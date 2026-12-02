"""Facts served from the generated dataset (vendor master, contracts, ERP snapshot).

shortcut: stands in for the app database until M3; history is kept in memory per run.
"""

import json
from collections import defaultdict
from pathlib import Path

from core.engine import Screener, norm_name
from core.models import Invoice


class DatasetFacts:
    def __init__(self, generated: Path, tenant: str, screener: Screener, erp=None):
        base = generated / tenant
        self.vendors = json.loads((base / "vendors.json").read_text())
        self.contracts = json.loads((base / "contracts.json").read_text())
        self.by_name = {norm_name(v["name"]): v for v in self.vendors.values()}
        if erp is None:
            snap = json.loads((generated / "wwi_snapshot.json").read_text())
            pos = {p["po_id"]: p for p in snap["purchase_orders"]}
            self._po = pos.get
        else:
            self._po = erp.purchase_order
        self._screener = screener
        self.history: dict[str, list[Invoice]] = defaultdict(list)

    @property
    def screener(self) -> Screener:
        return self._screener

    def vendor_by_name(self, name):
        return self.by_name.get(norm_name(name))

    def contract(self, supplier_id):
        return self.contracts.get(supplier_id)

    def purchase_order(self, po_id):
        return self._po(po_id)

    def prior_invoices(self, supplier_key):
        return self.history[supplier_key]

    def record(self, inv: Invoice, supplier_key: str):
        self.history[supplier_key].append(inv)
