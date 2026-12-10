"""Verification of a case against reference data, per workflow. Code decides: findings and the recommendation come
from the checks engine (core/engine.py) and the rules below, never from a model.

Each run is stored as a new check_run row with an inputs_hash over everything the result depends on (effective
fields after corrections, reference data as_of dates, active waivers, engine version). Approvals are bound to that
hash, so any change to the inputs makes an earlier approval invalid."""

import hashlib
import json
import re

from rapidfuzz import fuzz

from core.engine import ReferenceUnavailable, evaluate, norm_name
from core.models import Invoice
from core.policy import CODES, LINK_SIMILARITY, finding
from services import cases as C
from services.db import DbFacts
from services.queries import RECOMMENDATION, reference_status

ENGINE_VERSION = "checks-3"
# Which extracted fields each finding is about, so its evidence can point at the file, page and box they came from.
FINDING_FIELDS = {
    "ARITHMETIC_ERROR": ("net", "tax", "total", "lines"), "PRICE_OVER_CONTRACT": ("lines",), "QTY_OVER_RECEIVED": ("lines",),
    "NO_PO": ("po_ref",), "BANK_DETAILS_CHANGED": ("bank",), "DUPLICATE_EXACT": ("invoice_number", "total"),
    "DUPLICATE_SUSPECT": ("invoice_number", "po_ref", "total"), "UNKNOWN_SUPPLIER": ("supplier_name",),
    "SANCTIONS_HIT": ("supplier_name",), "SANCTIONS_POSSIBLE": ("supplier_name",), "CONTRACT_EXPIRED": ("invoice_date",),
    "PAYMENT_TERMS_MISMATCH": ("payment_terms_days",), "MISSING_DATA": (), "ORIGINAL_NOT_FOUND": (),
    "RETURN_QTY_OVER_RECEIVED": ("lines",),
}
EDITORS = re.compile(r"ilovepdf|smallpdf|sejda|pdfescape|pdf-?xchange|foxit phantom|pdffiller|dochub|sodapdf|pdf candy|"
                     r"photoshop|gimp|paint\.net|pixelmator|canva", re.I)
PO_RX = re.compile(r"\bP\.?O\.?\s*(?:number|no\.?|#)?\s*:?\s*(\d{1,7})\b", re.I)
ORIG_RX = re.compile(r"(?:original|against|ref(?:erence)?|for)\s+invoice\s*(?:no\.?|number|#)?\s*:?\s*([A-Za-z0-9][A-Za-z0-9/_.-]{1,40})", re.I)


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _document(conn, case) -> dict:
    return conn.execute("select document_id, filename, mime, stored_path, parsed, received_at, doc_type from document "
                        "where document_id = %s", (case["document_id"],)).fetchone()


def _provenance(conn, case) -> dict:
    r = conn.execute("select extraction from invoice where invoice_id = %s", (case["document_id"],)).fetchone()
    return (r["extraction"] or {}).get("provenance", {}) if r else {}


def _sources(doc: dict, prov: dict, fields: tuple, corrected: set) -> list[dict]:
    out = []
    for f in fields:
        p = prov.get(f)
        if f in corrected:
            out.append({"field": f, "document_id": doc["document_id"], "filename": doc["filename"], "corrected": True})
        elif p and p.get("page"):
            out.append({"field": f, "document_id": doc["document_id"], "filename": doc["filename"], "page": p["page"],
                        "bbox": p.get("bbox"), "loc": p.get("loc"), "confidence": p.get("confidence")})
    return out or [{"document_id": doc["document_id"], "filename": doc["filename"]}]


def tamper_signals(meta: dict) -> list[str]:
    """Signs a file was edited after it was made. Risk flags only: absence proves nothing, presence proves nothing."""
    out = []
    if meta.get("incremental_updates", 0) > 0:
        out.append(f"PDF was saved {meta['incremental_updates']} more time(s) after it was first written (incremental update)")
    cd, md = meta.get("creation_date"), meta.get("mod_date")
    if cd and md and str(md) > str(cd) and str(md)[:12] != str(cd)[:12]:
        out.append(f"modified ({md}) after it was created ({cd})")
    for k in ("producer", "creator", "software"):
        if meta.get(k) and EDITORS.search(str(meta[k])):
            out.append(f"{k} is an editing tool: {meta[k]}")
    if meta.get("has_javascript"):
        out.append("PDF contains JavaScript")
    return out


def _file_meta(svc, doc) -> dict:
    import storage
    from parsers.meta import file_metadata

    data = storage.get(svc.settings, "store", doc["stored_path"])
    if data is None:
        return {"_unavailable": "stored file missing"}
    try:
        return file_metadata(data, doc["mime"]) or {}
    except Exception as e:  # noqa: BLE001 - a metadata reader failure is a not-performed check, never a pass
        return {"_unavailable": f"metadata unreadable: {type(e).__name__}"}


def _ref_versions(ctx_like) -> dict:
    return {s["source"]: s.get("as_of") for s in reference_status(ctx_like)["sources"]}


class _CtxLike:  # reference_status/DbFacts need (conn, erp); the pipeline has no request Ctx
    def __init__(self, svc, conn, tenant):
        self.svc, self.conn, self.erp = svc, conn, svc.erps.get(tenant)


def run(svc, conn, case: dict, trigger: str) -> dict:
    """Verify the case and store a new check_run. -> the stored row (as dict)."""
    cx = _CtxLike(svc, conn, case["tenant_id"])
    doc = _document(conn, case)
    w = case["workflow"]
    waivers = {(r["code"], r["evidence_hash"]) for r in conn.execute(
        "select code, evidence_hash from waiver where case_id = %s and revoked_at is null", (case["case_id"],))}
    fields = C.effective_fields(conn, case)
    corrected = set(C.corrections(conn, case["case_id"]))
    prov = _provenance(conn, case)
    findings, performed, not_performed, risk = [], [], [], {}
    amount = currency = supplier_id = None

    kind = C.wf(case).kind
    if kind == "document":
        inv = Invoice.model_validate({k: v for k, v in fields.items() if k in Invoice.model_fields})
        facts = DbFacts(conn, cx.erp, svc.screener, doc["received_at"], case["document_id"])
        a = evaluate(inv, facts)
        supplier_id, amount, currency = a.supplier_id, inv.total, inv.currency
        keep = set(C.wf(case).required_checks) | {"MISSING_DATA", "REFERENCE_UNAVAILABLE", "SUSPICIOUS_CONTENT"}
        if w == "return":  # credit notes: no PO is fine, a "duplicate" is the original being credited
            keep -= {"NO_PO", "DUPLICATE_EXACT", "DUPLICATE_SUSPECT"}
        raw = [f.model_dump(mode="json") for f in a.findings if f.code in keep]
        if w == "return":
            raw += _return_checks(conn, cx, inv, fields)
        if w == "purchase_order":
            raw = [f for f in raw if not (f["code"] == "MISSING_DATA" and set(f["evidence"].get("fields", [])) <= {"invoice_number"})]
        meta = _file_meta(svc, doc)
        if "_unavailable" in meta:
            raw.append(finding("REFERENCE_UNAVAILABLE", f"Document tamper check not performed: {meta['_unavailable']}. Held.",
                               check="document metadata", source="file").model_dump(mode="json"))
        elif (sig := tamper_signals(meta)):
            raw.append(finding("DOCUMENT_TAMPER_RISK", "The file shows signs of editing after it was created: " + "; ".join(sig)
                               + ". This is a risk flag, not proof the document is forged.", signals=sig, metadata=meta)
                       .model_dump(mode="json"))
        for f in raw:
            f["sources"] = _sources(doc, prov, FINDING_FIELDS.get(f["code"], ()), corrected)
            f["waived"] = (f["code"], C.evidence_hash(f)) in waivers and CODES.get(f["code"]) == "soft"
            if f["code"] == "REFERENCE_UNAVAILABLE":
                not_performed.append(f["evidence"])
        findings = raw
        performed = [c for c in C.wf(case).required_checks
                     if not any(np.get("check") and c in _covers(np["check"]) for np in not_performed)]
        risk = _risk(findings)
    elif kind == "ticket":
        risk, performed, not_performed = _lookups(conn, cx, case, doc, fields)
    else:
        performed = []

    open_ = [f for f in findings if not f.get("waived")]
    sev = {f["severity"] for f in open_}
    rec = None
    if kind == "document":
        rec = RECOMMENDATION["reject" if "hard" in sev else "hold" if sev else "approve"]
    inputs = {"engine": ENGINE_VERSION, "workflow": w, "fields": {k: v for k, v in fields.items() if k != "text"},
              "text": _hash(fields.get("text", "")), "waivers": sorted(waivers), "reference": _ref_versions(cx)}
    run_no = (conn.execute("select coalesce(max(run_no), 0) + 1 as n from check_run where case_id = %s",
                           (case["case_id"],)).fetchone()["n"])
    from psycopg.types.json import Jsonb
    row = conn.execute(
        "insert into check_run (tenant_id, case_id, run_no, trigger, inputs_hash, recommendation, findings, checks_performed,"
        " checks_not_performed, risk) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *",
        (case["tenant_id"], case["case_id"], run_no, trigger, _hash(inputs), rec, Jsonb(json.loads(json.dumps(findings, default=str))),
         performed, Jsonb(json.loads(json.dumps(not_performed, default=str))), Jsonb(json.loads(json.dumps(risk, default=str))))).fetchone()
    conn.execute("update case_file set recommendation = %s, supplier_id = coalesce(%s, supplier_id), amount = coalesce(%s, amount),"
                 " currency = coalesce(%s, currency), risk_flags = %s where case_id = %s",
                 (rec, supplier_id, amount, currency, risk.get("flags", []), case["case_id"]))
    # Approvals given on other inputs are no longer valid (corrections already revoke; this also covers reference reloads).
    stale = conn.execute("select count(*) as n from approval where case_id = %s and revoked_at is null and kind <> 'payment_release'"
                         " and decision in ('approved','released') and basis_hash <> %s", (case["case_id"], row["inputs_hash"])).fetchone()["n"]
    if stale:
        C.revoke_approvals(conn, case, "Checks re-run on different inputs; earlier approval no longer applies")
    return row


def _covers(check_label: str) -> set[str]:
    """Which required check codes a not-performed check (engine label) stands for."""
    lab = check_label.lower()
    out = set()
    if "vendor master" in lab:
        out |= {"UNKNOWN_SUPPLIER", "BANK_DETAILS_CHANGED", "DUPLICATE_EXACT", "DUPLICATE_SUSPECT"}
    if "contract" in lab or "price" in lab:
        out |= {"PRICE_OVER_CONTRACT", "CONTRACT_EXPIRED", "PAYMENT_TERMS_MISMATCH", "NO_PO", "QTY_OVER_RECEIVED"}
    if "3-way" in lab or "goods received" in lab:
        out |= {"NO_PO", "QTY_OVER_RECEIVED"}
    if "sanctions" in lab:
        out |= {"SANCTIONS_HIT", "SANCTIONS_POSSIBLE"}
    if "metadata" in lab:
        out |= {"DOCUMENT_TAMPER_RISK"}
    if "original" in lab:
        out |= {"ORIGINAL_NOT_FOUND", "RETURN_QTY_OVER_RECEIVED"}
    return out


def _risk(findings: list[dict]) -> dict:
    """Authenticity and duplicate risk, summarised from the findings. Flags risk; never certifies a document."""
    names = {"UNKNOWN_SUPPLIER": "unknown supplier", "BANK_DETAILS_CHANGED": "bank details changed",
             "ARITHMETIC_ERROR": "totals do not add up", "SANCTIONS_HIT": "sanctions match", "SANCTIONS_POSSIBLE": "possible sanctions match",
             "DOCUMENT_TAMPER_RISK": "signs of editing", "DUPLICATE_EXACT": "exact duplicate", "DUPLICATE_SUSPECT": "possible duplicate",
             "SUSPICIOUS_CONTENT": "instructions aimed at automation"}
    flags = [names[f["code"]] for f in findings if f["code"] in names]
    high = {"sanctions match", "exact duplicate", "bank details changed", "signs of editing"}
    level = "high" if set(flags) & high else "medium" if flags else "low"
    return {"level": level, "flags": flags,
            "note": "Risk indicators only. The system never states that a document is genuine."}


def _return_checks(conn, cx, inv: Invoice, fields: dict) -> list[dict]:
    out = []
    text = fields.get("text") or ""
    m = ORIG_RX.search(text)
    if m:
        number = m.group(1)
        hit = conn.execute("select 1 from invoice where kind = 'invoice' and fields->>'invoice_number' = %s limit 1", (number,)).fetchone()
        if hit is None and cx.erp is not None and inv.supplier_name:
            sup = conn.execute("select erp_supplier_id from supplier where onboarded and upper(name) = upper(%s)",
                               (inv.supplier_name,)).fetchone()
            try:
                if sup and sup["erp_supplier_id"]:
                    hit = any(r["invoice_number"] == number for r in cx.erp.supplier_invoices(sup["erp_supplier_id"]))
            except ReferenceUnavailable as e:
                out.append(finding("REFERENCE_UNAVAILABLE", f"Original invoice lookup not performed: {e.source} unavailable.",
                                   check="original invoice lookup", source=e.source).model_dump(mode="json"))
                hit = True
        if not hit:
            out.append(finding("ORIGINAL_NOT_FOUND", f"Original invoice {number} is not on file for this supplier.",
                               original=number).model_dump(mode="json"))
    else:
        out.append(finding("ORIGINAL_NOT_FOUND", "The credit note or return names no original invoice.").model_dump(mode="json"))
    if inv.po_ref is not None and cx.erp is not None:
        try:
            po = cx.erp.purchase_order(inv.po_ref)
        except ReferenceUnavailable as e:
            po = None
            out.append(finding("REFERENCE_UNAVAILABLE", f"Return quantity check not performed: {e.source} unavailable.",
                               check="original PO lookup", source=e.source).model_dump(mode="json"))
        over = []
        for line in inv.lines if po else ():
            best = max(po["lines"], key=lambda l: fuzz.ratio(norm_name(l["description"]), norm_name(line.description)), default=None)
            if best and fuzz.ratio(norm_name(best["description"]), norm_name(line.description)) >= LINK_SIMILARITY \
                    and line.qty > best["received_qty"]:
                over.append({"line": line.description, "returned": str(line.qty), "received": best["received_qty"]})
        if over:
            out.append(finding("RETURN_QTY_OVER_RECEIVED", f"{len(over)} line(s) return more than PO {inv.po_ref} received.",
                               po_id=inv.po_ref, lines=over).model_dump(mode="json"))
    return out


def _lookups(conn, cx, case, doc, fields) -> tuple[dict, list, list]:
    """Operational messages: look up the POs they mention so the department sees ordered vs received at once."""
    from ingest.schema import ParsedDocument

    parsed = ParsedDocument.from_json(doc["parsed"])
    text = " ".join(parsed.page_text(n) for n in range(1, parsed.page_count + 1))
    pos = sorted({int(x) for x in PO_RX.findall(text)} | ({int(fields["po_ref"])} if str(fields.get("po_ref", "")).isdigit() else set()))
    facts, missing = [], []
    if not pos:
        return {"purchase_orders": [], "flags": [], "note": "The message names no PO number."}, ["REFERENCE_LOOKUP"], []
    if cx.erp is None:
        return {"purchase_orders": [], "flags": []}, [], [{"check": "PO lookup", "source": "ERP", "reason": "no ERP configured"}]
    try:
        for n in pos[:10]:
            po = cx.erp.purchase_order(n)
            if po is None:
                missing.append(n)
                continue
            facts.append({"po_id": n, "supplier_id": po["supplier_id"], "order_date": po["order_date"],
                          "expected_delivery_date": po.get("expected_delivery_date"),
                          "lines": [{"description": l["description"], "ordered": l["ordered_qty"], "received": l["received_qty"],
                                     "backordered": max(0, l["ordered_qty"] - l["received_qty"])} for l in po["lines"]]})
    except ReferenceUnavailable as e:
        return {"purchase_orders": facts, "flags": []}, [], [{"check": "PO lookup", "source": e.source, "reason": e.reason}]
    flags = [f"PO {n} not found in the ERP" for n in missing]
    flags += [f"PO {f['po_id']}: {sum(1 for l in f['lines'] if l['backordered'])} line(s) not fully received" for f in facts
              if any(l["backordered"] for l in f["lines"])]
    return {"purchase_orders": facts, "not_found": missing, "flags": flags}, ["REFERENCE_LOOKUP"], []

