"""Turn an upload into per-page model inputs.

- Images (jpg/png/...): never have embedded text -> always sent as an image.
- PDFs: decided per page (PDFs can mix digital pages with scanned attachments):
    digital      real text layer        -> extracted text (layout-preserving), optionally + page image
    scanned      no text layer          -> rendered page image
    scanned_ocr  full-page scan with an invisible OCR layer -> rendered page image
                 (OCR text can hold errors like 0/O, 1/l; vision is never worse than bad OCR)
"""
from dataclasses import dataclass, field

import pymupdf

PDF_MIME = "application/pdf"


@dataclass
class Page:
    number: int                    # 1-based
    kind: str                      # image | digital | scanned | scanned_ocr
    text: str | None = None        # text layer (digital pages)
    image: bytes | None = None     # raw image bytes (upload, or PNG render of the page)
    info: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"page": self.number, "kind": self.kind, **self.info}


def _big_image(page: pymupdf.Page) -> bool:
    area = page.rect.width * page.rect.height
    if area <= 0:
        return False
    for img in page.get_images():
        try:
            rects = page.get_image_rects(img[0])
        except Exception:
            continue
        if any((r.width * r.height) / area > 0.8 for r in rects):
            return True
    return False


def _mostly_invisible_text(page: pymupdf.Page) -> bool:
    """Text drawn with render mode 3 (invisible) is how most OCR layers are written."""
    try:
        spans = page.get_texttrace()
    except Exception:
        return False
    total = sum(len(s["chars"]) for s in spans)
    invisible = sum(len(s["chars"]) for s in spans if s.get("type") == 3)
    return total > 0 and invisible / total > 0.5


def page_kind(page: pymupdf.Page) -> str:
    text = page.get_text().strip()
    if len(text) < 50:
        return "scanned"  # no text layer -> render page, use vision
    if _big_image(page):
        fonts = [f[3] for f in page.get_fonts()]
        if any("GlyphLess" in f for f in fonts) or _mostly_invisible_text(page):
            return "scanned_ocr"  # scan with an invisible OCR layer -> treat as scanned
    return "digital"  # real text -> use the text


def is_pdf(data: bytes, mime: str | None) -> bool:
    return mime == PDF_MIME or data[:5] == b"%PDF-"


def load_pages(data: bytes, mime: str | None, cfg: dict) -> list[Page]:
    if not is_pdf(data, mime):
        return [Page(1, "image", image=data)]

    dpi = int(cfg.get("pdf_dpi") or 200)
    max_pages = int(cfg.get("pdf_max_pages") or 20)
    with_image = (cfg.get("pdf_digital_mode") or "text") == "text+image"
    pages: list[Page] = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("PDF is password-protected")
        if doc.page_count == 0:
            raise ValueError("PDF has no pages")
        if doc.page_count > max_pages:
            raise ValueError(f"PDF has {doc.page_count} pages (limit {max_pages}, setting pdf_max_pages)")
        for p in doc:
            kind = page_kind(p)
            page = Page(p.number + 1, kind)
            if kind == "digital":
                page.text = p.get_text("text", sort=True)  # same job as pdftotext -layout
                page.info["chars"] = len(page.text)
                if with_image:
                    page.image = p.get_pixmap(dpi=dpi).tobytes("png")
            else:
                page.image = p.get_pixmap(dpi=dpi).tobytes("png")
            pages.append(page)
    return pages
