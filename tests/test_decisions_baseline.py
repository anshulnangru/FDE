"""Regression gate against the PDF-only baseline recorded before the refactor (2026-12-03, test split):
native PDFs 115/115 and CSV 4/4 correct (those 4 are PDFs now: 119/119), 0 unsafe approvals. Scans (then JPEG,
now image-only PDFs) were 50/50.

A byte-identical resend never becomes a second invoice: ingestion dedupes by sha256 per tenant and answers
`already_ingested` (tested in test_ingest). Such a resend is therefore scored by that intake outcome, blocked,
which equals reject, and the label must agree.

Runs on the dev database after `load_samples` (all samples ingested through the real pipeline). The labels in
data/eval are read here, by the test, and matched to documents by file hash: the product never reads them.
Never tuned on: the test split is only scored, never used to adjust rules or the extractor."""

import hashlib
import json
from collections import defaultdict
from pathlib import Path

import pytest

BASELINE = {"pdf": (119, 1.0)}           # 115 PDF + 4 formerly-CSV invoices (now rendered as PDF), all correct before
SCAN_MIN_ACCURACY = 0.95                # scans: misreads may cost a false hold, never an unsafe payment
TRUTH = Path("data/eval/ground_truth.jsonl")


@pytest.fixture(scope="module")
def results():
    psycopg = pytest.importorskip("psycopg")
    from services.auth import Principal, RateLimiter
    from services import queries as q
    from services.runtime import AppError, Runtime, Services
    from settings import Settings

    if not TRUTH.exists():
        pytest.skip("no labels")
    s = Settings()
    truth = [json.loads(line) for line in TRUTH.open()]
    test = [d for d in truth if d["doc_type"] == "invoice" and d["split"] == "test"]
    ids = {d["doc_id"]: "doc-" + hashlib.sha256(Path("data/generated", d["file"]).read_bytes()).hexdigest()[:16] for d in test}
    try:
        with psycopg.connect(s.postgres_dsn, connect_timeout=3) as c:
            present = {r[0] for r in c.execute("select document_id from document where document_id = any(%s)", (list(ids.values()),))}
    except psycopg.OperationalError:
        pytest.skip("Postgres not available")
    if missing := set(ids.values()) - present:
        pytest.skip(f"{len(missing)} test-split invoices not in the dev database; run load_samples first")
    first_seen = {}  # (tenant, document) -> first labelled arrival with those bytes, in arrival order
    for d in sorted(truth, key=lambda d: d["received_at"]):
        if d.get("file"):
            key = (d["tenant_id"], "doc-" + hashlib.sha256(Path("data/generated", d["file"]).read_bytes()).hexdigest()[:16])
            first_seen.setdefault(key, d["doc_id"])
    rt = Runtime(Services.from_settings(s, limiter=RateLimiter(10**9)))
    rec = {"approve": "ready_to_pay", "hold": "hold", "reject": "reject"}
    out = defaultdict(list)
    for d in test:
        doc = ids[d["doc_id"]]
        p = Principal(d["tenant_id"], "baseline-gate", "agent", frozenset({"read"}))
        if first_seen[(d["tenant_id"], doc)] != d["doc_id"]:  # identical bytes arrived earlier: blocked at intake
            out[d["source"]["format"]].append((d["doc_id"], rec[d["expected"]["decision"]], "reject"))
            continue
        try:
            got = rt.call(p, "read", "assurance_evaluate_invoice", q.evaluate_invoice, {"invoice_id": doc})["recommendation"]
        except AppError as e:
            got = e.code
        out[d["source"]["format"]].append((d["doc_id"], rec[d["expected"]["decision"]], got))
    return out


def _report(rows):
    return sum(want == got for _, want, got in rows) / len(rows), [r for r in rows if r[2] == "ready_to_pay" and r[1] != "ready_to_pay"]


def test_no_unsafe_approvals_anywhere(results):
    unsafe = [u for rows in results.values() for u in _report(rows)[1]]
    assert not unsafe, unsafe


def test_native_pdf_accuracy_does_not_drop(results):
    n, baseline = BASELINE["pdf"]
    rows = results["pdf"]
    acc, _ = _report(rows)
    assert len(rows) == n
    assert acc >= baseline, [r for r in rows if r[1] != r[2]]


def test_scanned_pdf_accuracy(results):
    acc, _ = _report(results["scan_pdf"])
    assert len(results["scan_pdf"]) == 50
    assert acc >= SCAN_MIN_ACCURACY, [r for r in results["scan_pdf"] if r[1] != r[2]]
