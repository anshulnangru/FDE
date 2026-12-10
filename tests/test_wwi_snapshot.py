"""Optional live ERP: needs `docker compose --profile erp up -d --wait mssql` and the read-only login; skipped otherwise."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

pymssql = pytest.importorskip("pymssql")

from datagen.generate_scenarios import load_wwi_snapshot  # noqa: E402
from settings import Settings  # noqa: E402


@pytest.fixture(scope="module")
def snap():
    try:
        return load_wwi_snapshot(Settings())
    except (pymssql.OperationalError, ValidationError, SystemExit) as e:  # DB down, no .env or no read-only login → skip
        pytest.skip(f"WWI database not available: {e}")


def test_counts_match_wwi(snap):
    assert len(snap["suppliers"]) == 13
    assert len(snap["purchase_orders"]) == 2074
    assert len(snap["invoices"]) == 2072


def test_every_real_invoice_equals_received_value(snap):
    pos = {p["po_id"]: p for p in snap["purchase_orders"]}
    for inv in snap["invoices"]:
        lines = pos[inv["po_id"]]["lines"]
        received = sum(Decimal(l["received_qty"]) * Decimal(l["unit_price"]) for l in lines)
        assert Decimal(inv["net"]) == received
        assert Decimal(inv["net"]) + Decimal(inv["tax"]) == Decimal(inv["total"])


def test_money_is_exact_strings(snap):
    inv = snap["invoices"][0]
    assert isinstance(inv["total"], str) and Decimal(inv["total"]) > 0
