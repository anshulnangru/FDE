"""Customer ERP adapter: Wide World Importers on SQL Server, read-only queries only."""

import pymssql

from settings import Settings

PO_SQL = """
SELECT po.PurchaseOrderID, po.SupplierID, l.PurchaseOrderLineID, l.StockItemID, l.Description,
       l.OrderedOuters, l.ReceivedOuters, l.ExpectedUnitPricePerOuter
FROM Purchasing.PurchaseOrders po JOIN Purchasing.PurchaseOrderLines l ON l.PurchaseOrderID = po.PurchaseOrderID
WHERE po.PurchaseOrderID = %s ORDER BY l.PurchaseOrderLineID"""


class WwiErp:
    def __init__(self, settings: Settings):
        # shortcut: sa login until a read-only ERP role exists; upgrade with the security milestone
        self.conn = pymssql.connect(server=settings.mssql_host, port=settings.mssql_port, user="sa",
                                    password=settings.mssql_sa_password.get_secret_value(),
                                    database="WideWorldImporters", login_timeout=5)

    def purchase_order(self, po_id: int) -> dict | None:
        with self.conn.cursor(as_dict=True) as cur:
            cur.execute(PO_SQL, (po_id,))  # parameterised: po_id never reaches SQL as text
            rows = cur.fetchall()
        if not rows:
            return None
        return {"po_id": po_id, "supplier_id": rows[0]["SupplierID"], "lines": [
            {"line_id": r["PurchaseOrderLineID"], "stock_item_id": r["StockItemID"], "description": r["Description"],
             "ordered_qty": r["OrderedOuters"], "received_qty": r["ReceivedOuters"], "unit_price": str(r["ExpectedUnitPricePerOuter"])}
            for r in rows]}
