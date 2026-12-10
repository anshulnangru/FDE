"""Image, audio, CSV, XLSX and plain-text parser plugins: happy paths (text and locations), sniffing by content,
refusals (corrupt, encrypted, empty, oversized, zip/decompression bombs) and invoice extraction from spreadsheets.
OCR and transcription tests call the cloud services (config/ai.yaml) and skip without their keys."""

import importlib
import io
import shutil
import struct
import sys
import zipfile
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from extraction.classify import classify
from extraction.invoice import extract_invoice
from ingest import registry
from ingest.errors import IngestError
from ingest.registry import load_plugins, parser_for
from ingest.schema import full_text
from settings import Settings

PLUGIN_ORDER = Settings.model_fields["parser_plugins"].default  # the order production registers them in
LIMITS = SimpleNamespace(max_pages=50, ocr_timeout_s=120, max_upload_mb=20)
FONT = Path("/usr/share/fonts/liberation-sans-fonts/LiberationSans-Regular.ttf")


@pytest.fixture(scope="module", autouse=True)
def plugins():
    """Register the plugins in the production order for this module only, then restore the registry."""
    before, mods = dict(registry._PARSERS), set(sys.modules)
    load_plugins(PLUGIN_ORDER)
    rank = {m: i for i, m in enumerate(PLUGIN_ORDER)}
    ordered = sorted(registry._PARSERS.values(), key=lambda p: rank.get(type(p).__module__, -1))
    registry._PARSERS.clear()
    registry._PARSERS.update({p.name: p for p in ordered})
    yield
    registry._PARSERS.clear()
    registry._PARSERS.update(before)
    for m in set(sys.modules) - mods:
        if m.startswith("parsers."):
            sys.modules.pop(m)  # so a later load_plugins registers them again


def parse(data: bytes, limits=LIMITS):
    p = parser_for(data)
    return p, p.parse(data, limits)


def refused(data: bytes, code: str, limits=LIMITS) -> str:
    with pytest.raises(IngestError) as e:
        parse(data, limits)
    assert e.value.code == code, (e.value.code, str(e.value))
    return str(e.value)


def test_text_is_tried_last_and_csv_before_it():
    names = [p.name for p in registry.parsers()]
    assert names.index("csv") < names.index("text") and names[-1] == "text"


# ---------------- sniffing ----------------
@pytest.mark.parametrize("head,name", [
    (b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n", "pdf"),
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 20, "image-png"),
    (b"\xff\xd8\xff\xe0\0\x10JFIF", "image-jpeg"),
    (b"II*\x00\x08\0\0\0", "image-tiff"), (b"MM\x00*\0\0\0\x08", "image-tiff"),
    (b"RIFF\x10\0\0\0WEBPVP8 ", "image-webp"),
    (b"RIFF\x10\0\0\0WAVEfmt ", "audio-wav"),
    (b"ID3\x04\0\0\0\0\0\0", "audio-mp3"), (b"\xff\xfb\x90\x64\0\0", "audio-mp3"),
    (b"OggS\0\x02" + b"\0" * 20, "audio-ogg"), (b"fLaC\0\0\0\x22", "audio-flac"),
    (b"\0\0\0\x20ftypM4A \0\0\x02\0M4A isommp42", "audio-m4a"),
    (b"a,b,c\n1,2,3\n4,5,6\n", "csv"), (b"\xef\xbb\xbfx;y\n1;2\n", "csv"),
    (b"Dear supplier,\nplease find the invoice attached.\nRegards\n", "text"),
])
def test_sniff_by_content(head, name):
    assert parser_for(head).name == name


@pytest.mark.parametrize("blob", [
    bytes(range(256)) * 4,                                     # binary with NUL bytes
    b"\0\0\0\x20ftypisom\0\0\x02\0isomiso2avc1mp41",           # MP4 video, not an audio brand
    b"PK\x03\x04 a zip archive",                               # zip magic without a real entry header
    b"\xff\xfe" + "hello".encode("utf-16-le")[:3] + b"\x01",   # control characters: not text
])
def test_unknown_content_refused(blob):
    with pytest.raises(IngestError) as e:
        parser_for(blob)
    assert e.value.code == "UNSUPPORTED_FORMAT"


# ---------------- plain text ----------------
def test_text_lines_pages_and_locations():
    body = "INVOICE\nInvoice Number: INV-77\n\nInvoice Date: 2024-02-01\nTotal: 99.50\n" + "".join(f"filler {i}\n" for i in range(120))
    p, doc = parse(body.encode())
    assert p.name == "text" and doc.mime == "text/plain" and doc.page_count == 3
    seg = next(s for s in doc.segments if s.text == "Invoice Date: 2024-02-01")
    assert seg.loc == "line 4" and seg.page == 1 and seg.bbox[0] == 0.05
    assert next(s for s in doc.segments if s.text == "filler 60").page == 2  # line 66 -> page 2
    assert max(s.bbox[3] for s in doc.segments) < 0.88
    f = extract_invoice(doc.segments)["fields"]
    assert f["invoice_number"] == "INV-77" and f["invoice_date"] == "2024-02-01" and str(f["total"]) == "99.50"
    assert classify(doc)["doc_type"] == "invoice"


def test_text_refusals():
    assert "pages" in refused(b"line\n" * 200, "TOO_MANY_PAGES", SimpleNamespace(max_pages=2, ocr_timeout_s=1))
    refused(b"plain text head\n" + b"x" * 2000 + b"\xff\xfe end", "CORRUPT")       # invalid UTF-8 after the head
    refused(b"plain text head\n" + b"x" * 2000 + b"\x00 end", "CORRUPT")           # binary after the head
    with pytest.raises(IngestError) as e:
        parser_for(b"   \n\t\n")
    assert e.value.code == "UNSUPPORTED_FORMAT"  # whitespace only: not text at all


# ---------------- CSV / XLSX invoices ----------------
HEADER = [["INVOICE"], ["Supplier", "Acme Office Supplies Ltd"], ["Invoice Number", "INV-2041"],
          ["Invoice Date", "2024-03-15"], ["PO Number", "4500123"], ["Terms", "Net 30 days"], []]
TABLE = [["Description", "Qty", "Unit Price", "Amount"], ["Printer paper A4", 10, 4.5, 45],
         ["Toner cartridge, black", 2, 62.5, 125], ["Desk stapler", 3, 10, 30], []]
TOTALS = [["", "", "Subtotal", 200], ["", "", "Tax 15%", 30], ["", "", "Total", 230]]
LINES = [{"description": "Printer paper A4", "qty": "10", "unit_price": "4.50", "amount": "45.00"},
         {"description": "Toner cartridge, black", "qty": "2", "unit_price": "62.50", "amount": "125.00"},
         {"description": "Desk stapler", "qty": "3", "unit_price": "10.00", "amount": "30.00"}]


def _money(v):
    return f"{v:.2f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def invoice_csv() -> bytes:
    import csv

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerows(HEADER)
    w.writerows([r[:1] + [str(r[1])] + [_money(v) for v in r[2:]] if len(r) == 4 and r[0] != "Description" else r
                 for r in TABLE])
    w.writerows([r[:3] + [_money(r[3])] for r in TOTALS])
    return buf.getvalue().encode()


def invoice_xlsx(extra_sheet=True) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoice"
    for r in HEADER:
        ws.append(r)
    ws["B4"] = datetime(2024, 3, 15)
    ws["B4"].number_format = "yyyy-mm-dd"
    for r in TABLE + TOTALS:
        ws.append(r)
        for cell in ws[ws.max_row][2:4]:
            if isinstance(cell.value, (int, float)):
                cell.number_format = "#,##0.00"
    if extra_sheet:
        notes = wb.create_sheet("Notes")
        notes["A1"] = "Thank you for your business"
        notes["C3"] = "=SUM(1,2)"  # a formula without a cached value: never evaluated, so no text
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_spreadsheet_invoice_extracts(kind):
    data = invoice_csv() if kind == "csv" else invoice_xlsx()
    p, doc = parse(data)
    assert p.name == kind
    ex = extract_invoice(doc.segments)
    f = ex["fields"]
    assert f["invoice_number"] == "INV-2041" and f["invoice_date"] == "2024-03-15"
    assert (str(f["net"]), str(f["tax"]), str(f["total"]), f["tax_rate"]) == ("200.00", "30.00", "230.00", "0.15")
    assert f["po_ref"] == 4500123 and f["payment_terms_days"] == 30
    assert f["lines"] == LINES
    assert classify(doc)["doc_type"] == "invoice"
    sheet = "csv" if kind == "csv" else "Invoice"
    assert next(s for s in doc.segments if s.text == "INV-2041").loc == f"{sheet}!B3"
    heads = sorted((s for s in doc.segments if s.text in ("Description", "Qty", "Unit Price", "Amount")), key=lambda s: s.bbox[0])
    assert [s.text for s in heads] == ["Description", "Qty", "Unit Price", "Amount"]
    assert all(b.bbox[0] > a.bbox[2] for a, b in zip(heads, heads[1:]))  # distinct, non-overlapping columns
    assert ex["provenance"]["total"]["page"] == 1


def test_xlsx_sheets_are_pages_and_formulas_are_not_evaluated():
    _, doc = parse(invoice_xlsx())
    assert doc.page_count == 2 and doc.mime.endswith("spreadsheetml.sheet")
    notes = [s for s in doc.segments if s.page == 2]
    assert [(s.text, s.loc) for s in notes] == [("Thank you for your business", "Notes!A1")]
    assert "Thank you" not in full_text([s for s in doc.segments if s.page == 1])


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in entries.items():
            z.writestr(name, body)
    return buf.getvalue()


def test_xlsx_refusals(monkeypatch):
    docx = _zip({"[Content_Types].xml": b"<Types/>", "word/document.xml": b"<w:document/>"})
    assert parser_for(docx).name == "xlsx"  # zip magic: decided by looking inside
    assert "not an Excel workbook" in refused(docx, "UNSUPPORTED_FORMAT")
    many = _zip({"xl/workbook.xml": b"<x/>", **{f"xl/f{i}.xml": b"" for i in range(2001)}})
    refused(many, "UNSAFE_ARCHIVE")
    bomb = _zip({"xl/workbook.xml": b"<x/>", "xl/worksheets/sheet1.xml": b"\0" * (101 * 2**20)})
    assert "unpack" in refused(bomb, "UNSAFE_ARCHIVE")
    cfb = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 500
    assert "password" in refused(cfb + "EncryptionInfo".encode("utf-16-le") + b"\0" * 100, "ENCRYPTED")
    assert ".xls" in refused(cfb, "UNSUPPORTED_FORMAT")
    good = invoice_xlsx()
    refused(good[: len(good) // 2], "CORRUPT")
    refused(_zip({"[Content_Types].xml": b"<Types/>", "xl/workbook.xml": b"<not-a-workbook"}), "CORRUPT")
    import openpyxl

    wb = openpyxl.Workbook()
    for i in range(51):
        wb.create_sheet(f"S{i}")["A1"] = "x"
    buf = io.BytesIO()
    wb.save(buf)
    refused(buf.getvalue(), "TOO_MANY_PAGES")
    empty = io.BytesIO()
    openpyxl.Workbook().save(empty)
    refused(empty.getvalue(), "NO_TEXT")
    import parsers.tabular as tab

    monkeypatch.setattr(tab, "MAX_ROWS", 5)
    assert "rows" in refused(good, "TOO_LARGE")
    assert "rows" in refused(invoice_csv(), "TOO_LARGE")


def test_csv_refusals():
    refused(b",,\n,,\n,,\n", "NO_TEXT")
    refused(b"a,b\n1,2\n" + b"3,4\n" * 400 + b"\xc3\x28,5\n", "CORRUPT")  # invalid UTF-8 after the head


# ---------------- images (OCR) ----------------
def _render(lines: list[str], size=(1400, 700)):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(FONT), 40)
    for i, line in enumerate(lines):
        draw.text((60, 60 + i * 80), line, fill="black", font=font)
    return img


def _no_key(name):
    import ai
    return not ai.key(name)


@pytest.mark.skipif(not FONT.exists(), reason="Liberation Sans font not installed")
@pytest.mark.skipif(_no_key("GEMINI_API_KEY") and _no_key("GROQ_API_KEY"), reason="cloud OCR keys not set")
def test_image_png_and_multipage_tiff_ocr():
    page1 = _render(["INVOICE", "Invoice Number: INV-5512", "Total: 1,250.00"])
    buf = io.BytesIO()
    page1.save(buf, "PNG")
    p, doc = parse(buf.getvalue())
    assert p.name == "image-png" and doc.mime == "image/png" and doc.ocr_pages == [1]
    text = full_text(doc.segments)
    assert "INV-5512" in text and "1,250.00" in text
    assert all(0 <= v <= 1 for s in doc.segments for v in s.bbox) and all(0 < s.conf <= 1 for s in doc.segments)
    assert extract_invoice(doc.segments)["fields"]["invoice_number"] == "INV-5512"

    tif = io.BytesIO()
    page1.save(tif, "TIFF", save_all=True, append_images=[_render(["Second page", "Remit to Acme"])])
    p, doc = parse(tif.getvalue())
    assert p.name == "image-tiff" and doc.page_count == 2 and doc.ocr_pages == [1, 2]
    assert "Second page" in doc.page_text(2)
    refused(tif.getvalue(), "TOO_MANY_PAGES", SimpleNamespace(max_pages=1, ocr_timeout_s=60))


def _png_header(w: int, h: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\0" * 64)) + chunk(b"IEND", b"")


def test_image_refusals():
    assert "decompression bomb" in refused(_png_header(20_000, 20_000), "TOO_LARGE")  # 400 Mpx: Pillow's own guard
    assert "megapixels" in refused(_png_header(10_000, 6_000), "TOO_LARGE")           # 60 Mpx: our limit
    refused(b"\x89PNG\r\n\x1a\n" + b"garbage" * 50, "CORRUPT")
    buf = io.BytesIO()
    _render(["truncated"]).save(buf, "JPEG")
    refused(buf.getvalue()[:2000], "CORRUPT")


def test_image_and_pdf_metadata():
    from PIL import Image

    from parsers.meta import file_metadata, pdf_metadata

    img = Image.new("RGB", (40, 30), "white")
    exif = Image.Exif()
    exif[0x0131], exif[0x0132], exif[0x010F] = "FakeEditor 2.0", "2024:03:15 10:00:00", "PhoneCo"
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    m = file_metadata(buf.getvalue(), "image/jpeg")
    assert m["software"] == "FakeEditor 2.0" and m["datetime"] == "2024:03:15 10:00:00" and m["make"] == "PhoneCo"
    assert (m["format"], m["width"], m["height"], m["has_exif"]) == ("JPEG", 40, 30, True)
    assert file_metadata(b"\x89PNG broken", "image/png") == {}

    from reportlab.pdfgen import canvas

    pdf = io.BytesIO()
    c = canvas.Canvas(pdf)
    c.setCreator("InvoiceMaker 9")
    c.drawString(100, 700, "INVOICE")
    c.save()
    data = pdf.getvalue()
    m = pdf_metadata(data)
    assert m["creator"] == "InvoiceMaker 9" and "ReportLab" in m["producer"] and m["creation_date"]
    assert (m["incremental_updates"], m["has_javascript"], m["encrypted"]) == (0, False, False)
    edited = data + b"\n9 0 obj << /S /JavaScript /JS (app.alert(1)) >> endobj\nstartxref\n0\n%%EOF\n"
    m = pdf_metadata(edited)
    assert m["incremental_updates"] == 1 and m["eof_markers"] == 2 and m["has_javascript"] is True
    assert pdf_metadata(b"%PDF-1.7 not really")["producer"] is None  # damaged: byte-scan facts only, no exception
    assert file_metadata(b"a,b\n", "text/csv") == {}


# ---------------- audio (transcription) ----------------
def _model_available() -> str | None:
    if not shutil.which("espeak-ng"):
        return "espeak-ng not installed (needed to synthesise test speech)"
    if _no_key("GROQ_API_KEY"):
        return "GROQ_API_KEY not set (cloud transcription)"
    return None


@pytest.fixture(scope="module")
def speech(tmp_path_factory):
    import subprocess

    if (why := _model_available()):
        pytest.skip(why)
    out = tmp_path_factory.mktemp("audio") / "speech.wav"
    subprocess.run(["espeak-ng", "-w", str(out), "Invoice number four five six. The total is three hundred dollars."], check=True)
    return out.read_bytes()


def _wav(samples: bytes, rate=16_000) -> bytes:
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples)
    return buf.getvalue()


def test_audio_transcribes_with_time_locations(speech):
    p, doc = parse(speech)
    assert p.name == "audio-wav" and doc.mime == "audio/wav" and doc.page_count == 1
    text = full_text(doc.segments).lower()
    assert "total" in text and "300" in text  # synthetic voice: "invoice" is sometimes heard as "in voice"
    s = doc.segments[0]
    assert s.loc.startswith("00:00:0") and len(s.loc) == 17 and 0 < s.conf <= 1 and s.bbox[3] < 0.88


def test_audio_refusals(speech, monkeypatch):
    refused(b"RIFF\x24\0\0\0WAVEfmt " + b"\x07" * 300, "CORRUPT")  # the cloud service cannot decode it
    refused(_wav(b"\0\0" * 16_000), "NO_TEXT")  # one second of silence: no invented words
    import parsers.audio as audio

    monkeypatch.setattr(audio, "MAX_SECONDS", 1)
    assert "longer than" in refused(speech, "TOO_LARGE")
