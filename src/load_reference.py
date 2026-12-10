"""Load reference data into the app database and issue API tokens. Documents are NOT loaded here: they arrive
through the ingestion service (API upload, MCP document_ingest, or load_samples).

  uv run python -m load_reference                          # schema + OFAC list + every tenant in config/tenants/
  uv run python -m load_reference token wwi alice approver  # prints a new bearer token once (only its hash is stored)

Per tenant this replaces the vendor master and contract register (reference data, from the files named in the
tenant config). It never touches documents, invoices, chunks, tokens or the audit trail, and never another tenant.
"""

import argparse
import hashlib
import json
import secrets
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from reference.manifest import as_of
from reference.sanctions import LIST as SDN_LIST
from reference.sanctions import load_sdn_entities
from services.runtime import tenant_configs
from settings import Settings

SCHEMA = Path("scripts/app_schema.sql")  # relative to the project root, like every other path in Settings
MIGRATIONS = Path("scripts/migrations")   # NNNN_name.sql, applied once each, in order, recorded in schema_migration
CHAIN_FUNCTIONS = Path("scripts/chain_functions.sql")
GRANTS = Path("scripts/grants.sql")       # app-role privileges on migrated tables, re-applied every run
ROLE_SCOPES = {"agent": ["read", "write"], "analyst": ["read", "write"],
               "approver": ["read", "write", "decide"], "auditor": ["read", "audit"]}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_sanctions(cur, path: Path, manifest: str, name: str = SDN_LIST) -> str:
    """Load the SDN entity names; skipped when the file's hash is unchanged since the last load."""
    digest = _sha(path)
    cur.execute("select sha256 from sanctions_list where list = %s", (name,))
    if (row := cur.fetchone()) and row[0] == digest:
        cur.execute("update sanctions_list set as_of = %s where list = %s", (as_of(manifest, path), name))
        return "unchanged"
    names = sorted(set(load_sdn_entities(path)))
    cur.execute("delete from sanctions_list where list = %s", (name,))  # cascades to its entities only
    cur.execute("insert into sanctions_list (list, sha256, entries, as_of) values (%s, %s, %s, %s)",
                (name, digest, len(names), as_of(manifest, path)))
    with cur.copy("copy sanctions_entity (list, name) from stdin") as cp:
        for n in names:
            cp.write_row((name, n))
    return f"loaded {len(names)}"


def load_tenant_reference(cur, cfg: dict, manifest: str) -> dict:
    t, ref = cfg["tenant_id"], cfg["reference"]
    cur.execute("select set_config('app.tenant', %s, true)", (t,))
    cur.execute("insert into tenant values (%s, %s, %s) on conflict (tenant_id) do update set name = excluded.name, "
                "config = excluded.config", (t, cfg["name"], Jsonb(cfg)))
    vendors_path, contracts_path = Path(ref["vendor_master"]), Path(ref["contract_register"])
    vendors = json.loads(vendors_path.read_text())
    unknown = json.loads(Path(ref["unknown_suppliers"]).read_text()) if ref.get("unknown_suppliers") else {}
    contracts = json.loads(contracts_path.read_text())
    for table in ("contract", "supplier"):  # reference tables of this tenant only
        cur.execute(sql.SQL("delete from {} where tenant_id = %s").format(sql.Identifier(table)), (t,))
    for onboarded, group in ((True, vendors), (False, unknown)):
        for v in group.values():
            cur.execute("insert into supplier values (%s,%s,%s,%s,%s,%s)",
                        (t, v["supplier_id"], v["erp_supplier_id"], v["name"], onboarded, Jsonb(v)))
    for c in contracts.values():
        cur.execute("insert into contract values (%s,%s,%s,%s)", (t, c["contract_id"], c["supplier_id"], Jsonb(c)))
    for source, path, n in (("vendor_master", vendors_path, len(vendors)), ("contract_register", contracts_path, len(contracts))):
        cur.execute("insert into reference_load (tenant_id, source, path, sha256, entries, as_of) values (%s,%s,%s,%s,%s,%s) "
                    "on conflict (tenant_id, source) do update set path = excluded.path, sha256 = excluded.sha256, "
                    "entries = excluded.entries, as_of = excluded.as_of, loaded_at = now()",
                    (t, source, str(path), _sha(path), n, as_of(manifest, path)))
    return {"suppliers": len(vendors) + len(unknown), "contracts": len(contracts)}


def apply_schema(settings: Settings, cur) -> list[str]:
    """Baseline schema (idempotent), then every migration not yet applied. A migration whose file changed after it
    was applied is refused: migrations are append-only, a fix is a new migration."""
    cur.execute(SCHEMA.read_text())
    cur.execute("create table if not exists schema_migration (version text primary key, sha256 text not null, "
                "applied_at timestamptz not null default now())")
    cur.execute("select version, sha256 from schema_migration")
    done, applied = dict(cur.fetchall()), []
    for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        digest = _sha(path)
        if path.stem in done:
            if done[path.stem] != digest:
                raise SystemExit(f"migration {path.name} changed after it was applied; add a new migration instead")
            continue
        cur.execute(path.read_text())
        cur.execute("insert into schema_migration values (%s, %s)", (path.stem, digest))
        applied.append(path.stem)
    cur.execute(CHAIN_FUNCTIONS.read_text())  # app_schema.sql re-created the original chain trigger function
    cur.execute(GRANTS.read_text())  # every run: app_schema.sql revoked the app role's privileges on migrated tables
    cur.execute(sql.SQL("alter role assurance_app password {}").format(sql.Literal(settings.app_db_password.get_secret_value())))
    return applied


def load(settings: Settings, only: str | None = None) -> dict:
    counts = {}
    with psycopg.connect(settings.postgres_dsn, connect_timeout=settings.db_connect_timeout_s) as conn, conn.cursor() as cur:
        counts["migrations_applied"] = apply_schema(settings, cur)
        counts["sanctions"] = load_sanctions(cur, Path(settings.sdn_path), settings.reference_manifest)
        for cfg in tenant_configs(settings):
            if only and cfg["tenant_id"] != only:
                continue
            with conn.transaction():
                counts[cfg["tenant_id"]] = load_tenant_reference(cur, cfg, settings.reference_manifest)
    return counts


def issue_token(settings: Settings, tenant: str, principal: str, role: str) -> str:
    token = "ia_" + secrets.token_urlsafe(32)
    with psycopg.connect(settings.postgres_dsn) as conn:
        conn.execute("insert into api_token values (%s,%s,%s,%s,%s)", (token_hash(token), tenant, principal, role, ROLE_SCOPES[role]))
    return token


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", help="load only this tenant's reference data")
    sub = ap.add_subparsers(dest="cmd")
    t = sub.add_parser("token")
    t.add_argument("tenant")
    t.add_argument("principal")
    t.add_argument("role", choices=sorted(ROLE_SCOPES))
    args = ap.parse_args()
    s = Settings()
    if args.cmd == "token":
        print(issue_token(s, args.tenant, args.principal, args.role))
    else:
        print(json.dumps(load(s, args.tenant), indent=1))


if __name__ == "__main__":
    main()
