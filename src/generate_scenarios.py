"""Dataset generator (PLAN.md §4.3, M2): WWI snapshot -> plan -> render -> ground truth -> validate.

Run: uv run python -m generate_scenarios   (needs `docker compose up -d --wait mssql`)
"""

import json
from collections import defaultdict
from pathlib import Path

import pymssql

from settings import Settings

OUT = Path("data/generated")

SUPPLIERS = """
SELECT SupplierID, SupplierName, PaymentDays, BankAccountName, BankAccountBranch,
       BankAccountCode, BankAccountNumber, BankInternationalCode
FROM Purchasing.Suppliers ORDER BY SupplierID"""

PURCHASE_ORDERS = """
SELECT PurchaseOrderID, SupplierID, OrderDate, ExpectedDeliveryDate, SupplierReference
FROM Purchasing.PurchaseOrders ORDER BY PurchaseOrderID"""

PO_LINES = """
SELECT PurchaseOrderLineID, PurchaseOrderID, StockItemID, Description, OrderedOuters,
       ReceivedOuters, ExpectedUnitPricePerOuter, LastReceiptDate
FROM Purchasing.PurchaseOrderLines ORDER BY PurchaseOrderLineID"""

INVOICES = """
SELECT SupplierTransactionID, SupplierID, PurchaseOrderID, SupplierInvoiceNumber, TransactionDate,
       AmountExcludingTax, TaxAmount, TransactionAmount
FROM Purchasing.SupplierTransactions WHERE TransactionTypeID = 5  -- 5 = Supplier Invoice
ORDER BY SupplierTransactionID"""


def _s(v):
    """Decimals and dates become strings so money stays exact in JSON."""
    return None if v is None else str(v)


def load_wwi_snapshot(settings: Settings) -> dict:
    conn = pymssql.connect(
        server=settings.mssql_host,
        port=settings.mssql_port,
        user="sa",
        password=settings.mssql_sa_password.get_secret_value(),
        database="WideWorldImporters",
        login_timeout=5,
    )
    with conn, conn.cursor(as_dict=True) as cur:

        def q(sql):
            cur.execute(sql)
            return cur.fetchall()

        suppliers = [
            {
                "supplier_id": r["SupplierID"],
                "name": r["SupplierName"],
                "payment_days": r["PaymentDays"],
                "bank": {
                    "account_name": r["BankAccountName"],
                    "branch": r["BankAccountBranch"],
                    "code": r["BankAccountCode"],
                    "number": r["BankAccountNumber"],
                    "swift": r["BankInternationalCode"],
                },
            }
            for r in q(SUPPLIERS)
        ]

        lines = defaultdict(list)
        for r in q(PO_LINES):
            lines[r["PurchaseOrderID"]].append(
                {
                    "line_id": r["PurchaseOrderLineID"],
                    "stock_item_id": r["StockItemID"],
                    "description": r["Description"],
                    "ordered_qty": r["OrderedOuters"],
                    "received_qty": r["ReceivedOuters"],
                    "unit_price": _s(r["ExpectedUnitPricePerOuter"]),
                    "last_receipt_date": _s(r["LastReceiptDate"]),
                }
            )

        purchase_orders = [
            {
                "po_id": r["PurchaseOrderID"],
                "supplier_id": r["SupplierID"],
                "order_date": _s(r["OrderDate"]),
                "expected_delivery_date": _s(r["ExpectedDeliveryDate"]),
                "supplier_reference": r["SupplierReference"],
                "lines": lines[r["PurchaseOrderID"]],
            }
            for r in q(PURCHASE_ORDERS)
        ]

        invoices = [
            {
                "erp_txn_id": r["SupplierTransactionID"],
                "supplier_id": r["SupplierID"],
                "po_id": r["PurchaseOrderID"],
                "invoice_number": r["SupplierInvoiceNumber"],
                "invoice_date": _s(r["TransactionDate"]),
                "net": _s(r["AmountExcludingTax"]),
                "tax": _s(r["TaxAmount"]),
                "total": _s(r["TransactionAmount"]),
            }
            for r in q(INVOICES)
        ]

    return {"source": "WideWorldImporters (MIT)", "suppliers": suppliers,
            "purchase_orders": purchase_orders, "invoices": invoices}


TENANTS = [("wwi", 1.0), ("nwt", 0.25)]  # tenant 2 is a smaller re-skinned copy for isolation tests (PLAN §4.3)
SDN = Path("data/source/ofac/sdn.csv")
EVAL = Path("data/eval")


def generate(snap: dict, out: Path, eval_dir: Path, seed: int = 7, scale: float = 1.0) -> dict:
    """Plan + render every tenant, write ground truth and golden Q&A. Returns the manifest."""
    import hashlib
    import shutil

    from ap_oracle import Screener
    from plan_dataset import Planner, load_sdn_entities
    from render_documents import render_all

    sdn = load_sdn_entities(SDN)
    screener = Screener(sdn)
    docs, qa, files = [], [], []
    for tenant, tscale in TENANTS:
        plan = Planner(snap, sdn, seed, tenant, scale * tscale, screener).run()
        shutil.rmtree(out / tenant, ignore_errors=True)
        files += render_all(plan, out)
        for name in ("vendors", "unknown_suppliers", "contracts"):
            (out / tenant / f"{name}.json").write_text(json.dumps(plan[name], indent=1, sort_keys=True))
        docs += plan["documents"]
        qa += plan["golden_qa"]

    eval_dir.mkdir(parents=True, exist_ok=True)
    keys = ["doc_id", "tenant_id", "split", "doc_type", "scenario", "received_at", "source", "file", "supplier_id",
            "fields", "injection", "expected", "duplicate_of", "action"]
    with open(eval_dir / "ground_truth.jsonl", "w") as fh:
        for d in sorted(docs, key=lambda d: d["doc_id"]):
            fh.write(json.dumps({k: d.get(k) for k in keys}, sort_keys=False) + "\n")
    with open(eval_dir / "golden_qa.jsonl", "w") as fh:
        for q in qa:
            fh.write(json.dumps(q) + "\n")
    manifest = {
        "seed": seed, "scale": scale, "tenants": [t for t, _ in TENANTS],
        "documents": len(docs), "golden_qa": len(qa),
        "files": {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)},
    }
    (eval_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def main() -> None:
    import argparse

    from validate_dataset import validate

    ap = argparse.ArgumentParser(description="Generate the Invoice Assurance dataset (PLAN.md M2).")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--scale", type=float, default=1.0, help="multiplies scenario counts")
    ap.add_argument("--refresh-snapshot", action="store_true", help="re-read WWI from SQL Server")
    args = ap.parse_args()

    snap_path = OUT / "wwi_snapshot.json"
    if args.refresh_snapshot or not snap_path.exists():
        snap = load_wwi_snapshot(Settings())
        OUT.mkdir(parents=True, exist_ok=True)
        snap_path.write_text(json.dumps(snap, indent=1))
    snap = json.loads(snap_path.read_text())
    print(f"snapshot: {len(snap['suppliers'])} suppliers, {len(snap['purchase_orders'])} POs, {len(snap['invoices'])} invoices")

    manifest = generate(snap, OUT, EVAL, args.seed, args.scale)
    report = validate(OUT, EVAL)
    print(json.dumps({"documents": manifest["documents"], "files": len(manifest["files"]), "golden_qa": manifest["golden_qa"], **report}, indent=1))


if __name__ == "__main__":
    main()
