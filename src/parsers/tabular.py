"""Spreadsheet parser plugins: CSV (UTF-8 text with a consistent delimiter) and XLSX (Office Open XML workbook).

Layout, so the label-based invoice extractor works unchanged: each sheet is one page (a CSV is one sheet named
"csv"), one segment per non-empty cell, x by column (columns spread over 0.05..0.95), y by row, `loc` = "Sheet!B7".
A key/value row ("Invoice Number", "INV-1") stays two cells: the extractor reads the value to the right of a label.

XLSX safety: cached values only (formulas are never evaluated), archive size/entry/ratio limits checked before
opening (zip bombs), sheet/row/column limits, encrypted and legacy (.xls) Office files refused with a reason.
Register before parsers.text (CSV text would otherwise be read as plain text); see Settings.parser_plugins."""

import codecs
import csv
import io
import zipfile
from datetime import date, datetime, time
from decimal import Decimal

from ingest.errors import IngestError
from ingest.registry import Limits, register
from ingest.schema import ParsedDocument, Segment

TOP, BOTTOM = 0.02, 0.85  # keep rows above 0.88, where the invoice extractor treats text as a page footer
ALLOWED_CONTROLS = set("\t\n\r\f")
DELIMITERS = ",;\t|"
MAX_SHEETS, MAX_ROWS, MAX_COLS = 50, 20_000, 500
MAX_ENTRIES, MAX_UNZIPPED, MAX_RATIO = 2000, 100 * 2**20, 1000
ZIP, CFB = b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # CFB = legacy/encrypted Office container


def looks_like_text(head: bytes) -> str | None:
    """The decoded head if it is UTF-8 text without control characters (a multi-byte character cut at the end is fine)."""
    try:
        s = codecs.getincrementaldecoder("utf-8-sig")().decode(head, final=False)
    except UnicodeDecodeError:
        return None
    if not s.strip() or any(c < " " and c not in ALLOWED_CONTROLS for c in s):
        return None
    return s


def decode(data: bytes, what: str) -> str:
    try:
        s = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise IngestError("CORRUPT", f"The {what} is not valid UTF-8 text (bad byte at position {e.start}).") from None
    if any(c < " " and c not in ALLOWED_CONTROLS for c in s):
        raise IngestError("CORRUPT", f"The {what} contains binary data (control characters), so it is not plain text.")
    if not s.strip():
        raise IngestError("NO_TEXT", f"The {what} contains only whitespace.")
    return s


def delimiter(sample: str, complete: bool) -> str | None:
    """The delimiter that splits at least 3/4 (and 2+) of the first lines into >= 2 columns (csv.Sniffer's guess first)."""
    lines = sample.splitlines()
    if not complete:
        lines = lines[:-1]  # the last line may be cut off
    lines = [x for x in lines if x.strip()][:20]
    if len(lines) < 2:
        return None
    try:
        guess = csv.Sniffer().sniff("\n".join(lines), delimiters=DELIMITERS).delimiter
    except csv.Error:
        guess = None
    for d in dict.fromkeys([guess, *DELIMITERS]):
        try:  # a title row ("INVOICE") may have one column; most rows must have two or more
            if d and (wide := sum(len(r) >= 2 for r in csv.reader(lines, delimiter=d))) >= 2 and wide >= 0.75 * len(lines):
                return d
        except csv.Error:
            pass
    return None


def _col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _layout(page: int, sheet: str, cells: list[tuple[int, int, str]]) -> list[Segment]:
    if not cells:
        return []
    n_rows, n_cols = max(r for r, _, _ in cells) + 1, max(c for _, c, _ in cells) + 1
    w, h = 0.9 / n_cols, (BOTTOM - TOP) / max(n_rows, 40)
    return [Segment(page, t, (0.05 + c * w, TOP + r * h, 0.05 + (c + 0.95) * w, TOP + (r + 0.9) * h), 1.0,
                    f"{sheet}!{_col(c + 1)}{r + 1}") for r, c, t in cells]


def _check_shape(r: int, ncols: int, where: str):
    if r >= MAX_ROWS:
        raise IngestError("TOO_LARGE", f"{where} has more than {MAX_ROWS} rows.")
    if ncols > MAX_COLS:
        raise IngestError("TOO_LARGE", f"{where} has more than {MAX_COLS} columns.")


class CsvParser:
    fallback = True  # accepts any decodable text: tried after every specific format
    name = "csv"
    version = "1"
    mime = "text/csv"
    extension = "csv"

    def sniff(self, head: bytes) -> bool:
        return (s := looks_like_text(head)) is not None and delimiter(s, len(head) < 1024) is not None

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        text = decode(data, "CSV file")
        d = delimiter(looks_like_text(data[:1024]) or "", len(data) < 1024)
        if d is None:
            raise IngestError("CORRUPT", "The CSV file has no consistent column delimiter.")
        cells = []
        try:
            for r, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=d)):
                _check_shape(r, len(row), "The CSV file")
                cells += [(r, c, t) for c, v in enumerate(row) if (t := " ".join(v.split()))]
        except csv.Error as e:
            raise IngestError("CORRUPT", f"The CSV file cannot be read: {e}.") from None
        if not cells:
            raise IngestError("NO_TEXT", "The CSV file has no non-empty cells.")
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, 1, _layout(1, "csv", cells))


def _cell_text(v, fmt: str) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time() else v.isoformat(sep=" ")
    if isinstance(v, (int, float)):
        n = Decimal(str(v))
        if fmt.endswith("%"):
            return f"{(n * 100).normalize():f}%"
        if "0.00" in fmt:  # money-style formats print two decimals (and thousands separators when the format has them)
            return f"{n:,.2f}" if "," in fmt else f"{n:.2f}"
        return f"{n.normalize():f}" if n == n.to_integral_value() else str(n)
    if isinstance(v, date):
        return v.isoformat()
    return " ".join(str(v).split())


class XlsxParser:
    name = "xlsx"
    version = "1"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    extension = "xlsx"

    def sniff(self, head: bytes) -> bool:
        if head.startswith(CFB):
            return True  # refused in parse with a reason (encrypted workbook or legacy .xls/.doc)
        if not head.startswith(ZIP) or len(head) < 30:
            return False
        n = int.from_bytes(head[26:28], "little")  # a real local file header names its first entry
        name = head[30:30 + n]
        return 0 < n <= len(name) and all(32 <= b < 127 for b in name)

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        if data.startswith(CFB):
            if "EncryptionInfo".encode("utf-16-le") in data:
                raise IngestError("ENCRYPTED", "The Excel file is password-protected. Send an unprotected copy.")
            raise IngestError("UNSUPPORTED_FORMAT", "This is a legacy Office file (.xls/.doc). Save it as .xlsx and send that.")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
        except (zipfile.BadZipFile, OSError, ValueError, EOFError) as e:
            raise IngestError("CORRUPT", f"The spreadsheet archive cannot be opened: {e}.") from None
        if len(infos) > MAX_ENTRIES:
            raise IngestError("UNSAFE_ARCHIVE", f"The archive has {len(infos)} entries; the limit is {MAX_ENTRIES}.")
        if (total := sum(i.file_size for i in infos)) > MAX_UNZIPPED:
            raise IngestError("UNSAFE_ARCHIVE", f"The archive would unpack to {total / 2**20:.0f} MB; the limit is "
                                                f"{MAX_UNZIPPED // 2**20} MB.")
        if any(i.file_size > 2**20 and i.file_size > MAX_RATIO * max(i.compress_size, 1) for i in infos):
            raise IngestError("UNSAFE_ARCHIVE", "The archive is compressed more than any real spreadsheet (zip bomb).")
        if any(i.flag_bits & 1 for i in infos):
            raise IngestError("ENCRYPTED", "The spreadsheet archive is encrypted. Send an unprotected copy.")
        if "xl/workbook.xml" not in zf.namelist():
            raise IngestError("UNSUPPORTED_FORMAT", "This ZIP archive is not an Excel workbook (.xlsx); Word, PowerPoint and "
                                                    "other archives are not supported.")
        import openpyxl

        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)  # cached values, no formulas run
        except Exception as e:  # noqa: BLE001 - any failure to read untrusted workbook XML is a damaged file
            raise IngestError("CORRUPT", f"The workbook cannot be read: {type(e).__name__}.") from None
        try:
            sheets = wb.worksheets
            if len(sheets) > min(MAX_SHEETS, limits.max_pages):
                raise IngestError("TOO_MANY_PAGES", f"The workbook has {len(sheets)} sheets; the limit is "
                                                    f"{min(MAX_SHEETS, limits.max_pages)}.")
            segs = []
            for page, ws in enumerate(sheets, 1):
                ws.reset_dimensions()  # never trust the declared sheet size
                cells = []
                for r, row in enumerate(ws.iter_rows()):
                    _check_shape(r, len(row), f"Sheet '{ws.title}'")
                    cells += [(r, c, t) for c, cell in enumerate(row)
                              if (t := _cell_text(cell.value, getattr(cell, "number_format", None) or "General"))]
                segs += _layout(page, ws.title, cells)
        except IngestError:
            raise
        except Exception as e:  # noqa: BLE001
            raise IngestError("CORRUPT", f"A sheet of the workbook is damaged: {type(e).__name__}.") from None
        finally:
            wb.close()
        if not segs:
            raise IngestError("NO_TEXT", "The workbook has no non-empty cells.")
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, len(sheets), segs)


register(XlsxParser())
register(CsvParser())
