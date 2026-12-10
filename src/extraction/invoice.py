"""Invoice field extraction (PLAN.md §4.2, M4): fields found by their printed labels, each with the page, box
and confidence it came from. Deterministic, no LLM: values that cannot be read or parsed are left empty,
and fields below CONFIDENCE_MIN are withheld from the engine, which then holds the invoice (fail closed)."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from core.engine import REQUIRED
from core.policy import CONFIDENCE_MIN
from ingest.schema import Segment, full_text, rows

EXTRACTOR_VERSION = "labels-4"
MONEY = re.compile(r"^-?\d{1,3}(?:,?\d{3})*\.\d{2}$")
CURRENCY = re.compile(r"^(?:[$€£]|USD|EUR|GBP)|(?:[$€£]|USD|EUR|GBP)$")
DATE_FORMATS = ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y")
BANK = re.compile(r"Remit to:?\s*(?P<name>.+?)\s+Account\s*(?P<number>\d+)\s+SWIFT\s*(?P<swift>[A-Z0-9]{4,11})", re.I)


def _money(s: str | None) -> Decimal | None:
    s = CURRENCY.sub("", (s or "").replace(" ", "")).strip()
    return Decimal(s.replace(",", "")) if MONEY.match(s) else None


def _terms(s: str) -> int | None:
    if (m := re.fullmatch(r"net\s*(\d+)\s*days?", s, re.I)):
        return int(m.group(1))
    return 0 if re.fullmatch(r"due on receipt", s, re.I) else None


def _date(s: str) -> date | None:
    """ISO or a month spelled out. All-numeric forms like 03/04/2013 are ambiguous (day/month) and stay unread."""
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s.strip().rstrip("."), fmt).date()
        except ValueError:
            pass
    return None


def _qty(s: str | None) -> Decimal | None:
    try:
        q = Decimal((s or "").replace(",", ""))
        return q if q >= 0 else None
    except InvalidOperation:
        return None


class _Doc:
    def __init__(self, segs: list[Segment]):
        self.segs, self.rows = segs, rows(segs)
        self.fields: dict = {}
        self.prov: dict = {}

    def put(self, name, value, *src: Segment):
        if value is None:
            return
        self.fields[name] = value
        self.prov[name] = {"value": value if isinstance(value, (str, int)) else str(value),
                           "page": src[0].page, "bbox": [round(v, 4) for v in src[0].bbox],
                           "confidence": min(s.conf for s in src)}

    def labelled(self, label: str, parse=lambda v: v or None):
        """(parsed value, label segment, value segment) for the first `label` whose value parses. The value is printed
        after the label in the same segment, to its right on the same row, or just below it."""
        pat = re.compile(rf"^(?:{label})\s*:?\s*(?P<rest>.*)$", re.I)
        for s in self.segs:
            if not (m := pat.match(s.text)):
                continue
            cands = [s] if m["rest"].strip() else []
            right = [o for o in self.segs if o.page == s.page and o is not s and abs(o.cy - s.cy) < 0.6 * s.h
                     and s.bbox[2] - 0.005 <= o.bbox[0] < s.bbox[2] + 0.2 and not o.text.endswith(":")]
            below = [o for o in self.segs if o.page == s.page and 0 < o.cy - s.cy < 3 * s.h
                     and abs(o.bbox[0] - s.bbox[0]) < 0.02 and not o.text.endswith(":")]
            cands += sorted(right, key=lambda o: o.bbox[0])[:1] + sorted(below, key=lambda o: o.cy)[:1]
            for o in cands:
                if (v := parse(m["rest"].strip() if o is s else o.text)) is not None:
                    return v, s, o
        return None


def extract_invoice(segs: list[Segment]) -> dict:
    """-> {"fields": Invoice-shaped dict, "provenance": {field: {value, page, bbox, confidence}}, "low_confidence": [...]}"""
    d = _Doc(segs)
    number = lambda v: v if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_.-]*", v) else None
    if (v := d.labelled(r"(?:invoice|credit note)\s*(?:no\.?|number|id|#)", number)):
        d.put("invoice_number", *v)
    if (v := d.labelled(r"(?:invoice\s+)?date", lambda t: (x := _date(t)) and x.isoformat())):
        d.put("invoice_date", *v)
    if (v := d.labelled(r"po\s*(?:number|no\.?|#)", lambda t: int(t) if t.isdigit() else None)):
        d.put("po_ref", *v)
    if (v := d.labelled("terms", _terms)):
        d.put("payment_terms_days", *v)
    _supplier(d)
    _totals(d)
    _lines(d)
    for s in segs:
        if (m := BANK.search(s.text)):
            d.put("bank", {"account_name": m["name"].strip(), "number": m["number"], "swift": m["swift"].upper()}, s)
            break
    d.fields["text"] = full_text(segs)
    low = sorted(k for k, p in d.prov.items() if p["confidence"] < CONFIDENCE_MIN)
    return {"fields": d.fields, "provenance": d.prov, "low_confidence": low}


def _supplier(d: _Doc):
    # The letterhead: the supplier's name sits directly above its address and accounts@ e-mail line.
    mail = next((s for s in d.segs if s.page == 1 and re.match(r"^accounts\s*@", s.text, re.I)), None)
    if mail is None:  # no letterhead (spreadsheets, text, transcripts): a labelled "Supplier: ..." field
        not_label = re.compile(r"^(invoice|po\b|purchase|date|terms|bill|ship|total|sub ?total|tax|vat)", re.I)
        if (v := d.labelled(r"supplier(?: name)?|vendor(?: name)?|from", lambda x: x if x and not not_label.match(x) else None)):
            d.put("supplier_name", v[0], v[2])
        return
    block = [s for s in d.segs if s.page == 1 and abs(s.bbox[0] - mail.bbox[0]) < 0.02 and 0 < mail.cy - s.cy < 0.12]
    if block:
        top = min(block, key=lambda s: s.cy)
        d.put("supplier_name", top.text, top)


def _totals(d: _Doc):
    for label, field in (("subtotal", "net"), (r"(?:credit )?total(?: due| amount)?(?: \([A-Z]{3}\))?", "total")):
        if (v := d.labelled(label, _money)):
            d.put(field, *v)
            if field == "total" and (m := re.search(r"\(([A-Z]{3})\)", v[1].text)):
                d.put("currency", m.group(1), v[1])
    if (v := d.labelled(r"tax\s*\d+(?:\.\d+)?\s*%", _money)):
        d.put("tax", *v)
        rate = re.search(r"(\d+(?:\.\d+)?)\s*%", v[1].text).group(1)
        d.put("tax_rate", str(Decimal(rate) / 100), v[1])


COLS = ("description", "qty", "unit_price", "amount")
HEAD = {"description": "description", "qty": "qty", "unit price": "unit_price", "amount": "amount"}
END = re.compile(r"^(subtotal|total|credit total|continued on next page|remit to|tax \d)", re.I)


def _lines(d: _Doc):
    lines, srcs, cols = [], [], None
    for row in d.rows:
        heads = {HEAD[s.text.lower()]: s.bbox[0] for s in row if s.text.lower() in HEAD}
        if len(heads) == 4:
            cols = heads
            continue
        if cols is None:
            continue
        if any(END.match(s.text) for s in row) or row[0].bbox[1] > 0.88:  # totals block or page footer
            cols = None
            continue
        cells: dict[str, list[Segment]] = {}
        for s in row:
            col = min(COLS, key=lambda c: abs(cols[c] - s.bbox[0]))
            cells.setdefault(col, []).append(s)
        text = {c: " ".join(s.text for s in v) for c, v in cells.items()}
        if set(text) == {"description"} and lines:  # wrapped description continues the line above
            lines[-1]["description"] += " " + text["description"]
            srcs[-1] += cells["description"]
            continue
        qty, price, amount = _qty(text.get("qty")), _money(text.get("unit_price")), _money(text.get("amount"))
        if not text.get("description") or qty is None or price is None:
            lines, srcs = None, None  # a row we cannot read: withhold all lines rather than guess (fail closed)
            break
        lines.append({"description": text["description"], "qty": str(qty), "unit_price": str(price),
                      "amount": str(amount) if amount is not None else None})
        srcs.append([s for v in cells.values() for s in v])
    if lines:
        d.fields["lines"] = lines
        d.prov["lines"] = {"value": f"{len(lines)} lines", "page": srcs[0][0].page, "bbox": [round(v, 4) for v in srcs[0][0].bbox],
                           "confidence": min(s.conf for src in srcs for s in src)}
    elif lines is None:
        d.prov["lines"] = {"value": None, "page": None, "bbox": None, "confidence": 0.0}


def for_engine(extraction: dict) -> dict:
    """The fields the checks engine may use: anything read below CONFIDENCE_MIN is withheld, so the engine
    reports it as missing and holds the invoice instead of deciding on a guess."""
    low = set(extraction["low_confidence"])
    return {k: v for k, v in extraction["fields"].items() if k not in low and v is not None}


def missing_fields(extraction: dict) -> list[str]:
    """Required fields the checks engine will not get (unread, unparseable or low confidence): the reason an
    invoice in an unknown layout is held."""
    usable = for_engine(extraction)
    return [f for f in REQUIRED if f not in usable] + ([] if usable.get("lines") else ["lines"])
