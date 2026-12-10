"""The format-independent document every parser produces (schema `document/v2`). Everything after parsing
(classification, extraction, chunking, retrieval) works on this, never on PDF or any other source format."""

from dataclasses import dataclass, field

SCHEMA_VERSION = "document/v2"   # v2 = v1 + optional `loc` per segment; v1 documents are still read

READABLE = ("document/v1", SCHEMA_VERSION)


@dataclass(frozen=True)
class Segment:
    """A piece of text and where it sits: page number, box as page fractions (x0, y0, x1, y1, origin top-left),
    and confidence (1.0 for a native text layer, the recogniser's score for OCR). `loc` is the human-readable source
    location when a page box is not enough: "Sheet1!B7" (spreadsheet), "line 12" (text), "00:01:05-00:01:09" (audio)."""
    page: int
    text: str
    bbox: tuple[float, float, float, float]
    conf: float
    loc: str | None = None

    @property
    def cy(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2

    @property
    def h(self) -> float:
        return self.bbox[3] - self.bbox[1]


@dataclass
class ParsedDocument:
    parser: str                 # "<name>/<version>" of the plugin that produced it
    mime: str
    page_count: int
    segments: list[Segment]
    ocr_pages: list[int] = field(default_factory=list)
    schema_version: str = SCHEMA_VERSION

    def to_json(self) -> dict:
        return {"schema_version": self.schema_version, "parser": self.parser, "mime": self.mime,
                "page_count": self.page_count, "ocr_pages": self.ocr_pages,
                "segments": [[s.page, s.text, list(s.bbox), s.conf] + ([s.loc] if s.loc else []) for s in self.segments]}

    @classmethod
    def from_json(cls, d: dict) -> "ParsedDocument":
        if d.get("schema_version") not in READABLE:
            raise ValueError(f"unsupported document schema {d.get('schema_version')!r}")
        return cls(d["parser"], d["mime"], d["page_count"], [Segment(x[0], x[1], tuple(x[2]), x[3], *x[4:5]) for x in d["segments"]],
                   d["ocr_pages"], d["schema_version"])

    def page_text(self, page: int) -> str:
        return full_text([s for s in self.segments if s.page == page])


def rows(segs: list[Segment]) -> list[list[Segment]]:
    """Group segments into visual rows (same page, overlapping vertical centre), top to bottom, left to right."""
    out: list[list[Segment]] = []
    for s in sorted(segs, key=lambda s: (s.page, s.cy)):
        last = out[-1] if out else None
        if last and last[0].page == s.page and abs(last[0].cy - s.cy) < 0.6 * max(min(last[0].h, s.h), 1e-3):
            last.append(s)
        else:
            out.append([s])
    return [sorted(r, key=lambda s: s.bbox[0]) for r in out]


def full_text(segs: list[Segment]) -> str:
    return "\n".join(" ".join(s.text for s in r) for r in rows(segs))
