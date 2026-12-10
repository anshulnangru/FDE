"""The thin path end to end through the service layer: upload -> case -> checks -> forms -> pre-audit -> auditor
approval -> payment queue -> human release; plus the controls around it (separation of duties, agents cannot sign
off, corrections revoke approvals, no paying twice, optimistic concurrency, hold-and-explain)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import ingest_file

TRUTH = Path("data/eval/ground_truth.jsonl")


def human(name, role, tenant="wwi"):
    from services.auth import Principal
    from services.rbac import HUMAN_ROLES

    return Principal(tenant, name, role, frozenset(HUMAN_ROLES[role]), kind="human")


def pick(scenario, tenant="wwi", n=0):
    rows = [json.loads(l) for l in TRUTH.open()]
    r = [x for x in rows if x["tenant_id"] == tenant and x["scenario"] == scenario and x["split"] == "dev"
         and x["source"]["format"] == "pdf"][n]
    return Path("data/generated", r["file"]), datetime.fromisoformat(r["received_at"]).replace(tzinfo=UTC)


def call(svc, p, scope, fn, **args):
    from services.runtime import Runtime
    return Runtime(svc).call(p, scope, fn.__name__, fn, args)


@pytest.fixture(scope="module")
def flow(svc, seeded):
    from services import events

    events.drain(svc)  # whatever the seeded documents queued
    return svc


def case_of(svc, case_id, tenant="wwi"):
    from services import cases as C
    from services.db import tenant_tx
    with tenant_tx(svc.settings.app_dsn, tenant, svc.settings) as conn:
        return dict(C.load(conn, case_id)), conn.execute("select * from payment where case_id = %s", (case_id,)).fetchall()


def test_clean_invoice_reaches_payment_queue_only_with_human_signoff(flow):
    from services import cases as C
    from services import events
    from services.runtime import AppError

    svc = flow
    path, ts = pick("clean_goods")
    out = ingest_file(svc, "wwi", path, received_at=ts)
    cid = out["case_id"]
    events.drain(svc)
    case, _ = case_of(svc, cid)
    assert case["workflow"] == "payment_request" and case["state"] == "awaiting_audit", case
    assert case["recommendation"] == "ready_to_pay"

    # An agent token can never sign off, whatever scopes it carries.
    from services.auth import Principal
    agent = Principal("wwi", "bot", "agent", frozenset({"read", "audit.decide", "payment.release"}))
    with pytest.raises(AppError) as e:
        call(svc, agent, "read", C.act, case_id=cid, action="audit_approve")
    assert e.value.code == "FORBIDDEN"
    # A clerk lacks the permission.
    with pytest.raises(AppError):
        call(svc, human("cleo", "ap_clerk"), "read", C.act, case_id=cid, action="audit_approve")
    # Stale version is refused.
    with pytest.raises(AppError) as e:
        call(svc, human("aud", "auditor"), "read", C.act, case_id=cid, action="audit_approve", version=case["version"] - 1)
    assert e.value.code == "CONFLICT"

    call(svc, human("aud", "auditor"), "read", C.act, case_id=cid, action="audit_approve", version=case["version"])
    events.drain(svc)
    case, pays = case_of(svc, cid)
    assert case["state"] == "payment_queued" and len(pays) == 1 and pays[0]["status"] == "queued" and pays[0]["audited"]

    # The approving auditor cannot release; a payments person can. Nothing moves money: it is recorded.
    with pytest.raises(AppError):
        call(svc, Principal("wwi", "aud", "payments", frozenset({"read", "payment.release"}), kind="human"), "read",
             C.act, case_id=cid, action="release_payment")
    out = call(svc, human("pam", "payments"), "read", C.act, case_id=cid, action="release_payment")
    assert out["state"] == "payment_released"
    case, pays = case_of(svc, cid)
    assert pays[0]["status"] == "released" and pays[0]["decided_by"] == "pam"
    # Terminal: no more corrections.
    with pytest.raises(AppError):
        call(svc, human("cleo", "ap_clerk"), "read", C.act, case_id=cid, action="correct", reason="x",
             data={"field": "total", "value": "1.00"})


def test_correction_after_approval_revokes_it_and_rechecks(flow):
    from services import cases as C
    from services import events

    svc = flow
    path, ts = pick("clean_goods", n=1)
    cid = ingest_file(svc, "wwi", path, received_at=ts)["case_id"]
    events.drain(svc)
    call(svc, human("aud", "auditor"), "read", C.act, case_id=cid, action="audit_approve")
    events.drain(svc)
    assert case_of(svc, cid)[0]["state"] == "payment_queued"
    case, _ = case_of(svc, cid)
    call(svc, human("cleo", "ap_clerk"), "read", C.act, case_id=cid, action="correct", reason="typo in total on scan",
         data={"field": "total", "value": "1.00"})
    events.drain(svc)
    case, pays = case_of(svc, cid)
    assert pays[0]["status"] == "cancelled"
    assert case["state"] == "exceptions"  # arithmetic no longer adds up after the bad correction: held, not paid
    from services.db import tenant_tx
    with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
        appr = conn.execute("select * from approval where case_id = %s", (cid,)).fetchall()
        assert appr and all(a["revoked_at"] for a in appr if a["decision"] == "approved")
        assert conn.execute("select count(*) as n from check_run where case_id = %s", (cid,)).fetchone()["n"] == 2
    # The corrector may not now approve (separation of duties) even if it were clean.


def test_held_invoice_waiver_rules(flow):
    from services import cases as C
    from services import events
    from services.runtime import AppError

    svc = flow
    path, ts = pick("price_over_contract")
    cid = ingest_file(svc, "wwi", path, received_at=ts)["case_id"]
    events.drain(svc)
    case, _ = case_of(svc, cid)
    assert case["state"] == "exceptions" and case["recommendation"] == "hold"
    with pytest.raises(AppError):  # clerk cannot waive
        call(svc, human("cleo", "ap_clerk"), "read", C.act, case_id=cid, action="waive", reason="ok", data={"code": "PRICE_OVER_CONTRACT"})
    call(svc, human("max", "manager"), "read", C.act, case_id=cid, action="waive", reason="price increase agreed by phone, ref 42",
         data={"code": "PRICE_OVER_CONTRACT"})
    events.drain(svc)
    case, _ = case_of(svc, cid)
    assert case["state"] in ("awaiting_audit", "form_review"), case["state"]
    if case["state"] == "awaiting_audit":
        with pytest.raises(AppError):  # the waiver's author is not an independent approver
            call(svc, human("max", "auditor"), "read", C.act, case_id=cid, action="audit_approve")


def test_hard_finding_cannot_be_waived(flow):
    from services import cases as C
    from services import events
    from services.runtime import AppError

    svc = flow
    path, ts = pick("sanctions_hit")
    cid = ingest_file(svc, "wwi", path, received_at=ts)["case_id"]
    events.drain(svc)
    case, _ = case_of(svc, cid)
    assert case["recommendation"] == "reject" and case["state"] == "exceptions"
    with pytest.raises(AppError) as e:
        call(svc, human("max", "manager"), "read", C.act, case_id=cid, action="waive", reason="x", data={"code": "SANCTIONS_HIT"})
    assert e.value.code == "FORBIDDEN"


def test_event_handlers_are_idempotent(flow):
    """Replaying an already handled event changes nothing (the step ran once)."""
    from services import events
    from services.db import tenant_tx

    svc = flow
    with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
        ev = conn.execute("select * from event where type = 'case.entered' and status = 'done' order by id limit 1").fetchone()
        before = conn.execute("select count(*) as n from case_event").fetchone()["n"]
        events.HANDLERS["case.entered"](svc, conn, ev)
        after = conn.execute("select count(*) as n from case_event").fetchone()["n"]
        assert before == after
        assert not events.emit(conn, "wwi", ev["type"], ev["case_id"], ev["idem_key"], ev["payload"])
        raise __import__("psycopg").Rollback()
