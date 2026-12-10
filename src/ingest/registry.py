"""Parser plugins. A parser turns raw bytes into a ParsedDocument. Formats are found by content (magic bytes),
never by file name or the client's content type. Plugins register themselves on import; which modules are
imported comes from Settings.parser_plugins, so adding a format never touches this file or the pipeline."""

import importlib
from typing import Protocol

from ingest.errors import IngestError
from ingest.schema import ParsedDocument


class Limits(Protocol):
    max_pages: int
    ocr_timeout_s: float


class Parser(Protocol):
    name: str
    version: str
    mime: str
    extension: str

    def sniff(self, head: bytes) -> bool: ...
    def parse(self, data: bytes, limits: Limits) -> ParsedDocument: ...


_PARSERS: dict[str, Parser] = {}


def register(parser: Parser) -> Parser:
    _PARSERS[parser.name] = parser
    return parser


def unregister(name: str) -> None:
    _PARSERS.pop(name, None)


def load_plugins(modules: list[str]) -> None:
    for m in modules:
        importlib.import_module(m)


def parsers() -> list[Parser]:
    return list(_PARSERS.values())


def parser_for(data: bytes) -> Parser:
    head = data[:1024]
    # Permissive sniffers (plain text, CSV) declare `fallback = True` and are tried after every specific format,
    # whatever order the plugins were loaded in.
    for p in sorted(_PARSERS.values(), key=lambda p: bool(getattr(p, "fallback", False))):
        if p.sniff(head):
            return p
    known = ", ".join(sorted(p.mime for p in _PARSERS.values())) or "none"
    raise IngestError("UNSUPPORTED_FORMAT", f"File content is not a supported format (supported: {known}).")
