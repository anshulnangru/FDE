"""Plain-text parser plugin: any UTF-8 text (BOM allowed) without binary bytes. One segment per non-empty line,
pages of LINES_PER_PAGE lines, `loc` = "line N" (the line number in the original file).

The text sniffer accepts any decodable text, so it must be the LAST plugin in Settings.parser_plugins. CSV (parsers.tabular) is text too and must be registered before this
parser; importing this module imports parsers.tabular first, which guarantees that."""

from ingest.errors import IngestError
from ingest.registry import Limits, register
from ingest.schema import ParsedDocument, Segment
from parsers.tabular import BOTTOM, TOP, decode, looks_like_text  # also registers CSV/XLSX first, so they win over text

LINES_PER_PAGE = 60


class TextParser:
    fallback = True  # accepts any decodable text: tried after every specific format
    name = "text"
    version = "1"
    mime = "text/plain"
    extension = "txt"

    def sniff(self, head: bytes) -> bool:
        return looks_like_text(head) is not None

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        lines = decode(data, "text file").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        pages = (len(lines) - 1) // LINES_PER_PAGE + 1
        if pages > limits.max_pages:
            raise IngestError("TOO_MANY_PAGES", f"The text has {len(lines)} lines ({pages} pages of {LINES_PER_PAGE}); "
                                                f"the limit is {limits.max_pages} pages.")
        h = (BOTTOM - TOP) / LINES_PER_PAGE
        segs = []
        for i, line in enumerate(lines):
            if (t := line.strip()):
                y = TOP + (i % LINES_PER_PAGE) * h
                segs.append(Segment(i // LINES_PER_PAGE + 1, t, (0.05, y, 0.95, y + 0.9 * h), 1.0, f"line {i + 1}"))
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, pages, segs)


register(TextParser())
