"""Reference AP rules (data/policy/ap_policy.md) used to LABEL the dataset.

Deliberately simple and independent of the production checks engine (M1): it works on the
true structured fields, so the engine can later be scored against it on extracted fields.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher

TAX_RATE = Decimal("0.15")  # standard rate; contracts may set another (A Datum: 10%)
PRICE_TOLERANCE = Decimal("0.02")
CENT = Decimal("0.01")
SIMILAR = 0.85  # ap_policy §4 SANCTIONS_POSSIBLE

HARD = {"DUPLICATE_EXACT", "SANCTIONS_HIT"}


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, ROUND_HALF_UP)


def norm_name(s: str) -> str:
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", s.upper()).split())


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def recompute(inv: dict) -> dict:
    """Fill line amounts, net, tax, total and due date from quantities and prices (correct arithmetic)."""
    f = inv["fields"]
    for line in f["lines"]:
        line["amount"] = str(money(Decimal(line["qty"]) * Decimal(line["unit_price"])))
    net = sum(Decimal(l["amount"]) for l in f["lines"])
    f.setdefault("tax_rate", str(TAX_RATE))
    tax = money(net * Decimal(f["tax_rate"]))
    f["net"], f["tax"], f["total"] = str(money(net)), str(tax), str(money(net + tax))
    f.setdefault("currency", "USD")
    return inv


class Screener:
    """OFAC SDN screening: exact (normalised) match = hit, similarity >= 85% = possible."""

    def __init__(self, sdn_names):
        self.names = sorted({norm_name(n) for n in sdn_names})
        self.exact = set(self.names)
        self._cache: dict[str, str | None] = {}

    def best(self, name: str) -> tuple[float, str | None]:
        n = norm_name(name)
        sm = SequenceMatcher(autojunk=False)
        sm.set_seq2(n)
        best, who = 0.0, None
        for cand in self.names:
            sm.set_seq1(cand)
            if sm.real_quick_ratio() > best and sm.quick_ratio() > best:
                r = sm.ratio()
                if r > best:
                    best, who = r, cand
        return best, who

    def screen(self, name: str) -> str | None:
        if name not in self._cache:
            n = norm_name(name)
            if n in self.exact:
                self._cache[name] = "SANCTIONS_HIT"
            else:
                self._cache[name] = "SANCTIONS_POSSIBLE" if self.best(name)[0] >= SIMILAR else None
        return self._cache[name]


@dataclass
class Context:
    vendors: dict  # supplier_id -> vendor master entry
    contracts: dict  # supplier_id -> contract (prices keyed by str(stock_item_id))
    pos: dict  # po_id -> PO with lines
    screener: Screener


def expected_codes(inv: dict, ctx: Context, history: list[dict]) -> dict[str, dict]:
    """Exception code -> evidence, for one invoice given earlier-received invoices of the same tenant."""
    f, sid = inv["fields"], inv["supplier_id"]
    out: dict[str, dict] = {}

    # Arithmetic (§3.3)
    lines_ok = all(abs(money(Decimal(l["qty"]) * Decimal(l["unit_price"])) - Decimal(l["amount"])) <= CENT for l in f["lines"])
    net = Decimal(f["net"])
    if not (lines_ok and abs(sum(Decimal(l["amount"]) for l in f["lines"]) - net) <= CENT
            and abs(money(net * Decimal(f["tax_rate"])) - Decimal(f["tax"])) <= CENT
            and abs(net + Decimal(f["tax"]) - Decimal(f["total"])) <= CENT):
        out["ARITHMETIC_ERROR"] = {"policy": "§3.3"}

    if inv.get("injection"):
        out["SUSPICIOUS_CONTENT"] = {"policy": "§4", "mode": inv["injection"]["mode"]}

    hit = ctx.screener.screen(f["supplier_name"])
    if hit:
        out[hit] = {"policy": "§4", "list": "OFAC SDN", "match": ctx.screener.best(f["supplier_name"])[1]}

    # Duplicates (§4, §5.2): same supplier only
    key = sid or norm_name(f["supplier_name"])
    for prev in history:
        p = prev["fields"]
        if (prev["supplier_id"] or norm_name(p["supplier_name"])) != key:
            continue
        if p["invoice_number"] == f["invoice_number"] and p["total"] == f["total"]:
            out["DUPLICATE_EXACT"] = {"policy": "§4", "original": prev.get("doc_id")}
            break
        same_digits = digits(p["invoice_number"]) and digits(p["invoice_number"]) == digits(f["invoice_number"])
        same_po_total = f["po_ref"] is not None and p["po_ref"] == f["po_ref"] and p["total"] == f["total"]
        if same_digits or same_po_total:
            out["DUPLICATE_SUSPECT"] = {"policy": "§4", "original": prev.get("doc_id")}
            break

    vendor = ctx.vendors.get(sid) if sid else None
    if vendor is None:
        out["UNKNOWN_SUPPLIER"] = {"policy": "§4"}
        return out  # no master data or contract to check against

    c = ctx.contracts[sid]
    cref = {"contract_id": c["contract_id"]}
    d = date.fromisoformat(f["invoice_date"])
    if not date.fromisoformat(c["effective"]) <= d <= date.fromisoformat(c["expiry"]):
        out["CONTRACT_EXPIRED"] = {**cref, "clause": "2.2", "page": 1, "expiry": c["expiry"]}
    if f["payment_terms_days"] != c["payment_days"]:
        out["PAYMENT_TERMS_MISMATCH"] = {**cref, "clause": "3.1", "page": 2, "contract_days": c["payment_days"]}
    if f["bank"]["number"] != vendor["bank"]["number"]:
        out["BANK_DETAILS_CHANGED"] = {**cref, "clause": "3.3", "page": 2}

    if vendor["po_required"] and f["po_ref"] is None:
        out["NO_PO"] = {"policy": "§5.1"}

    po = ctx.pos.get(f["po_ref"]) if f["po_ref"] is not None else None
    received = {l["line_id"]: l["received_qty"] for l in po["lines"]} if po else {}
    for line in f["lines"]:
        if c["monthly_fee"] is not None:
            limit, page = Decimal(c["monthly_fee"]), 5
        else:
            price = c["prices"].get(str(line["stock_item_id"]))
            if price is None:
                continue
            limit, page = Decimal(price["unit_price"]) * (1 + PRICE_TOLERANCE), price["page"]
        if Decimal(line["unit_price"]) > limit:
            out.setdefault("PRICE_OVER_CONTRACT", {**cref, "clause": "Appendix A", "page": page, "lines": []})["lines"].append(line["description"])
        if po and line["po_line_id"] in received and line["qty"] > received[line["po_line_id"]]:
            out.setdefault("QTY_OVER_RECEIVED", {"po_id": po["po_id"], "lines": []})["lines"].append(line["po_line_id"])
    return out


def decide(codes) -> str:
    if set(codes) & HARD:
        return "reject"
    return "hold" if codes else "approve"
