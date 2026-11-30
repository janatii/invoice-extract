"""Normalization, tax ids, ingestion, preprocessing and layout."""
import pytest

from app import ingest, layout
from app.documents import load_pages
from app.schema import currency_in_text, diff, normalize, parse_date, to_number
from app.verification import check_tax_id
from fixtures import SIREN, SIRET, VAT_FR, blurry_png, invoice_pdf, photo_png, scanned_pdf

CFG = {"pdf_dpi": "200", "pdf_max_pages": "20", "pdf_digital_mode": "text"}


@pytest.mark.parametrize("raw,lang,expected", [
    ("1 250,50 €", "fr", 1250.5), ("1 250,50 €", "fr", 1250.5), ("1,250.50", "en", 1250.5),
    ("1.250,50", "fr", 1250.5), ("12,5", None, 12.5), ("1,234", "en", 1234), ("1,234", "fr", 1.234),
    ("12.500", "fr", 12500), ("20 %", None, 20), ("5,5 %", "fr", 5.5), ("(100.00)", "en", -100.0),
    ("-42", None, -42), ("abc", None, None), (None, None, None), ("1.250.000", None, 1250000),
])
def test_to_number(raw, lang, expected):
    assert to_number(raw, lang) == expected


@pytest.mark.parametrize("raw,month_first,expected", [
    ("15/03/2026", False, "2026-03-15"), ("2026-03-15", False, "2026-03-15"), ("15.03.26", False, "2026-03-15"),
    ("03/04/2026", False, "2026-04-03"), ("03/04/2026", True, "2026-03-04"), ("15 mars 2026", False, "2026-03-15"),
    ("1er avril 2026", False, "2026-04-01"), ("March 15, 2026", False, "2026-03-15"),
    ("15th March 2026", False, "2026-03-15"), ("31/02/2026", False, None), ("soon", False, None),
])
def test_parse_date(raw, month_first, expected):
    assert parse_date(raw, None, month_first) == expected


def test_to_rate():
    from app.schema import to_rate
    assert [to_rate(x, "fr") for x in ("20 %", "0,20", "0.055", "5,5", "0 %", "0", None)] == [20, 20, 5.5, 5.5, 0, 0, None]


def test_currency_in_text():
    assert currency_in_text("1 250,50 €") == "EUR"
    assert currency_in_text("$12.00") == "USD"
    assert currency_in_text("1 200 DH") == "MAD"
    assert currency_in_text("1200") is None


def test_tax_ids():
    assert check_tax_id(SIREN)[:2] == ("SIREN", True)
    assert check_tax_id(SIRET)[:2] == ("SIRET", True)
    assert check_tax_id(f"{SIRET[:3]} {SIRET[3:6]} {SIRET[6:9]} {SIRET[9:]}")[:2] == ("SIRET", True)
    assert check_tax_id(VAT_FR)[:2] == ("VAT FR", True)
    bad_key = VAT_FR[:2] + f"{(int(VAT_FR[2:4]) + 1) % 97:02d}" + VAT_FR[4:]
    assert check_tax_id(bad_key)[1] is False
    assert check_tax_id(SIRET[:-1] + str((int(SIRET[-1]) + 1) % 10))[1] is False
    assert check_tax_id("001525317000088")[:2] == ("ICE", True)
    assert check_tax_id("GB123456789")[:2] == ("VAT GB", True)
    assert check_tax_id("DE123456789")[:2] == ("VAT DE", True)
    assert check_tax_id("DE12345")[1] is False
    assert check_tax_id("hello")[1] is None


def test_normalize_legacy_and_diff():
    d = normalize({"total": "1 159,13 €", "line_items": [{"sku": "A1", "amount": "10,00"}], "currency": "€"})
    assert d["total"] == 1159.13 and d["currency"] == "EUR"
    assert d["line_items"][0]["reference"] == "A1" and d["line_items"][0]["amount"] == 10.0
    changed = dict(d, total=1000)
    assert diff(d, changed) == [{"field": "total", "model_value": 1159.13, "corrected_value": 1000}]


# ---------------------------------------------------------------- stage 1

def test_ingest_pdf_and_image():
    i = ingest.inspect(invoice_pdf())
    assert i.mime == "application/pdf" and i.page_count == 1 and len(i.sha256) == 64
    assert i.meta["repaired"] is False
    p = ingest.inspect(photo_png())
    assert p.mime == "image/png" and p.meta["width"] > 1000


@pytest.mark.parametrize("data,msg", [
    (b"", "Empty"), (b"%PDF-1.7 garbage", "Corrupt PDF"), (b"hello world", "Not a readable"),
])
def test_ingest_rejects(data, msg):
    with pytest.raises(ingest.IngestError, match=msg):
        ingest.inspect(data)


def test_ingest_rejects_password_and_page_limit():
    import pymupdf
    doc = pymupdf.open(stream=invoice_pdf(), filetype="pdf")
    locked = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
    with pytest.raises(ingest.IngestError, match="password"):
        ingest.inspect(locked)
    with pytest.raises(ingest.IngestError, match="limit 0"):
        ingest.inspect(invoice_pdf(), max_pages=0)


# ---------------------------------------------------------------- stages 2-3

def test_digital_page_native_layout():
    pages = load_pages(invoice_pdf(), "application/pdf", CFG)
    assert [p.kind for p in pages] == ["digital"]
    lay = pages[0].layout
    tables = [b for b in lay["blocks"] if b["type"] == "table"]
    assert len(tables) == 1 and tables[0]["rows"][1][0] == "A-100"
    assert tables[0]["row_bboxes"][1] is not None
    assert all(0 <= v <= 1 for b in lay["blocks"] for v in b["bbox"])
    assert any(w[4] == "F-2026-0042" for w in lay["words"])
    doc, warnings = layout.build(pages, CFG)
    text = layout.prompt_text(doc)
    assert "[p1-t1] TABLE" in text and "r1 | A-100 | Conseil stratégie" in text and not warnings
    ev = layout.resolve_source(doc, "p1-t1:r2")
    assert ev["row"] == 2 and "Livres" in ev["text"]
    assert layout.word_boxes(doc, 1, "F-2026-0042") is not None


def test_scanned_page_rendered_at_native_resolution():
    pages = load_pages(scanned_pdf(dpi=250), "application/pdf", CFG)
    p = pages[0]
    assert p.kind == "scanned" and p.image and 240 <= p.dpi <= 260
    assert "blurry" not in p.quality["flags"]
    low = load_pages(scanned_pdf(dpi=96), "application/pdf", CFG)[0]
    assert low.dpi == 150 and "low_resolution" in low.quality["flags"]
    doc, warnings = layout.build(pages, {"ocr_backend": "none"})
    assert doc["pages"][0]["source"] == "image" and not warnings
    assert "p1-image" in layout.prompt_text(doc)


def test_photo_quality_flags():
    assert "blurry" in load_pages(blurry_png(), "image/png", CFG)[0].quality["flags"]
    assert load_pages(photo_png(), "image/png", CFG)[0].quality["flags"] == []


def test_ocr_failure_falls_back_to_image():
    pages = load_pages(scanned_pdf(), "application/pdf", CFG)
    doc, warnings = layout.build(pages, {"ocr_backend": "service", "ocr_service_url": "http://127.0.0.1:9",
                                         "request_timeout": "2"})
    assert doc["pages"][0]["source"] == "ocr_failed" and warnings[0]["code"] == "ocr_failed"
