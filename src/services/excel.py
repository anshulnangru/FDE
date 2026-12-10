"""Excel: export any report as XLSX, and import suppliers or contacts from XLSX with a preview, validation and
per-row conflict resolution. The database stays the source of truth: an import only changes it after a person
reviews the preview and commits, and every supplier change is versioned (supplier_change).

Exported text that a spreadsheet would run as a formula (starts with = + - @ or a control character) is prefixed
with an apostrophe so it is shown, never executed."""

import io
import json
import re
import uuid
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook, load_workbook
from psycopg.types.json import Jsonb

from core.models import last4
from services.runtime import AppError, Ctx

FORMULA = re.compile(r"^[=+\-@\t\r]")
ENTITIES = {
    "suppliers": {"key": "supplier_id", "columns": ["supplier_id", "name", "payment_days", "po_required", "category",
                                                  "bank_account_name", "bank_number", "bank_swift"], "required": ["supplier_id", "name"]},
    "contacts": {"key": "contact_id", "columns": ["contact_id", "supplier_id", "name", "email", "phone", "title"],
                 "required": ["contact_id", "name"]},
}
MAX_ROWS = 5000
ID_RX = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _cell(v):
    if isinstance(v, (dict, list)):
        v = json.dumps(v, default=str)
    if isinstance(v, Decimal):
        return str(v)  # exact: never round-trip money through float
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, str) and FORMULA.match(v):
        return "'" + v
    return v


def to_xlsx(title: str, rows: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    cols = list(rows[0].keys()) if rows else ["(no rows)"]
    ws.append(cols)
    for r in rows:
        ws.append([_cell(r.get(c)) for c in cols])
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_entity(ctx: Ctx, entity: str) -> bytes:
    if entity not in ENTITIES:
        raise AppError("VALIDATION_ERROR", "entity must be suppliers or contacts.")
    rows = list(_current(ctx, entity).values())
    if "admin" not in ctx.p.scopes:
        for r in rows:
            n = str(r.get("bank_number") or "")
            r["bank_number"] = ("*" * max(0, len(n) - 4) + n[-4:]) or None
    return to_xlsx(entity, rows)


def _current(ctx: Ctx, entity: str) -> dict[str, dict]:
    if entity == "suppliers":
        out = {}
        for r in ctx.conn.execute("select supplier_id, name, profile from supplier where onboarded order by supplier_id"):
            pr, bank = r["profile"], r["profile"].get("bank") or {}
            out[r["supplier_id"]] = {"supplier_id": r["supplier_id"], "name": r["name"], "payment_days": pr.get("payment_days"),
                                     "po_required": pr.get("po_required"), "category": pr.get("category"),
                                     "bank_account_name": bank.get("account_name"), "bank_number": bank.get("number"),
                                     "bank_swift": bank.get("swift")}
        return out
    return {r["contact_id"]: {k: r[k] for k in ENTITIES["contacts"]["columns"]}
            for r in ctx.conn.execute("select * from contact order by contact_id")}


def _norm(v):
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s or None


def _validate(entity: str, row: dict) -> list[str]:
    errs = [f"{c} is required" for c in ENTITIES[entity]["required"] if not row.get(c)]
    for c in ("supplier_id", "contact_id"):
        if row.get(c) and not ID_RX.fullmatch(str(row[c])):
            errs.append(f"{c} may contain only letters, digits and . _ : - (up to 64)")
    if entity == "suppliers":
        if row.get("payment_days") is not None and not str(row["payment_days"]).isdigit():
            errs.append("payment_days must be a whole number")
        if row.get("po_required") is not None and str(row["po_required"]).lower() not in ("true", "false", "yes", "no", "1", "0"):
            errs.append("po_required must be yes or no")
        if row.get("bank_number") is not None and not str(row["bank_number"]).startswith("*") \
                and not re.fullmatch(r"\d{6,34}", str(row["bank_number"])):
            errs.append("bank_number must be 6-34 digits")
    if entity == "contacts" and row.get("email") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", row["email"]):
        errs.append("email is not valid")
    for k, v in row.items():
        if isinstance(v, str) and len(v) > 200:
            errs.append(f"{k} is longer than 200 characters")
    return errs


def import_preview(ctx: Ctx, entity: str, filename: str, data: bytes) -> dict:
    if entity not in ENTITIES:
        raise AppError("VALIDATION_ERROR", "entity must be suppliers or contacts.")
    from ingest.errors import IngestError
    from parsers.tabular import XlsxParser
    if len(data) > ctx.svc.settings.max_upload_mb * 2**20:
        raise AppError("VALIDATION_ERROR", "The file is larger than the upload limit.")
    try:
        XlsxParser().parse(data, ctx.svc.settings)  # same archive-safety checks as document intake (zip bombs, encryption)
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except IngestError as e:
        raise AppError("VALIDATION_ERROR", str(e)) from None
    except Exception:  # noqa: BLE001 - anything openpyxl cannot read is the user's file, not our error
        raise AppError("VALIDATION_ERROR", "This is not a readable .xlsx workbook.") from None
    ws = wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    header = [(_norm(h) or "").lower().replace(" ", "_") for h in next(it, [])]
    cols = ENTITIES[entity]["columns"]
    missing = [c for c in ENTITIES[entity]["required"] if c not in header]
    if missing:
        raise AppError("VALIDATION_ERROR", f"Missing columns: {', '.join(missing)}. Expected: {', '.join(cols)}.")
    records = []
    for n, values in enumerate(it, start=2):
        if n > MAX_ROWS + 1:
            raise AppError("VALIDATION_ERROR", f"More than {MAX_ROWS} rows; split the file.")
        records.append({c: values[header.index(c)] if c in header and header.index(c) < len(values) else None for c in cols})
    return preview_rows(ctx, entity, filename, records)


def preview_rows(ctx: Ctx, entity: str, filename: str, records: list[dict], start: int = 2) -> dict:
    """An import preview (nothing saved to the records yet) from rows of {column: value}: an Excel file, or a
    company's own system (services/sources.py). Row numbers count from `start` (2 = first row under the header)."""
    if len(records) > MAX_ROWS:
        raise AppError("VALIDATION_ERROR", f"More than {MAX_ROWS} rows; split the import.")
    cols = ENTITIES[entity]["columns"]
    current = _current(ctx, entity)
    rows, key = [], ENTITIES[entity]["key"]
    for n, rec in enumerate(records, start=start):
        data_row = {c: _norm(rec.get(c)) for c in cols}
        if not any(data_row.values()):
            continue
        if str(data_row.get("bank_number") or "").startswith("*"):
            data_row["bank_number"] = None  # a masked value from an export means "leave as it is"
        errs = _validate(entity, data_row)
        cur = current.get(data_row.get(key) or "")
        cur_s = {k: _norm(v) for k, v in cur.items()} if cur else None
        status = "invalid" if errs else "new" if cur is None else "same" if all(
            data_row.get(c) is None or data_row[c] == cur_s.get(c) for c in cols) else "conflict"
        changes = {c: {"current": cur_s.get(c), "file": data_row[c]} for c in cols
                   if cur_s and data_row.get(c) is not None and data_row[c] != cur_s.get(c)}
        rows.append({"row": n, "data": data_row, "status": status, "errors": errs, "changes": changes})
    batch_id = f"imp-{uuid.uuid4().hex[:10]}"
    ctx.conn.execute("insert into import_batch (tenant_id, batch_id, entity, filename, rows, status, created_by) values (%s,%s,%s,%s,%s,'preview',%s)",
                     (ctx.p.tenant_id, batch_id, entity, filename[:200], Jsonb(rows), ctx.p.principal))
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("new", "same", "conflict", "invalid")}
    return {"batch_id": batch_id, "entity": entity, "counts": counts, "rows": rows}


def import_commit(ctx: Ctx, batch_id: str, resolutions: dict[str, str]) -> dict:
    """resolutions: {row number: "file" | "keep"} for conflicts. New rows are added; invalid rows are skipped;
    conflicts without a resolution are kept as they are (nothing is overwritten silently)."""
    b = ctx.conn.execute("select * from import_batch where batch_id = %s for update", (batch_id,)).fetchone()
    if b is None:
        raise AppError("NOT_FOUND", f"Import {batch_id} not found.")
    if b["status"] != "preview":
        raise AppError("CONFLICT", f"Import {batch_id} was already {b['status']}.")
    entity, applied, skipped, pending = b["entity"], 0, 0, 0
    current = _current(ctx, entity)
    for r in b["rows"]:
        take = r["status"] == "new" or (r["status"] == "conflict" and resolutions.get(str(r["row"])) == "file")
        if not take:
            skipped += 1
            continue
        d = r["data"]
        key = d[ENTITIES[entity]["key"]]
        if r["status"] == "conflict" and {k: _norm(v) for k, v in (current.get(key) or {}).items()} != \
                {c: v["current"] for c, v in r["changes"].items()} | {k: _norm(v) for k, v in (current.get(key) or {}).items() if k not in r["changes"]}:
            raise AppError("CONFLICT", f"Row {r['row']} ({key}) changed since the preview. Preview the file again.")
        if entity == "suppliers":
            if _upsert_supplier(ctx, d, source=f"import {batch_id}") == "pending":
                pending += 1
        else:
            merged = {**(current.get(key) or {}), **{k: v for k, v in d.items() if v is not None}}
            ctx.conn.execute("insert into contact (tenant_id, contact_id, supplier_id, name, email, phone, title, updated_by) "
                             "values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict (tenant_id, contact_id) do update set supplier_id = excluded.supplier_id,"
                             " name = excluded.name, email = excluded.email, phone = excluded.phone, title = excluded.title,"
                             " updated_by = excluded.updated_by, updated_at = now()",
                             (ctx.p.tenant_id, key, merged.get("supplier_id"), merged["name"], merged.get("email"), merged.get("phone"),
                              merged.get("title"), ctx.p.principal))
        applied += 1
    ctx.conn.execute("update import_batch set status = 'committed', committed_by = %s, committed_at = now() where batch_id = %s",
                     (ctx.p.principal, batch_id))
    return {"batch_id": batch_id, "applied": applied, "skipped": skipped, "awaiting_second_approval": pending,
            "note": "New suppliers and bank-detail changes apply only after a second person approves them." if pending else None}


def _upsert_supplier(ctx: Ctx, d: dict, source: str) -> str:
    """Names, terms and categories apply at once. A new supplier or a bank-detail change moves money, so it is stored
    as pending and applies only when a second person approves it (approve_supplier_change)."""
    row = ctx.conn.execute("select name, profile, erp_supplier_id from supplier where supplier_id = %s for update", (d["supplier_id"],)).fetchone()
    before = dict(row["profile"]) if row else None
    prof = dict(before or {"supplier_id": d["supplier_id"], "erp_supplier_id": None, "flags": []})
    prof["name"] = d["name"]
    if d.get("payment_days") is not None:
        prof["payment_days"] = int(d["payment_days"])
    if d.get("po_required") is not None:
        prof["po_required"] = str(d["po_required"]).lower() in ("true", "yes", "1")
    if d.get("category") is not None:
        prof["category"] = d["category"]
    bank = dict(prof.get("bank") or {})
    for col, k in (("bank_account_name", "account_name"), ("bank_number", "number"), ("bank_swift", "swift")):
        if d.get(col) is not None and not str(d[col]).startswith("*"):  # masked export values mean "unchanged"
            bank[k] = d[col]
    sensitive = row is None or bank != (prof.get("bank") or {})
    prof["bank"] = bank
    status = "pending" if sensitive else "applied"
    if not sensitive:
        ctx.conn.execute("update supplier set name = %s, profile = %s where supplier_id = %s", (d["name"], Jsonb(prof), d["supplier_id"]))
    ctx.conn.execute("insert into supplier_change (tenant_id, supplier_id, before, after, actor, source, status) values (%s,%s,%s,%s,%s,%s,%s)",
                     (ctx.p.tenant_id, d["supplier_id"], Jsonb(before), Jsonb(prof), ctx.p.principal, source, status))
    return status


def pending_supplier_changes(ctx: Ctx) -> dict:
    rows = ctx.conn.execute("select id, supplier_id, before, after, actor, source, ts from supplier_change where status = 'pending' order by id").fetchall()
    def mask(p):
        if p and (p.get("bank") or {}).get("number"):
            p = {**p, "bank": {**p["bank"], "number": last4(p["bank"]["number"])}}
        return p
    return {"items": [{**r, "before": mask(r["before"]), "after": mask(r["after"]), "ts": r["ts"].isoformat(),
                       "new_supplier": r["before"] is None} for r in rows]}


def approve_supplier_change(ctx: Ctx, change_id: int, approve: bool) -> dict:
    if not ctx.p.human or not ({"admin", "finding.waive"} & ctx.p.scopes):
        raise AppError("FORBIDDEN", "Only a signed-in manager or administrator can approve supplier master changes.")
    c = ctx.conn.execute("select * from supplier_change where id = %s and status = 'pending' for update", (change_id,)).fetchone()
    if c is None:
        raise AppError("NOT_FOUND", "No pending supplier change with that id.")
    if c["actor"] == ctx.p.principal:
        raise AppError("FORBIDDEN", "Separation of duties: you made this change, someone else must approve it.")
    if approve:
        cur = ctx.conn.execute("select profile from supplier where supplier_id = %s for update", (c["supplier_id"],)).fetchone()
        if (cur["profile"] if cur else None) != c["before"]:
            raise AppError("CONFLICT", "The supplier changed since this was requested; import it again.")
        if cur:
            ctx.conn.execute("update supplier set name = %s, profile = %s where supplier_id = %s",
                             (c["after"]["name"], Jsonb(c["after"]), c["supplier_id"]))
        else:
            ctx.conn.execute("insert into supplier (tenant_id, supplier_id, erp_supplier_id, name, onboarded, profile) values (%s,%s,null,%s,true,%s)",
                             (ctx.p.tenant_id, c["supplier_id"], c["after"]["name"], Jsonb(c["after"])))
    ctx.conn.execute("update supplier_change set status = %s, decided_by = %s, decided_at = now() where id = %s",
                     ("applied" if approve else "refused", ctx.p.principal, change_id))
    return {"id": change_id, "status": "applied" if approve else "refused"}
