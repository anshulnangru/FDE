"""A new format needs only a new module, its tests and one registration (Settings.parser_plugins). This throwaway
"dummy ledger" format is written here, in the test, and goes through the unchanged pipeline: validation, dedupe,
classification, chunking, retrieval with citations, storage, API-independent service calls."""

import sys
import textwrap

import pytest
from conftest import principal

PLUGIN = textwrap.dedent('''
    from ingest.registry import register
    from ingest.schema import ParsedDocument, Segment

    class DummyLedger:
        name, version, mime, extension = "dummy-ledger", "1", "text/x-dummy-ledger", "ledger"

        def sniff(self, head):
            return head.startswith(b"DUMMY-LEDGER\\n")

        def parse(self, data, limits):
            pages = data.decode()[len("DUMMY-LEDGER\\n"):].split("\\f")
            segs = [Segment(n, line, (0.1, k / 50, 0.9, (k + 1) / 50), 1.0)
                    for n, page in enumerate(pages, 1) for k, line in enumerate(page.splitlines()) if line.strip()]
            return ParsedDocument(f"{self.name}/{self.version}", self.mime, len(pages), segs)

    register(DummyLedger())
''')


@pytest.fixture
def dummy_svc(test_settings, tmp_path, monkeypatch):
    from ingest.registry import unregister
    from services.auth import RateLimiter
    from services.runtime import Services

    (tmp_path / "dummy_ledger_plugin.py").write_text(PLUGIN)
    monkeypatch.syspath_prepend(str(tmp_path))
    settings = test_settings.model_copy(update={"parser_plugins": [*test_settings.parser_plugins, "dummy_ledger_plugin"]})
    yield Services.from_settings(settings, limiter=RateLimiter(10**6))  # the one registration
    unregister("dummy-ledger")
    sys.modules.pop("dummy_ledger_plugin", None)


def test_new_format_runs_through_the_unchanged_pipeline(dummy_svc, seeded):
    from services import queries as q
    from services.ingest import ingest
    from services.runtime import Runtime

    rt = Runtime(dummy_svc)
    data = b"DUMMY-LEDGER\nWarehouse ledger\nPallet count 42\n\fSecond page\nQuarantine zebra crates in bay 7\n"
    out = rt.call(principal(), "write", "document_ingest", ingest, {"filename": "bay.ledger", "data": data, "source": "api"}, tx=False)
    assert out["status"] == "ingested" and out["pages"] == 2 and out["doc_type"] == "other"
    hits = rt.call(principal(), "read", "documents_search", q.search, {"query": "zebra crates"})["results"]
    assert hits and hits[0]["filename"] == "bay.ledger" and hits[0]["page"] == 2
    meta = rt.call(principal(), "read", "document_get", q.get_document, {"document_id": out["document_id"]})["document"]
    assert meta["mime"] == "text/x-dummy-ledger" and meta["pipeline"].startswith("dummy-ledger/1")
    again = rt.call(principal(), "write", "document_ingest", ingest, {"filename": "copy.ledger", "data": data, "source": "api"}, tx=False)
    assert again["status"] == "already_ingested"


def test_pdf_still_works_and_unknown_formats_still_refused(dummy_svc):
    from ingest.errors import IngestError
    from ingest.registry import parser_for, parsers

    assert {p.name for p in parsers()} >= {"pdf", "dummy-ledger"}
    assert parser_for(b"%PDF-1.7\n...").name == "pdf"
    with pytest.raises(IngestError) as e:
        parser_for(b"PK\x03\x04 a zip archive")
    assert e.value.code == "UNSUPPORTED_FORMAT" and "text/x-dummy-ledger" in str(e.value)  # message lists the new format
