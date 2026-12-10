"""Image parser plugins (PNG, JPEG, TIFF, WEBP): every page is OCR'd with the PDF plugin's cloud OCR (with a time
limit). A multi-frame TIFF is one page per frame; other formats use their first frame.
Decompression bombs, corrupt and oversized images are refused with a reason. `metadata(data)` returns the EXIF
facts (software, dates, camera) a later authenticity check can use."""

import io
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

from ingest.errors import IngestError
from ingest.registry import Limits, register
from ingest.schema import ParsedDocument, Segment
from parsers.pdf import OCR_VERSION, ocr

MAX_PIXELS = 50_000_000  # per frame; far above any scan (A4 at 600 dpi is ~35 Mpx)
OCR_SIDE = 3000          # longer side sent to OCR; the recogniser downsizes larger images anyway

FORMATS = {  # name: (mime, extension, Pillow format, magic test)
    "png": ("image/png", "png", "PNG", lambda h: h.startswith(b"\x89PNG\r\n\x1a\n")),
    "jpeg": ("image/jpeg", "jpg", "JPEG", lambda h: h.startswith(b"\xff\xd8\xff")),
    "tiff": ("image/tiff", "tif", "TIFF", lambda h: h[:4] in (b"II*\x00", b"MM\x00*")),
    "webp": ("image/webp", "webp", "WEBP", lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP"),
}


def _open(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))  # header only; Pillow raises DecompressionBombError past 2x MAX_IMAGE_PIXELS
    except Image.DecompressionBombError:
        raise IngestError("TOO_LARGE", "The image is too large to process safely (decompression bomb).") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as e:
        raise IngestError("CORRUPT", f"The image cannot be opened: {e}") from None
    if img.width * img.height > MAX_PIXELS:
        raise IngestError("TOO_LARGE", f"The image is {img.width}x{img.height} pixels; the limit is {MAX_PIXELS // 10**6} megapixels.")
    return img


class ImageParser:
    version = f"1+{OCR_VERSION}"

    def __init__(self, name: str):
        self.name = f"image-{name}"
        self.mime, self.extension, self.format, self._magic = FORMATS[name]

    def sniff(self, head: bytes) -> bool:
        return self._magic(head)

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        img = _open(data)
        if img.format != self.format:
            raise IngestError("CORRUPT", f"The file starts like {self.format} but is not a valid {self.format} image.")
        n = getattr(img, "n_frames", 1) if self.format == "TIFF" else 1
        if n > limits.max_pages:
            raise IngestError("TOO_MANY_PAGES", f"The image has {n} pages; the limit is {limits.max_pages}.")
        pages = []
        try:
            for number in range(1, n + 1):
                img.seek(number - 1)
                if img.width * img.height > MAX_PIXELS:
                    raise IngestError("TOO_LARGE", f"Page {number} of the image is larger than {MAX_PIXELS // 10**6} megapixels.")
                frame = ImageOps.exif_transpose(img).convert("RGB")
                frame.thumbnail((OCR_SIDE, OCR_SIDE))
                pages.append((number, frame.size, frame.tobytes()))
        except (OSError, ValueError, SyntaxError, EOFError) as e:
            raise IngestError("CORRUPT", f"The image data is damaged: {e}") from None
        segs = [Segment(p, t, tuple(b), c) for p, t, b, c in ocr(pages, limits.ocr_timeout_s)]
        if not segs:
            raise IngestError("NO_TEXT", "OCR found no readable text in the image.")
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, n, segs, list(range(1, n + 1)))


EXIF_TAGS = {"software": 0x0131, "datetime": 0x0132, "make": 0x010F, "model": 0x0110, "artist": 0x013B}
EXIF_IFD, DATETIME_ORIGINAL, DATETIME_DIGITIZED = 0x8769, 0x9003, 0x9004


def metadata(data: bytes) -> dict:
    """Facts for an authenticity check: format, size, frames and EXIF/PNG-text software, dates and camera.
    Values are untrusted strings from the file (trimmed to 200 chars). Unreadable image -> {}."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            img = Image.open(io.BytesIO(data))
            exif = img.getexif()
            sub = exif.get_ifd(EXIF_IFD)
    except Exception:  # noqa: BLE001 - metadata is best-effort; parse() reports damaged files
        return {}
    clean = lambda v: " ".join(str(v).split())[:200] if v not in (None, b"", "") else None
    out = {"format": img.format, "width": img.width, "height": img.height, "frames": getattr(img, "n_frames", 1)}
    out.update({k: clean(exif.get(tag)) for k, tag in EXIF_TAGS.items()})
    out["datetime_original"] = clean(sub.get(DATETIME_ORIGINAL))
    out["datetime_digitized"] = clean(sub.get(DATETIME_DIGITIZED))
    out["software"] = out["software"] or clean(img.info.get("Software") or img.info.get("software"))  # PNG text chunk
    out["has_exif"] = bool(exif)
    return out


for _name in FORMATS:
    register(ImageParser(_name))
