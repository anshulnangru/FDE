"""Tenant-scoped data access. Every query runs inside a transaction where `app.tenant` is set, as the
least-privilege role, so Postgres row-level security enforces isolation even if a query forgets a filter."""

import logging
import time
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from core.engine import ReferenceUnavailable, norm_name
from core.models import Invoice

log = logging.getLogger("db")


def connect(dsn: str, settings, **kw) -> psycopg.Connection:
    """Connect with a timeout, retrying only the connection itself (safe: nothing has run yet)."""
    opts = f"-c statement_timeout={settings.db_statement_timeout_ms}"
    for attempt in range(1, settings.db_connect_retries + 1):
        try:
            return psycopg.connect(dsn, connect_timeout=settings.db_connect_timeout_s, options=opts, **kw)
        except psycopg.OperationalError:
            if attempt == settings.db_connect_retries:
                raise
            log.warning("db connect failed, retrying", extra={"attempt": attempt})
            time.sleep(0.2 * 2 ** attempt)


@contextmanager
def tenant_tx(dsn: str, tenant_id: str, settings):
    # shortcut: one connection per call (~ms); add psycopg_pool when load testing says so
    with connect(dsn, settings, row_factory=dict_row) as conn, conn.transaction():
        conn.execute("select set_config('app.tenant', %s, true)", (tenant_id,))
        yield conn


def audit(conn, tenant: str, principal: str, action: str, result: str, args_hash: str = "-", ms: int = 0) -> None:
    """One audit_event row; the database fills in prev_hash and hash (tamper-evident chain)."""
    conn.execute("insert into audit_event (tenant_id, principal, action, args_hash, result_code, latency_ms, prev_hash, hash)"
                 " values (%s,%s,%s,%s,%s,%s,'','')", (tenant, principal, action, args_hash, result, ms))


class DbFacts:
    """core.engine.Facts over the app DB + the tenant's ERP adapter, as seen at one invoice's arrival.
    Missing reference data raises ReferenceUnavailable (the engine holds and reports the check as not performed)."""

    def __init__(self, conn, erp, screener_fn, received_before=None, exclude_id: str | None = None):
        self.conn, self.erp, self._screener_fn = conn, erp, screener_fn
        self.received_before, self.exclude_id = received_before, exclude_id
        self.loaded = {r["source"]: r for r in conn.execute("select source, as_of, loaded_at from reference_load")}
        self._vendors = {norm_name(r["name"]): r["profile"] for r in
                         conn.execute("select name, profile from supplier where onboarded")}

    @property
    def screener(self):
        return self._screener_fn(self.conn)

    def _need(self, source: str, label: str):
        if source not in self.loaded:
            raise ReferenceUnavailable(label, "not loaded for this tenant (run load_reference)")

    def vendor_by_name(self, name):
        self._need("vendor_master", "vendor master")
        return self._vendors.get(norm_name(name))

    def contract(self, supplier_id):
        self._need("contract_register", "contract register")
        row = self.conn.execute("select terms from contract where supplier_id = %s", (supplier_id,)).fetchone()
        return row["terms"] if row else None

    def purchase_order(self, po_id):
        if self.erp is None:
            raise ReferenceUnavailable("ERP", "no ERP is configured for this tenant")
        return self.erp.purchase_order(po_id)

    def prior_invoices(self, supplier_key):
        # shortcut: scans the tenant's earlier invoices in Python (hundreds); index on a normalised name column at scale
        rows = self.conn.execute(
            "select i.invoice_id, i.supplier_id, i.fields from invoice i join document d "
            "on d.tenant_id = i.tenant_id and d.document_id = i.invoice_id "
            "where i.kind = 'invoice' and (%s::timestamptz is null or d.received_at < %s) and i.invoice_id <> %s",
            (self.received_before, self.received_before, self.exclude_id or ""))
        out = []
        for r in rows:
            if r["supplier_id"] == supplier_key or norm_name(r["fields"].get("supplier_name") or "") == supplier_key:
                out.append(Invoice.model_validate(r["fields"]))
        return out
