"""End to end over real processes and sockets: a PDF uploaded to the HTTP API is ingested once, then found,
evaluated and cited through the MCP server over streamable HTTP, with the same token and tenant."""

import json
import os
import socket
import subprocess
import sys
import time

import anyio
import pytest
from conftest import TEST_DB

pytestmark = pytest.mark.anyio


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _wait(port):
    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            await anyio.sleep(0.1)
    raise TimeoutError(port)


async def test_upload_via_api_then_query_via_mcp(svc, seeded):
    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    from load_reference import issue_token
    from test_ingest import _new_invoice

    s = svc.settings
    env = {**os.environ, "POSTGRES_DB": TEST_DB, "STORE_ROOT": s.store_root, "INGEST_DIR": s.ingest_dir, "LOG_LEVEL": "WARNING"}
    api_port, mcp_port = _free_port(), _free_port()
    procs = [subprocess.Popen([sys.executable, "-m", "api.app", "--port", str(api_port)], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
             subprocess.Popen([sys.executable, "-m", "mcp_server.server", "--http", "--port", str(mcp_port)], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    try:
        await _wait(api_port)
        await _wait(mcp_port)
        token = issue_token(s, "wwi", f"e2e-{time.time_ns()}", "agent")
        auth = {"Authorization": f"Bearer {token}"}
        data = _new_invoice(number="E2E-88001")
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{api_port}", headers=auth) as h:
            assert (await h.get("/health")).json()["status"] == "ok"
            up = await h.post("/v1/documents", files={"file": ("e2e-invoice.pdf", data, "application/pdf")})
            assert up.status_code == 201, up.text
            doc = up.json()["document_id"]
            assert (await h.post("/v1/documents", files={"file": ("again.pdf", data, "application/pdf")})).status_code == 200

        async with httpx2.AsyncClient(headers=auth) as h:
            async with Client(streamable_http_client(f"http://127.0.0.1:{mcp_port}/mcp", http_client=h)) as c:
                ev = json.loads((await c.call_tool("assurance_evaluate_invoice", {"invoice_id": doc})).content[0].text)
                hits = json.loads((await c.call_tool("documents_search", {"query": "E2E-88001"})).content[0].text)
                fields = json.loads((await c.call_tool("invoice_extract_fields", {"document_id": doc})).content[0].text)
        assert ev["recommendation"] == "ready_to_pay" and all(r["as_of"] for r in ev["reference"])
        assert hits["results"][0]["filename"] == "e2e-invoice.pdf" and hits["results"][0]["page"] == 1
        assert fields["fields"]["invoice_number"] == "E2E-88001" and fields["provenance"]["invoice_number"]["page"] == 1
    finally:
        for p in procs:
            p.terminate()
            p.wait(10)
