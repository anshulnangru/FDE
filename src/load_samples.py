"""Ingest the demo's sample PDFs through the normal ingestion service (same validation, parsing, dedupe and audit
as an API upload). The list comes from each tenant's `samples` file written by the generator: file, display name
and arrival time, oldest first, so duplicate detection sees originals before resends.

  uv run python -m load_samples            # every tenant
  uv run python -m load_samples --tenant nwt
"""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from logs import setup_logging
from services.auth import Principal, RateLimiter
from services.events import drain
from services.ingest import ingest
from services.people import seed_demo_users
from services.runtime import AppError, Runtime, Services, tenant_configs
from settings import Settings


def _utc(ts: str) -> datetime:
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def load_samples(svc: Services, cfg: dict, key: str = "samples", expect_refusals: bool = False) -> dict:
    path = Path(cfg.get(key) or "")
    if not path.is_file():
        return {"error": f"no {key} file at {path} (run: uv run python -m datagen.generate_scenarios / datagen.inputs)"}
    rt = Runtime(svc)
    p = Principal(cfg["tenant_id"], "sample-loader", "agent", frozenset({"read", "write"}))
    stats, failures = Counter(), []
    for s in sorted(json.loads(path.read_text()), key=lambda s: (s["received_at"], s["file"])):
        data = Path(s["file"]).read_bytes()
        try:
            out = rt.call(p, "write", "document_ingest", ingest,
                          {"filename": s["filename"], "data": data, "source": "sample",
                           "received_at": _utc(s["received_at"])}, tx=False)
            stats[f"{out['status']}:{out['doc_type']}"] += 1
        except AppError as e:
            if expect_refusals and e.code not in ("INTERNAL", "UPSTREAM_UNAVAILABLE"):
                stats[f"refused:{e.code}"] += 1  # bad files in the demo set are refused on purpose, with a reason
            else:
                failures.append({"file": s["file"], "code": e.code, "message": str(e)})
    return {"by_status_and_type": dict(sorted(stats.items())), "failures": failures}


def backfill_cases(svc: Services, tenant: str) -> int:
    """Documents ingested before cases existed get their case now (same classifier, same idempotent case id)."""
    from extraction.case_class import case_class
    from ingest.schema import ParsedDocument, full_text
    from services.cases import open_case
    from services.db import tenant_tx

    n = 0
    with tenant_tx(svc.settings.app_dsn, tenant, svc.settings) as conn:
        rows = conn.execute("select d.document_id, d.sha256, d.filename, d.doc_type, d.doc_type_confidence, d.parsed, d.supplier_id,"
                            " i.fields from document d left join invoice i on i.invoice_id = d.document_id"
                            " where not exists (select 1 from case_file c where c.document_id = d.document_id) order by d.received_at").fetchall()
        for r in rows:
            klass = case_class(r["doc_type"], r["doc_type_confidence"], full_text(ParsedDocument.from_json(r["parsed"]).segments))
            f = r["fields"] or {}
            title = " ".join(str(x) for x in (f.get("supplier_name"), f.get("invoice_number")) if x) or r["filename"]
            open_case(conn, tenant, r["document_id"], r["sha256"], klass, title, r["supplier_id"], f.get("total"), f.get("currency"))
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant")
    args = ap.parse_args()
    s = Settings()
    setup_logging("WARNING")
    svc = Services.from_settings(s, limiter=RateLimiter(10**9))  # bulk load, not an abuse case
    out = {}
    for cfg in tenant_configs(s):
        if args.tenant and cfg["tenant_id"] != args.tenant:
            continue
        t = cfg["tenant_id"]
        out[t] = load_samples(svc, cfg)
        out[f"{t}:cases_backfilled"] = backfill_cases(svc, t)
        if cfg.get("inputs") and Path(cfg["inputs"]).is_file():
            out[f"{t}:inputs"] = load_samples(svc, cfg, "inputs", expect_refusals=True)
        if s.demo_password:
            out[f"{t}:demo_users"] = seed_demo_users(s, t, s.demo_password.get_secret_value())
    out["events_processed"] = drain(svc)  # run every workflow step the new cases queued
    print(json.dumps(out, indent=1))
    if any(isinstance(v, dict) and (v.get("failures") or v.get("error")) for v in out.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
