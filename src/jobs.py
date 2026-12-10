"""Scheduled freshness jobs: keep what the agents read current, without anyone re-running a loader.

  embeddings       every 5 min   embed new chunks for vector search (only when EMBEDDING_PROVIDER is set)
  sanctions        every 24 h    download the OFAC SDN list and reload it (only when SANCTIONS_REFRESH_URL is set)
  masterdata       every 10 min  Excel master files dropped in MASTERDATA_INBOX/<tenant>/suppliers|contacts/ become an
                                 import *preview*; an administrator reviews and commits it (bank changes then need a
                                 second person, as for any import). Nothing is applied without a person.
  sources          every 6 h     each enabled data source (Odoo, Zoho Books) is read into import previews, same rule.

Live business data (POs, payments, cases) needs no job: agents read it from the database at question time.

  uv run python -m jobs            # loop forever (the `scheduler` service in compose)
  uv run python -m jobs --once     # run every job that is due, then exit (cron-friendly)
"""

import argparse
import logging
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
from psycopg.types.json import Jsonb

from logs import setup_logging
from services.auth import Principal, RateLimiter
from services.runtime import AppError, Runtime, Services, tenant_configs
from settings import Settings

log = logging.getLogger("jobs")
SCHEDULER = "scheduler"


def _due(s: Settings, job: str, tenant: str | None, every_s: int) -> bool:
    with psycopg.connect(s.postgres_dsn) as c:
        r = c.execute("select max(started_at) from job_run where job = %s and tenant_id is not distinct from %s and status <> "
                      "'skipped'", (job, tenant)).fetchone()[0]
    return r is None or (datetime.now(UTC) - r).total_seconds() >= every_s


def _record(s: Settings, job: str, tenant: str | None, fn) -> dict:
    with psycopg.connect(s.postgres_dsn, autocommit=True) as c:
        rid = c.execute("insert into job_run (job, tenant_id, status) values (%s,%s,'running') returning id", (job, tenant)).fetchone()[0]
        try:
            detail, status = fn(), "done"
        except Exception as e:  # noqa: BLE001 - a failed job is recorded and retried at its next interval
            log.exception("job failed", extra={"job": job, "tenant": tenant})
            detail, status = {"error": f"{type(e).__name__}: {e}"[:300]}, "failed"
        c.execute("update job_run set status = %s, detail = %s, finished_at = now() where id = %s", (status, Jsonb(detail), rid))
    log.info("job", extra={"job": job, "tenant": tenant, "status": status})
    return {"job": job, "tenant": tenant, "status": status, **detail}


def job_embeddings(svc: Services, tenant: str) -> dict:
    from retrieval.embeddings import make_embedder
    from retrieval.hybrid import embed_pending
    from retrieval.vectors import make_vectors
    from services.db import tenant_tx

    emb, vectors = make_embedder(svc.settings), make_vectors(svc.settings)
    added = 0
    for _ in range(20):  # at most 20 batches per run; the rest next run
        with tenant_tx(svc.settings.app_dsn, tenant, svc.settings) as conn:
            n = embed_pending(conn, emb, vectors=vectors)
        added += n
        if n == 0:
            break
    return {"embedded": added, "model": emb.model}


def job_sanctions(svc: Services) -> dict:
    from load_reference import load_sanctions

    s = svc.settings
    r = httpx.get(s.sanctions_refresh_url, timeout=120, follow_redirects=True)
    r.raise_for_status()
    if len(r.content) < 10_000 or b"," not in r.content[:2000]:
        raise ValueError("downloaded file does not look like the SDN CSV; kept the current list")
    path = Path("data/source/ofac") / f"sdn-{datetime.now(UTC):%Y%m%d}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(r.content)
    with psycopg.connect(s.postgres_dsn) as c, c.cursor() as cur:
        result = load_sanctions(cur, path, s.reference_manifest)
    return {"result": result, "file": str(path), "bytes": len(r.content)}


def job_masterdata(svc: Services, tenant: str) -> dict:
    from services import excel
    from services.cases import notify

    root = Path(svc.settings.masterdata_inbox) / tenant
    rt, done = Runtime(svc), []
    p = Principal(tenant, SCHEDULER, "service", frozenset({"read", "admin"}), "service")
    for entity in ("suppliers", "contacts"):
        for f in sorted((root / entity).glob("*.xlsx")):
            try:
                out = rt.call(p, "admin", "import_preview", excel.import_preview,
                              {"entity": entity, "filename": f.name, "data": f.read_bytes()})
                with rt_conn(svc, tenant) as conn:
                    notify(conn, tenant, "role:admin", None, f"Master file {f.name} is ready to review: import "
                           f"{out['batch_id']} ({entity}). Nothing changes until an administrator commits it.")
                dest, note = root / "processed", out["batch_id"]
            except AppError as e:
                dest, note = root / "refused", f"{e.code}: {e}"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), dest / f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{f.name}")
            done.append({"file": f.name, "result": note})
    return {"files": done}


def job_sources(svc: Services, tenant: str) -> dict:
    from services import sources
    from services.cases import notify

    rt, done = Runtime(svc), []
    p = Principal(tenant, SCHEDULER, "service", frozenset({"read", "admin"}), "service")
    with rt_conn(svc, tenant) as conn:
        ids = [r["source_id"] for r in conn.execute("select source_id from data_source where enabled order by source_id")]
    for sid in ids:
        try:
            out = rt.call(p, "admin", "source_sync", sources.sync, {"source_id": sid})
            if out["batches"]:
                with rt_conn(svc, tenant) as conn:
                    notify(conn, tenant, "role:admin", None, f"Data source {sid} was read: "
                           + ", ".join(f"{e} import {b['batch_id']}" for e, b in out["batches"].items())
                           + ". Nothing changes until an administrator commits it.")
            done.append({"source": sid, "result": out["batches"]})
        except AppError as e:
            done.append({"source": sid, "result": f"{e.code}: {e}"})
    return {"sources": done}


def rt_conn(svc: Services, tenant: str):
    from services.db import tenant_tx
    return tenant_tx(svc.settings.app_dsn, tenant, svc.settings)


def run_due(svc: Services) -> list[dict]:
    from retrieval.embeddings import make_embedder

    s, out = svc.settings, []
    tenants = [c["tenant_id"] for c in tenant_configs(s)]
    if make_embedder(s) is not None:
        out += [_record(s, "embeddings", t, lambda t=t: job_embeddings(svc, t)) for t in tenants if _due(s, "embeddings", t, 300)]
    if s.sanctions_refresh_url and _due(s, "sanctions", None, 86_400):
        out.append(_record(s, "sanctions", None, lambda: job_sanctions(svc)))
    for t in tenants:
        if any((Path(s.masterdata_inbox) / t / e).glob("*.xlsx") for e in ("suppliers", "contacts")) and _due(s, "masterdata", t, 600):
            out.append(_record(s, "masterdata", t, lambda t=t: job_masterdata(svc, t)))
        if _due(s, "sources", t, 21_600):
            with rt_conn(svc, t) as conn:
                has = conn.execute("select 1 from data_source where enabled limit 1").fetchone()
            if has:
                out.append(_record(s, "sources", t, lambda t=t: job_sources(svc, t)))
    return out


def main():
    ap = argparse.ArgumentParser(description="Scheduled freshness jobs")
    ap.add_argument("--once", action="store_true", help="run due jobs once and exit")
    a = ap.parse_args()
    s = Settings()
    setup_logging(s.log_level)
    svc = Services.from_settings(s, limiter=RateLimiter(10**9))
    while True:
        try:
            run_due(svc)
        except psycopg.OperationalError:
            log.warning("database unavailable; scheduler retrying")
        if a.once:
            return
        time.sleep(30)


if __name__ == "__main__":
    main()
