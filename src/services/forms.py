"""Company forms filled automatically from the case's documents. Every field carries its value, where it came from
(file, page, box or cell/line/time), the read confidence, and `uncertain` when a person should look at it: low
confidence, not found, or computed from uncertain inputs. Forms are versioned (a new row per change)."""

from datetime import date, timedelta
from decimal import Decimal

from psycopg.types.json import Jsonb

from core.models import last4
from services import cases as C

UNCERTAIN_BELOW = 0.90

# form type per workflow: [(key, label, required, how)] ; how = extracted field name, or a callable(ctx dict)
FORMS = {
    "payment_request": ("ap_invoice_voucher", "AP invoice voucher"),
    "return": ("credit_memo_request", "Credit memo / return authorisation"),
    "purchase_order": ("po_approval", "Purchase order approval"),
    "stuck_stock": ("issue_ticket", "Issue ticket"),
    "error": ("issue_ticket", "Issue ticket"),
    "hazard": ("incident_report", "Safety incident report"),
}


def _due(f):
    try:
        return (date.fromisoformat(str(f["invoice_date"])) + timedelta(days=int(f["payment_terms_days"]))).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


SPECS = {
    "ap_invoice_voucher": [
        ("supplier_id", "Supplier ID", True, lambda x: x["case"]["supplier_id"], ("supplier_name",)),
        ("supplier_name", "Supplier name", True, "supplier_name", None),
        ("invoice_number", "Invoice number", True, "invoice_number", None),
        ("invoice_date", "Invoice date", True, "invoice_date", None),
        ("po_number", "PO number", False, "po_ref", None),
        ("currency", "Currency", True, "currency", None),
        ("net", "Net amount", True, "net", None),
        ("tax", "Tax", True, "tax", None),
        ("total", "Total", True, "total", None),
        ("payment_terms_days", "Payment terms (days)", False, "payment_terms_days", None),
        ("due_date", "Due date", False, lambda x: _due(x["fields"]), ("invoice_date", "payment_terms_days")),
        ("bank_account", "Remit-to account", True, lambda x: last4((x["fields"].get("bank") or {}).get("number")) or None, ("bank",)),
        ("cost_centre", "Department", True, lambda x: x["case"]["department"], ()),
    ],
    "credit_memo_request": [
        ("supplier_name", "Supplier name", True, "supplier_name", None),
        ("credit_number", "Credit note number", True, "invoice_number", None),
        ("credit_date", "Credit note date", True, "invoice_date", None),
        ("po_number", "PO number", False, "po_ref", None),
        ("total", "Credit amount", True, "total", None),
        ("currency", "Currency", True, "currency", None),
    ],
    "po_approval": [
        ("supplier_name", "Supplier name", True, "supplier_name", None),
        ("po_number", "PO number", False, "po_ref", None),
        ("order_date", "Date", True, "invoice_date", None),
        ("total", "Order total", True, "total", None),
        ("currency", "Currency", True, "currency", None),
        ("lines", "Line count", True, lambda x: len(x["fields"].get("lines") or []) or None, ("lines",)),
    ],
    "issue_ticket": [
        ("summary", "Summary", True, lambda x: x["fields"].get("summary") or x["case"]["title"], ()),
        ("po_number", "PO number", False, lambda x: x["fields"].get("po_ref") or _first_po(x), ()),
        ("department", "Department", True, lambda x: x["case"]["department"], ()),
        ("reported_at", "Reported at", True, lambda x: x["doc"]["received_at"].isoformat(timespec="minutes"), ()),
    ],
    "incident_report": [
        ("summary", "What happened", True, lambda x: x["fields"].get("summary") or x["case"]["title"], ()),
        ("location", "Location", True, lambda x: x["fields"].get("location") or _location(x), ()),
        ("reported_at", "Reported at", True, lambda x: x["doc"]["received_at"].isoformat(timespec="minutes"), ()),
        ("severity", "Severity", True, lambda x: x["case"]["priority"], ()),
    ],
}


def _first_po(x):
    pos = (x["check"]["risk"] or {}).get("purchase_orders") if x["check"] else None
    return pos[0]["po_id"] if pos else None


def _location(x):
    import re

    m = re.search(r"\b(aisle|dock|bay|zone|warehouse|rack|loading area|yard)\s*[A-Z0-9-]{0,6}\b", x["text"], re.I)
    return m.group(0) if m else None


def fill(conn, case: dict, check: dict | None) -> dict | None:
    spec = FORMS.get(case["workflow"])
    if spec is None:
        return None
    form_type, _ = spec
    doc = conn.execute("select document_id, filename, received_at, parsed from document where document_id = %s",
                       (case["document_id"],)).fetchone()
    fields = C.effective_fields(conn, case)
    corrected = set(C.corrections(conn, case["case_id"]))
    prov = (conn.execute("select extraction from invoice where invoice_id = %s", (case["document_id"],)).fetchone() or
            {"extraction": {}})["extraction"].get("provenance", {})
    text = "\n".join(s[1] for s in (doc["parsed"] or {}).get("segments", []))[:20000]
    x = {"case": case, "fields": fields, "doc": doc, "check": check, "text": text}
    out = []
    for key, label, required, how, deps in SPECS[form_type]:
        if callable(how):
            value, srcs = how(x), list(deps or ())
        else:
            value, srcs = fields.get(how), [how]
        value = str(value) if isinstance(value, Decimal) else value
        src, conf, was_corrected = None, None, any(d in corrected for d in srcs)
        for d in srcs:
            p = prov.get(d)
            if p and p.get("page"):
                src = {"document_id": doc["document_id"], "filename": doc["filename"], "page": p["page"],
                       "bbox": p.get("bbox"), "loc": p.get("loc")}
                conf = p.get("confidence") if conf is None else min(conf, p.get("confidence") or 0)
        if was_corrected:
            conf = 1.0
        # Uncertain: empty, or read from the document without enough confidence. Values that come from the case
        # itself (department, priority) or that a person corrected are known.
        uncertain = value in (None, "") or (bool(srcs) and not was_corrected and (conf is None or conf < UNCERTAIN_BELOW))
        out.append({"key": key, "label": label, "value": value, "required": required, "source": src,
                    "confidence": conf, "corrected": was_corrected, "uncertain": bool(uncertain)})
    status = "needs_review" if any(f["uncertain"] and f["required"] for f in out) else "complete"
    prev = C.latest_form(conn, case["case_id"])
    if prev and prev["fields"] == out and prev["status"] == status:
        return prev
    version = (prev["version"] + 1) if prev else 1
    return conn.execute("insert into form (tenant_id, case_id, form_type, version, fields, status, actor) values (%s,%s,%s,%s,%s,%s,%s)"
                        " returning *", (case["tenant_id"], case["case_id"], form_type, version, Jsonb(out), status, "system")).fetchone()
