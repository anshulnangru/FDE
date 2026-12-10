"""Shared fixtures. Integration tests run against a separate database, `assurance_test`, which this suite creates
fresh each session (schema + reference data + a few sample PDFs ingested through the real service). The dev
database is never written by these fixtures. Everything skips cleanly when Postgres or the generated samples
are not available."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import os as _os

# Local hosts whose system OpenSSL config the bundled OpenSSL cannot load (see config/openssl-local.cnf).
_os.environ.setdefault("OPENSSL_CONF", str(Path(__file__).resolve().parent.parent / "config" / "openssl-local.cnf"))
# Tests never call a language model or an embeddings service, whatever .env says (deterministic, free, offline).
_os.environ["LLM_PROVIDER"] = "none"
_os.environ["EMBEDDING_PROVIDER"] = "none"
import pytest

TEST_DB = __import__("os").environ.get("TEST_DB", "assurance_test")  # parallel runners use their own


def doc_id(path: str | Path) -> str:
    return "doc-" + hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def principal(tenant="wwi", scopes=("read", "write"), name="test-agent"):
    from services.auth import Principal

    return Principal(tenant, name, "agent", frozenset(scopes))


@pytest.fixture(scope="session")
def test_settings(tmp_path_factory):
    psycopg = pytest.importorskip("psycopg")
    from pydantic import ValidationError

    from settings import Settings

    if not Path("data/generated/wwi/samples.json").exists():
        pytest.skip("sample PDFs not generated: uv run python -m datagen.generate_scenarios")
    try:
        base = Settings()
        with psycopg.connect(base.postgres_dsn, connect_timeout=3, autocommit=True) as c:
            c.execute(f"drop database if exists {TEST_DB} with (force)")  # the suite's own scratch database
            c.execute(f"create database {TEST_DB}")
    except (psycopg.OperationalError, ValidationError):
        pytest.skip("Postgres not available")
    root = tmp_path_factory.mktemp("app")
    s = Settings(postgres_db=TEST_DB, store_root=str(root / "store"), ingest_dir=str(root / "inbox"))
    (root / "inbox").mkdir()
    from load_reference import load

    load(s)
    return s


@pytest.fixture(scope="session")
def svc(test_settings):
    from services.auth import RateLimiter
    from services.runtime import Services

    return Services.from_settings(test_settings, limiter=RateLimiter(10**6))


def ingest_file(svc, tenant: str, path, name: str | None = None, received_at=None, source="sample"):
    from services.ingest import ingest
    from services.runtime import Runtime

    data = Path(path).read_bytes()
    return Runtime(svc).call(principal(tenant, name="test-loader"), "write", "document_ingest", ingest,
                             {"filename": name or Path(path).name, "data": data, "source": source,
                              "received_at": received_at}, tx=False)


@pytest.fixture(scope="session")
def seeded(svc):
    """Contracts + the first sample documents of each tenant, in arrival order (incl. at least one scan)."""
    out = {}
    for tenant, n in (("wwi", 14), ("nwt", 6)):
        samples = sorted(json.loads(Path(f"data/generated/{tenant}/samples.json").read_text()),
                         key=lambda s: (s["received_at"], s["file"]))
        contracts = [s for s in samples if "/contracts/" in s["file"]]
        docs = [s for s in samples if "/documents/" in s["file"]][:n]
        scan = next(s for s in samples if "/documents/" in s["file"] and _is_scan(s["file"]))
        chosen = sorted(contracts + docs + ([scan] if scan not in docs else []), key=lambda s: (s["received_at"], s["file"]))
        out[tenant] = [dict(s, result=ingest_file(svc, tenant, s["file"], s["filename"],
                                                  datetime.fromisoformat(s["received_at"]).replace(tzinfo=UTC)))
                       for s in chosen]
    return out


def _is_scan(path: str) -> bool:
    import pypdfium2 as pdfium

    return not pdfium.PdfDocument(path)[0].get_textpage().get_text_range().strip()


@pytest.fixture
def anyio_backend():
    return "asyncio"

