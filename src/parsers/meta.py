"""File metadata for authenticity risk checks (no I/O, never raises). Values come from the file itself, so they
are untrusted evidence ("Producer: PhotoEditor", "edited after creation"), not facts."""

import re

import pypdfium2 as pdfium

from parsers.pdf import PDFIUM_PASSWORD_ERROR


def pdf_metadata(data: bytes) -> dict:
    """{producer, creator, creation_date, mod_date, eof_markers, incremental_updates, has_javascript, encrypted}.
    incremental_updates = startxref sections - 1: a PDF saved again after creation (edited, signed, or linearized,
    which also adds one) has more than one. Byte scans cannot see inside compressed object streams, so
    has_javascript can miss a hidden script (and a True only means the marker is in the bytes)."""
    objects = re.sub(rb"stream\r?\n.*?endstream", b"", data, flags=re.S)  # stream bodies are binary: /JS can occur by chance
    out = {"producer": None, "creator": None, "creation_date": None, "mod_date": None,
           "eof_markers": data.count(b"%%EOF"), "incremental_updates": max(0, len(re.findall(rb"startxref", data)) - 1),
           "has_javascript": bool(re.search(rb"/(?:JavaScript|JS)[\s/<(\[]", objects)), "encrypted": b"/Encrypt" in objects}
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        out["encrypted"] = out["encrypted"] or getattr(e, "err_code", None) == PDFIUM_PASSWORD_ERROR
        return out
    try:
        m = doc.get_metadata_dict(skip_empty=True)
    except Exception:  # noqa: BLE001 - damaged info dictionary: keep the byte-scan facts
        m = {}
    finally:
        doc.close()
    clean = lambda v: " ".join(str(v).split())[:200] or None if v else None
    out.update(producer=clean(m.get("Producer")), creator=clean(m.get("Creator")),
               creation_date=clean(m.get("CreationDate")), mod_date=clean(m.get("ModDate")))
    return out


def file_metadata(data: bytes, mime: str) -> dict:
    if mime == "application/pdf":
        return pdf_metadata(data)
    if mime.startswith("image/"):
        from parsers.image import metadata  # lazy: importing parsers.image registers the image plugins

        return metadata(data)
    return {}
