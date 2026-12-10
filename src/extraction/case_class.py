"""Which workflow a received document or message belongs to (the case class), with a confidence and the signals
used. Format-independent: works on any parsed document's text. Below TRIAGE_BELOW the case goes to a person.

A printed document title decides directly (an invoice is a payment request). Free text (e-mails, notes, voice
messages, spreadsheets without a title) is scored with phrase lists per class; the confidence is the winner's share
of the score, so a message that talks about two things (a damaged pallet that leaks) lands in triage, not in a guess.
Rules were written from the domain, not fitted to evaluation labels."""

import re

VERSION = "case-class-1"
TRIAGE_BELOW = 0.70

FROM_DOC_TYPE = {"invoice": "payment_request", "credit_note": "return", "purchase_order": "purchase_order",
                 "contract": "other", "statement": "other", "quote": "other"}

# (pattern, weight). Patterns are phrases, matched case-insensitively on word boundaries.
PHRASES: dict[str, list[tuple[str, float]]] = {
    "hazard": [(r"hazard(ous)?", 3), (r"leak(ing|ed|s)?", 3), (r"spill(ed|age|ing)?", 3), (r"fire (exit|door|alarm)", 3),
               (r"smoke", 3), (r"fumes?", 3), (r"injur(y|ed|ies)", 3), (r"unsafe", 3), (r"toxic|corrosive|flammable", 3),
               (r"(broken|collapsed|damaged|leaning) rack(ing|s)?", 3), (r"blocked (exit|aisle|walkway)", 3),
               (r"(electric(al)?|exposed) (wire|wiring|cable)s?", 3), (r"safety (risk|issue|concern|incident)", 3),
               (r"evacuat(e|ed|ion)", 3), (r"chemical", 2), (r"slip(ped|pery)?", 1), (r"danger(ous)?", 2)],
    "stuck_stock": [(r"stuck", 3), (r"(held|holding|detained) (at|in|by) (customs|the port|the dock|dock)", 3),
                    (r"not (moving|shipped|dispatched|picked)", 2), (r"back-?order(ed|s)?", 3), (r"stock (is )?held", 3),
                    (r"(sitting|waiting) (at|in) (the )?(dock|bay|warehouse|yard|port)", 3), (r"customs (hold|clearance)", 3),
                    (r"(pallets?|containers?|shipment) (has|have)? ?not (arrived|moved|cleared)", 3), (r"awaiting (delivery|stock)", 2),
                    (r"out of stock", 2), (r"delayed (shipment|delivery|stock)", 2), (r"dock", 1), (r"pallets?", 1)],
    "error": [(r"(wrong|incorrect) (amount|price|total|quantity|item|invoice|address|account)", 3), (r"overcharg(ed|e)", 3),
              (r"charged twice|double[- ]charged|duplicate (charge|payment|billing)", 3), (r"(system|edi|sync|integration|portal) (error|failure|fault|outage)", 3),
              (r"error", 2), (r"mistake", 2), (r"mis-?ship(ped|ment)", 3), (r"discrepanc(y|ies)", 2), (r"(does not|doesn't) match", 2),
              (r"billed (for|twice)", 2), (r"incorrect(ly)?", 1), (r"failed to (post|sync|load|send)", 3)],
    "return": [(r"return(ed|ing|s)?\b(?! policy)", 2), (r"\brma\b", 3), (r"return (authori[sz]ation|request)", 3),
               (r"send (it|them|the goods|the items) back", 3), (r"refund", 2), (r"credit (note|memo)", 3),
               (r"(arrived|delivered) damaged|damaged (on|in) (arrival|transit)", 2), (r"faulty|defective", 2)],
    "payment_request": [(r"please (pay|remit|process (the |our )?payment)", 3), (r"payment request", 3), (r"amount due", 3),
                        (r"invoice (no|number|#|attached|enclosed)", 3), (r"remit(tance)? to", 2), (r"(overdue|outstanding) (invoice|balance|payment)", 2),
                        (r"total due", 3), (r"due date", 1), (r"\binvoice\b", 1)],
    "purchase_order": [(r"purchase order", 3), (r"purchase requisition|requisition", 3), (r"please (order|purchase|buy)", 3),
                       (r"(raise|create|issue) a (po|purchase order)", 3), (r"(we|i) (need|would like) to order", 3),
                       (r"request (to|for) (order|purchase)", 3), (r"quotation accepted", 2)],
}
COMPILED = {c: [(re.compile(rf"\b(?:{p})\b", re.I), w) for p, w in ps] for c, ps in PHRASES.items()}


def case_class(doc_type: str, doc_type_confidence: float, text: str) -> dict:
    """-> {class, confidence, signals}"""
    if doc_type in FROM_DOC_TYPE and doc_type_confidence >= 0.9:
        return {"class": FROM_DOC_TYPE[doc_type], "confidence": round(doc_type_confidence, 3),
                "signals": [f"document title: {doc_type.replace('_', ' ')}"]}
    scores: dict[str, float] = {}
    signals: dict[str, list[str]] = {}
    for c, pats in COMPILED.items():
        for rx, w in pats:
            hits = rx.findall(text)
            if hits:
                scores[c] = scores.get(c, 0) + w * min(len(hits), 3)
                signals.setdefault(c, []).append(rx.search(text).group(0).lower())
    if doc_type in FROM_DOC_TYPE:  # a weak title signal (no title, but invoice + total) still counts
        c = FROM_DOC_TYPE[doc_type]
        scores[c] = scores.get(c, 0) + 6 * doc_type_confidence
        signals.setdefault(c, []).append(f"looks like a {doc_type.replace('_', ' ')}")
    if not scores:
        return {"class": "other", "confidence": 0.5, "signals": ["no class signal in the text"]}
    # Safety first: any clear hazard signal wins over a stronger commercial one, but at reduced confidence so a
    # person confirms it (it is routed to safety straight away, at critical priority).
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best, top = ranked[0]
    total = sum(scores.values())
    conf = top / total if total else 0.0
    if top < 3:       # one weak phrase is not enough to route
        conf = min(conf, 0.6)
    if best != "hazard" and scores.get("hazard", 0) >= 3:
        best, conf = "hazard", min(0.69, scores["hazard"] / total)
    return {"class": best, "confidence": round(conf, 3),
            "signals": [f"{c}: {', '.join(dict.fromkeys(signals[c]))} (score {scores[c]:g})" for c, _ in ranked[:3]]}
