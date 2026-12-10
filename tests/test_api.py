"""HTTP API contract: same tokens, scopes, tenant isolation and error envelope as the MCP server; every endpoint
answers from the service layer; uploads go through the one ingestion service."""

import time

import pytest
from conftest import doc_id


@pytest.fixture(scope="module")
def api(svc, seeded):
    from starlette.testclient import TestClient

    from api.app import create_app
    from load_reference import issue_token

    s = svc.settings
    tokens = {role: issue_token(s, tenant, f"api-{role}-{time.time_ns()}", role)
              for tenant, role in (("wwi", "agent"), ("wwi", "auditor"))}
    tokens["nwt"] = issue_token(s, "nwt", f"api-nwt-{time.time_ns()}", "agent")
    client = TestClient(create_app(svc))
    hdr = {k: {"Authorization": f"Bearer {v}"} for k, v in tokens.items()}
    return client, hdr, seeded


def first(seeded, tenant, doc_type):
    return next(s for s in seeded[tenant] if s["result"]["doc_type"] == doc_type)


def test_health_needs_no_token_and_reports_readiness(api):
    c, _, _ = api
    r = c.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["sanctions_list"]["as_of"] == "2026-11-28"
    assert "application/pdf" in r.json()["parsers"]


def test_backend_serves_no_ui(api):
    """The UI lives in frontend/ (Vercel); the backend is API only."""
    c, _, _ = api
    r = c.get("/")
    assert r.status_code == 404 and not r.headers["content-type"].startswith("text/html")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic abc"}])
def test_v1_requires_a_valid_bearer_token(api, headers):
    c, _, _ = api
    r = c.get("/v1/documents", headers=headers)
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED" and r.headers["www-authenticate"] == "Bearer"


def test_upload_is_idempotent_and_refuses_non_pdf(api, tmp_path):
    from test_ingest import _new_invoice

    c, h, _ = api
    data = _new_invoice(number="API-55001")
    r1 = c.post("/v1/documents", headers=h["agent"], files={"file": ("may.pdf", data, "application/pdf")})
    r2 = c.post("/v1/documents", headers=h["agent"], files={"file": ("again.pdf", data, "application/pdf")})
    assert r1.status_code == 201 and r1.json()["status"] == "ingested" and r1.json()["doc_type"] == "invoice"
    assert r2.status_code == 200 and r2.json()["status"] == "already_ingested" and r2.json()["document_id"] == r1.json()["document_id"]
    bad = c.post("/v1/documents", headers=h["agent"], files={"file": ("x.pdf", b"PK\x03\x04 a zip", "application/pdf")})
    assert bad.status_code == 415 and bad.json()["code"] == "UNSUPPORTED_FORMAT" and bad.json()["request_id"]
    r = c.get(f"/v1/documents/{r1.json()['document_id']}/file", headers=h["agent"])
    assert r.status_code == 200 and r.content == data and r.headers["content-type"] == "application/pdf"


def test_upload_needs_write_scope(api):
    c, h, _ = api
    r = c.post("/v1/documents", headers=h["auditor"], files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"


def test_read_endpoints(api):
    c, h, seeded = api
    inv = first(seeded, "wwi", "invoice")["result"]["document_id"]
    con = first(seeded, "wwi", "contract")["result"]
    get = lambda url, **kw: c.get(url, headers=h["agent"], **kw)  # noqa: E731
    assert get("/v1/documents", params={"limit": 5}).json()["items"]
    assert get(f"/v1/documents/{inv}").json()["document"]["doc_type"] == "invoice"
    assert get(f"/v1/documents/{inv}/classification").json()["doc_type"] == "invoice"
    f = get(f"/v1/invoices/{inv}/fields").json()
    assert f["fields"]["invoice_number"] and f["provenance"]["total"]["page"] >= 1 and "missing_fields" in f
    ev = get(f"/v1/invoices/{inv}/evaluation").json()
    assert ev["recommendation"] in ("ready_to_pay", "hold", "reject") and ev["reference"]
    assert get(f"/v1/invoices/{inv}").json()["assessment"]["decision"] in ("approve", "hold", "reject")
    assert get(f"/v1/invoices/{inv}/duplicates").json()["verdict"] in ("unique", "possible", "likely")
    terms = get(f"/v1/contracts/{con['supplier_id']}").json()
    assert terms["contract_id"] == con["contract_id"] and terms["document"]["document_id"] == con["document_id"]
    hits = get("/v1/contracts/search", params={"q": "payment terms"}).json()["results"]
    assert hits and all(x["filename"].endswith(".pdf") and x["page"] >= 1 for x in hits)
    hits = get("/v1/search", params={"q": "remit to account", "doc_type": "invoice"}).json()
    assert hits["results"] and all(x["doc_type"] == "invoice" and x["page"] >= 1 for x in hits["results"]) and hits["untrusted_content"]
    assert get("/v1/purchase-orders/1").json()["purchase_order"]["lines"]
    assert get("/v1/suppliers/S004").json()["bank_account_masked"].startswith("*")
    assert get("/v1/suppliers/S004/history", params={"months": 12, "as_of": "2015-06-30"}).json()["in_erp"] is True
    assert c.post("/v1/sanctions/screen", headers=h["agent"], json={"name": "Banco Nacional de Cuba"}).json()["result"] == "match"
    ref = {r["source"]: r for r in get("/v1/reference").json()["sources"]}
    assert ref["ERP snapshot"]["as_of"] == "2026-11-28" and ref["OFAC SDN list"]["available"]
    assert "Exception codes" in get("/v1/policy").json()["text"]


def test_tenant_isolation(api):
    c, h, seeded = api
    wwi_doc = first(seeded, "wwi", "invoice")["result"]["document_id"]
    nwt_docs = {s["result"]["document_id"] for s in seeded["nwt"]}
    if wwi_doc in nwt_docs:
        pytest.skip("same file in both tenants")
    r = c.get(f"/v1/invoices/{wwi_doc}/evaluation", headers=h["nwt"])
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"
    listed = {d["document_id"] for d in c.get("/v1/documents", headers=h["nwt"], params={"limit": 100}).json()["items"]}
    assert wwi_doc not in listed


@pytest.mark.parametrize("url, code", [("/v1/documents/bad%20id!", 422), ("/v1/documents/doc-nope", 404),
                                       ("/v1/search?q=a", 422), ("/v1/purchase-orders/0", 422)])
def test_errors_use_one_envelope(api, url, code):
    c, h, _ = api
    r = c.get(url, headers=h["agent"])
    assert r.status_code == code and set(r.json()) >= {"code", "message", "retryable"}


def test_unknown_body_fields_are_rejected(api):
    c, h, _ = api
    r = c.post("/v1/sanctions/screen", headers=h["agent"], json={"name": "Acme", "tenant_id": "nwt"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"


def test_document_ids_are_content_hashes(api):
    _, _, seeded = api
    s = seeded["wwi"][0]
    assert s["result"]["document_id"] == doc_id(s["file"])


def test_data_sources_are_for_administrators_only(api):
    c, hdr, _ = api
    for method, path in (("get", "/v1/sources"), ("post", "/v1/sources/x/sync"), ("delete", "/v1/sources/x")):
        r = getattr(c, method)(path, headers=hdr["agent"])
        assert r.status_code == 403, (path, r.status_code)
    r = c.put("/v1/sources/x", headers=hdr["agent"], json={"kind": "odoo", "name": "Acme", "secret": {"api_key": "k"}})
    assert r.status_code == 403
