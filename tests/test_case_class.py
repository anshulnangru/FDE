from extraction.case_class import TRIAGE_BELOW, case_class


def test_titled_documents_map_directly():
    assert case_class("invoice", 0.95, "")["class"] == "payment_request"
    assert case_class("credit_note", 0.95, "")["class"] == "return"
    assert case_class("purchase_order", 0.95, "")["class"] == "purchase_order"


def test_messages():
    assert case_class("other", 0.5, "Pallet of USB missile launchers stuck at dock 4 since Monday, PO 1234 not moving")["class"] == "stuck_stock"
    r = case_class("other", 0.5, "Chemical drum leaking in aisle 7, fumes, area evacuated")
    assert r["class"] == "hazard" and r["confidence"] >= TRIAGE_BELOW
    assert case_class("other", 0.5, "You overcharged us: wrong amount on the last invoice, we were charged twice")["class"] == "error"
    assert case_class("other", 0.5, "Please send an RMA, the chairs arrived damaged and we want to return them")["class"] == "return"


def test_mixed_safety_signal_goes_to_a_person_but_stays_hazard():
    r = case_class("other", 0.5, "Please pay invoice number 77, amount due 300. Also a box was leaking in the dock")
    assert r["class"] == "hazard" and r["confidence"] < TRIAGE_BELOW


def test_nothing_to_go_on_is_other_low_confidence():
    r = case_class("other", 0.5, "Hello, newsletter for December")
    assert r["class"] == "other" and r["confidence"] < TRIAGE_BELOW
