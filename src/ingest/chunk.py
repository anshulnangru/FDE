"""Chunks for retrieval: consecutive text rows of one page, up to ~max_chars, never crossing a page boundary,
so every passage cites exactly one file and page."""

from ingest.schema import ParsedDocument, rows


def chunks(doc: ParsedDocument, max_chars: int = 800) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for page in range(1, doc.page_count + 1):
        buf: list[str] = []
        for r in rows([s for s in doc.segments if s.page == page]):
            line = " ".join(s.text for s in r)
            if buf and sum(len(x) + 1 for x in buf) + len(line) > max_chars:
                out.append((page, "\n".join(buf)))
                buf = []
            buf.append(line)
        if buf:
            out.append((page, "\n".join(buf)))
    return out
