"""PDF parser plugin: native text layer with positions; pages without text (scans) go through cloud OCR (ai.ocr_image,
Gemini vision; nothing runs locally) with a time limit. Corrupt, encrypted, empty, oversized and unreadable PDFs
are refused with a reason (ingest.errors)."""

import io
from concurrent.futures import ThreadPoolExecutor, wait

import pypdfium2 as pdfium

from ingest.errors import IngestError
from ingest.registry import Limits, register
from ingest.schema import ParsedDocument, Segment

OCR_VERSION = "gemini-ocr-1"
PDFIUM_PASSWORD_ERROR = 4  # FPDF_ERR_PASSWORD


class PdfParser:
    name = "pdf"
    version = f"2+{OCR_VERSION}"  # 2: full-precision boxes in the cached document
    mime = "application/pdf"
    extension = "pdf"

    def sniff(self, head: bytes) -> bool:
        return b"%PDF-" in head  # the PDF spec allows the header anywhere in the first 1024 bytes

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        try:
            doc = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as e:
            if getattr(e, "err_code", None) == PDFIUM_PASSWORD_ERROR:
                raise IngestError("ENCRYPTED", "The PDF is password-protected. Send an unprotected copy.") from None
            raise IngestError("CORRUPT", f"The PDF cannot be opened: {e}") from None
        try:
            n = len(doc)
            if n == 0:
                raise IngestError("CORRUPT", "The PDF has no pages.")
            if n > limits.max_pages:
                raise IngestError("TOO_MANY_PAGES", f"The PDF has {n} pages; the limit is {limits.max_pages}.")
            segs, scans = [], []
            for number, page in enumerate(doc, 1):
                text = _text_layer(page, number)
                if text:
                    segs += text
                else:  # image-only page (scanned): render for OCR
                    img = page.render(scale=2).to_pil().convert("RGB")
                    scans.append((number, img.size, img.tobytes()))
        except pdfium.PdfiumError as e:
            raise IngestError("CORRUPT", f"A page of the PDF is damaged: {e}") from None
        finally:
            doc.close()
        if scans:
            segs += [Segment(p, t, tuple(b), c) for p, t, b, c in ocr(scans, limits.ocr_timeout_s)]
        if not segs:
            raise IngestError("NO_TEXT", "No readable text on any page (blank pages, or scans OCR could not read).")
        segs.sort(key=lambda s: s.page)  # stable: keeps reading order within a page
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, n, segs, [p for p, _, _ in scans])


def _text_layer(page, number: int) -> list[Segment]:
    w, h = page.get_size()
    tp = page.get_textpage()
    out = []
    for i in range(tp.count_rects()):
        left, bottom, right, top = tp.get_rect(i)
        text = tp.get_text_bounded(left, bottom, right, top).strip()
        if text:
            out.append(Segment(number, text, (left / w, 1 - top / h, right / w, 1 - bottom / h), 1.0))
    return out


# ---------------- cloud OCR, pages in parallel, with one time limit for the whole document ----------------
def ocr(pages: list, timeout: float) -> list[tuple]:
    """pages: [(number, (w, h), raw RGB bytes)] -> [(page, text, bbox, conf)] in page order."""
    import ai
    from PIL import Image

    def one(page):
        number, size, raw = page
        buf = io.BytesIO()
        Image.frombytes("RGB", size, raw).convert("L").save(buf, "JPEG", quality=85)  # grey JPEG: ~5x smaller upload
        return [(number, t, b, c) for t, b, c in ai.ocr_image(buf.getvalue(), timeout=timeout)]

    pool = ThreadPoolExecutor(max_workers=2)  # free tiers limit requests per minute
    futures = [pool.submit(one, p) for p in pages]
    done, pending = wait(futures, timeout=timeout)
    pool.shutdown(wait=False, cancel_futures=True)
    if pending:
        raise IngestError("OCR_TIMEOUT", f"OCR of {len(pages)} scanned page(s) took longer than {timeout:g}s.")
    try:
        return [seg for f in futures for seg in f.result()]
    except ai.Unavailable as e:
        raise IngestError("OCR_UNAVAILABLE", f"Scanned pages need the cloud OCR service, which is unavailable: {e}") from None


register(PdfParser())
