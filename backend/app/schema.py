"""Invoice data model, extraction schemas/prompts (stage 4) and normalization.

The model copies values *as printed* and cites where it read them; Python normalizes them
(French/English numbers, dates, currencies). Each field keeps both:

    sources["total"] = {"original_value": "1 250,50 €", "normalized_value": 1250.5,
                        "evidence": [{"page": 1, "block": "p1-b12", "bbox": [...], "text": "..."}]}

`data` holds only the normalized values: that is what the API returns and what reviewers edit.
"""
import re
from datetime import date

# ---------------------------------------------------------------- output (normalized) data

# Moroccan identifiers (ICE, IF, RC, Patente, CNSS) and French ones (tax_id = SIREN/SIRET, vat_number = TVA intracom.).
PARTY_KEYS = ["name", "address", "ice", "if_number", "rc", "patente", "cnss", "tax_id", "vat_number",
              "email", "phone", "iban"]
ITEM_KEYS = ["reference", "description", "quantity", "unit", "unit_price", "discount", "tax_rate", "amount"]
ITEM_NUMBERS = {"quantity", "unit_price", "discount", "tax_rate", "amount"}
TAX_KEYS = ["label", "rate", "base", "amount"]
MONEY_FIELDS = ["subtotal", "discount", "shipping", "total", "withholding_tax", "amount_paid", "amount_due"]
DATE_FIELDS = ["invoice_date", "due_date"]
TEXT_FIELDS = ["invoice_number", "purchase_order", "payment_terms", "payment_details", "notes"]
DOC_TYPES = ["invoice", "receipt", "credit_note", "quote", "other"]
FIELD_ORDER = ["document_type", "invoice_number", "invoice_date", "due_date", "purchase_order", "currency",
               "vendor", "customer", "line_items", "subtotal", "taxes", "discount", "shipping", "total",
               "withholding_tax", "amount_paid", "amount_due", "payment_terms", "payment_details", "notes", "language"]


def _n(t: str) -> dict:
    return {"anyOf": [{"type": t}, {"type": "null"}]}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


INVOICE_SCHEMA = _obj({  # shape of `data` (served at /api/schema)
    "document_type": {"type": "string", "enum": DOC_TYPES},
    "invoice_number": _n("string"), "invoice_date": _n("string"), "due_date": _n("string"),
    "purchase_order": _n("string"), "currency": _n("string"),
    "vendor": _obj({k: _n("string") for k in PARTY_KEYS}),
    "customer": _obj({k: _n("string") for k in PARTY_KEYS}),
    "line_items": {"type": "array", "items": _obj({
        "reference": _n("string"), "description": _n("string"), "quantity": _n("number"), "unit": _n("string"),
        "unit_price": _n("number"), "discount": _n("number"), "tax_rate": _n("number"), "amount": _n("number")})},
    "subtotal": _n("number"),
    "taxes": {"type": "array", "items": _obj({"label": _n("string"), "rate": _n("number"),
                                              "base": _n("number"), "amount": _n("number")})},
    # withholding_tax: tax withheld by the customer ("Retenue à la source", RAS), a positive amount deducted
    # from the total: amount_due = total - withholding_tax - amount_paid
    **{k: _n("number") for k in ["discount", "shipping", "total", "withholding_tax", "amount_paid", "amount_due"]},
    "payment_terms": _n("string"), "payment_details": _n("string"), "notes": _n("string"),
    "language": _n("string"),
})

# ---------------------------------------------------------------- stage 4 extraction schemas

_SRC = {"type": "array", "items": {"type": "string"}}
_F = _obj({"value": _n("string"), "source": _SRC})  # value as printed + ids of the blocks it came from

HEADER_SCHEMA = _obj({
    "document_type": {"type": "string", "enum": DOC_TYPES},
    "language": _n("string"),
    **{k: _F for k in ["invoice_number", "invoice_date", "due_date", "purchase_order", "currency"]},
    "vendor": _obj({k: _F for k in PARTY_KEYS}),
    "customer": _obj({k: _F for k in PARTY_KEYS}),
    "subtotal": _F,
    "taxes": {"type": "array", "items": _obj({"label": _F, "rate": _F, "base": _F, "amount": _F})},
    **{k: _F for k in ["discount", "shipping", "total", "withholding_tax", "amount_paid", "amount_due",
                       "payment_terms", "payment_details", "notes"]},
})

ITEMS_SCHEMA = _obj({"line_items": {"type": "array", "items": _obj({
    **{k: _n("string") for k in ITEM_KEYS}, "source": _SRC})}})

_COMMON_RULES = """The document is given as text blocks tagged with ids like [p1-b3], tables like [p1-t1] whose rows are
numbered r0 (header row), r1, r2..., and page images. A table marked "(continues ...)" has no header of its
own: its r0 is a data row and its cells follow the columns listed.
Most invoices are Moroccan, from Moroccan or French suppliers, written in French (sometimes with Arabic or
English labels); amounts in dirhams (DH, DHS, MAD) or euros, printed like "1 250,00", "1.250,00" or "1,250.00".
Scans and photos may be tilted, creased, stained or low contrast: read digits carefully (450 is not 4500)
and check the rightmost columns (amount, tax) are not cut off.

Rules:
- Copy every value exactly as printed (keep currency symbols, spaces, commas and units, e.g. "1 250,50 €",
  "20 %", "15/03/2024"). Do not convert, compute or translate values.
- Use null for anything that is not printed or not readable. Never guess or invent values; never compute a
  value that is not printed (e.g. a due date from "Net 30").
- Ignore stamps, watermarks and handwritten notes ("PAID", "RECEIVED", "COPY", "PAYÉ", "REÇU", signatures)
  that overlap printed fields: they are never part of an invoice number, date or amount. A "PAID" stamp does
  not give amount_paid, and a "RECEIVED" date is not a due date.
- source: the ids where you read the value, e.g. ["p1-b3"], or a table row like ["p1-t1:r2"].
  For a value read only from a page image with no text block, use ["p2-image"]. Use [] when value is null."""

HEADER_PROMPT = f"""You extract invoice header and totals data.

{_COMMON_RULES}
- vendor is the party issuing the invoice ("fournisseur", "émetteur", "prestataire", usually the letterhead or
  the footer with the legal mentions); customer is the party billed ("client", "facturé à", "doit", "bill to").
- Moroccan identifiers, each in its own field, copied as printed:
  ice: "ICE" (Identifiant Commun de l'Entreprise, 15 digits); if_number: "IF" / "Identifiant fiscal";
  rc: "RC" / "Registre de commerce" (number and city, e.g. "123456 Casablanca"); patente: "Patente" /
  "Taxe professionnelle"; cnss: "CNSS" / "N° d'affiliation CNSS".
- French identifiers: tax_id: "SIRET" (14 digits) or "SIREN" (9 digits) / "RCS"; vat_number: "TVA
  intracommunautaire" / "N° TVA", e.g. FR12345678901. Other countries: company id in tax_id, VAT id in vat_number.
- These ids usually sit in the footer; the customer's ICE is often printed next to the client name.
- taxes: one entry per statutory tax line of the tax summary: TVA per rate (Morocco 20/14/10/7 %, France
  20/10/5,5/2,1 %), "Droit de timbre" (0,25 % on cash payments), or VAT/sales tax on foreign invoices: label,
  rate, base (taxable amount, "base HT"), amount. Never put discounts ("remise"), shipping ("frais de port",
  "transport"), withholding ("retenue à la source", "RAS"), deposits ("acompte"), subtotals or totals in taxes.
- shipping: shipping/freight/delivery charge ("Frais de port", "Livraison"). Copy it even when printed as
  0.00 / 0,00 € / FREE; null only when no shipping line is printed. discount: invoice-level discount
  ("Remise", "Discount").
- subtotal: total before tax ("Total HT", "Montant HT", "Net HT", "Subtotal"); total: amount including tax
  ("Total TTC", "Montant TTC", "Total"); amount_due: what remains to pay ("Net à payer", "Reste à payer",
  "Amount due"); amount_paid: "Acompte", "Déjà réglé", "Avance". withholding_tax: tax withheld at source
  ("Retenue à la source", "RAS", "Withholding tax"), never in taxes; total stays the TTC amount before it.
- language: ISO 639-1 code of the main language of the document ("fr", "en", "ar"), nothing else.
- invoice_number: "Facture N°", "N° de facture"; purchase_order: "Bon de commande", "BC N°", "Commande N°",
  "Marché N°"; due_date: "Échéance", "Date d'échéance", "Date limite de paiement"; payment_terms: "Mode de
  règlement", "Conditions de paiement" (e.g. "Chèque", "Virement", "Espèces", "60 jours fin de mois").
- notes: include the amount in words if printed ("Arrêtée la présente facture à la somme de ...").
- document_type: invoice ("facture"), receipt ("ticket", "reçu"), credit_note ("avoir"), quote ("devis",
  "facture proforma") or other ("bon de livraison", "bon de commande")."""

ITEMS_PROMPT = f"""You extract the line items (products/services billed) of an invoice.

{_COMMON_RULES}
- One entry per billed line, in document order. A description continuing on the next row belongs to the same item.
- Do not include subtotal, total, tax, discount-summary, shipping-summary or carried-forward rows.
- quantity: the quantity cell ("Qté", "Qty", "Hours"), e.g. "2" or "8 hrs"; unit: only a unit word
  ("hrs", "pcs", "jours") if printed. A number always goes in quantity, never in unit.
- reference: product code ("Réf.", "Code", "Article"); description: "Désignation", "Libellé";
  unit_price: price per unit ("PU HT", "Prix unitaire", "P.U"); unit: "U", "Unité", "Forfait", "Ens.", "H",
  "J", "m²", "ml", "Kg"...;
  discount: line discount as printed ("Remise", e.g. "10 %"); tax_rate: VAT rate of the line;
  amount: line total ("Montant HT", "Total", "Amount").
- If the document has no line items, return an empty list."""


# ---------------------------------------------------------------- normalization

_CURRENCY_SYMBOLS = {"€": "EUR", "EUR": "EUR", "EURO": "EUR", "EUROS": "EUR", "£": "GBP", "GBP": "GBP",
                     "$": "USD", "US$": "USD", "USD": "USD", "¥": "JPY", "₹": "INR", "CHF": "CHF",
                     "DH": "MAD", "DHS": "MAD", "MAD": "MAD", "د.م": "MAD", "DIRHAM": "MAD", "DIRHAMS": "MAD",
                     "FCFA": "XOF", "CFA": "XOF", "R$": "BRL", "C$": "CAD", "CA$": "CAD", "A$": "AUD"}


_LANGS = {"fr": ("fr", "french", "français", "francais", "française"), "en": ("en", "english", "anglais"),
          "ar": ("ar", "arabic", "arabe", "عربي", "العربية"), "es": ("es", "spanish", "español", "espagnol"),
          "de": ("de", "german", "deutsch", "allemand"), "it": ("it", "italian", "italiano", "italien"),
          "nl": ("nl", "dutch", "nederlands", "néerlandais"), "pt": ("pt", "portuguese", "português", "portugais")}


def language_code(v) -> str | None:
    """'French (with Arabic labels)' / 'Français' / 'fr-FR' -> 'fr'. The first language named wins."""
    s = clean_text(v)
    if not s:
        return None
    low = s.lower()
    m = re.match(r"^([a-z]{2})(?:[-_][a-z]{2})?$", low)
    if m:
        return m.group(1)
    best = None
    for code, names in _LANGS.items():
        for n in names:
            hit = re.search(rf"(?<![a-zà-ÿ]){re.escape(n)}(?![a-zà-ÿ])", low) if len(n) > 2 else None
            if hit and (best is None or hit.start() < best[0]):
                best = (hit.start(), code)
    return best[1] if best else low[:2] if re.fullmatch(r"[a-z]{2,3}", low) else None


def to_number(v, lang: str | None = None):
    """'1 250,50 €' / '1,234.50' / '20 %' / '(12.00)' -> number; unparseable -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    raw = str(v).strip()
    negative = raw.startswith("(") and raw.endswith(")") or bool(re.match(r"^-|^−", raw)) or raw.endswith("-")
    s = re.sub(r"[^\d,.]", "", raw)
    if not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        # One comma = decimal point ("12,50"), except English "1,234" (thousands); French is always decimal.
        if s.count(",") == 1 and (len(tail) != 3 or (lang or "").startswith("fr")):
            s = f"{head}.{tail}"
        else:
            s = s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")  # 1.250.000
    elif "." in s and (lang or "").startswith("fr") and re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", s):
        s = s.replace(".", "")  # French thousands separator: 12.500
    try:
        f = float(s)
    except ValueError:
        return None
    f = -f if negative else f
    return int(f) if f.is_integer() and "." not in s else round(f, 6)


def currency_code(v) -> str | None:
    if v is None:
        return None
    s = re.sub(r"[\s.]", "", str(v).strip().upper())   # "DHS", "Dhs.", "D.H" -> MAD
    known = _CURRENCY_SYMBOLS.get(s) or _CURRENCY_SYMBOLS.get(str(v).strip())
    if known:
        return known
    return s if re.fullmatch(r"[A-Z]{3}", s) else None


def currency_in_text(text: str | None) -> str | None:
    """Currency implied by a printed amount ('1 250,50 €' -> EUR)."""
    if not text:
        return None
    t = str(text).upper()
    for sym in sorted(_CURRENCY_SYMBOLS, key=len, reverse=True):
        if sym in ("$",):
            continue
        if re.search(r"(?<![A-Z])" + re.escape(sym) + r"(?![A-Z])", t):
            return _CURRENCY_SYMBOLS[sym]
    return "USD" if "$" in t else None


_MONTHS = {
    "janvier": 1, "janv": 1, "jan": 1, "january": 1, "février": 2, "fevrier": 2, "févr": 2, "fevr": 2,
    "fév": 2, "fev": 2, "feb": 2, "february": 2, "mars": 3, "mar": 3, "march": 3, "avril": 4, "avr": 4,
    "apr": 4, "april": 4, "mai": 5, "may": 5, "juin": 6, "jun": 6, "june": 6, "juillet": 7, "juil": 7,
    "jul": 7, "july": 7, "août": 8, "aout": 8, "aug": 8, "august": 8, "septembre": 9, "sept": 9, "sep": 9,
    "september": 9, "octobre": 10, "oct": 10, "october": 10, "novembre": 11, "nov": 11, "november": 11,
    "décembre": 12, "decembre": 12, "déc": 12, "dec": 12, "december": 12,
}


def _mk(y: int, m: int, d: int) -> str | None:
    if y < 100:
        y += 2000 if y < 70 else 1900
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def to_rate(v, lang: str | None = None):
    """VAT rate as a percentage: '20 %' -> 20, and '0,20' (printed as a fraction) -> 20.
    No VAT rate is below 1 %, so 0 < x < 1 without a '%' sign means a fraction."""
    n = to_number(v, lang)
    # Only text as printed can be a fraction: numbers were already converted once (0.25 % stays 0.25).
    if n is not None and 0 < n < 1 and isinstance(v, str) and "%" not in v:
        n = round(n * 100, 4)
        n = int(n) if float(n).is_integer() else n
    return n


def parse_date(v, lang: str | None = None, month_first: bool = False) -> str | None:
    """French/English printed date -> ISO 8601. Numeric dates are day-first unless month_first
    (US-style English invoices) or the first number can't be a day."""
    if v is None:
        return None
    s = str(v).strip().lower()
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a > 12:
            return _mk(y, b, a)
        if b > 12:
            return _mk(y, a, b)
        return _mk(y, a, b) if month_first else _mk(y, b, a)
    s2 = re.sub(r"[,./\-]", " ", s.replace("1er", "1"))   # 15 mars 2024, 05-May-2026, 5/Jan/2026
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-zéûô]+)\s+(\d{2,4})", s2)  # 15 mars 2024 / 15th March 2024
    if m and m.group(2) in _MONTHS:
        return _mk(int(m.group(3)), _MONTHS[m.group(2)], int(m.group(1)))
    m = re.search(r"([a-zéûô]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{2,4})", s2)  # March 15, 2024
    if m and m.group(1) in _MONTHS:
        return _mk(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))
    return None


_NULL_WORDS = {"null", "none", "n/a", "nan", "undefined"}


def clean_text(v) -> str | None:
    if v is None:
        return None
    s = str(v)
    s = re.sub(r"(?<=\w)­(?=\w)", "-", s).replace("­", "")   # soft hyphen: BC­9364 -> BC-9364
    s = re.sub(r"\s+", " ", s).strip()
    return None if not s or s.lower() in _NULL_WORDS else s


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def normalize(data: dict) -> dict:
    """Coerce any (possibly hand-edited or legacy) invoice JSON to the INVOICE_SCHEMA shape."""
    d = data if isinstance(data, dict) else {}
    out = {}
    for key in FIELD_ORDER:
        v = d.get(key)
        if key in ("vendor", "customer"):
            v = v if isinstance(v, dict) else {}
            v = {k: clean_text(v.get(k)) for k in PARTY_KEYS}
            if not v["ice"] and re.fullmatch(r"\d{15}", re.sub(r"\D", "", v["tax_id"] or "x")):
                v["ice"], v["tax_id"] = v["tax_id"], None   # legacy: ICE was stored in tax_id
        elif key == "line_items":
            items = v if isinstance(v, list) else []
            v = []
            for it in items:
                if not isinstance(it, dict) or all(_empty(x) for x in it.values()):
                    continue
                it = {**it, "reference": it.get("reference", it.get("sku"))}  # legacy key
                v.append({k: (to_rate(it.get(k)) if k == "tax_rate" else
                              to_number(it.get(k)) if k in ITEM_NUMBERS else clean_text(it.get(k)))
                          for k in ITEM_KEYS})
        elif key == "taxes":
            taxes = v if isinstance(v, list) else []
            v = [{"label": clean_text(t.get("label")) or "Tax", "rate": to_rate(t.get("rate")),
                  "base": to_number(t.get("base")), "amount": to_number(t.get("amount"))}
                 for t in taxes if isinstance(t, dict) and any(not _empty(x) for x in t.values())]
        elif key in MONEY_FIELDS:
            v = to_number(v)
            if key == "withholding_tax" and v is not None:
                v = abs(v)   # printed as -2 550,00 or 2 550,00; always deducted
        elif key == "currency":
            v = currency_code(v) or clean_text(v)
        elif key == "document_type":
            v = v if v in DOC_TYPES else ("other" if v else "invoice")
        else:
            v = clean_text(v)
        out[key] = v
    return out


# ---------------------------------------------------------------- flatten / paths (review + corrections)

def flatten(data: dict, prefix: str = "") -> dict:
    """{'vendor': {'name': 'X'}, 'line_items': [{'amount': 1}]} -> {'vendor.name': 'X', 'line_items[0].amount': 1}"""
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else k))
    elif isinstance(data, list):
        if not data:
            out[prefix] = []
        for i, v in enumerate(data):
            out.update(flatten(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = data
    return out


def diff(before: dict, after: dict) -> list[dict]:
    a, b = flatten(before or {}), flatten(after or {})
    rows = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) != b.get(path):
            rows.append({"field": path, "model_value": a.get(path), "corrected_value": b.get(path)})
    return rows
