"""Platform controls through the real HTTP API: sessions, CSRF, lockout, role permissions, separation of duties,
tenant isolation, customer tools (allowlist, approval for writes, failure isolation), Excel export/import, metrics."""

import io
import socket
import subprocess
import sys
import time

import pytest

PW = "Test-Password-2026"


@pytest.fixture(scope="module")
def api(svc, seeded):
    from starlette.testclient import TestClient

    from api.app import create_app
    from services import events
    from services.people import seed_demo_users

    for t in ("wwi", "nwt"):
        seed_demo_users(svc.settings, t, PW)
    events.drain(svc)
    return TestClient(create_app(svc))


def login(api, user, tenant="wwi", password=PW):
    from starlette.testclient import TestClient

    c = TestClient(api.app)
    r = c.post("/v1/session", json={"tenant": tenant, "user": user, "password": password})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = r.json()["csrf"]
    return c


def test_session_cookie_is_httponly_strict_and_csrf_is_required(api):
    from starlette.testclient import TestClient

    c = TestClient(api.app)
    r = c.post("/v1/session", json={"tenant": "wwi", "user": "clerk", "password": PW})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/v1/me").json()["role"] == "ap_clerk"
    assert c.post("/v1/notifications/read", json={"ids": []}).status_code == 403  # no CSRF header
    c.headers["X-CSRF-Token"] = "wrong"
    assert c.post("/v1/notifications/read", json={"ids": []}).status_code == 403
    c.headers["X-CSRF-Token"] = r.json()["csrf"]
    assert c.post("/v1/notifications/read", json={"ids": []}).status_code == 200
    assert c.delete("/v1/session").status_code == 200
    assert c.get("/v1/me").status_code == 401  # session revoked server-side


def test_wrong_password_is_generic_and_locks_after_five(api):
    from starlette.testclient import TestClient

    c = TestClient(api.app)
    msgs = set()
    for _ in range(5):
        r = c.post("/v1/session", json={"tenant": "nwt", "user": "finops", "password": "Not-The-Password-1"})
        assert r.status_code == 401
        msgs.add(r.json()["message"])
    r = c.post("/v1/session", json={"tenant": "nwt", "user": "nobody", "password": "Not-The-Password-1"})
    msgs.add(r.json()["message"])
    assert len(msgs) == 1, "unknown user and wrong password must look the same"
    assert c.post("/v1/session", json={"tenant": "nwt", "user": "finops", "password": PW}).status_code == 401  # locked


def test_roles_see_only_their_screens(api):
    clerk, admin, auditor = login(api, "clerk"), login(api, "admin"), login(api, "auditor")
    assert clerk.get("/v1/users").status_code == 403
    assert admin.get("/v1/users").status_code == 200
    assert clerk.get("/v1/audit/export").status_code == 403
    exp = auditor.get("/v1/audit/export").json()
    v = exp["verification"]
    assert v["audit_chain"]["ok"] and v["case_event_chain"]["ok"], v
    assert clerk.get("/v1/connectors").status_code == 403
    assert login(api, "warehouse").get("/v1/reports/cases").status_code == 403


def test_tenant_isolation_through_sessions(api):
    wwi_cases = login(api, "clerk").get("/v1/cases?limit=5").json()["items"]
    assert wwi_cases
    other = login(api, "clerk", tenant="nwt")
    assert other.get(f"/v1/cases/{wwi_cases[0]['case_id']}").status_code == 404


def _case_in(api, c, state):
    items = c.get(f"/v1/cases?state={state}&limit=200").json()["items"]
    return items[0]["case_id"] if items else None


def test_separation_of_duties_end_to_end_over_http(api, svc):
    """Clerk confirms the form, auditor approves, payments releases. The same person can never do two of these;
    bearer tokens (agents) are refused every sign-off."""
    from load_reference import issue_token

    clerk, auditor, payments, manager = (login(api, u) for u in ("clerk", "auditor", "payments", "manager"))
    cid = _case_in(api, clerk, "awaiting_audit")
    if cid is None:
        pytest.skip("no case reached awaiting_audit in the seeded set")
    case = clerk.get(f"/v1/cases/{cid}").json()
    v = case["case"]["version"]
    token = issue_token(svc.settings, "wwi", f"agent-{time.time_ns()}", "approver")
    from starlette.testclient import TestClient
    bot = TestClient(api.app, headers={"Authorization": f"Bearer {token}"})
    r = bot.post(f"/v1/cases/{cid}/actions", json={"action": "audit_approve", "version": v, "reason": "looks fine"})
    assert r.status_code == 403, "an agent token must never sign off"
    assert clerk.post(f"/v1/cases/{cid}/actions", json={"action": "audit_approve", "version": v}).status_code == 403
    r = auditor.post(f"/v1/cases/{cid}/actions", json={"action": "audit_approve", "version": v, "reason": "checked"})
    assert r.status_code == 200, r.text
    from services import events
    events.drain(svc)
    case = payments.get(f"/v1/cases/{cid}").json()
    assert case["case"]["state"] in ("payment_queued", "on_hold"), case["case"]["state"]
    if case["case"]["state"] == "payment_queued":
        v = case["case"]["version"]
        assert manager.post(f"/v1/cases/{cid}/actions", json={"action": "release_payment", "version": v}).status_code == 403
        r = payments.post(f"/v1/cases/{cid}/actions", json={"action": "release_payment", "version": v, "reason": "released"})
        assert r.status_code == 200, r.text
        assert payments.get(f"/v1/cases/{cid}").json()["case"]["state"] == "payment_released"


def test_stale_version_is_a_conflict(api):
    clerk = login(api, "clerk")
    items = clerk.get("/v1/cases?open_only=true&limit=50").json()["items"]
    cid = items[0]["case_id"]
    v = clerk.get(f"/v1/cases/{cid}").json()["case"]["version"]
    r = clerk.post(f"/v1/cases/{cid}/assign", json={"user_id": "clerk", "version": v - 1 if v > 1 else v + 5})
    assert r.status_code == 409


# ---------------- customer tools ----------------
def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def tool_server():
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "integrations.example_supplier_tool", "--port", str(port)],
                            env={**__import__("os").environ, "EXAMPLE_TOOL_DELAY_S": "5"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/mcp"
    proc.terminate()


def test_add_your_tool_flow(api, svc, tool_server):
    import ssl
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ssl.SSLError:
        pytest.skip("this host's OpenSSL config is unusable here; run with OPENSSL_CONF=config/openssl-local.cnf")
    from cryptography.fernet import Fernet

    svc.settings.app_secret_key = __import__("pydantic").SecretStr(Fernet.generate_key().decode())
    admin, manager, clerk = login(api, "admin"), login(api, "manager"), login(api, "clerk")
    # host allowlist
    r = admin.put("/v1/connectors/evil", json={"name": "Evil", "kind": "mcp", "base_url": "http://example.com/mcp"})
    assert r.status_code == 403
    r = admin.put("/v1/connectors/evil", json={"name": "Evil", "kind": "mcp", "base_url": "http://u:p@127.0.0.1/mcp"})
    assert r.status_code == 422
    # connect, test, discover
    r = admin.put("/v1/connectors/portal", json={"name": "Supplier portal", "kind": "mcp", "base_url": tool_server,
                                                 "secret": "s3cret-value", "timeout_s": 2})
    assert r.status_code == 200 and r.json()["connector"]["has_secret"] and "s3cret" not in r.text
    assert admin.post("/v1/connectors/portal/config", json={"enabled": True}).status_code == 409  # not tested yet
    t = admin.post("/v1/connectors/portal/test").json()
    assert t["test"]["ok"], t
    names = {x["name"] for x in t["connector"]["tools"]}
    assert {"supplier_rating", "create_followup", "slow_lookup"} <= names
    # secrets and bank numbers cannot be mapped
    r = admin.post("/v1/connectors/portal/config", json={"allowed_tools": ["supplier_rating"],
                                                         "mapping": {"supplier_rating": {"supplier_name": "bank_number"}}})
    assert r.status_code == 422
    r = admin.post("/v1/connectors/portal/config", json={
        "allowed_tools": ["supplier_rating", "create_followup", "slow_lookup"],
        "mapping": {"supplier_rating": {"supplier_name": "supplier_name"}, "create_followup": {"case_id": "case_id"},
                    "slow_lookup": {"case_id": "case_id"}},
        "access": "read", "steps": [{"workflow": "payment_request", "state": "awaiting_audit", "tool": "supplier_rating"}],
        "enabled": True})
    assert r.status_code == 200, r.text
    cid = clerk.get("/v1/cases?workflow=payment_request&limit=1").json()["items"][0]["case_id"]
    # read-only tool runs straight away
    out = clerk.post("/v1/connectors/portal/call", json={"tool": "supplier_rating", "case_id": cid}).json()
    assert out["status"] == "ok" and "rating" in str(out["result"])
    # a tool that changes things waits for a person; the requester cannot approve it
    out = clerk.post("/v1/connectors/portal/call", json={"tool": "create_followup", "case_id": cid}).json()
    assert out["status"] == "pending_approval"
    assert clerk.post(f"/v1/connector-calls/{out['call_id']}/decision", json={"approve": True}).status_code == 403
    done = manager.post(f"/v1/connector-calls/{out['call_id']}/decision", json={"approve": True}).json()
    assert done["status"] == "ok" and "FU-" in str(done["result"])
    # a slow tool times out, is recorded, and does not break anything
    out = clerk.post("/v1/connectors/portal/call", json={"tool": "slow_lookup", "case_id": cid}).json()
    assert out["status"] == "timeout"
    assert clerk.get(f"/v1/cases/{cid}").status_code == 200
    calls = admin.get("/v1/connectors").json()["recent_calls"]
    assert {"ok", "timeout"} <= {c["status"] for c in calls}
    # disallowed tool
    admin.post("/v1/connectors/portal/config", json={"allowed_tools": ["supplier_rating"], "mapping": {}, "enabled": True})
    assert clerk.post("/v1/connectors/portal/call", json={"tool": "create_followup", "case_id": cid}).status_code == 403


# ---------------- Excel ----------------
def test_excel_export_is_formula_safe_and_import_previews_conflicts(api):
    from openpyxl import Workbook, load_workbook

    admin = login(api, "admin")
    r = admin.get("/v1/excel/suppliers")
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content)).active
    rows = list(ws.iter_rows(values_only=True))
    header, first = rows[0], rows[1]
    sid, name = first[header.index("supplier_id")], first[header.index("name")]

    wb = Workbook()
    w = wb.active
    w.append(["supplier_id", "name", "payment_days", "bank_number"])
    w.append([sid, name + " Renamed", 30, None])             # conflict
    w.append(["SUP-NEW-1", "+cmd|calc", 45, None])           # new; formula-like text stays text
    w.append(["", "No id", None, None])                      # invalid
    w.append(["SUP-NEW-2", "Bad Bank", 30, "12ab"])          # invalid
    buf = io.BytesIO()
    wb.save(buf)
    p = admin.post("/v1/excel/suppliers/preview", files={"file": ("s.xlsx", buf.getvalue())}).json()
    assert p["counts"] == {"new": 1, "same": 0, "conflict": 1, "invalid": 2}, p["counts"]
    conflict = next(x for x in p["rows"] if x["status"] == "conflict")
    assert conflict["changes"]["name"]["file"].endswith("Renamed")
    # keep the current value for the conflict: nothing silently overwritten
    c = admin.post(f"/v1/imports/{p['batch_id']}/commit", json={"resolutions": {str(conflict["row"]): "keep"}}).json()
    assert c["applied"] == 1 and c["awaiting_second_approval"] == 1  # a new supplier waits for a second person
    pend = admin.get("/v1/supplier-changes").json()["items"]
    ch = next(x for x in pend if x["supplier_id"] == "SUP-NEW-1")
    assert admin.post(f"/v1/supplier-changes/{ch['id']}/decision", json={"approve": True}).status_code == 403
    assert "SUP-NEW-1" not in {x["supplier_id"] for x in admin.get("/v1/crm/suppliers").json()["items"]}
    assert login(api, "manager").post(f"/v1/supplier-changes/{ch['id']}/decision", json={"approve": True}).status_code == 200
    assert admin.post(f"/v1/imports/{p['batch_id']}/commit", json={}).status_code == 409  # one commit per preview
    names = {s["supplier_id"]: s["name"] for s in admin.get("/v1/crm/suppliers").json()["items"]}
    assert names[sid] == name and "SUP-NEW-1" in names
    # the exported value that looks like a formula is escaped
    ws = load_workbook(io.BytesIO(admin.get("/v1/excel/suppliers").content)).active
    assert any(isinstance(v, str) and v.startswith("'+") for row in ws.iter_rows(values_only=True) for v in row)
    assert admin.post("/v1/excel/suppliers/preview", files={"file": ("x.xlsx", b"not a workbook")}).status_code == 422


def test_metrics_count_requests(api):
    r = api.get("/metrics")
    assert r.status_code == 200 and "invoice_assurance_http_requests_total" in r.text


def test_case_detail_explains_blocked_actions_and_shows_segments(api):
    clerk = login(api, "clerk")
    cid = _case_in(api, clerk, "awaiting_audit") or clerk.get("/v1/cases?limit=1").json()["items"][0]["case_id"]
    c = clerk.get(f"/v1/cases/{cid}").json()
    assert c["segments"]["items"] and "page" in c["segments"]["items"][0]
    for a in c["actions"]:
        assert a["permitted"] == (a["blocked_reason"] is None)
    import json as _j
    import re as _re
    bank = _j.dumps([(c["extraction"] or {}).get("fields", {}).get("bank"), (c["effective_fields"] or {}).get("bank")])
    assert not _re.search(r"\d{6,}", bank), "bank numbers are masked in case detail"
    appr = next((a for a in c["actions"] if a["action"] == "audit_approve"), None)
    if c["case"]["state"] == "awaiting_audit":  # a clerk never approves
        assert appr is not None and not appr["permitted"] and appr["blocked_reason"]


def test_ageing_report_and_executable_upload(api):
    admin, clerk = login(api, "admin"), login(api, "clerk")
    assert admin.get("/v1/reports/ageing").status_code == 200
    r = clerk.post("/v1/documents", files={"file": ("tool.exe", b"Invoice 1 total 10.00\n" * 3)})
    assert r.status_code == 415 and r.json()["code"] == "UNSUPPORTED_FORMAT"


def test_pdf_page_renders_as_png(api):
    clerk = login(api, "clerk")
    doc = next(c for c in clerk.get("/v1/cases?workflow=payment_request&limit=20").json()["items"])
    d = clerk.get(f"/v1/cases/{doc['case_id']}").json()["document"]
    r = clerk.get(f"/v1/documents/{d['document_id']}/pages/1.png")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    assert clerk.get(f"/v1/documents/{d['document_id']}/pages/400.png").status_code == 404


def test_bank_change_by_import_needs_second_person(api):
    from openpyxl import Workbook

    admin = login(api, "admin")
    sup = admin.get("/v1/crm/suppliers").json()["items"][0]
    wb = Workbook()
    wb.active.append(["supplier_id", "name", "bank_number"])
    wb.active.append([sup["supplier_id"], sup["name"], "99887766554433"])
    buf = io.BytesIO()
    wb.save(buf)
    p = admin.post("/v1/excel/suppliers/preview", files={"file": ("b.xlsx", buf.getvalue())}).json()
    row = next(x for x in p["rows"] if x["status"] == "conflict")
    c = admin.post(f"/v1/imports/{p['batch_id']}/commit", json={"resolutions": {str(row["row"]): "file"}}).json()
    assert c["awaiting_second_approval"] == 1
    assert admin.get(f"/v1/crm/suppliers?q={sup['supplier_id']}").json()["items"][0]["bank_account_masked"].endswith(
        sup["bank_account_masked"][-4:])  # unchanged until approved
    # a non-admin export never shows full bank numbers
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(login(api, "clerk").get("/v1/excel/suppliers").content)).active
    rows = list(ws.iter_rows(values_only=True))
    i = rows[0].index("bank_number")
    assert all(r[i] is None or str(r[i]).startswith("*") for r in rows[1:])


def test_privileged_role_grant_needs_second_admin(api):
    admin, admin2 = login(api, "admin"), login(api, "admin2")
    r = admin.post("/v1/users", json={"user_id": f"aud{time.time_ns() % 10**6}", "display_name": "New Auditor",
                                      "role": "auditor", "password": "Another-Pass-2026"}).json()
    assert r["status"] == "pending_second_admin"
    assert admin.post(f"/v1/admin-requests/{r['request_id']}/decision", json={"approve": True}).status_code == 403
    ok = admin2.post(f"/v1/admin-requests/{r['request_id']}/decision", json={"approve": True}).json()
    assert ok["status"] == "applied" and ok["user"]["role"] == "auditor"
    # a clerk account is created straight away
    r = admin.post("/v1/users", json={"user_id": f"clk{time.time_ns() % 10**6}", "display_name": "New Clerk",
                                      "role": "ap_clerk", "password": "Another-Pass-2026"})
    assert r.status_code == 201 and r.json()["user"]["role"] == "ap_clerk"


def test_approvals_and_payments_are_write_once_in_the_database(svc):
    import psycopg

    with psycopg.connect(svc.settings.app_dsn) as c:
        c.execute("set app.tenant = 'wwi'")
        row = c.execute("select id from approval limit 1").fetchone()
        if row is None:
            pytest.skip("no approval rows")
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("update approval set actor = 'someone-else' where id = %s", row)


def test_rerunning_the_loader_keeps_the_app_roles_privileges(api, test_settings):
    """Every container start runs load_reference; the app must still reach the migrated tables afterwards."""
    from load_reference import load

    load(test_settings)
    assert login(api, "clerk").get("/v1/cases?limit=1").status_code == 200
    import psycopg
    with psycopg.connect(test_settings.postgres_dsn) as c:  # and the chain trigger is still the fixed one
        assert "chain_tip" in c.execute("select prosrc from pg_proc where proname = 'audit_chain'").fetchone()[0]


def test_concurrent_writers_never_fork_the_audit_chain(api, svc):
    """Ids are assigned before the chain lock; the tip table keeps the chain linear under concurrency (migration 0004)."""
    from concurrent.futures import ThreadPoolExecutor

    from services import work
    from services.runtime import Runtime
    from conftest import principal

    p = principal("nwt", ("read",), "chain-race")
    with ThreadPoolExecutor(12) as ex:
        list(ex.map(lambda _: Runtime(svc).call(p, "read", "dashboard", work.dashboard, {}), range(120)))
    v = login(api, "auditor", tenant="nwt").get("/v1/audit/export").json()["verification"]
    assert v["audit_chain"]["ok"] and v["case_event_chain"]["ok"], v
