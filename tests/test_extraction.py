"""Extractor, classifier, confidence gate and line linking, on the format-independent document schema."""

from decimal import Decimal

import pytest

from core.engine import evaluate
from core.models import Decision, Invoice
from extraction.classify import classify
from extraction.invoice import _date, _money, extract_invoice, for_engine
from ingest.schema import ParsedDocument, Segment



def seg(text, x0, y0, x1=None, page=1, conf=1.0, h=0.012):
    return Segment(page, text, (x0, y0, x1 if x1 is not None else x0 + 0.01 * len(text), y0 + h), conf)


# ---------------- parsers ----------------
@pytest.mark.parametrize("s, want", [("2150.00", "2150.00"), ("1,234.50", "1234.50"), ("489.97 $", "489.97"),
                                     ("USD 12.00", "12.00"), ("12", None), ("12.5", None), ("1.234,50", None), ("", None)])
def test_money_is_strict(s, want):
    assert _money(s) == (Decimal(want) if want else None)


@pytest.mark.parametrize("s, want", [("2013-01-02", "2013-01-02"), ("20-Apr-2007", "2007-04-20"), ("April 3, 2014", "2014-04-03"),
                                     ("03/04/2013", None), ("3.4.2013", None)])
def test_dates_ambiguous_forms_stay_unread(s, want):
    got = _date(s)
    assert (got.isoformat() if got else None) == want


# ---------------- extractor: position rules independent of template ----------------
def test_value_right_of_label_same_segment_or_below():
    segs = [seg("Acme Ltd", 0.1, 0.05), seg("accounts@acme.example", 0.1, 0.09),
            seg("Invoice No.:", 0.6, 0.15), seg("A-17", 0.72, 0.15),         # right of label
            seg("Date:", 0.1, 0.25), seg("2014-03-01", 0.1, 0.265),          # below label
            seg("PO Number: 42", 0.6, 0.2),                                   # same segment
            seg("Total (USD)", 0.7, 0.6), seg("115.00", 0.85, 0.6)]
    f = extract_invoice(segs)["fields"]
    assert (f["supplier_name"], f["invoice_number"], f["invoice_date"], f["po_ref"], f["total"], f["currency"]) == \
           ("Acme Ltd", "A-17", "2014-03-01", 42, Decimal("115.00"), "USD")


def test_neighbouring_label_is_not_taken_as_a_value():
    segs = [seg("Invoice No.:", 0.1, 0.15), seg("Date:", 0.3, 0.15), seg("2014-03-01", 0.3, 0.17)]
    f = extract_invoice(segs)["fields"]
    assert "invoice_number" not in f and f["invoice_date"] == "2014-03-01"


def test_unreadable_line_withholds_all_lines():
    head = [seg(t, x, 0.4) for t, x in (("Description", 0.1), ("Qty", 0.6), ("Unit price", 0.7), ("Amount", 0.8))]
    rows = [seg("Widget", 0.1, 0.43), seg("2", 0.6, 0.43), seg("5.00", 0.7, 0.43), seg("10.00", 0.8, 0.43),
            seg("Gadget", 0.1, 0.46), seg("two", 0.6, 0.46), seg("5.00", 0.7, 0.46), seg("10.00", 0.8, 0.46)]
    r = extract_invoice(head + rows)
    assert "lines" not in r["fields"] and r["provenance"]["lines"]["confidence"] == 0.0


def test_low_confidence_fields_are_withheld_and_the_engine_holds():
    segs = [seg("Acme Ltd", 0.1, 0.05), seg("accounts@acme.example", 0.1, 0.09),
            seg("Invoice No.:", 0.6, 0.15), seg("A-17", 0.72, 0.15, conf=0.55)]
    r = extract_invoice(segs)
    assert r["low_confidence"] == ["invoice_number"] and "invoice_number" not in for_engine(r)

    class NoFacts:
        screener = __import__("core.engine", fromlist=["Screener"]).Screener([])
        vendor_by_name = contract = purchase_order = staticmethod(lambda *_: None)
        prior_invoices = staticmethod(lambda *_: [])

    a = evaluate(Invoice.model_validate(for_engine(r)), NoFacts())
    assert a.decision == Decision.HOLD and "MISSING_DATA" in a.codes


# ---------------- classifier ----------------
def doc(*segs):
    return ParsedDocument("test/1", "application/pdf", max(s.page for s in segs), list(segs))


@pytest.mark.parametrize("title, want", [("CREDIT NOTE", "credit_note"), ("INVOICE", "invoice"), ("QUOTATION", "quote"),
                                         ("MASTER SUPPLY AGREEMENT", "contract"), ("Statement of account", "statement")])
def test_title_decides_the_type(title, want):
    r = classify(doc(seg(title, 0.6, 0.05), seg("Total 10.00", 0.6, 0.5)))
    assert r["doc_type"] == want and r["signals"]


def test_no_title_falls_back_to_content_then_other():
    assert classify(doc(seg("Invoice for March", 0.1, 0.1), seg("Total 10.00", 0.1, 0.5)))["doc_type"] == "invoice"
    assert classify(doc(seg("Meeting notes", 0.1, 0.1)))["doc_type"] == "other"


def test_contract_number_links_a_contract_pdf():
    from extraction.classify import contract_number

    assert contract_number(doc(seg("Contract No. C-WWI-S004", 0.1, 0.1))) == "C-WWI-S004"
    assert contract_number(doc(seg("Contract", 0.1, 0.1))) is None


# ---------------- line linking (engine) ----------------
def _goods_case(description, po_lines):
    from test_engine_properties import CONTRACTS, VENDORS, Facts

    contract = dict(CONTRACTS["S004"], prices={"10": {"unit_price": "100.00", "page": 5, "description": "Blue widget (L)"},
                                               "11": {"unit_price": "45.50", "page": 5, "description": "Blue widget (XL)"}})
    po = {"po_id": 7, "supplier_id": 4, "lines": po_lines}

    class F(Facts):
        def contract(self, sid):
            return contract

        def purchase_order(self, po_id):
            return po

    inv = Invoice.model_validate({"supplier_name": "Fabrikam, Inc.", "invoice_number": "X1", "invoice_date": "2014-01-01",
                                  "po_ref": 7, "payment_terms_days": 30, "bank": VENDORS["S004"]["bank"], "tax_rate": "0.15",
                                  "net": "300.00", "tax": "45.00", "total": "345.00",
                                  "lines": [{"description": description, "qty": "3", "unit_price": "100.00", "amount": "300.00"}]})
    return evaluate(inv, F())


def test_line_links_by_description_and_qty_check_applies():
    a = _goods_case("Blue widget (L)", [{"line_id": 70, "stock_item_id": 10, "description": "Blue widget (L)", "received_qty": 2}])
    assert "QTY_OVER_RECEIVED" in a.codes and "MISSING_DATA" not in a.codes


def test_ocr_spacing_still_links_but_ambiguous_or_unknown_holds():
    assert "MISSING_DATA" not in _goods_case("Blue widget(L)", []).codes  # norm_name absorbs OCR spacing
    a = _goods_case("Red gizmo", [])
    assert a.decision != Decision.APPROVE and "MISSING_DATA" in a.codes
