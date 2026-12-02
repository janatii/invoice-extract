"""Stage 2, adaptive preprocessing: split an upload into pages and pick a path per page.

- Images (jpg/png/...): EXIF rotation fixed, sent to OCR (stage 3) and to the model as an image.
- PDFs, decided per page (PDFs can mix digital pages with scanned attachments):
    digital      real text layer -> native text, word boxes and tables from PyMuPDF (no OCR)
    scanned      no text layer   -> page rendered for OCR
    scanned_ocr  full-page scan with an invisible OCR layer -> rendered for OCR
                 (embedded OCR text can hold errors like 0/O, 1/l; our OCR re-reads the image)
- Scans are rendered at the resolution of the embedded image (clamped to 150-300 dpi), so a
  300 dpi scan keeps its detail and a 96 dpi one is not upscaled for nothing.
- Scans and photos are deskewed (small tilts, up to 10°; 90° turns are handled by OCR) so table rows
  stay aligned and the rightmost columns are not lost.
- Every rendered page/photo gets a quality check (blur, contrast, resolution); problems become
  verification warnings and lower the confidence of fields read from that page.
"""
import io
from dataclasses import dataclass, field

import numpy as np
import pymupdf
from PIL import Image, ImageOps

from . import rtl

PDF_MIME = "application/pdf"
MIN_DPI, MAX_DPI = 150, 300


@dataclass
class Page:
    number: int                    # 1-based
    kind: str                      # image | digital | scanned | scanned_ocr
    width: float = 0               # page size: PDF points, or pixels for photos
    height: float = 0
    text: str | None = None        # layout-preserving native text (digital pages)
    image: bytes | None = None     # PNG/JPEG bytes (photo, or render of the page)
    dpi: int | None = None         # render DPI
    native_dpi: int | None = None  # resolution of the embedded scan
    orientation: int = 0           # text direction in degrees (0 = upright)
    quality: dict = field(default_factory=dict)
    layout: dict | None = None     # native layout (digital pages), see layout.py
    info: dict = field(default_factory=dict)

    def summary(self) -> dict:
        s = {"page": self.number, "kind": self.kind, **{k: v for k, v in self.info.items() if k != "deskew_sizes"}}
        if self.dpi:
            s["dpi"] = self.dpi
        if self.quality.get("flags"):
            s["quality"] = self.quality["flags"]
        if self.orientation:
            s["orientation"] = self.orientation
        return s


# ---------------------------------------------------------------- page classification

def _big_image(page: pymupdf.Page) -> tuple[bool, int | None]:
    """(covers most of the page, native DPI of the largest image)."""
    area = page.rect.width * page.rect.height
    best, dpi = 0.0, None
    if area <= 0:
        return False, None
    for img in page.get_images(full=True):
        try:
            rects = page.get_image_rects(img[0])
        except Exception:
            continue
        for r in rects:
            frac = (r.width * r.height) / area
            if frac > best and r.width > 0:
                best, dpi = frac, round(img[2] / (r.width / 72))  # pixels / inches
    return best > 0.8, dpi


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
        return "scanned"
    big, _ = _big_image(page)
    if big:
        fonts = [f[3] for f in page.get_fonts()]
        if any("GlyphLess" in f for f in fonts) or _mostly_invisible_text(page):
            return "scanned_ocr"
    return "digital"


def _text_orientation(page: pymupdf.Page) -> int:
    """Dominant text direction from line vectors: 0, 90, 180 or 270 degrees."""
    votes: dict[int, int] = {}
    for b in page.get_text("dict").get("blocks", []):
        for line in b.get("lines", []):
            cos, sin = line.get("dir", (1, 0))
            angle = {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}.get((round(cos), round(sin)), 0)
            n = sum(len(s.get("text", "")) for s in line.get("spans", []))
            votes[angle] = votes.get(angle, 0) + n
    return max(votes, key=votes.get) if votes else 0


# ---------------------------------------------------------------- image quality

def image_quality(data: bytes, native_dpi: int | None = None) -> dict:
    """Blur (variance of the Laplacian), contrast (1st-99th percentile grey levels) and resolution flags.
    Measured on a 1000 px wide copy so scores compare across sizes."""
    with Image.open(io.BytesIO(data)) as img:
        w, h = img.size
        g = img.convert("L")
        if g.width > 1000:
            g = g.resize((1000, max(1, round(g.height * 1000 / g.width))), Image.BILINEAR)
        a = np.asarray(g, dtype=np.float32)
    lap = (-4 * a[1:-1, 1:-1] + a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:])
    blur = float(lap.var()) if lap.size else 0.0
    lo, hi = np.percentile(a, [1, 99])  # ink vs paper; std would punish mostly-white pages
    contrast = float(hi - lo)
    flags = []
    if blur < 60:
        flags.append("blurry")
    if contrast < 60:
        flags.append("low_contrast")
    if (native_dpi and native_dpi < MIN_DPI) or (not native_dpi and min(w, h) < 800):
        flags.append("low_resolution")
    return {"blur": round(blur, 1), "contrast": round(contrast, 1), "width": w, "height": h, "flags": flags}


# ---------------------------------------------------------------- deskew

def skew_angle(data: bytes, max_angle: float = 10.0) -> float:
    """Small rotation (degrees, PIL convention: positive = counter-clockwise) that makes text lines
    horizontal: the angle whose horizontal ink profile is sharpest. 90° turns are left to OCR."""
    with Image.open(io.BytesIO(data)) as img:
        g = img.convert("L")
        g = g.resize((800, max(1, round(g.height * 800 / g.width))), Image.BILINEAR) if g.width > 800 else g.copy()
    a = np.asarray(g, dtype=np.float32)
    lo, hi = np.percentile(a, [1, 99])
    if hi - lo < 20:
        return 0.0
    ink = Image.fromarray(((a < (lo + hi) / 2) * 255).astype(np.uint8))

    def score(angle: float) -> float:
        rows = np.asarray(ink.rotate(angle, resample=Image.NEAREST, fillcolor=0), dtype=np.float32).sum(axis=1)
        return float(np.var(np.diff(rows)))

    coarse = {round(x, 2): score(x) for x in np.arange(-max_angle, max_angle + 0.01, 0.5)}
    best = max(coarse, key=coarse.get)
    fine = {round(x, 2): score(x) for x in np.arange(best - 0.4, best + 0.41, 0.1)}
    best = max(fine, key=fine.get)
    return best if abs(best) >= 0.3 and fine[best] > coarse.get(0.0, 0) * 1.05 else 0.0


def deskew(data: bytes) -> tuple[bytes, float]:
    """-> (straightened PNG, angle applied); the input unchanged when it is already straight."""
    angle = skew_angle(data)
    if not angle:
        return data, 0.0
    with Image.open(io.BytesIO(data)) as img:
        out = img.convert("RGB").rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=(255, 255, 255))
        buf = io.BytesIO()
        out.save(buf, format="PNG")
    return buf.getvalue(), angle


def _straighten(page: "Page", cfg: dict) -> None:
    if str(cfg.get("deskew", "true")).lower() not in ("1", "true", "yes") or page.image is None:
        return
    try:
        with Image.open(io.BytesIO(page.image)) as img:
            size = list(img.size)
        page.image, angle = deskew(page.image)
        with Image.open(io.BytesIO(page.image)) as img:
            new_size = list(img.size)
    except Exception:  # best effort: a page we can't analyse is sent as is
        return
    if angle:   # sizes let stage 3 map OCR boxes back onto the original page
        page.info.update(deskew=angle, deskew_sizes=[size, new_size])


# ---------------------------------------------------------------- loading

def is_pdf(data: bytes, mime: str | None) -> bool:
    return mime == PDF_MIME or data[:5] == b"%PDF-"


def _load_image(data: bytes) -> Page:
    with Image.open(io.BytesIO(data)) as img:
        fixed = ImageOps.exif_transpose(img)
        w, h = fixed.size
        if fixed is not img:  # rotated by EXIF: re-encode upright
            buf = io.BytesIO()
            fixed.convert("RGB").save(buf, format="PNG")
            data = buf.getvalue()
        dpi = img.info.get("dpi")
    native = round(float(dpi[0])) if dpi and float(dpi[0]) > 1 else None
    return Page(1, "image", width=w, height=h, image=data, native_dpi=native,
                quality=image_quality(data, None))


def load_pages(data: bytes, mime: str | None, cfg: dict) -> list[Page]:
    if not is_pdf(data, mime):
        page = _load_image(data)
        _straighten(page, cfg)
        if page.info.get("deskew"):
            page.quality = image_quality(page.image, page.native_dpi)
        return [page]

    from .layout import native_layout  # stage 3 representation for digital pages

    fallback_dpi = int(cfg.get("pdf_dpi") or 200)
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
            page = Page(p.number + 1, kind, width=p.rect.width, height=p.rect.height)
            if kind == "digital":
                page.text = "\n".join(rtl.fix_all(p.get_text("text", sort=True).split("\n")))
                page.orientation = _text_orientation(p)
                page.layout = native_layout(p, page.number)
                page.info["chars"] = len(page.text)
                if with_image:
                    page.dpi = fallback_dpi
                    page.image = p.get_pixmap(dpi=page.dpi).tobytes("png")
            else:
                _, native = _big_image(p)
                page.native_dpi = native
                page.dpi = max(MIN_DPI, min(MAX_DPI, native)) if native else fallback_dpi
                page.image = p.get_pixmap(dpi=page.dpi).tobytes("png")
                _straighten(page, cfg)
                page.quality = image_quality(page.image, native)
            pages.append(page)
    return pages
