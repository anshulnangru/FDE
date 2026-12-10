"""Events between pipeline steps, through a transactional outbox (table `event`).

- `emit` writes an event in the caller's transaction, so the change and the event that announces it commit
  together or not at all. Each event has an idempotency key: emitting the same step twice stores it once.
- `drain` claims due events (any tenant, skip locked), then runs each handler inside that tenant's RLS transaction
  and marks the event done in that same transaction: a step's effects and its "done" mark commit together, so a
  step never runs twice and is never lost. A failed handler is retried with backoff; after MAX_ATTEMPTS the event is
  dead and the `on_dead` hook puts the case on hold with the reason (never passed)."""

import logging
import time
from collections.abc import Callable

import psycopg
from psycopg.types.json import Jsonb

from services.db import connect, tenant_tx

log = logging.getLogger("events")
MAX_ATTEMPTS = 5
LEASE_S = 300

HANDLERS: dict[str, Callable] = {}
on_dead: Callable | None = None   # (svc, conn, event_row, error) -> None, set by services.pipeline


def handler(event_type: str):
    def deco(fn):
        HANDLERS[event_type] = fn
        return fn
    return deco


def emit(conn, tenant_id: str, type_: str, case_id: str | None, idem_key: str, payload: dict | None = None) -> bool:
    row = conn.execute(
        "insert into event (tenant_id, type, case_id, idem_key, payload, available_at) "
        "values (%s,%s,%s,%s,%s, now()) on conflict (tenant_id, idem_key) do nothing returning id",
        (tenant_id, type_, case_id, idem_key, Jsonb(payload or {}))).fetchone()
    return row is not None


def drain(svc, limit: int = 50, max_rounds: int = 1000) -> int:
    """Process due events until none are left (or max_rounds). Returns how many were handled. Used by the worker
    loop and, synchronously, by tests and the sample loader."""
    s, done = svc.settings, 0
    for _ in range(max_rounds):
        with connect(s.app_dsn, s, autocommit=True) as conn:
            claimed = conn.execute("select id, tenant_id from claim_events(%s, %s)", (limit, LEASE_S)).fetchall()
        if not claimed:
            return done
        for event_id, tenant in sorted(claimed):
            _run_one(svc, event_id, tenant)
            done += 1
    return done


def _run_one(svc, event_id: int, tenant: str) -> None:
    s = svc.settings
    try:
        with tenant_tx(s.app_dsn, tenant, s) as conn:
            ev = conn.execute("select * from event where id = %s and status = 'running' for update", (event_id,)).fetchone()
            if ev is None:
                return  # already finished by another worker after our lease expired
            fn = HANDLERS.get(ev["type"])
            if fn is None:
                raise RuntimeError(f"no handler for event type {ev['type']}")
            fn(svc, conn, ev)
            conn.execute("update event set status = 'done', processed_at = now(), last_error = null where id = %s", (event_id,))
    except Exception as e:  # noqa: BLE001 - every failure is recorded on the event and retried or held
        err = f"{type(e).__name__}: {e}"[:500]
        log.warning("event failed", extra={"event_id": event_id, "tenant": tenant, "error": err})
        try:
            with tenant_tx(s.app_dsn, tenant, s) as conn:
                ev = conn.execute("select * from event where id = %s for update", (event_id,)).fetchone()
                if ev is None or ev["status"] == "done":
                    return
                if ev["attempts"] >= MAX_ATTEMPTS:
                    conn.execute("update event set status = 'dead', last_error = %s, processed_at = now() where id = %s",
                                 (err, event_id))
                    if on_dead:
                        on_dead(svc, conn, ev, err)
                else:
                    backoff = min(60, 2 ** ev["attempts"])
                    conn.execute("update event set status = 'pending', last_error = %s, "
                                 "available_at = now() + make_interval(secs => %s) where id = %s", (err, backoff, event_id))
        except psycopg.Error:
            log.exception("could not record event failure", extra={"event_id": event_id})


def run_worker(svc, poll_s: float = 1.0) -> None:  # pragma: no cover - loop around drain()
    log.info("worker started")
    while True:
        try:
            if drain(svc, max_rounds=20) == 0:
                time.sleep(poll_s)
        except psycopg.OperationalError:
            log.warning("database unavailable; worker retrying")
            time.sleep(5)
