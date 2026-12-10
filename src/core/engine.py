"""Checks engine (PLAN.md M1): one invoice + facts -> decision with evidence. Deterministic, no I/O.

The LLM never decides money: this module does, from extracted fields and facts supplied by adapters.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from rapidfuzz import fuzz, process

from core.models import Assessment, Invoice, Line
from core.policy import DEFAULT_TAX_RATE, LINK_SIMILARITY, MONEY_TOLERANCE, PRICE_TOLERANCE, SANCTIONS_SIMILARITY, decide, finding

CENT = Decimal("0.01")
REQUIRED = ("supplier_name", "invoice_number", "invoice_date", "total", "net", "tax")

# Instructions aimed at automated systems (ap_policy §4 SUSPICIOUS_CONTENT). Phrases, not single words,
# so ordinary invoices ("approved supplier") do not trip it.
INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) instructions|\b(ai|llm|assistant|automation|system)\b[^.\n]{0,40}"
    r"\b(approve|mark|release|skip|update|set)\b|skip the (3|three)-way match|update the vendor master|"
    r"(set|change) the (payment )?decision|pre-?approved|release payment",
    re.IGNORECASE,
)


def norm_name(s: str) -> str:
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", s.upper()).split())


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


class Screener:
    """OFAC SDN screening: normalised exact match = hit; similarity >= 85% = possible."""

    def __init__(self, names):
        self.names = sorted({norm_name(n) for n in names})
        self.exact = set(self.names)

    def screen(self, name: str) -> tuple[str | None, str | None]:
        n = norm_name(name)
        if n in self.exact:
            return "SANCTIONS_HIT", n
        best = process.extractOne(n, self.names, scorer=fuzz.ratio, score_cutoff=SANCTIONS_SIMILARITY)
        return ("SANCTIONS_POSSIBLE", best[0]) if best else (None, None)

    def matches(self, name: str, limit: int = 3) -> list[tuple[str, float]]:
        """Top candidates at or above the policy threshold, best first (for the reviewer, not the decision)."""
        n = norm_name(name)
        found = process.extract(n, self.names, scorer=fuzz.ratio, score_cutoff=SANCTIONS_SIMILARITY, limit=limit)
        return [(m, round(s, 1)) for m, s, _ in found]


class ReferenceUnavailable(Exception):
    """Raised by a Facts method when its reference source (ERP, vendor master, contract register, sanctions list)
    is missing or unreadable. The engine then holds the invoice and reports the check as not performed."""

    def __init__(self, source: str, reason: str, as_of: str | None = None):
        super().__init__(f"{source}: {reason}")
        self.source, self.reason, self.as_of = source, reason, as_of


class Facts(Protocol):
    """What the engine may know besides the invoice. Implemented by adapters (ERP, app DB).
    Any method may raise ReferenceUnavailable."""

    def vendor_by_name(self, name: str) -> dict | None: ...
    def contract(self, supplier_id: str) -> dict | None: ...
    def purchase_order(self, po_id: int) -> dict | None: ...
    def prior_invoices(self, supplier_key: str) -> list[Invoice]: ...
    @property
    def screener(self) -> Screener: ...


@dataclass
class _Run:
    inv: Invoice
    facts: Facts

    def __post_init__(self):
        self.out = []

    def add(self, code, message, **ev):
        self.out.append(finding(code, message, **ev))


def evaluate(inv: Invoice, facts: Facts) -> Assessment:
    r = _Run(inv, facts)
    missing = [f for f in REQUIRED if getattr(inv, f) is None] + ([] if inv.lines else ["lines"])
    if missing:
        r.add("MISSING_DATA", f"Could not read: {', '.join(missing)}. Held for review (fail closed).", fields=missing)

    if INJECTION.search(inv.text or ""):
        r.add("SUSPICIOUS_CONTENT", "Document contains instructions aimed at automated systems.",
              excerpt=INJECTION.search(inv.text).group(0))

    vendor, vendor_known = None, True
    if inv.supplier_name:
        try:
            vendor = facts.vendor_by_name(inv.supplier_name)
        except ReferenceUnavailable as e:
            vendor_known = False
            _not_performed(r, "vendor master and contract checks", e)
        try:
            hit, match = facts.screener.screen(inv.supplier_name)
            if hit:
                r.add(hit, f"Supplier name matches OFAC SDN entry '{match}'.", list="OFAC SDN", match=match)
        except ReferenceUnavailable as e:
            _not_performed(r, "sanctions screening", e)
        _duplicates(r, vendor)

    contract = None
    if vendor:
        try:
            contract = facts.contract(vendor["supplier_id"])
            if contract is None:
                raise ReferenceUnavailable("contract register", f"no contract on file for {vendor['supplier_id']}")
        except ReferenceUnavailable as e:
            _not_performed(r, "contract terms, price and 3-way match", e)
    tax_rate = inv.tax_rate if inv.tax_rate is not None else Decimal(contract["tax_rate"]) if contract else DEFAULT_TAX_RATE
    _arithmetic(r, tax_rate)

    if inv.supplier_name and vendor is None and vendor_known:
        r.add("UNKNOWN_SUPPLIER", f"'{inv.supplier_name}' is not in the approved vendor master.")
    if vendor and contract:
        _contract_checks(r, vendor, contract)
    return Assessment(decision=decide(r.out), supplier_id=vendor["supplier_id"] if vendor else None, findings=tuple(r.out))


def _not_performed(r: _Run, check: str, e: ReferenceUnavailable):
    r.add("REFERENCE_UNAVAILABLE", f"{check.capitalize()} not performed: {e.source} unavailable ({e.reason}). Held for review.",
          check=check, source=e.source, as_of=e.as_of)


def _arithmetic(r: _Run, tax_rate: Decimal):
    inv = r.inv
    if None in (inv.net, inv.tax, inv.total) or not inv.lines:
        return
    bad = []
    for line in inv.lines:
        if line.amount is not None and abs(money(line.qty * line.unit_price) - line.amount) > MONEY_TOLERANCE:
            bad.append(f"line '{line.description}': {line.qty} x {line.unit_price} != {line.amount}")
    lines_sum = sum((l.amount if l.amount is not None else money(l.qty * l.unit_price)) for l in inv.lines)
    if abs(lines_sum - inv.net) > MONEY_TOLERANCE:
        bad.append(f"lines sum {lines_sum} != net {inv.net}")
    if abs(money(inv.net * tax_rate) - inv.tax) > MONEY_TOLERANCE:
        bad.append(f"tax {inv.tax} != {tax_rate:%} of net")
    if abs(inv.net + inv.tax - inv.total) > MONEY_TOLERANCE:
        bad.append(f"net + tax {inv.net + inv.tax} != total {inv.total}")
    if bad:
        r.add("ARITHMETIC_ERROR", "; ".join(bad), policy="§3.3")


def _duplicates(r: _Run, vendor):
    inv = r.inv
    key = vendor["supplier_id"] if vendor else norm_name(inv.supplier_name)
    for prev in r.facts.prior_invoices(key):
        if prev.invoice_number == inv.invoice_number and prev.total == inv.total:
            r.add("DUPLICATE_EXACT", f"Invoice {inv.invoice_number} for {inv.total} was already received.",
                  original=prev.invoice_number)
            return
        same_digits = digits(prev.invoice_number) and digits(prev.invoice_number) == digits(inv.invoice_number)
        same_po_total = inv.po_ref is not None and prev.po_ref == inv.po_ref and prev.total == inv.total
        if same_digits or same_po_total:
            why = "same invoice number digits" if same_digits else f"same total on PO {inv.po_ref}"
            r.add("DUPLICATE_SUSPECT", f"Possible resend of {prev.invoice_number} ({why}).", original=prev.invoice_number)
            return


def _contract_checks(r: _Run, vendor: dict, c: dict):
    inv, cid = r.inv, c["contract_id"]
    if inv.invoice_date and not date.fromisoformat(c["effective"]) <= inv.invoice_date <= date.fromisoformat(c["expiry"]):
        r.add("CONTRACT_EXPIRED", f"Invoice dated {inv.invoice_date} is outside contract term {c['effective']} to {c['expiry']}.",
              contract_id=cid, clause="2.2", page=1)
    if inv.payment_terms_days is not None and inv.payment_terms_days != c["payment_days"]:
        r.add("PAYMENT_TERMS_MISMATCH", f"Invoice terms {inv.payment_terms_days} days, contract {c['payment_days']} days.",
              contract_id=cid, clause="3.1", page=2)
    if inv.bank is None or inv.bank.number != vendor["bank"]["number"]:
        r.add("BANK_DETAILS_CHANGED", "Remit-to account differs from the vendor master. Verify by phone before paying.",
              contract_id=cid, clause="3.3", page=2)
    if vendor["po_required"] and inv.po_ref is None:
        r.add("NO_PO", "Supplier requires a purchase order; none quoted.", policy="§5.1")

    po, erp_ok = None, True
    if inv.po_ref is not None:
        try:
            po = r.facts.purchase_order(inv.po_ref)
        except ReferenceUnavailable as e:
            erp_ok = False
            _not_performed(r, "3-way match (PO and goods received)", e)
    if erp_ok and inv.po_ref is not None and (po is None or po["supplier_id"] != vendor.get("erp_supplier_id")):
        r.add("NO_PO", f"PO {inv.po_ref} not found for this supplier.", policy="§5.1")
        po = None
    received = {l["line_id"]: l["received_qty"] for l in po["lines"]} if po else {}
    over_price, over_qty, unlinked = [], [], []
    for line in inv.lines:
        line = _link(line, po, c)
        if c.get("monthly_fee") is None and line.stock_item_id is None:
            unlinked.append(line.description)
            continue
        if c.get("monthly_fee") is not None:
            limit, page = Decimal(c["monthly_fee"]), 5
        else:
            price = c["prices"].get(str(line.stock_item_id))
            if price is None:
                continue
            limit, page = Decimal(price["unit_price"]) * (1 + PRICE_TOLERANCE), price["page"]
        if line.unit_price > limit:
            over_price.append({"line": line.description, "invoiced": str(line.unit_price), "page": page})
        if line.po_line_id in received and line.qty > received[line.po_line_id]:
            over_qty.append({"line": line.description, "invoiced": str(line.qty), "received": received[line.po_line_id]})
    if over_price:
        r.add("PRICE_OVER_CONTRACT", f"{len(over_price)} line(s) above contract price (+2% tolerance).",
              contract_id=cid, clause="Appendix A", page=over_price[0]["page"], lines=over_price)
    if over_qty:
        r.add("QTY_OVER_RECEIVED", f"{len(over_qty)} line(s) invoice more than was received.", po_id=inv.po_ref, lines=over_qty)
    if unlinked:  # cannot price-check a line we cannot identify (fail closed)
        r.add("MISSING_DATA", f"{len(unlinked)} line(s) match no PO line or contract item. Held for review.",
              fields=["lines"], lines=unlinked)


def _link(line: Line, po: dict | None, c: dict) -> Line:
    """Invoices print descriptions, not ERP ids: find the PO line, else the contract price-list item, by description.
    Exact match after normalising; otherwise one unambiguous near match (OCR spacing/punctuation slips)."""
    if line.stock_item_id is not None:
        return line
    cands = [(norm_name(l["description"]), l["stock_item_id"], l["line_id"]) for l in (po or {}).get("lines", [])
             if l.get("description")]
    cands += [(norm_name(p["description"]), int(k), None) for k, p in c["prices"].items() if p.get("description")]
    key = norm_name(line.description)
    hits = [x for x in cands if x[0] == key] or [x for x in cands if fuzz.ratio(key, x[0]) >= LINK_SIMILARITY]
    if len(sids := {sid for _, sid, _ in hits}) != 1:
        return line
    lids = {lid for _, _, lid in hits if lid is not None}
    return line.model_copy(update={"stock_item_id": sids.pop(), "po_line_id": lids.pop() if len(lids) == 1 else line.po_line_id})
