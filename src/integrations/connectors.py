"""Customer tools ("Add your tool"). An administrator registers a tool server (MCP over HTTP, or a plain JSON HTTP
API), tests the connection, sees the tools it offers, allows some of them, maps case fields to their inputs, chooses
read or write access, and enables them on a workflow step. No code for the common case.

Customer tools are untrusted:
- the host must be on CONNECTOR_ALLOWED_HOSTS; no credentials in the URL; https or http only
- only allowed tools are called, only with mapped case fields; bank numbers, tokens and secrets are never mappable
- the tool's own secret (encrypted with APP_SECRET_KEY) is sent only to that tool's host
- every call has a timeout and is recorded; after 3 failures in 5 minutes the tool is skipped for a while (circuit)
- tools that change things (write access, or not marked read-only) wait for a person's approval for each call
- a failing tool is recorded on the case and never stops the workflow or other cases
- tool output is stored as untrusted data: it is shown to people, never executed or used to decide money"""

import json
import logging
import time
from urllib.parse import urlparse

import anyio
from psycopg.types.json import Jsonb

from services import cases as C
from services.auth import args_hash
from services.runtime import AppError, Ctx, secret_box

CASE_FIELDS = ("case_id", "workflow", "state", "department", "priority", "title", "supplier_id", "supplier_name",
               "invoice_number", "invoice_date", "po_number", "total", "currency", "recommendation")
MAX_RESULT = 20_000
log = logging.getLogger("connectors")


def check_url(settings, url: str) -> str:
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise AppError("VALIDATION_ERROR", "Address must be http(s)://host[:port]/path, without a user name or password in it.")
    if u.hostname.lower() not in [h.lower() for h in settings.connector_allowed_hosts]:
        raise AppError("FORBIDDEN", f"Host {u.hostname!r} is not on the allowed list ({', '.join(settings.connector_allowed_hosts)}). "
                                    "An administrator adds hosts with CONNECTOR_ALLOWED_HOSTS in .env.")
    _check_resolved(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    return u._replace(query="", fragment="").geturl()


def _check_resolved(host: str, port: int) -> None:
    """Whatever an allowed name resolves to now (DNS can change), never reach link-local / cloud metadata, multicast or
    unspecified addresses. Checked when saving and again before every call."""
    import ipaddress
    import socket
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)}
    except socket.gaierror:
        raise AppError("VALIDATION_ERROR", f"Host {host!r} does not resolve.") from None
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or \
                (ip.version == 6 and ip.ipv4_mapped and ip.ipv4_mapped.is_link_local):
            raise AppError("FORBIDDEN", f"Host {host!r} resolves to {ip}, an address customer tools may never use.")


def _public(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k not in ("secret_enc", "tenant_id")}
    out["has_secret"] = bool(r.get("secret_enc"))
    for k in ("created_at", "updated_at"):
        if out.get(k):
            out[k] = out[k].isoformat()
    return out


def list_connectors(ctx: Ctx) -> dict:
    rows = ctx.conn.execute("select * from connector order by connector_id").fetchall()
    calls = ctx.conn.execute("select id, connector_id, case_id, tool, status, error, latency_ms, requested_by, approved_by, ts, "
                             "result from connector_call order by id desc limit 50").fetchall()
    return {"connectors": [_public(r) for r in rows], "case_fields": list(CASE_FIELDS),
            "recent_calls": [{**c, "ts": c["ts"].isoformat()} for c in calls]}


def save(ctx: Ctx, connector_id: str, name: str, kind: str, base_url: str, secret: str | None = None,
         timeout_s: float = 10) -> dict:
    if kind not in ("mcp", "http"):
        raise AppError("VALIDATION_ERROR", "kind must be mcp or http.")
    if not 1 <= timeout_s <= 60:
        raise AppError("VALIDATION_ERROR", "timeout must be 1-60 seconds.")
    url = check_url(ctx.svc.settings, base_url)
    enc = secret_box(ctx.svc.settings).encrypt(secret.encode()).decode() if secret else None
    row = ctx.conn.execute(
        "insert into connector (tenant_id, connector_id, name, kind, base_url, secret_enc, timeout_s, created_by) values (%s,%s,%s,%s,%s,%s,%s,%s)"
        " on conflict (tenant_id, connector_id) do update set name = excluded.name, kind = excluded.kind, base_url = excluded.base_url,"
        " secret_enc = coalesce(excluded.secret_enc, connector.secret_enc), timeout_s = excluded.timeout_s, enabled = false,"
        " updated_at = now() returning *",
        (ctx.p.tenant_id, connector_id, name[:100], kind, url, enc, timeout_s, ctx.p.principal)).fetchone()
    return {"connector": _public(row), "note": "Saved and disabled. Test the connection, choose tools and enable it."}


def _secret(settings, row) -> str | None:
    return secret_box(settings).decrypt(row["secret_enc"].encode()).decode() if row.get("secret_enc") else None


# ---------------- transport ----------------
def _discover(settings, row) -> list[dict]:
    check_url(settings, row["base_url"])
    secret, timeout = _secret(settings, row), float(row["timeout_s"])
    if row["kind"] == "http":
        import httpx
        r = httpx.get(row["base_url"].rstrip("/") + "/tools", timeout=timeout, follow_redirects=False,
                      headers={"Authorization": f"Bearer {secret}"} if secret else {})
        r.raise_for_status()
        tools = r.json().get("tools", [])
        return [{"name": str(t["name"])[:64], "description": str(t.get("description", ""))[:500],
                 "input_schema": t.get("input_schema") or {}, "read_only": bool(t.get("read_only"))} for t in tools[:100]]

    async def go():
        import httpx2
        from mcp.client import Client
        from mcp.client.streamable_http import streamable_http_client
        with anyio.fail_after(timeout):
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {secret}"} if secret else {}, timeout=timeout,
                                          follow_redirects=False) as h:
                async with Client(streamable_http_client(row["base_url"], http_client=h)) as c:
                    res = await c.list_tools()
        return [{"name": t.name[:64], "description": (t.description or "")[:500], "input_schema": t.input_schema,
                 "read_only": bool(t.annotations and getattr(t.annotations, "read_only_hint", None))} for t in res.tools[:100]]
    return anyio.run(go)


def _invoke(settings, row, tool: str, args: dict) -> dict:
    check_url(settings, row["base_url"])
    secret, timeout = _secret(settings, row), float(row["timeout_s"])
    if row["kind"] == "http":
        import httpx
        r = httpx.post(row["base_url"].rstrip("/") + f"/tools/{tool}", json=args, timeout=timeout, follow_redirects=False,
                       headers={"Authorization": f"Bearer {secret}"} if secret else {})
        r.raise_for_status()
        return r.json()

    async def go():
        import httpx2
        from mcp.client import Client
        from mcp.client.streamable_http import streamable_http_client
        with anyio.fail_after(timeout):
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {secret}"} if secret else {}, timeout=timeout,
                                          follow_redirects=False) as h:
                async with Client(streamable_http_client(row["base_url"], http_client=h)) as c:
                    r = await c.call_tool(tool, args)
        text = "".join(getattr(b, "text", "") for b in r.content)
        if r.is_error:
            raise RuntimeError(f"tool error: {text[:300]}")
        return r.structured_content or {"text": text}
    return anyio.run(go)


# ---------------- admin actions ----------------
def _load(ctx_conn, connector_id) -> dict:
    row = ctx_conn.execute("select * from connector where connector_id = %s", (connector_id,)).fetchone()
    if row is None:
        raise AppError("NOT_FOUND", f"Tool {connector_id} not found.")
    return row


def test_connection(ctx: Ctx, connector_id: str) -> dict:
    row = _load(ctx.conn, connector_id)
    t0 = time.perf_counter()
    try:
        tools = _discover(ctx.svc.settings, row)
        result = {"ok": True, "tools": len(tools), "ms": int((time.perf_counter() - t0) * 1000)}
    except AppError:
        raise
    except BaseException as e:  # noqa: BLE001 - any failure of the customer's server is reported, never raised
        tools, result = row["tools"], {"ok": False, "error": _err(e), "ms": int((time.perf_counter() - t0) * 1000)}
    row = ctx.conn.execute("update connector set tools = %s, last_test = %s, updated_at = now() where connector_id = %s returning *",
                           (Jsonb(tools), Jsonb(result), connector_id)).fetchone()
    return {"connector": _public(row), "test": result}


def _err(e: BaseException) -> str:
    log.warning("customer tool failed", exc_info=e)
    if isinstance(e, TimeoutError) or type(e).__name__ in ("TimeoutException", "ReadTimeout", "ConnectTimeout"):
        return "timed out"
    if isinstance(e, BaseExceptionGroup):
        return _err(e.exceptions[0])
    return f"{type(e).__name__}: {str(e)[:200]}"


def configure(ctx: Ctx, connector_id: str, allowed_tools: list[str], mapping: dict, access: str, steps: list[dict],
              enabled: bool) -> dict:
    from workflow.definitions import WORKFLOWS

    row = _load(ctx.conn, connector_id)
    known = {t["name"]: t for t in row["tools"]}
    if bad := [t for t in allowed_tools if t not in known]:
        raise AppError("VALIDATION_ERROR", f"Unknown tool(s): {', '.join(bad)}. Test the connection to discover tools.")
    if access not in ("read", "write"):
        raise AppError("VALIDATION_ERROR", "access must be read or write.")
    for tool, m in mapping.items():
        if tool not in allowed_tools:
            raise AppError("VALIDATION_ERROR", f"Mapping for {tool}, which is not allowed.")
        props = set((known[tool].get("input_schema") or {}).get("properties", {}))
        for arg, field in m.items():
            if field not in CASE_FIELDS:
                raise AppError("VALIDATION_ERROR", f"{tool}.{arg}: {field!r} is not a shareable case field "
                                                   f"(allowed: {', '.join(CASE_FIELDS)}).")
            if props and arg not in props:
                raise AppError("VALIDATION_ERROR", f"{tool} has no input {arg!r}.")
    for st in steps:
        w = WORKFLOWS.get(st.get("workflow"))
        if w is None or st.get("state") not in w.states or st.get("tool") not in allowed_tools:
            raise AppError("VALIDATION_ERROR", f"Step {st}: workflow, state and an allowed tool are required.")
    if enabled and not (row["last_test"] or {}).get("ok"):
        raise AppError("CONFLICT", "Test the connection successfully before enabling the tool.")
    row = ctx.conn.execute("update connector set allowed_tools = %s, mapping = %s, access = %s, steps = %s, enabled = %s,"
                           " updated_at = now() where connector_id = %s returning *",
                           (allowed_tools, Jsonb(mapping), access, Jsonb([{k: st.get(k) for k in ("workflow", "state", "tool", "required")}
                                                                          for st in steps]), enabled, connector_id)).fetchone()
    return {"connector": _public(row)}


def delete(ctx: Ctx, connector_id: str) -> dict:
    _load(ctx.conn, connector_id)
    ctx.conn.execute("delete from connector where connector_id = %s", (connector_id,))
    return {"deleted": connector_id, "note": "Call history is kept."}


# ---------------- calls ----------------
def _case_values(conn, case: dict) -> dict:
    f = C.effective_fields(conn, case)
    return {"case_id": case["case_id"], "workflow": case["workflow"], "state": case["state"], "department": case["department"],
            "priority": case["priority"], "title": case["title"], "supplier_id": case["supplier_id"],
            "supplier_name": f.get("supplier_name"), "invoice_number": f.get("invoice_number"),
            "invoice_date": f.get("invoice_date"), "po_number": f.get("po_ref"),
            "total": str(f["total"]) if f.get("total") is not None else None, "currency": f.get("currency"),
            "recommendation": case["recommendation"]}


def _needs_approval(row, tool) -> bool:
    t = next((t for t in row["tools"] if t["name"] == tool), {})
    return row["access"] == "write" or not t.get("read_only")


def _circuit_open(conn, connector_id) -> bool:
    r = conn.execute("select count(*) filter (where status in ('error','timeout')) as bad from (select status from connector_call "
                     "where connector_id = %s and ts > now() - interval '5 minutes' order by id desc limit 3) x", (connector_id,)).fetchone()
    return r["bad"] >= 3


def call(svc, conn, row: dict, tool: str, case: dict | None, requested_by: str, approved_by: str | None = None) -> dict:
    if not row["enabled"] or tool not in row["allowed_tools"]:
        raise AppError("FORBIDDEN", f"Tool {tool} of {row['connector_id']} is not enabled or not allowed.")
    vals = _case_values(conn, case) if case else {}
    args = {arg: vals.get(field) for arg, field in (row["mapping"].get(tool) or {}).items()}
    base = (row["tenant_id"], row["connector_id"], case and case["case_id"], tool, args_hash(args), requested_by)
    if _needs_approval(row, tool) and not approved_by:
        r = conn.execute("insert into connector_call (tenant_id, connector_id, case_id, tool, args_hash, status, requested_by, result)"
                         " values (%s,%s,%s,%s,%s,'pending_approval',%s,%s) returning id", (*base, Jsonb({"args": args, "base_url": row["base_url"]}))).fetchone()
        C.notify(conn, row["tenant_id"], "role:manager", case and case["case_id"],
                 f"Approve call to {row['name']}.{tool} for {case['case_id'] if case else 'no case'}")
        return {"status": "pending_approval", "call_id": r["id"]}
    if _circuit_open(conn, row["connector_id"]):
        conn.execute("insert into connector_call (tenant_id, connector_id, case_id, tool, args_hash, status, requested_by, error)"
                     " values (%s,%s,%s,%s,%s,'blocked',%s,'paused after 3 failures in 5 minutes')", base)
        return {"status": "blocked"}
    t0 = time.perf_counter()
    status, result, error = "ok", None, None
    try:
        out = _invoke(svc.settings, row, tool, args)
        result = json.loads(json.dumps(out, default=str)[:MAX_RESULT]) if len(json.dumps(out, default=str)) <= MAX_RESULT \
            else {"truncated": json.dumps(out, default=str)[:MAX_RESULT]}
    except BaseException as e:  # noqa: BLE001 - isolate the customer's tool from the workflow
        status, error = ("timeout" if _err(e) == "timed out" else "error"), _err(e)
    ms = int((time.perf_counter() - t0) * 1000)
    conn.execute("insert into connector_call (tenant_id, connector_id, case_id, tool, args_hash, status, requested_by, approved_by,"
                 " result, error, latency_ms) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (*base[:5], status, requested_by, approved_by, Jsonb(result), error, ms))
    if case:
        C.record_event(conn, row["tenant_id"], case["case_id"], f"tool:{row['connector_id']}", "service", "tool_call", case["state"],
                 case["state"], error, {"tool": tool, "status": status, "result": result, "untrusted": True})
    return {"status": status, "result": result, "error": error, "latency_ms": ms}


def run_steps_for(svc, conn, case: dict) -> None:
    """Called by the pipeline when a case enters a state: run every enabled tool step for (workflow, state)."""
    for row in conn.execute("select * from connector where enabled").fetchall():
        for st in row["steps"]:
            if st["workflow"] == case["workflow"] and st["state"] == case["state"]:
                try:
                    with conn.transaction():
                        out = call(svc, conn, row, st["tool"], case, "system")
                except Exception as e:  # noqa: BLE001
                    out = {"status": "error", "error": _err(e)}
                if out["status"] in ("error", "timeout", "blocked") and st.get("required"):
                    C.notify(conn, case["tenant_id"], "role:admin", case["case_id"],
                             f"Required tool {row['name']}.{st['tool']} failed on {case['case_id']}: {out.get('error') or out['status']}")


def approve_call(ctx: Ctx, call_id: int, approve: bool) -> dict:
    if not ctx.p.human or not ({"admin", "finding.waive"} & ctx.p.scopes):
        raise AppError("FORBIDDEN", "Only a signed-in manager or administrator can approve a tool call.")
    c = ctx.conn.execute("select * from connector_call where id = %s and status = 'pending_approval' for update", (call_id,)).fetchone()
    if c is None:
        raise AppError("NOT_FOUND", "No pending tool call with that id.")
    if c["requested_by"] == ctx.p.principal:
        raise AppError("FORBIDDEN", "Separation of duties: you requested this call, someone else must approve it.")
    ctx.conn.execute("update connector_call set status = %s, approved_by = %s where id = %s",
                     ("approved" if approve else "refused", ctx.p.principal, call_id))
    if not approve:
        return {"status": "refused"}
    row = _load(ctx.conn, c["connector_id"])
    case = C.load(ctx.conn, c["case_id"]) if c["case_id"] else None
    vals = _case_values(ctx.conn, case) if case else {}
    now_args = {arg: vals.get(field) for arg, field in (row["mapping"].get(c["tool"]) or {}).items()}
    if args_hash(now_args) != c["args_hash"] or row["base_url"] != (c["result"] or {}).get("base_url"):
        raise AppError("CONFLICT", "The case or the tool's settings changed since this call was requested, so it would not send "
                                   "what you are approving. Refuse it and request it again.")
    return call(ctx.svc, ctx.conn, row, c["tool"], case, c["requested_by"], approved_by=ctx.p.principal)


def request_call(ctx: Ctx, connector_id: str, tool: str, case_id: str | None = None) -> dict:
    row = _load(ctx.conn, connector_id)
    case = C.load(ctx.conn, case_id) if case_id else None
    return call(ctx.svc, ctx.conn, row, tool, case, ctx.p.principal)
