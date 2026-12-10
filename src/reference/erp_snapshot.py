"""ERP adapter over a frozen snapshot file (same interface as WwiErp). The default for every tenant: it needs no
SQL Server. A missing or unreadable file raises ReferenceUnavailable on use, so checks are held, never passed."""

import json
from collections import defaultdict
from pathlib import Path

from core.engine import ReferenceUnavailable

SOURCE = "ERP snapshot"


class SnapshotErp:
    def __init__(self, path: Path, as_of: str | None = None):
        self.path, self.as_of = Path(path), as_of
        self._loaded: tuple[dict, dict] | None = None
        self.error: str | None = None

    def _data(self) -> tuple[dict, dict]:
        if self._loaded is None:
            try:
                snap = json.loads(self.path.read_text())
                pos = {p["po_id"]: p for p in snap["purchase_orders"]}
                invoices = defaultdict(list)
                for i in sorted(snap["invoices"], key=lambda i: i["invoice_date"], reverse=True):
                    invoices[i["supplier_id"]].append(
                        {"invoice_number": i["invoice_number"], "invoice_date": i["invoice_date"], "po_id": i["po_id"],
                         "total": i["total"], "outstanding": None})  # the snapshot does not record balances: unknown, not zero
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.error = f"cannot read {self.path.name}: {type(e).__name__}"
                raise ReferenceUnavailable(SOURCE, self.error, self.as_of) from None
            self._loaded = pos, invoices
        return self._loaded

    def info(self) -> dict:
        try:
            pos, _ = self._data()
            return {"source": SOURCE, "available": True, "as_of": self.as_of, "detail": f"{len(pos)} purchase orders",
                    "path": str(self.path)}
        except ReferenceUnavailable as e:
            return {"source": SOURCE, "available": False, "as_of": self.as_of, "detail": e.reason, "path": str(self.path)}

    def purchase_order(self, po_id: int) -> dict | None:
        return self._data()[0].get(po_id)

    def supplier_invoices(self, erp_supplier_id: int) -> list[dict]:
        return self._data()[1].get(erp_supplier_id, [])
