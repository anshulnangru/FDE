"""Dataset generator (PLAN.md §4.3, M2): WWI snapshot -> plan -> render -> ground truth -> validate.

Run: uv run python -m datagen.generate_scenarios   (reads the committed ERP snapshot; SQL Server only for --refresh-snapshot)
"""

import json
from collections import defaultdict
from pathlib import Path

import pymssql

from settings import Settings

OUT = Path("data/generated")
SNAPSHOT = Path("data/reference/wwi_erp_snapshot.json")
REFERENCE_MANIFEST = "data/reference/manifest.yaml"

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
    if settings.mssql_ro_password is None:
        raise SystemExit("Set MSSQL_RO_PASSWORD (read-only login, scripts/mssql_readonly.sql) to refresh the snapshot.")
    conn = pymssql.connect(
        server=settings.mssql_host,
        port=settings.mssql_port,
        user=settings.mssql_ro_user,
        password=settings.mssql_ro_password.get_secret_value(),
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
SDN = Path("data/reference/ofac_sdn.csv")
EVAL = Path("data/eval")


def generate(snap: dict, out: Path, eval_dir: Path, seed: int = 7, scale: float = 1.0) -> dict:
    """Plan + render every tenant, write ground truth and golden Q&A. Returns the manifest."""
    import hashlib
    import shutil

    from datagen.ap_oracle import Screener
    import yaml

    from datagen.plan_dataset import Planner
    from reference.manifest import as_of
    from reference.sanctions import load_sdn_entities
    from datagen.render_documents import render_all

    sdn = load_sdn_entities(SDN)
    screener = Screener(sdn)
    docs, qa, files = [], [], []
    for tenant, tscale in TENANTS:
        plan = Planner(snap, sdn, seed, tenant, scale * tscale, screener).run()
        shutil.rmtree(out / tenant, ignore_errors=True)
        files += render_all(plan, out)
        for name in ("vendors", "unknown_suppliers", "contracts"):
            (out / tenant / f"{name}.json").write_text(json.dumps(plan[name], indent=1, sort_keys=True))
        # the vendor master and contract register are derived from the ERP snapshot: same as_of date
        snap_as_of = as_of(REFERENCE_MANIFEST, SNAPSHOT)
        (out / tenant / "reference_manifest.yaml").write_text(yaml.safe_dump([
            {"id": name, "path": str(out / tenant / f"{name}.json"), "as_of": snap_as_of,
             "derived_from": str(SNAPSHOT)} for name in ("vendors", "unknown_suppliers", "contracts")], sort_keys=False))
        pdfs = [d for d in plan["documents"] if d.get("file")]
        samples = [{"file": str(out / tenant / "contracts" / f"{c['contract_id']}.pdf"), "filename": f"{c['contract_id']}.pdf",
                    "received_at": f"{c['effective']}T09:00:00"} for c in plan["contracts"].values()]
        samples += [{"file": str(out / d["file"]), "filename": d["source"]["filename"], "received_at": d["received_at"]} for d in pdfs]
        (out / tenant / "samples.json").write_text(json.dumps(samples, indent=1))
        docs += pdfs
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

    from datagen.validate_dataset import validate

    ap = argparse.ArgumentParser(description="Generate the Invoice Assurance dataset (PLAN.md M2).")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--scale", type=float, default=1.0, help="multiplies scenario counts")
    ap.add_argument("--refresh-snapshot", action="store_true", help="re-read WWI from SQL Server")
    args = ap.parse_args()

    if args.refresh_snapshot:  # needs the optional SQL Server; update as_of in data/reference/manifest.yaml after
        SNAPSHOT.write_text(json.dumps(load_wwi_snapshot(Settings()), indent=1))
    snap = json.loads(SNAPSHOT.read_text())
    print(f"snapshot: {len(snap['suppliers'])} suppliers, {len(snap['purchase_orders'])} POs, {len(snap['invoices'])} invoices")

    manifest = generate(snap, OUT, EVAL, args.seed, args.scale)
    report = validate(OUT, EVAL)
    print(json.dumps({"documents": manifest["documents"], "files": len(manifest["files"]), "golden_qa": manifest["golden_qa"], **report}, indent=1))


if __name__ == "__main__":
    main()
