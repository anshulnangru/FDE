"""CRM and ERP connectors. The product's database is the single source of truth; external CRMs get copies.

`CrmConnector` is the interface a connector implements. `StandInCrm` is the working reference connector, against
the local stand-in (integrations/crm_standin.py). Sync is idempotent: each record's content hash is kept in
crm_link, so unchanged records are not sent again, and a failed sync can simply be run again."""

import hashlib
import json
from typing import Protocol

from services.runtime import AppError, Ctx


class CrmConnector(Protocol):
    system: str

    def upsert(self, entity: str, external_id: str, body: dict) -> None: ...
    def list(self, entity: str) -> list[dict]: ...


class StandInCrm:
    system = "crm-standin"

    def __init__(self, base_url: str, token: str, timeout: float = 10):
        self.base_url, self.token, self.timeout = base_url.rstrip("/"), token, timeout

    def _h(self):
        return {"Authorization": f"Bearer {self.token}"}

    def upsert(self, entity, external_id, body):
        import httpx
        from urllib.parse import quote
        seg = quote(external_id, safe="").replace(".", "%2E")  # one path segment: no ../ tricks
        r = httpx.put(f"{self.base_url}/api/{entity}/{seg}", json=body, headers=self._h(), timeout=self.timeout)
        r.raise_for_status()

    def list(self, entity):
        import httpx
        r = httpx.get(f"{self.base_url}/api/{entity}", headers=self._h(), timeout=self.timeout)
        r.raise_for_status()
        return r.json()["items"]


def make_crm(settings) -> CrmConnector:
    if not settings.crm_standin_token:
        raise AppError("CONFLICT", "No CRM is configured (CRM_STANDIN_TOKEN is not set in .env).")
    return StandInCrm(settings.crm_standin_url, settings.crm_standin_token.get_secret_value())


def _records(ctx: Ctx):
    for r in ctx.conn.execute("select supplier_id, name, profile from supplier where onboarded order by supplier_id"):
        p = r["profile"]
        yield "accounts", r["supplier_id"], {"name": r["name"], "category": p.get("category"), "payment_days": p.get("payment_days")}
    for r in ctx.conn.execute("select * from contact order by contact_id"):
        yield "contacts", r["contact_id"], {"name": r["name"], "account": r["supplier_id"], "email": r["email"], "phone": r["phone"],
                                            "title": r["title"]}
    for r in ctx.conn.execute("select c.case_id, c.supplier_id, c.title, c.workflow, c.state, c.updated_at from case_file c "
                              "where c.supplier_id is not null order by c.case_id"):
        yield "activities", r["case_id"], {"account": r["supplier_id"], "subject": r["title"], "type": r["workflow"],
                                           "status": r["state"], "updated_at": r["updated_at"].isoformat()}


def sync(ctx: Ctx, crm: CrmConnector | None = None) -> dict:
    """Push suppliers, contacts and case activity to the CRM. Only changed records are sent (no bank details ever)."""
    crm = crm or make_crm(ctx.svc.settings)
    sent = same = failed = 0
    errors = []
    for entity, local_id, body in _records(ctx):
        h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        link = ctx.conn.execute("select synced_hash from crm_link where system = %s and entity = %s and local_id = %s",
                                (crm.system, entity, local_id)).fetchone()
        if link and link["synced_hash"] == h:
            same += 1
            continue
        try:
            crm.upsert(entity, local_id, body)
        except Exception as e:  # noqa: BLE001 - one bad record must not stop the sync; it is retried next time
            failed += 1
            if len(errors) < 5:
                errors.append(f"{entity}/{local_id}: {type(e).__name__}")
            if failed >= 5 and sent == 0:
                raise AppError("UPSTREAM_UNAVAILABLE", f"The CRM is not answering ({errors[0]}). Nothing was lost; sync again later.",
                               retryable=True) from None
            continue
        ctx.conn.execute("insert into crm_link (tenant_id, system, entity, local_id, external_id, synced_hash) values (%s,%s,%s,%s,%s,%s)"
                         " on conflict (tenant_id, system, entity, local_id) do update set synced_hash = excluded.synced_hash, synced_at = now()",
                         (ctx.p.tenant_id, crm.system, entity, local_id, local_id, h))
        sent += 1
    return {"system": crm.system, "sent": sent, "unchanged": same, "failed": failed, "errors": errors}


# ---------------- built-in CRM records ----------------
def suppliers(ctx: Ctx, q: str | None = None) -> dict:
    rows = ctx.conn.execute("select s.supplier_id, s.name, s.onboarded, s.profile, (select count(*) from case_file c where c.supplier_id = s.supplier_id) as cases,"
                            " (select count(*) from contact k where k.supplier_id = s.supplier_id) as contacts from supplier s"
                            " where %s::text is null or s.name ilike %s or s.supplier_id ilike %s order by s.name",
                            (q, f"%{q}%", f"%{q}%")).fetchall()
    out = []
    for r in rows:
        num = str((r["profile"].get("bank") or {}).get("number") or "")
        out.append({"supplier_id": r["supplier_id"], "name": r["name"], "onboarded": r["onboarded"], "cases": r["cases"],
                    "contacts": r["contacts"], "payment_days": r["profile"].get("payment_days"),
                    "po_required": r["profile"].get("po_required"), "category": r["profile"].get("category"),
                    "bank_account_masked": ("*" * max(0, len(num) - 4)) + num[-4:]})
    return {"items": out}


def supplier_detail(ctx: Ctx, supplier_id: str) -> dict:
    from services.queries import vendor_profile
    prof = vendor_profile(ctx, supplier_id)
    contacts = ctx.conn.execute("select * from contact where supplier_id = %s order by name", (supplier_id,)).fetchall()
    cases = ctx.conn.execute("select case_id, title, workflow, state, amount, currency, updated_at from case_file where supplier_id = %s"
                             " order by updated_at desc limit 50", (supplier_id,)).fetchall()
    changes = ctx.conn.execute("select actor, source, ts from supplier_change where supplier_id = %s order by id desc limit 20", (supplier_id,)).fetchall()
    return {"supplier": prof, "contacts": [{**c, "updated_at": c["updated_at"].isoformat()} for c in contacts],
            "cases": [{**c, "amount": str(c["amount"]) if c["amount"] is not None else None, "updated_at": c["updated_at"].isoformat()} for c in cases],
            "changes": [{**c, "ts": c["ts"].isoformat()} for c in changes]}


def save_contact(ctx: Ctx, contact_id: str, name: str, supplier_id: str | None = None, email: str | None = None,
                 phone: str | None = None, title: str | None = None) -> dict:
    import re
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise AppError("VALIDATION_ERROR", "Email is not valid.")
    if supplier_id and not ctx.conn.execute("select 1 from supplier where supplier_id = %s", (supplier_id,)).fetchone():
        raise AppError("VALIDATION_ERROR", f"No supplier {supplier_id}.")
    ctx.conn.execute("insert into contact (tenant_id, contact_id, supplier_id, name, email, phone, title, updated_by) values (%s,%s,%s,%s,%s,%s,%s,%s)"
                     " on conflict (tenant_id, contact_id) do update set supplier_id = excluded.supplier_id, name = excluded.name,"
                     " email = excluded.email, phone = excluded.phone, title = excluded.title, updated_by = excluded.updated_by, updated_at = now()",
                     (ctx.p.tenant_id, contact_id, supplier_id, name, email, phone, title, ctx.p.principal))
    return {"contact_id": contact_id, "saved": True}
