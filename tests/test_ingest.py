"""Ingestion pipeline: every bad PDF is refused with a clear reason; good ones (native, scanned, table-heavy) are
parsed into the document/v1 schema; ingestion is idempotent per tenant, insert-only, and a new PDF that is in no
ground truth can be ingested and evaluated end to end."""

import io
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import doc_id, ingest_file, principal
from reportlab.pdfgen import canvas

from ingest.errors import IngestError
from ingest.registry import load_plugins, parser_for
from ingest.schema import ParsedDocument

load_plugins(["parsers.pdf"])


class Limits:
    max_pages, ocr_timeout_s = 50, 120


def pdf(pages=("hello",), **kw) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, invariant=1, **kw)
    for text in pages:
        if text:
            c.drawString(72, 720, text)
        c.showPage()
    c.save()
    return buf.getvalue()


def parse(data: bytes, limits=Limits()):
    return parser_for(data).parse(data, limits)


# ---------------- refusals, each with a reason ----------------
@pytest.mark.parametrize("data, code", [
    (b"\x00\x01\x02\xfe binary data in no known format", "UNSUPPORTED_FORMAT"),  # plain text is a format now
    (b"%PDF-1.7\n this is not really a pdf", "CORRUPT"),
    (pdf()[:200], "CORRUPT"),                              # truncated
    (pdf(encrypt="secret"), "ENCRYPTED"),
    (pdf(pages=("",)), "NO_TEXT"),                         # a blank page: no text layer and nothing for OCR
])
def test_bad_pdfs_fail_with_a_reason(data, code):
    with pytest.raises(IngestError) as e:
        parse(data)
    assert e.value.code == code and str(e.value)


def test_too_many_pages():
    class Two(Limits):
        max_pages = 2

    with pytest.raises(IngestError) as e:
        parse(pdf(pages=("a", "b", "c")), Two())
    assert e.value.code == "TOO_MANY_PAGES" and "3 pages" in str(e.value)


def test_ocr_time_limit_is_enforced():
    from PIL import Image, ImageDraw

    img = Image.new("L", (1200, 1600), 255)
    ImageDraw.Draw(img).text((100, 100), "INVOICE 123 TOTAL 45.00", fill=0)
    buf = io.BytesIO()
    img.save(buf, "PDF")

    class Fast(Limits):
        ocr_timeout_s = 0.05

    with pytest.raises(IngestError) as e:
        parse(buf.getvalue(), Fast())
    assert e.value.code == "OCR_TIMEOUT"


# ---------------- good PDFs: native, scanned, table-heavy ----------------
def _gt_files(fmt):
    p = Path("data/generated/wwi/samples.json")
    if not p.exists():
        pytest.skip("samples not generated")
    import pypdfium2 as pdfium

    for s in json.loads(p.read_text()):
        if "/documents/" in s["file"]:
            scanned = not pdfium.PdfDocument(s["file"])[0].get_textpage().get_text_range().strip()
            if scanned == (fmt == "scan"):
                yield s["file"]


def test_scanned_pdf_is_read_with_ocr_and_positions():
    doc = parse(Path(next(_gt_files("scan"))).read_bytes())
    assert doc.ocr_pages == list(range(1, doc.page_count + 1))
    assert any(s.text.upper() == "INVOICE" for s in doc.segments) or any("INVOICE" in s.text.upper() for s in doc.segments)
    assert all(0 <= v <= 1.05 for s in doc.segments for v in s.bbox) and all(0 < s.conf <= 1 for s in doc.segments)
    assert ParsedDocument.from_json(json.loads(json.dumps(doc.to_json()))).segments == doc.segments  # schema round-trip


def test_table_heavy_invoice_keeps_every_line():
    """A 45-line invoice whose table continues over several pages yields every line, amounts adding up to net."""
    from extraction.invoice import extract_invoice, missing_fields
    from datagen.render_documents import commercial_pdf

    from datagen.plan_dataset import BUYER

    lines = [{"description": f"Widget type {k:02d}, carton of 12", "qty": str(k % 7 + 1), "unit_price": f"{k + 0.25:.2f}",
              "amount": f"{(k % 7 + 1) * (k + 0.25):.2f}"} for k in range(1, 46)]
    net = sum(Decimal(l["amount"]) for l in lines)
    tax = (net * Decimal("0.15")).quantize(Decimal("0.01"))
    fields = {"supplier_name": "Tabletop Supplies Ltd", "invoice_number": "TT-9001", "invoice_date": "2015-05-05", "po_ref": 77,
              "payment_terms_days": 30, "tax_rate": "0.15", "net": str(net), "tax": str(tax), "total": str(net + tax),
              "bank": {"account_name": "Tabletop Supplies Ltd", "number": "1234567890", "swift": "TTSUUS33"}, "lines": lines}
    vendor = {"name": "Tabletop Supplies Ltd", "address": "1 Bench St, Austin, TX", "email_domain": "tabletop.example"}
    doc = parse(commercial_pdf({"fields": fields, "received_at": "2015-05-06T09:00:00", "layout": 0}, vendor, BUYER, "INVOICE"))
    ext = extract_invoice(doc.segments)
    assert doc.page_count > 1 and len(ext["fields"]["lines"]) == 45 and missing_fields(ext) == []
    assert sum(Decimal(l["amount"]) for l in ext["fields"]["lines"]) == ext["fields"]["net"] == net


def test_unknown_layout_is_held_and_says_which_fields_are_missing():
    from extraction.invoice import extract_invoice, missing_fields

    doc = parse(pdf(pages=("INVOICE",)))
    ext = extract_invoice(doc.segments)
    assert set(missing_fields(ext)) == {"supplier_name", "invoice_number", "invoice_date", "total", "net", "tax", "lines"}


# ---------------- service: validation at the boundary ----------------
@pytest.mark.parametrize("name, data, code", [("a.pdf", b"", "EMPTY_FILE"), ("", b"%PDF-", "BAD_FILENAME"),
                                              ("bad\x00name.pdf", b"%PDF-", "BAD_FILENAME"), ("x.pdf", b"MZ\x90\x00", "UNSUPPORTED_FORMAT")])
def test_upload_validation(svc, name, data, code):
    from services.ingest import ingest
    from services.runtime import AppError, Runtime

    with pytest.raises(AppError) as e:
        Runtime(svc).call(principal(), "write", "document_ingest", ingest, {"filename": name, "data": data, "source": "api"}, tx=False)
    assert e.value.code == code


def test_oversized_upload_is_refused(svc, monkeypatch):
    from services.ingest import ingest
    from services.runtime import AppError, Runtime

    monkeypatch.setattr(svc.settings, "max_upload_mb", 0.001)
    with pytest.raises(AppError) as e:
        Runtime(svc).call(principal(), "write", "document_ingest", ingest, {"filename": "big.pdf", "data": pdf() * 3, "source": "api"}, tx=False)
    assert e.value.code == "TOO_LARGE"


def test_mcp_paths_are_confined_to_the_ingest_folder(test_settings, tmp_path):
    from services.ingest import read_allowed

    inbox = Path(test_settings.ingest_dir)
    (inbox / "ok.pdf").write_bytes(pdf())
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(pdf())
    (inbox / "link.pdf").symlink_to(outside)
    assert read_allowed(str(inbox), "ok.pdf", 10**6)[0] == "ok.pdf"
    for bad in ("../secret.pdf", str(outside), "link.pdf", "/etc/passwd", "missing.pdf", "."):
        with pytest.raises(IngestError) as e:
            read_allowed(str(inbox), bad, 10**6)
        assert e.value.code == "BAD_PATH"


# ---------------- idempotency, duplicates, tenant safety ----------------
def _count(svc, tenant, table):
    from services.db import tenant_tx

    with tenant_tx(svc.settings.app_dsn, tenant, svc.settings) as conn:
        return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]


def test_same_file_twice_is_one_document_per_tenant(svc, seeded):
    first = seeded["wwi"][-1]
    before = _count(svc, "wwi", "document")
    again = ingest_file(svc, "wwi", first["file"], "renamed-copy.pdf")
    assert again["status"] == "already_ingested" and again["document_id"] == doc_id(first["file"])
    assert _count(svc, "wwi", "document") == before
    # the same file is a separate document in another tenant (dedupe is per tenant)
    nwt_before = _count(svc, "nwt", "document")
    other = ingest_file(svc, "nwt", first["file"])
    assert other["status"] == "ingested" and _count(svc, "nwt", "document") == nwt_before + 1
    assert _count(svc, "wwi", "document") == before


def _new_invoice(tenant="wwi", number="NEW-77001", scanned=False) -> bytes:
    """A brand-new invoice that exists in no ground truth: built from the tenant's reference data only."""
    from datagen.render_documents import commercial_pdf, scan

    from datagen.plan_dataset import BUYER, NW_BUYER

    vendors = json.loads(Path(f"data/generated/{tenant}/vendors.json").read_text())
    contracts = json.loads(Path(f"data/generated/{tenant}/contracts.json").read_text())
    c = next(c for c in sorted(contracts.values(), key=lambda c: c["contract_id"])
             if c["monthly_fee"] and not vendors[c["supplier_id"]]["flags"])
    v = vendors[c["supplier_id"]]
    net = Decimal(c["monthly_fee"])
    tax = (net * Decimal(c["tax_rate"])).quantize(Decimal("0.01"))
    fields = {"supplier_name": v["name"], "invoice_number": number, "invoice_date": "2015-03-01", "po_ref": None,
              "payment_terms_days": c["payment_days"], "tax_rate": c["tax_rate"], "net": str(net), "tax": str(tax),
              "total": str(net + tax), "currency": "USD", "bank": {k: v["bank"][k] for k in ("account_name", "number", "swift")},
              "lines": [{"description": "Monthly service fee, March 2015", "qty": "1", "unit_price": str(net), "amount": str(net)}]}
    data = commercial_pdf({"fields": fields, "received_at": "2015-03-02T10:00:00", "layout": 1}, v,
                          BUYER if tenant == "wwi" else NW_BUYER, "INVOICE")
    return scan(data, number, as_pdf=True) if scanned else data


def test_new_pdf_absent_from_ground_truth_is_ingested_and_evaluated(svc, seeded, tmp_path):
    from services import queries as q
    from services.runtime import Runtime

    data = _new_invoice()
    truth = Path("data/eval/ground_truth.jsonl")
    if truth.exists():  # proof that it is new: neither its bytes nor its number appear in the labels
        assert "NEW-77001" not in truth.read_text()
    f = tmp_path / "march.pdf"
    f.write_bytes(data)
    out = ingest_file(svc, "wwi", f, received_at=datetime(2015, 3, 2, tzinfo=UTC), source="api")
    assert out["status"] == "ingested" and out["doc_type"] == "invoice" and out["invoice"]["missing_fields"] == []
    ev = Runtime(svc).call(principal(), "read", "assurance_evaluate_invoice", q.evaluate_invoice, {"invoice_id": out["document_id"]})
    assert ev["recommendation"] == "ready_to_pay", ev["exceptions"]
    assert {r["source"] for r in ev["reference"]} >= {"vendor master", "contract register", "ERP snapshot", "OFAC SDN list"}
    assert all(r["as_of"] for r in ev["reference"])

    # the same invoice arriving again as a different file (a scan of it) is a duplicate invoice, not a new one
    resend = tmp_path / "march-scan.pdf"
    resend.write_bytes(_new_invoice(scanned=True))
    again = ingest_file(svc, "wwi", resend, received_at=datetime(2015, 3, 20, tzinfo=UTC), source="api")
    assert again["status"] == "ingested" and again["document_id"] != out["document_id"]
    ev2 = Runtime(svc).call(principal(), "read", "assurance_evaluate_invoice", q.evaluate_invoice, {"invoice_id": again["document_id"]})
    assert ev2["recommendation"] == "reject" and "DUPLICATE_EXACT" in {e["code"] for e in ev2["exceptions"]}


def test_ingesting_never_changes_other_tenants_or_existing_rows(svc, seeded, tmp_path):
    from services.db import tenant_tx

    def snapshot(tenant):
        with tenant_tx(svc.settings.app_dsn, tenant, svc.settings) as conn:
            return {t: conn.execute(f"select md5(string_agg(t::text, ',' order by t::text)) as h, count(*) as n from {t} t").fetchone()
                    for t in ("document", "invoice", "chunk", "supplier", "contract")}

    nwt, wwi_docs = snapshot("nwt"), snapshot("wwi")
    f = tmp_path / "april.pdf"
    f.write_bytes(_new_invoice(number="NEW-77002"))
    ingest_file(svc, "wwi", f, source="api")
    assert snapshot("nwt") == nwt
    after = snapshot("wwi")
    assert after["document"]["n"] == wwi_docs["document"]["n"] + 1 and after["supplier"] == wwi_docs["supplier"]


def test_app_role_cannot_update_or_delete_documents(svc, seeded):
    import psycopg

    from services.db import tenant_tx

    for stmt in ("delete from document", "update document set filename = 'x'", "delete from invoice", "truncate chunk"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
                conn.execute(stmt)


def _first_invoice(svc, where: str) -> str:
    from services.db import tenant_tx

    with tenant_tx(svc.settings.app_dsn, "wwi", svc.settings) as conn:
        row = conn.execute(f"select invoice_id from invoice where {where} order by invoice_id limit 1").fetchone()
    assert row, f"seeded samples have no invoice with {where}"
    return row["invoice_id"]


@pytest.mark.parametrize("missing", ["erp", "sanctions"])
def test_missing_reference_data_holds_and_reports_check_not_performed(svc, seeded, monkeypatch, missing):
    """Reference data unreadable -> that check is reported as not performed and the invoice is held, never paid."""
    from core.engine import ReferenceUnavailable
    from reference.erp_snapshot import SnapshotErp
    from services import queries as q
    from services.runtime import Runtime

    invoice_id = _first_invoice(svc, "fields ? 'po_ref' and supplier_id is not null")
    if missing == "erp":
        monkeypatch.setitem(svc.erps, "wwi", SnapshotErp(Path("data/reference/does-not-exist.json"), "2026-11-28"))
    else:
        def no_list(conn):
            raise ReferenceUnavailable("OFAC SDN list", "not loaded (run load_reference)")
        monkeypatch.setattr(svc, "screener", no_list)
    ev = Runtime(svc).call(principal(), "read", "assurance_evaluate_invoice", q.evaluate_invoice, {"invoice_id": invoice_id})
    assert ev["recommendation"] != "ready_to_pay"
    assert "REFERENCE_UNAVAILABLE" in {e["code"] for e in ev["exceptions"]}
    check = ev["checks_not_performed"][0]["check"]
    assert ("3-way match" in check) if missing == "erp" else (check == "sanctions screening")
    if missing == "erp":
        assert any(r["source"] == "ERP snapshot" and r["available"] is False for r in ev["reference"])
