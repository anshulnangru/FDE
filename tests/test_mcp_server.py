"""MCP server contract tests: schemas (existing tools unchanged), scopes, tenant isolation, error envelope, audit
chain, ingest-path confinement, and real stdio + HTTP transports. Runs on the suite's own test database."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest
from conftest import TEST_DB, principal

pytestmark = pytest.mark.anyio
SNAPSHOT = Path(__file__).parent / "snapshots" / "mcp_tools.json"
NEW_TOOLS = {"document_ingest", "documents_search", "reference_status"}


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def env(svc, seeded):
    return svc, seeded


def client(env, p, limiter=None):
    from mcp.client import Client

    from mcp_server.server import build_server

    svc, _ = env
    if limiter is not None:
        svc = type(svc)(svc.settings, svc.retriever, svc.erps, limiter)
    return Client(build_server(svc, local_principal=p))


async def call(c, name, **args):
    r = await c.call_tool(name, args)
    return r.is_error, json.loads(r.content[0].text)


def ids(env, tenant, doc_type):
    return [s["result"]["document_id"] for s in env[1][tenant] if s["result"]["doc_type"] == doc_type]


# ---------------- contract: schemas are snapshotted ----------------
async def test_tool_schemas_match_snapshot(env):
    async with client(env, principal()) as c:
        tools = {t.name: {"input": t.input_schema, "annotations": t.annotations.model_dump(exclude_none=True, by_alias=True)}
                 for t in (await c.list_tools()).tools}
    snap = json.loads(SNAPSHOT.read_text())
    old = {k: v for k, v in snap.items() if k not in NEW_TOOLS}
    assert {k: tools[k] for k in old} == old, "an existing tool contract changed: bump version (new tool name) instead"
    if os.getenv("UPDATE_SNAPSHOTS"):
        SNAPSHOT.write_text(json.dumps(tools, indent=1, sort_keys=True))
    assert tools == json.loads(SNAPSHOT.read_text()), "tool contract changed: UPDATE_SNAPSHOTS=1 for a reviewed, additive change"
    assert all(t["annotations"]["readOnlyHint"] for k, t in tools.items() if k not in ("document_ingest", "case_action"))
    assert not tools["document_ingest"]["annotations"]["readOnlyHint"] and tools["document_ingest"]["annotations"]["idempotentHint"]
    assert not any("tenant" in json.dumps(t["input"]) for t in tools.values()), "tenant must never be an argument"


# ---------------- auth ----------------
async def test_no_principal_is_forbidden(env):
    async with client(env, None) as c:
        err, body = await call(c, "vendor_get_profile", supplier_id="S004")
    assert err and body["code"] == "FORBIDDEN"


async def test_missing_scope_is_forbidden(env):
    async with client(env, principal(scopes=("read",))) as c:
        err, body = await call(c, "document_ingest", path="x.pdf")
    assert err and body["code"] == "FORBIDDEN" and "write" in body["message"]
    async with client(env, principal(scopes=("audit",))) as c:
        err, body = await call(c, "assurance_evaluate_invoice", invoice_id=ids(env, "wwi", "invoice")[0])
    assert err and body["code"] == "FORBIDDEN"


async def test_rate_limit(env):
    from services.auth import RateLimiter

    async with client(env, principal(name="rl"), RateLimiter(2)) as c:
        codes = [(await call(c, "vendor_get_profile", supplier_id="S004"))[1].get("code") for _ in range(3)]
    assert codes[:2] == [None, None] and codes[2] == "RATE_LIMITED"


# ---------------- validation + envelope ----------------
@pytest.mark.parametrize("args, code", [({"supplier_id": "S004", "tenant_id": "nwt"}, "VALIDATION_ERROR"),
                                        ({"supplier_id": "S004'; drop table supplier;--"}, None),
                                        ({"supplier_id": "NOPE"}, "NOT_FOUND")])
async def test_validation_and_error_envelope(env, args, code):
    async with client(env, principal()) as c:
        r = await c.call_tool("vendor_get_profile", args)
    assert r.is_error
    if code:  # SDK-level pydantic rejections (bad pattern) are plain text; ours are the JSON envelope
        body = json.loads(r.content[0].text)
        assert body["code"] == code and set(body) >= {"code", "message", "retryable"}


# ---------------- ingest + search ----------------
async def test_ingest_tool_reads_only_from_the_ingest_folder(env, tmp_path):
    from test_ingest import _new_invoice

    svc, _ = env
    inbox = Path(svc.settings.ingest_dir)
    (inbox / "june.pdf").write_bytes(_new_invoice(number="MCP-66001"))
    async with client(env, principal()) as c:
        err, out = await call(c, "document_ingest", path="june.pdf")
        assert not err and out["status"] == "ingested" and out["doc_type"] == "invoice"
        err, again = await call(c, "document_ingest", path="june.pdf")
        assert not err and again["status"] == "already_ingested"
        for bad in ("../../etc/passwd", "/etc/passwd", "nothing.pdf"):
            err, body = await call(c, "document_ingest", path=bad)
            assert err and body["code"] == "BAD_PATH"
        err, ev = await call(c, "assurance_evaluate_invoice", invoice_id=out["document_id"])
        assert not err and ev["recommendation"] == "ready_to_pay"


async def test_search_cites_file_and_page(env):
    async with client(env, principal()) as c:
        _, docs = await call(c, "documents_search", query="payment terms")
        _, clauses = await call(c, "contract_search_clauses", query="payment terms", k=3)
        _, ref = await call(c, "reference_status")
    assert docs["results"] and all(r["filename"] and r["page"] >= 1 for r in docs["results"])
    assert clauses["results"] and all(r["contract_id"] and r["filename"].endswith(".pdf") for r in clauses["results"])
    assert {r["source"]: r["as_of"] for r in ref["sources"]}["OFAC SDN list"] == "2026-11-28"


# ---------------- tenant isolation ----------------
ID_TOOLS = [("intake_classify_document", "document_id", "contract"), ("intake_detect_duplicate", "document_id", "invoice"),
            ("invoice_extract_fields", "document_id", "invoice"), ("invoice_get", "invoice_id", "invoice"),
            ("assurance_evaluate_invoice", "invoice_id", "invoice")]


@pytest.mark.parametrize("tool, arg, kind", ID_TOOLS)
async def test_tenant_cannot_read_other_tenant(env, tool, arg, kind):
    own, other = ids(env, "wwi", kind)[0], ids(env, "nwt", kind)[0]
    async with client(env, principal("wwi")) as c:
        own_err, _ = await call(c, tool, **{arg: own})
        err, body = await call(c, tool, **{arg: other})
    assert not own_err
    assert err and body["code"] == "NOT_FOUND"


async def test_listing_only_shows_own_tenant(env):
    """The listing equals exactly the tenant's own rows (as the admin role sees them): nothing more, nothing less."""
    import psycopg

    svc, _ = env
    for tenant in ("wwi", "nwt"):
        async with client(env, principal(tenant)) as c:
            seen, offset = [], 0
            while offset is not None:
                _, body = await call(c, "intake_list_new", limit=100, offset=offset)
                seen += [d["document_id"] for d in body["items"]]
                offset = body["next_offset"]
        with psycopg.connect(svc.settings.postgres_dsn) as conn:
            own = {r[0] for r in conn.execute("select document_id from document where tenant_id = %s", (tenant,))}
        assert seen and set(seen) == own and len(seen) == len(own)


async def test_cross_tenant_resource_is_not_found(env):
    from mcp.shared.exceptions import MCPError

    async with client(env, principal("wwi")) as c:
        text = (await c.read_resource("contract://C-WWI-S004")).contents[0].text
        assert "page 1" in text and "C-WWI-S004.pdf" in text
        with pytest.raises(MCPError):
            await c.read_resource("contract://C-NWT-S004")


def test_rls_without_tenant_sees_nothing(env):
    import psycopg

    svc, _ = env
    with psycopg.connect(svc.settings.app_dsn) as conn:
        assert conn.execute("select count(*) from invoice").fetchone()[0] == 0
        assert conn.execute("select count(*) from document").fetchone()[0] == 0


# ---------------- audit ----------------
async def test_every_call_is_audited_and_chain_verifies(env):
    import psycopg

    svc, _ = env
    s = svc.settings
    name = f"audit-{time.time_ns()}"
    async with client(env, principal(name=name)) as c:
        await call(c, "vendor_get_profile", supplier_id="S004")
        await call(c, "vendor_get_profile", supplier_id="NOPE")
    with psycopg.connect(s.postgres_dsn) as conn:
        mine = conn.execute("select action, result_code from audit_event where principal = %s order by id", (name,)).fetchall()
        rows = conn.execute("select tenant_id, ts, principal, action, args_hash, result_code, prev_hash, hash, ts::text "
                            "from audit_event where tenant_id = 'wwi' order by id").fetchall()
    assert mine == [("vendor_get_profile", "OK"), ("vendor_get_profile", "NOT_FOUND")]
    prev = "0" * 64
    for t, _, pr, action, ah, rc, prev_hash, h, ts_text in rows:
        assert prev_hash == prev
        assert h == hashlib.sha256(f"{prev}|{t}|{ts_text}|{pr}|{action}|{ah}|{rc}".encode()).hexdigest()
        prev = h


def test_sanctions_list_reloads_only_when_the_file_changes(env, tmp_path):
    import psycopg

    from load_reference import load_sanctions

    svc, _ = env
    s = svc.settings
    with psycopg.connect(s.postgres_dsn) as conn, conn.cursor() as cur:
        assert load_sanctions(cur, Path(s.sdn_path), s.reference_manifest) == "unchanged"
        sdn = tmp_path / "sdn.csv"
        sdn.write_text('1,"ACME SANCTIONED LTD",-0-,\n2,"DOE, John",individual,\n')
        assert load_sanctions(cur, sdn, s.reference_manifest) == "loaded 1"  # entities only, individuals never loaded
        conn.rollback()


# ---------------- real transports ----------------
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def server_env(svc) -> dict:
    s = svc.settings
    return {**os.environ, "POSTGRES_DB": TEST_DB, "STORE_ROOT": s.store_root, "INGEST_DIR": s.ingest_dir}


async def test_stdio_transport(env):
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    from load_reference import issue_token

    svc, _ = env
    token = issue_token(svc.settings, "wwi", f"stdio-{time.time_ns()}", "agent")
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"],
                                   env={**server_env(svc), "ASSURANCE_TOKEN": token}, cwd=os.getcwd())
    async with Client(params) as c:
        err, body = await call(c, "assurance_evaluate_invoice", invoice_id=ids(env, "wwi", "invoice")[0])
    assert not err and body["recommendation"] in ("ready_to_pay", "hold", "reject")


async def test_http_transport_requires_valid_bearer_token(env):
    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    from load_reference import issue_token

    svc, _ = env
    port = _free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    proc = subprocess.Popen([sys.executable, "-m", "mcp_server.server", "--http", "--port", str(port)],
                            env=server_env(svc), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                await anyio.sleep(0.1)
        async with httpx2.AsyncClient() as h:
            assert (await h.post(url, json={})).status_code == 401
            assert (await h.post(url, json={}, headers={"Authorization": "Bearer not-a-token"})).status_code == 401
        token = issue_token(svc.settings, "nwt", f"http-{time.time_ns()}", "agent")
        own, other = ids(env, "nwt", "invoice")[0], ids(env, "wwi", "invoice")[0]
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as h:
            async with Client(streamable_http_client(url, http_client=h)) as c:
                ok_err, mine = await call(c, "invoice_get", invoice_id=own)
                err, theirs = await call(c, "invoice_get", invoice_id=other)
        assert not ok_err and mine["invoice_id"] == own
        assert err and theirs["code"] == "NOT_FOUND"  # tenant came from the token, not the request
    finally:
        proc.terminate()
        proc.wait(10)
