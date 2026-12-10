"""A company's own systems as data sources (Odoo, Zoho Books). An administrator connects one, tests it, and syncs.

- Read-only: we only read suppliers (vendors) and their contacts. Nothing is ever written back to the source.
- A sync never changes records directly: it creates import previews (import_batch), which an administrator reviews
  and commits like an Excel import. Bank details are never taken from a source (they change only through the
  two-person supplier-change approval).
- The credential (Odoo API key; Zoho OAuth client id/secret/refresh token) is encrypted with APP_SECRET_KEY and
  never returned. It is sent only to the source's own host.
- Hosts: https only, on SOURCE_ALLOWED_DOMAINS (Odoo and Zoho by default), and never a private, loopback,
  link-local or reserved address (checked when saving and before every call).
- Data from a source is untrusted: it is validated like an uploaded file and shown to a person before it is used.
"""

import ipaddress
import json
import socket
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx
from psycopg.types.json import Jsonb

from services import excel
from services.runtime import AppError, Ctx, secret_box

KINDS = ("odoo", "zoho_books")
ZOHO_REGIONS = {"com", "in", "eu", "com.au", "jp", "ca", "sa"}
MAX_RECORDS = excel.MAX_ROWS
TRANSPORT = None  # tests put an httpx.MockTransport here


def _client(timeout: float = 20) -> httpx.Client:
    return httpx.Client(timeout=timeout, transport=TRANSPORT, follow_redirects=False)


def _check_host(settings, url: str) -> str:
    u = urlparse((url or "").strip())
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password:
        raise AppError("VALIDATION_ERROR", "Address must be https://host[/path], without a user name or password in it.")
    if not any(host == d or host.endswith("." + d) for d in settings.source_allowed_domains):
        raise AppError("FORBIDDEN", f"Host {host!r} is not an allowed source domain ({', '.join(settings.source_allowed_domains)}). "
                                    "An administrator adds domains with SOURCE_ALLOWED_DOMAINS in .env.")
    if TRANSPORT is None:  # a real network call: the name must resolve to public addresses only
        try:
            addrs = {ai[4][0] for ai in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
        except socket.gaierror:
            raise AppError("VALIDATION_ERROR", f"Host {host!r} does not resolve.") from None
        for a in addrs:
            if not ipaddress.ip_address(a.split("%")[0]).is_global:
                raise AppError("FORBIDDEN", f"Host {host!r} resolves to a private or reserved address.")
    return f"https://{host}{(':' + str(u.port)) if u.port else ''}"


def _zoho_urls(region: str) -> tuple[str, str]:
    return f"https://accounts.zoho.{region}", f"https://www.zohoapis.{region}"


def _public(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k not in ("secret_enc", "tenant_id")}
    out["has_secret"] = bool(r.get("secret_enc"))
    for k in ("created_at", "updated_at"):
        if out.get(k):
            out[k] = out[k].isoformat()
    return out


def list_sources(ctx: Ctx) -> dict:
    rows = ctx.conn.execute("select * from data_source order by source_id").fetchall()
    return {"sources": [_public(dict(r)) for r in rows], "kinds": list(KINDS)}


def save(ctx: Ctx, source_id: str, kind: str, name: str, url: str | None = None, database: str | None = None,
         username: str | None = None, organization_id: str | None = None, region: str | None = None,
         secret: dict | None = None, enabled: bool = True) -> dict:
    """Add or change a source. `secret` is {api_key} for Odoo, {client_id, client_secret, refresh_token} for Zoho;
    leave it out to keep the stored one."""
    if kind not in KINDS:
        raise AppError("VALIDATION_ERROR", f"kind must be one of {', '.join(KINDS)}.")
    if kind == "odoo":
        if not (database and username):
            raise AppError("VALIDATION_ERROR", "Odoo needs the database name and the user name (login e-mail).")
        base, config, need = _check_host(ctx.svc.settings, url), {"database": database, "username": username}, ("api_key",)
    else:
        region = (region or "com").lower()
        if region not in ZOHO_REGIONS or not organization_id:
            raise AppError("VALIDATION_ERROR", f"Zoho Books needs the organization id and a region ({', '.join(sorted(ZOHO_REGIONS))}).")
        base = _check_host(ctx.svc.settings, _zoho_urls(region)[1])
        config, need = {"organization_id": organization_id, "region": region}, ("client_id", "client_secret", "refresh_token")
    secret_enc = None
    if secret is not None:
        if any(not str(secret.get(k) or "").strip() for k in need):
            raise AppError("VALIDATION_ERROR", f"The credential needs: {', '.join(need)}.")
        secret_enc = secret_box(ctx.svc.settings).encrypt(json.dumps({k: str(secret[k]).strip() for k in need}).encode()).decode()
    existing = ctx.conn.execute("select secret_enc, kind from data_source where source_id = %s", (source_id,)).fetchone()
    if existing and existing["kind"] != kind and secret is None:
        raise AppError("VALIDATION_ERROR", "Changing the kind of system needs a new credential.")
    if not existing and secret is None:
        raise AppError("VALIDATION_ERROR", "A new source needs its credential.")
    ctx.conn.execute(
        "insert into data_source (tenant_id, source_id, kind, name, base_url, config, secret_enc, enabled, created_by) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (tenant_id, source_id) do update set kind = excluded.kind, "
        "name = excluded.name, base_url = excluded.base_url, config = excluded.config, enabled = excluded.enabled, "
        "secret_enc = coalesce(excluded.secret_enc, data_source.secret_enc), updated_at = now()",
        (ctx.p.tenant_id, source_id, kind, name.strip()[:100] or source_id, base, Jsonb(config), secret_enc, enabled, ctx.p.principal))
    return {"source": _public(dict(_row(ctx, source_id)))}


def delete(ctx: Ctx, source_id: str) -> dict:
    _row(ctx, source_id)
    ctx.conn.execute("delete from data_source where source_id = %s", (source_id,))
    return {"deleted": source_id}


def _row(ctx: Ctx, source_id: str) -> dict:
    r = ctx.conn.execute("select * from data_source where source_id = %s", (source_id,)).fetchone()
    if not r:
        raise AppError("NOT_FOUND", f"No data source {source_id!r}.")
    return dict(r)


def _secret(ctx: Ctx, r: dict) -> dict:
    return json.loads(secret_box(ctx.svc.settings).decrypt(r["secret_enc"].encode()))


# ---------------------------------------------------------------- Odoo (JSON-RPC, read-only calls)
class Odoo:
    def __init__(self, base: str, database: str, username: str, api_key: str):
        self.base, self.db, self.user, self.key, self.uid = base, database, username, api_key, None

    def _rpc(self, http: httpx.Client, service: str, method: str, *args):
        r = http.post(f"{self.base}/jsonrpc", json={"jsonrpc": "2.0", "method": "call", "id": 1,
                                                   "params": {"service": service, "method": method, "args": list(args)}})
        r.raise_for_status()
        d = r.json()
        if d.get("error"):
            msg = (d["error"].get("data") or {}).get("message") or d["error"].get("message") or "error"
            raise AppError("UPSTREAM_UNAVAILABLE", f"Odoo refused the request: {str(msg)[:200]}")
        return d.get("result")

    def login(self, http) -> None:
        self.uid = self._rpc(http, "common", "authenticate", self.db, self.user, self.key, {})
        if not self.uid:
            raise AppError("FORBIDDEN", "Odoo did not accept the database, user name or API key.")

    def read(self, http, model: str, domain: list, fields: list[str]) -> list[dict]:
        return self._rpc(http, "object", "execute_kw", self.db, self.uid, self.key, model, "search_read",
                         [domain], {"fields": fields, "limit": MAX_RECORDS + 1}) or []

    def pull(self, http) -> dict[str, list[dict]]:
        self.login(http)
        vendors = self.read(http, "res.partner", [["supplier_rank", ">", 0], ["is_company", "=", True]], ["id", "name"])
        ids = [v["id"] for v in vendors]
        people = self.read(http, "res.partner", [["parent_id", "in", ids]], ["id", "parent_id", "name", "email", "phone", "function"]) if ids else []
        return {"suppliers": [{"supplier_id": f"odoo-{v['id']}", "name": v.get("name")} for v in vendors],
                "contacts": [{"contact_id": f"odoo-{c['id']}", "supplier_id": f"odoo-{c['parent_id'][0]}", "name": c.get("name"),
                              "email": c.get("email") or None, "phone": c.get("phone") or None, "title": c.get("function") or None}
                             for c in people if c.get("parent_id")]}


# ---------------------------------------------------------------- Zoho Books (OAuth refresh token, REST, read-only)
class ZohoBooks:
    def __init__(self, region: str, organization_id: str, secret: dict):
        self.accounts, self.api = _zoho_urls(region)
        self.org, self.secret, self.token = organization_id, secret, None

    def login(self, http) -> None:
        r = http.post(f"{self.accounts}/oauth/v2/token", data={
            "grant_type": "refresh_token", "refresh_token": self.secret["refresh_token"],
            "client_id": self.secret["client_id"], "client_secret": self.secret["client_secret"]})
        tok = r.json().get("access_token") if r.status_code == 200 else None
        if not tok:
            raise AppError("FORBIDDEN", "Zoho did not accept the client id, client secret or refresh token.")
        self.token = tok

    def _get(self, http, path: str, params: dict) -> dict:
        r = http.get(f"{self.api}/books/v3/{path}", params={"organization_id": self.org, **params},
                     headers={"Authorization": f"Zoho-oauthtoken {self.token}"})
        d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or d.get("code") not in (0, None):
            raise AppError("UPSTREAM_UNAVAILABLE", f"Zoho Books refused the request: {str(d.get('message') or r.status_code)[:200]}")
        return d

    def pull(self, http) -> dict[str, list[dict]]:
        self.login(http)
        vendors, page = [], 1
        while len(vendors) <= MAX_RECORDS:
            d = self._get(http, "contacts", {"contact_type": "vendor", "page": page, "per_page": 200})
            vendors += d.get("contacts") or []
            if not (d.get("page_context") or {}).get("has_more_page"):
                break
            page += 1
        suppliers = [{"supplier_id": f"zoho-{v['contact_id']}", "name": v.get("contact_name") or v.get("company_name"),
                      "payment_days": v.get("payment_terms")} for v in vendors]
        contacts = [{"contact_id": f"zoho-{v['contact_id']}-primary", "supplier_id": f"zoho-{v['contact_id']}",
                     "name": " ".join(x for x in (v.get("first_name"), v.get("last_name")) if x) or None,
                     "email": v.get("email") or None, "phone": v.get("phone") or v.get("mobile") or None, "title": None}
                    for v in vendors if v.get("email") or v.get("first_name")]
        return {"suppliers": suppliers, "contacts": [c for c in contacts if c["name"]]}


def _system(ctx: Ctx, r: dict):
    if not r["secret_enc"]:
        raise AppError("CONFLICT", "This source has no credential yet.")
    _check_host(ctx.svc.settings, r["base_url"])  # DNS can change between saving and using
    s, c = _secret(ctx, r), r["config"]
    return Odoo(r["base_url"], c["database"], c["username"], s["api_key"]) if r["kind"] == "odoo" \
        else ZohoBooks(c["region"], c["organization_id"], s)


def test_connection(ctx: Ctx, source_id: str) -> dict:
    r = _row(ctx, source_id)
    try:
        with _client() as http:
            _system(ctx, r).login(http)
        return {"ok": True, "message": "Connected."}
    except httpx.HTTPError as e:
        return {"ok": False, "message": f"Could not reach the system: {type(e).__name__}."}
    except AppError as e:
        return {"ok": False, "message": str(e)}


def sync(ctx: Ctx, source_id: str) -> dict:
    """Read suppliers and contacts from the source into import previews. Nothing is applied until an administrator
    commits a preview."""
    r = _row(ctx, source_id)
    if not r["enabled"]:
        raise AppError("CONFLICT", "This source is switched off.")
    at = datetime.now(UTC).isoformat()
    try:
        with _client(timeout=60) as http:
            data = _system(ctx, r).pull(http)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        result = {"at": at, "ok": False, "error": f"Could not read from the system: {type(e).__name__}."}
        ctx.conn.execute("update data_source set last_sync = %s where source_id = %s", (Jsonb(result), source_id))
        raise AppError("UPSTREAM_UNAVAILABLE", result["error"]) from None
    batches = {}
    for entity in ("suppliers", "contacts"):
        rows = data.get(entity) or []
        if len(rows) > MAX_RECORDS:
            raise AppError("VALIDATION_ERROR", f"The source has more than {MAX_RECORDS} {entity}; import them in parts.")
        if rows:
            p = excel.preview_rows(ctx, entity, f"{r['kind']}:{source_id}", rows, start=1)
            batches[entity] = {"batch_id": p["batch_id"], "counts": p["counts"]}
    result = {"at": at, "ok": True, "batches": batches}
    ctx.conn.execute("update data_source set last_sync = %s where source_id = %s", (Jsonb(result), source_id))
    return {"source_id": source_id, **result}


def preview(ctx: Ctx, batch_id: str) -> dict:
    """An import preview made by a sync (or an upload), for review before committing."""
    b = ctx.conn.execute("select batch_id, entity, filename, rows, status from import_batch where batch_id = %s", (batch_id,)).fetchone()
    if not b:
        raise AppError("NOT_FOUND", f"No import {batch_id!r}.")
    rows = b["rows"] or []
    return {"batch_id": b["batch_id"], "entity": b["entity"], "source": b["filename"], "status": b["status"], "rows": rows,
            "counts": {s: sum(1 for x in rows if x["status"] == s) for s in ("new", "same", "conflict", "invalid")}}
