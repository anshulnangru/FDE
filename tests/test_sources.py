"""Company data sources (Odoo, Zoho Books), file storage and the Pinecone vector store, without real accounts:
the remote systems are recorded fakes (httpx.MockTransport)."""

import json

import httpx
import pytest

from conftest import principal


def _ctx(svc, conn, tenant="wwi"):
    from services.runtime import Ctx

    return Ctx(svc, principal(tenant, scopes=("read", "admin")), conn)


def _odoo(calls):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "acme.odoo.com" and req.url.path == "/jsonrpc"
        p = json.loads(req.content)["params"]
        calls.append((p["service"], p["method"], p["args"][3:6] if p["service"] == "object" else None))
        if p["method"] == "authenticate":
            return httpx.Response(200, json={"result": 7 if p["args"][2] == "odoo-key" else False})
        assert p["args"][4] == "search_read", "only reads are ever sent to the company's system"
        domain = p["args"][5][0]
        if domain[0][0] == "supplier_rank":
            return httpx.Response(200, json={"result": [{"id": 11, "name": "Acme Parts"}, {"id": 12, "name": "Bolt & Co"}]})
        return httpx.Response(200, json={"result": [{"id": 21, "parent_id": [11, "Acme Parts"], "name": "Riya Sen",
                                                     "email": "riya@acme.example", "phone": False, "function": "AR"}]})
    return httpx.MockTransport(handler)


def _zoho():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/v2/token":
            ok = b"refresh_token=good" in req.content
            return httpx.Response(200, json={"access_token": "tok"} if ok else {"error": "invalid_code"})
        assert req.method == "GET" and req.headers["authorization"] == "Zoho-oauthtoken tok"
        assert req.url.params["organization_id"] == "600123" and req.url.params["contact_type"] == "vendor"
        page = int(req.url.params["page"])
        contacts = [{"contact_id": f"9{page}", "contact_name": f"Vendor {page}", "payment_terms": 30,
                     "first_name": "Asha", "last_name": "K", "email": f"v{page}@x.example"}]
        return httpx.Response(200, json={"code": 0, "contacts": contacts, "page_context": {"has_more_page": page < 2}})
    return httpx.MockTransport(handler)


def test_odoo_source_is_read_only_and_becomes_an_import_preview(svc, monkeypatch):
    from services import sources
    from services.db import tenant_tx
    from services.runtime import AppError

    calls = []
    monkeypatch.setattr(sources, "TRANSPORT", _odoo(calls))
    with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
        ctx = _ctx(svc, conn)
        out = sources.save(ctx, "acme-odoo", "odoo", "Acme Odoo", url="https://acme.odoo.com/odoo", database="acme",
                           username="ap@acme.example", secret={"api_key": "odoo-key"})
        assert out["source"]["has_secret"] and "secret_enc" not in out["source"], "the credential is never returned"
        assert out["source"]["base_url"] == "https://acme.odoo.com"
        assert sources.test_connection(ctx, "acme-odoo")["ok"]
        res = sources.sync(ctx, "acme-odoo")
        assert res["batches"]["suppliers"]["counts"]["new"] == 2 and res["batches"]["contacts"]["counts"]["new"] == 1
        prev = sources.preview(ctx, res["batches"]["suppliers"]["batch_id"])
        assert prev["status"] == "preview", "nothing is applied until an administrator commits"
        assert not conn.execute("select 1 from supplier where supplier_id = 'odoo-11'").fetchone()
        assert {c[1] for c in calls} == {"authenticate", "execute_kw"}
        # wrong key: the connection test says so instead of failing the request
        sources.save(ctx, "acme-odoo", "odoo", "Acme Odoo", url="https://acme.odoo.com", database="acme",
                     username="ap@acme.example", secret={"api_key": "wrong"})
        assert not sources.test_connection(ctx, "acme-odoo")["ok"]
        with pytest.raises(AppError) as e:
            sources.save(ctx, "evil", "odoo", "x", url="https://169.254.169.254.example.com", database="d", username="u",
                         secret={"api_key": "k"})
        assert e.value.code == "FORBIDDEN", "only allowed source domains"
        with pytest.raises(AppError):
            sources.save(ctx, "plain", "odoo", "x", url="http://acme.odoo.com", database="d", username="u", secret={"api_key": "k"})
    with tenant_tx(svc.settings.app_dsn, "nwt", svc.settings) as conn:
        assert sources.list_sources(_ctx(svc, conn, "nwt"))["sources"] == [], "another company never sees it"


def test_zoho_books_source_pages_through_vendors(svc, monkeypatch):
    from services import sources
    from services.db import tenant_tx

    monkeypatch.setattr(sources, "TRANSPORT", _zoho())
    with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
        ctx = _ctx(svc, conn)
        sources.save(ctx, "books", "zoho_books", "Zoho Books", organization_id="600123", region="in",
                     secret={"client_id": "c", "client_secret": "s", "refresh_token": "good"})
        res = sources.sync(ctx, "books")
        assert res["batches"]["suppliers"]["counts"]["new"] == 2, "both pages are read"
        rows = sources.preview(ctx, res["batches"]["suppliers"]["batch_id"])["rows"]
        assert {r["data"]["supplier_id"] for r in rows} == {"zoho-91", "zoho-92"} and rows[0]["data"]["payment_days"] == "30"
        sources.save(ctx, "books", "zoho_books", "Zoho Books", organization_id="600123", region="in",
                     secret={"client_id": "c", "client_secret": "s", "refresh_token": "revoked"})
        assert not sources.test_connection(ctx, "books")["ok"]


def test_local_file_store_round_trip_and_no_escape(tmp_path):
    import storage
    from settings import Settings

    s = Settings(store_root=str(tmp_path / "store"), cache_dir=str(tmp_path / "cache"))
    storage.put(s, "store", "wwi/abc.pdf", b"%PDF")
    assert storage.get(s, "store", "wwi/abc.pdf") == b"%PDF"
    assert storage.get(s, "store", "wwi/missing.pdf") is None
    (tmp_path / "secret.txt").write_text("x")
    assert storage.get(s, "store", "../secret.txt") is None, "a stored path can never leave its folder"


def test_pinecone_store_uses_the_transactions_tenant_as_namespace(monkeypatch):
    from retrieval import vectors

    sent = []

    def fake_post(url, json, timeout, headers):
        sent.append((url, json))
        if url.endswith("/query"):
            return httpx.Response(200, json={"matches": [{"metadata": {"document_id": "D1", "chunk_no": 2}}]},
                                  request=httpx.Request("POST", url))
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    class Conn:
        def execute(self, *a):
            return self

        def fetchone(self):
            return {"t": "wwi"}

    monkeypatch.setattr(vectors.httpx, "post", fake_post)
    hits = vectors.PineconeVectors("https://idx.example", "k").query(Conn(), "voyage", [0.1, 0.2], 5)
    assert hits == [{"document_id": "D1", "chunk_no": 2, "r": 1}]
    assert sent[0][1]["namespace"] == "wwi" and sent[0][1]["filter"] == {"model": {"$eq": "voyage"}}
