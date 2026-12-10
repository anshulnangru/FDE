"""Document-type classifier (intake_classify_document). Rules over the document's own content: the title printed on
page 1 (e.g. "INVOICE", "CREDIT NOTE", "MASTER SUPPLY AGREEMENT"). Returns the signals used, so a reviewer can
see why. Format-independent: works on any parsed document."""

import re

from ingest.schema import ParsedDocument

VERSION = "classify-3"
TITLES = [(r"invoice|tax invoice", "invoice"), (r"credit note|credit memo", "credit_note"),
          (r"purchase order( request)?|purchase requisition", "purchase_order"),
          (r"quot(e|ation)", "quote"), (r"statement( of account)?", "statement"),
          (r"(master supply|services|supply|framework) agreement|contract", "contract")]


def classify(doc: ParsedDocument) -> dict:
    segs = doc.segments
    # Title: a short line on page 1 that is just the document type.
    for s in (s for s in segs if s.page == 1 and len(s.text) <= 40):
        for pat, t in TITLES:
            if re.fullmatch(pat, s.text.strip(" :"), re.I):
                return _out(t, round(0.95 * s.conf, 3), f"title '{s.text}' on page 1")
    text = " ".join(s.text for s in segs)
    if re.search(r"\binvoice\b", text, re.I) and re.search(r"\btotal\b", text, re.I):
        return _out("invoice", 0.6, "mentions 'invoice' and 'total' (no title)")
    return _out("other", 0.5, "no document-type signal")


def _out(t, conf, signal):
    return {"doc_type": t, "confidence": conf, "signals": [signal]}


def contract_number(doc: ParsedDocument) -> str | None:
    """The contract id printed on page 1 ("Contract No. C-WWI-S004"), used to link the PDF to the contract register."""
    for s in (s for s in doc.segments if s.page == 1):
        if (m := re.search(r"contract\s*(?:no\.?|number|#)\s*:?\s*([A-Z0-9][A-Z0-9-]{2,40})", s.text, re.I)):
            return m.group(1)
    return None
