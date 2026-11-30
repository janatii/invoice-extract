"""Stage 1, ingestion: validate an upload before it is stored and queued.

- File type from the bytes (magic numbers), not from the browser's MIME type.
- Integrity: the PDF opens, is not password-protected, has pages within the limit, every page loads;
  images decode.
- SHA-256 for duplicate detection.
- Document metadata kept with the invoice (producer, creation date, page size, repairs...).
"""
import hashlib
import io
from dataclasses import dataclass, field

import pymupdf
from PIL import Image

PDF_MIME = "application/pdf"
_IMAGE_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif",
               "BMP": "image/bmp", "TIFF": "image/tiff", "MPO": "image/jpeg"}
_EXT = {PDF_MIME: ".pdf", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tiff"}


class IngestError(ValueError):
    pass


@dataclass
class Ingested:
    mime: str
    ext: str
    sha256: str
    page_count: int
    meta: dict = field(default_factory=dict)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inspect(data: bytes, max_pages: int = 20) -> Ingested:
    if not data:
        raise IngestError("Empty file")
    digest = sha256(data)
    if data[:5] == b"%PDF-":
        return _inspect_pdf(data, digest, max_pages)
    return _inspect_image(data, digest)


def _inspect_pdf(data: bytes, digest: str, max_pages: int) -> Ingested:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        raise IngestError(f"Corrupt PDF: {e}")
    with doc:
        if doc.needs_pass:
            raise IngestError("PDF is password-protected")
        if doc.page_count == 0:
            raise IngestError("PDF has no pages")
        if doc.page_count > max_pages:
            raise IngestError(f"PDF has {doc.page_count} pages (limit {max_pages}, setting pdf_max_pages)")
        for i in range(doc.page_count):
            try:
                doc.load_page(i).get_text("text")
            except Exception as e:
                raise IngestError(f"PDF page {i + 1} is unreadable: {e}")
        first = doc[0].rect
        m = doc.metadata or {}
        meta = {
            "type": "pdf",
            "size_bytes": len(data),
            "pdf_version": m.get("format"),
            "producer": m.get("producer") or None,
            "creator": m.get("creator") or None,
            "title": m.get("title") or None,
            "created": m.get("creationDate") or None,
            "modified": m.get("modDate") or None,
            "page_size_pt": [round(first.width, 1), round(first.height, 1)],
            "encrypted": bool(doc.is_encrypted),
            "repaired": bool(doc.is_repaired),  # damaged xref fixed on open: content may be incomplete
        }
        return Ingested(PDF_MIME, ".pdf", digest, doc.page_count, meta)


def _inspect_image(data: bytes, digest: str) -> Ingested:
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            size = img.size
            dpi = img.info.get("dpi")
            frames = getattr(img, "n_frames", 1)
            img.verify()  # structure check; reopen needed for pixel access later
        with Image.open(io.BytesIO(data)) as img:
            img.load()  # catches truncated files that verify() misses
    except Exception as e:
        raise IngestError(f"Not a readable PDF or image: {e}")
    mime = _IMAGE_MIME.get(fmt or "")
    if not mime:
        raise IngestError(f"Unsupported image format {fmt}")
    meta = {"type": "image", "size_bytes": len(data), "format": fmt, "width": size[0], "height": size[1],
            "dpi": [round(float(x)) for x in dpi] if dpi else None, "frames": frames}
    return Ingested(mime, _EXT[mime], digest, 1, meta)
