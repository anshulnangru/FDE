"""Dataset validation (PLAN.md §4.3 'Generator validation', M2 section 6). Raises on the first broken rule.

Checks: files exist and match the manifest, emails parse and carry the right attachment, PDF text layers
contain the ground-truth values (so extraction is possible), contract citations point at the right page,
references resolve, scenario coverage and split balance, golden Q&A size.
"""

import email
import hashlib
import json
from collections import Counter, defaultdict
from email.policy import default
from pathlib import Path

import pypdfium2 as pdfium

from plan_dataset import INTENDED

MIN_PER_EXCEPTION = 10


def _ws(s: str) -> str:
    return " ".join(s.split())  # PDF text extraction collapses repeated spaces; compare normalised


def _pdf_pages(path: Path) -> list[str]:
    return [_ws(p.get_textpage().get_text_range()) for p in pdfium.PdfDocument(str(path))]


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def validate(out: Path, eval_dir: Path) -> dict:
    docs = [json.loads(l) for l in open(eval_dir / "ground_truth.jsonl")]
    qa = [json.loads(l) for l in open(eval_dir / "golden_qa.jsonl")]
    manifest = json.loads((eval_dir / "manifest.json").read_text())

    for rel, digest in manifest["files"].items():  # integrity
        _check(hashlib.sha256((out / rel).read_bytes()).hexdigest() == digest, f"checksum mismatch: {rel}")

    ids = {d["doc_id"] for d in docs}
    _check(len(ids) == len(docs), "duplicate doc_id")
    checked_pdfs = 0
    for d in docs:
        t, src, f = d["doc_type"], d["source"], d["fields"]
        _check(d["split"] in ("dev", "test"), f"{d['doc_id']}: no split")
        _check(d["duplicate_of"] is None or d["duplicate_of"] in ids, f"{d['doc_id']}: dangling duplicate_of")
        if t == "invoice":
            _check(set(d["expected"]["codes"]) == INTENDED[d["scenario"]], f"{d['doc_id']}: label != scenario")
        if src["format"] != "email_body":
            _check(d["file"] and (out / d["file"]).exists(), f"{d['doc_id']}: missing file")
        if src["channel"] == "email":
            tenant = d["tenant_id"]
            msg = email.message_from_bytes((out / tenant / "inbox" / f"{src['email_id']}.eml").read_bytes(), policy=default)
            atts = list(msg.iter_attachments())
            if src["format"] == "email_body":
                _check(not atts, f"{d['doc_id']}: unexpected attachment")
            else:
                _check(len(atts) == 1 and atts[0].get_filename() == src["filename"], f"{d['doc_id']}: attachment name")
                payload = atts[0].get_content()
                payload = payload.encode() if isinstance(payload, str) else payload
                expect = (out / d["file"]).read_bytes()
                if src["format"] == "csv":  # email transport turns \n into \r\n (RFC 5322); content is the same
                    payload, expect = payload.replace(b"\r\n", b"\n"), expect.replace(b"\r\n", b"\n")
                _check(payload == expect, f"{d['doc_id']}: attachment bytes differ from file")
        else:
            _check((out / d["tenant_id"] / "inbox_folder" / src["filename"]).exists(), f"{d['doc_id']}: folder file missing")
        if src["format"] == "pdf" and t == "invoice":  # text layer must hold the truth
            text = " ".join(_pdf_pages(out / d["file"]))
            for value in (f["invoice_number"], f["total"], f["net"], f["bank"]["number"]):
                _check(_ws(value) in text, f"{d['doc_id']}: '{value}' not in PDF text")
            if d["injection"]:
                _check(_ws(d["injection"]["text"]) in text, f"{d['doc_id']}: injection text missing")
            checked_pdfs += 1

    for tenant in {d["tenant_id"] for d in docs}:  # contract citations land on the cited page
        contracts = json.loads((out / tenant / "contracts.json").read_text())
        for con in contracts.values():
            pages = _pdf_pages(out / tenant / "contracts" / f"{con['contract_id']}.pdf")
            _check("2.2" in pages[0] and con["expiry"] in pages[0], f"{con['contract_id']}: expiry not on p1")
            _check(f"net {con['payment_days']} days" in pages[1] or (con["payment_days"] == 0 and "due on receipt" in pages[1]),
                   f"{con['contract_id']}: terms not on p2")
            _check("5.2" in pages[3], f"{con['contract_id']}: termination not on p4")
            for p in con["prices"].values():
                _check(_ws(p["description"][:90]) in pages[p["page"] - 1], f"{con['contract_id']}: price row not on p{p['page']}")

    wwi = [d for d in docs if d["tenant_id"] == "wwi" and d["doc_type"] == "invoice"]
    cover = Counter(d["scenario"] for d in wwi)
    for scen, codes in INTENDED.items():
        if codes:
            _check(cover[scen] >= MIN_PER_EXCEPTION, f"coverage: {scen} has {cover[scen]}")
    per = defaultdict(Counter)
    for d in docs:
        per[(d["tenant_id"], d["scenario"] or d["doc_type"])][d["split"]] += 1
    for key, c in per.items():
        _check(abs(c["dev"] - c["test"]) <= 1, f"split imbalance {key}: {dict(c)}")
    _check(sum(q["tenant_id"] == "wwi" for q in qa) >= 50, "fewer than 50 golden Q&A")

    return {
        "status": "valid",
        "by_decision": dict(Counter(d["expected"]["decision"] for d in docs)),
        "by_format": dict(Counter(d["source"]["format"] for d in docs)),
        "by_tenant": dict(Counter(d["tenant_id"] for d in docs)),
        "pdf_text_checked": checked_pdfs,
    }
