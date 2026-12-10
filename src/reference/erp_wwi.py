"""Optional live ERP adapter: Wide World Importers on SQL Server, through a read-only login (scripts/mssql_readonly.sql).
Connection or query failures raise ReferenceUnavailable, so the affected checks are held, never passed."""

from datetime import UTC, datetime

import pymssql

from core.engine import ReferenceUnavailable
from settings import Settings

SOURCE = "ERP (WWI SQL Server)"

PO_SQL = """
SELECT po.PurchaseOrderID, po.SupplierID, l.PurchaseOrderLineID, l.StockItemID, l.Description,
       l.OrderedOuters, l.ReceivedOuters, l.ExpectedUnitPricePerOuter
FROM Purchasing.PurchaseOrders po JOIN Purchasing.PurchaseOrderLines l ON l.PurchaseOrderID = po.PurchaseOrderID
WHERE po.PurchaseOrderID = %s ORDER BY l.PurchaseOrderLineID"""

INVOICES_SQL = """
SELECT SupplierInvoiceNumber, TransactionDate, PurchaseOrderID, TransactionAmount, OutstandingBalance
FROM Purchasing.SupplierTransactions
WHERE TransactionTypeID = 5 AND SupplierID = %s ORDER BY TransactionDate DESC"""


class WwiErp:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.as_of = None  # live data
        self._conn = None

    def _query(self, q: str, args: tuple) -> list[dict]:
        s = self.settings
        if s.mssql_ro_password is None:
            raise ReferenceUnavailable(SOURCE, "MSSQL_RO_PASSWORD is not set")
        try:
            if self._conn is None:
                self._conn = pymssql.connect(server=s.mssql_host, port=s.mssql_port, user=s.mssql_ro_user,
                                             password=s.mssql_ro_password.get_secret_value(), database="WideWorldImporters",
                                             login_timeout=5, timeout=10)
            with self._conn.cursor(as_dict=True) as cur:
                cur.execute(q, args)  # parameterised: values never reach SQL as text
                return cur.fetchall()
        except pymssql.Error as e:
            self._conn = None
            raise ReferenceUnavailable(SOURCE, f"query failed ({type(e).__name__})") from None

    def info(self) -> dict:
        try:
            self._query("SELECT 1 AS ok", ())
            return {"source": SOURCE, "available": True, "as_of": datetime.now(UTC).date().isoformat(), "detail": "live"}
        except ReferenceUnavailable as e:
            return {"source": SOURCE, "available": False, "as_of": None, "detail": e.reason}

    def purchase_order(self, po_id: int) -> dict | None:
        rows = self._query(PO_SQL, (po_id,))
        if not rows:
            return None
        return {"po_id": po_id, "supplier_id": rows[0]["SupplierID"], "lines": [
            {"line_id": r["PurchaseOrderLineID"], "stock_item_id": r["StockItemID"], "description": r["Description"],
             "ordered_qty": r["OrderedOuters"], "received_qty": r["ReceivedOuters"], "unit_price": str(r["ExpectedUnitPricePerOuter"])}
            for r in rows]}

    def supplier_invoices(self, erp_supplier_id: int) -> list[dict]:
        rows = self._query(INVOICES_SQL, (erp_supplier_id,))
        return [{"invoice_number": r["SupplierInvoiceNumber"], "invoice_date": str(r["TransactionDate"]),
                 "po_id": r["PurchaseOrderID"], "total": str(r["TransactionAmount"]),
                 "outstanding": str(r["OutstandingBalance"])} for r in rows]
