"""Public demo: one company, built-in demo people only, no password, limited per visitor; rules still apply."""
import dataclasses

import pytest


@pytest.fixture(scope="module")
def demo(svc, seeded):
    from starlette.testclient import TestClient

    from api.app import create_app
    from services.people import seed_demo_users

    seed_demo_users(svc.settings, "nwt", "DemoPass-2026")
    on = dataclasses.replace(svc, settings=svc.settings.model_copy(update={"demo_tenant": "nwt"}))
    return TestClient(create_app(svc)), lambda: TestClient(create_app(on))


def test_demo_is_off_unless_configured(demo):
    off, _ = demo
    assert off.get("/v1/demo").json()["enabled"] is False
    assert off.post("/v1/demo/session", json={"user": "admin"}).status_code == 404


def test_demo_signs_into_the_demo_company_only_as_a_demo_person(demo):
    c = demo[1]()
    info = c.get("/v1/demo").json()
    assert info["enabled"] and info["tenant"] == "nwt" and {"clerk", "auditor", "payments", "admin"} <= {x["user_id"] for x in info["people"]}
    r = c.post("/v1/demo/session", json={"user": "auditor"})
    assert r.status_code == 200 and r.json()["demo"] is True and r.json()["user"]["tenant_id"] == "nwt"
    me = c.get("/v1/me").json()
    assert me["tenant_id"] == "nwt" and me["role"] == "auditor"
    assert c.post("/v1/demo/session", json={"user": "someone-else"}).status_code == 422
    assert c.post("/v1/demo/session", json={"user": "admin", "tenant": "wwi"}).status_code == 422  # no way to pick a company


def test_demo_people_cannot_be_disabled_by_a_visitor(demo):
    c = demo[1]()
    csrf = c.post("/v1/demo/session", json={"user": "admin"}).json()["csrf"]
    r = c.patch("/v1/users/clerk", json={"active": False}, headers={"x-csrf-token": csrf})
    assert r.status_code == 403 and "demo" in r.json()["message"]


def test_demo_sign_ins_are_limited_per_visitor(demo):
    c = demo[1]()
    codes = [c.post("/v1/demo/session", json={"user": "clerk"}, headers={"x-real-ip": "203.0.113.9"}).status_code for _ in range(31)]
    assert codes[:30] == [200] * 30 and codes[30] == 429
    assert c.post("/v1/demo/session", json={"user": "clerk"}, headers={"x-real-ip": "203.0.113.10"}).status_code == 200
