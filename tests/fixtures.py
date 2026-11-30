"""Synthetic invoices and a fake extraction model for tests (no GPU or model server needed)."""
import io
import json
import re

import pymupdf
from PIL import Image


def luhn_complete(base: str) -> str:
    for d in range(10):
        s = base + str(d)
        total = 0
        for i, ch in enumerate(reversed(s)):
            x = int(ch) * (2 if i % 2 else 1)
            total += x - 9 if x > 9 else x
        if total % 10 == 0:
            return s
    raise ValueError


SIREN = luhn_complete("73282932")
SIRET = luhn_complete(SIREN + "0007")
VAT_FR = f"FR{(12 + 3 * (int(SIREN) % 97)) % 97:02d}{SIREN}"

ROWS = [["Réf.", "Désignation", "Qté", "PU HT", "TVA", "Montant HT"],
        ["A-100", "Conseil stratégie", "2", "450,00 EUR", "20 %", "900,00 EUR"],
        ["B-200", "Livres techniques", "3", "25,00 EUR", "5,5 %", "75,00 EUR"]]


_CACHE: dict = {}


def invoice_pdf(total: str = "1 159,13 EUR", extra_rows: int = 0) -> bytes:
    """A digital French invoice: header blocks, a ruled line-item table, a VAT summary and totals.
    Cached: PyMuPDF writes a new timestamp/id each time, and duplicate tests need identical bytes.
    (Amounts use 'EUR': the built-in PDF font has no euro sign; real invoices embed their fonts.)"""
    key = (total, extra_rows)
    if key not in _CACHE:
        _CACHE[key] = _invoice_pdf(total, extra_rows)
    return _CACHE[key]


def _invoice_pdf(total: str, extra_rows: int) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 50
    for line in ["Atelier Dupont SARL", "12 rue des Lilas, 75011 Paris", f"SIRET : {SIRET}",
                 f"N° TVA : {VAT_FR}"]:
        page.insert_text((50, y), line, fontsize=10)
        y += 14
    page.insert_text((330, 50), "FACTURE N° F-2026-0042", fontsize=12)
    page.insert_text((330, 66), "Date : 15/03/2026", fontsize=10)
    page.insert_text((330, 80), "Échéance : 14/04/2026", fontsize=10)
    page.insert_text((330, 110), "Client : Société Martin", fontsize=10)
    page.insert_text((330, 124), "5 avenue Foch, 69006 Lyon", fontsize=10)

    rows = ROWS + [[f"C-{i}", f"Article {i}", "1", "0,00 EUR", "20 %", "0,00 EUR"] for i in range(extra_rows)]
    xs = [50, 110, 260, 310, 380, 430, 545]
    top, h = 180, 20
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            page.insert_text((xs[c] + 3, top + r * h + 14), cell, fontsize=9)
    for r in range(len(rows) + 1):
        page.draw_line((xs[0], top + r * h), (xs[-1], top + r * h))
    for x in xs:
        page.draw_line((x, top), (x, top + len(rows) * h))

    y = top + len(rows) * h + 40
    for line in ["Total HT : 975,00 EUR", "TVA 20 % sur 900,00 EUR : 180,00 EUR", "TVA 5,5 % sur 75,00 EUR : 4,13 EUR",
                 f"Total TTC : {total}", f"Net à payer : {total}", "Paiement à 30 jours par virement"]:
        page.insert_text((330, y), line, fontsize=10)
        y += 16
    return doc.tobytes()


def scanned_pdf(dpi: int = 200) -> bytes:
    """The same invoice as an image-only PDF (as from a scanner)."""
    src = pymupdf.open(stream=invoice_pdf(), filetype="pdf")
    png = src[0].get_pixmap(dpi=dpi).tobytes("png")
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=png)
    return doc.tobytes()


def photo_png() -> bytes:
    src = pymupdf.open(stream=invoice_pdf(), filetype="pdf")
    return src[0].get_pixmap(dpi=150).tobytes("png")


def blurry_png() -> bytes:
    img = Image.open(io.BytesIO(photo_png())).resize((300, 424)).resize((1240, 1754))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- fake model

def _blocks(prompt: str) -> list[tuple[str, str]]:
    """[(id, text)] from the id-tagged DOCUMENT text; table rows become ('p1-t1:r1', 'A-100 | ...')."""
    out, table = [], None
    for line in prompt.splitlines():
        m = re.match(r"\[(p\d+-[a-z]\d+)\] (.*)", line)
        if m:
            table = m.group(1) if m.group(2).startswith("TABLE") else None
            if not table:
                out.append((m.group(1), m.group(2)))
            continue
        m = re.match(r"r(\d+) \| (.*) \|$", line)
        if m and table:
            out.append((f"{table}:r{m.group(1)}", m.group(2)))
    return out


def _f(blocks, needle, value=None):
    """Field whose value is `value` (default: the needle) cited from the first block containing needle."""
    for bid, text in blocks:
        if needle in text:
            return {"value": value if value is not None else needle, "source": [bid]}
    return {"value": None, "source": []}


def fake_model(total: str = "1 159,13 EUR", calls: list | None = None):
    """Stands in for PROVIDERS[...]: answers the header and line-item passes like a good model would."""
    from app.providers import Result

    def call(parts, cfg, *, system, schema, name, instruction, max_tokens):
        prompt = "\n".join(p["text"] for p in parts if p["type"] == "text")
        if calls is not None:
            calls.append({"name": name, "images": sum(p["type"] == "image" for p in parts), "prompt": prompt})
        b = _blocks(prompt)
        if not b:  # no text layer/OCR: answer from the page image, citing it
            b = [("p1-image", "Atelier Dupont SARL 12 rue des Lilas, 75011 Paris F-2026-0042 15/03/2026 14/04/2026 "
                  f"Société Martin 5 avenue Foch, 69006 Lyon EUR {SIRET} {VAT_FR} 975,00 EUR TVA 20 % 900,00 EUR "
                  f"180,00 EUR TVA 5,5 % sur 75,00 EUR 4,13 EUR Total TTC : {total} Net à payer : {total} "
                  "Paiement à 30 jours par virement")]
        if name == "invoice_header":
            empty = {"value": None, "source": []}
            party = lambda **kw: {k: kw.get(k, empty) for k in  # noqa: E731
                                  ["name", "address", "tax_id", "vat_number", "email", "phone", "iban"]}
            data = {
                "document_type": "invoice", "language": "fr",
                "invoice_number": _f(b, "F-2026-0042"), "invoice_date": _f(b, "15/03/2026"),
                "due_date": _f(b, "14/04/2026"), "purchase_order": empty, "currency": _f(b, "EUR", "EUR"),
                "vendor": party(name=_f(b, "Atelier Dupont SARL"), address=_f(b, "12 rue des Lilas, 75011 Paris"),
                                tax_id=_f(b, SIRET), vat_number=_f(b, VAT_FR)),
                "customer": party(name=_f(b, "Société Martin"), address=_f(b, "5 avenue Foch, 69006 Lyon")),
                "subtotal": _f(b, "975,00 EUR"),
                "taxes": [
                    {"label": _f(b, "TVA 20 %"), "rate": _f(b, "20 %"), "base": _f(b, "900,00 EUR"),
                     "amount": _f(b, "180,00 EUR")},
                    {"label": _f(b, "TVA 5,5 %"), "rate": _f(b, "5,5 %"), "base": _f(b, "sur 75,00 EUR", "75,00 EUR"),
                     "amount": _f(b, "4,13 EUR")},
                ],
                "discount": empty, "shipping": empty, "total": _f(b, f"Total TTC : {total}", total),
                "amount_paid": empty, "amount_due": _f(b, f"Net à payer : {total}", total),
                "payment_terms": _f(b, "Paiement à 30 jours par virement"), "payment_details": empty, "notes": empty,
            }
        else:
            items = []
            for bid, text in b:
                cells = [c.strip() for c in text.split("|")]
                if ":r" in bid and not bid.endswith(":r0") and len(cells) == 6:
                    items.append({"reference": cells[0], "description": cells[1], "quantity": cells[2],
                                  "unit": None, "unit_price": cells[3], "discount": None, "tax_rate": cells[4],
                                  "amount": cells[5], "source": [bid]})
            data = {"line_items": items}
        return Result(data, json.dumps(data, ensure_ascii=False), "fake-qwen3-vl", 100, 50)

    return call
