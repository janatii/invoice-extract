"""Invoice JSON schema and extraction prompt shared by all providers."""


def _n(t: str) -> dict:
    """Nullable scalar."""
    return {"anyOf": [{"type": t}, {"type": "null"}]}


_PARTY = {
    "type": "object",
    "properties": {
        "name": _n("string"),
        "address": _n("string"),
        "tax_id": _n("string"),
        "email": _n("string"),
        "phone": _n("string"),
    },
    "required": ["name", "address", "tax_id", "email", "phone"],
    "additionalProperties": False,
}

_LINE_ITEM = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "sku": _n("string"),
        "quantity": _n("number"),
        "unit": _n("string"),
        "unit_price": _n("number"),
        "tax_rate": _n("number"),
        "amount": _n("number"),
    },
    "required": ["description", "sku", "quantity", "unit", "unit_price", "tax_rate", "amount"],
    "additionalProperties": False,
}

_TAX = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "rate": _n("number"),
        "amount": _n("number"),
    },
    "required": ["label", "rate", "amount"],
    "additionalProperties": False,
}

INVOICE_SCHEMA = {
    "type": "object",
    "properties": {
        "document_type": {"type": "string", "enum": ["invoice", "receipt", "credit_note", "quote", "other"]},
        "invoice_number": _n("string"),
        "invoice_date": _n("string"),
        "due_date": _n("string"),
        "purchase_order": _n("string"),
        "currency": _n("string"),
        "vendor": _PARTY,
        "customer": _PARTY,
        "line_items": {"type": "array", "items": _LINE_ITEM},
        "subtotal": _n("number"),
        "taxes": {"type": "array", "items": _TAX},
        "discount": _n("number"),
        "shipping": _n("number"),
        "total": _n("number"),
        "amount_paid": _n("number"),
        "amount_due": _n("number"),
        "payment_terms": _n("string"),
        "payment_details": _n("string"),
        "notes": _n("string"),
        "language": _n("string"),
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    },
    "required": [
        "document_type", "invoice_number", "invoice_date", "due_date", "purchase_order", "currency",
        "vendor", "customer", "line_items", "subtotal", "taxes", "discount", "shipping", "total",
        "amount_paid", "amount_due", "payment_terms", "payment_details", "notes", "language", "confidence",
    ],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You extract structured data from images of invoices and receipts.

Return a single JSON object that matches the provided schema, and nothing else.

Rules:
- Copy values as printed; do not invent data. Use null for anything not present or unreadable.
- Dates: ISO 8601 (YYYY-MM-DD) when the date is unambiguous; otherwise copy it as printed.
- Money and quantities: plain numbers (no currency symbols or thousands separators; use '.' as the decimal point).
- currency: ISO 4217 code (e.g. USD, EUR, MAD) inferred from symbols or text.
- tax_rate / rate: percentage as a number (20 for 20%).
- vendor is the party issuing the invoice; customer is the party billed.
- line_items: one entry per printed line, in order.
- language: ISO 639-1 code of the document's main language.
- confidence: your overall confidence that the extracted values are correct (low if the image is blurry, cropped or not an invoice)."""

USER_PROMPT = "Extract the invoice data from this image."


# ---------------------------------------------------------------- NuExtract 2.0
# NuExtract takes a template (field -> type) instead of a JSON schema. Types: "verbatim-string"
# (copied as printed), "string" (may be normalized), "number", "integer", "date-time" (ISO),
# a list of options = enum, [ {...} ] = array of objects. Missing values come back null / [].
_NX_PARTY = {"name": "verbatim-string", "address": "verbatim-string", "tax_id": "verbatim-string",
             "email": "verbatim-string", "phone": "verbatim-string"}

NUEXTRACT_TEMPLATE = {
    "document_type": ["invoice", "receipt", "credit_note", "quote", "other"],
    "invoice_number": "verbatim-string",
    "invoice_date": "date-time",
    "due_date": "date-time",
    "purchase_order": "verbatim-string",
    "currency": "string",
    "vendor": _NX_PARTY,
    "customer": _NX_PARTY,
    "line_items": [{"description": "verbatim-string", "sku": "verbatim-string", "quantity": "number",
                    "unit": "verbatim-string", "unit_price": "number", "tax_rate": "number",
                    "amount": "number"}],
    "subtotal": "number",
    "taxes": [{"label": "verbatim-string", "rate": "number", "amount": "number"}],
    "discount": "number",
    "shipping": "number",
    "total": "number",
    "amount_paid": "number",
    "amount_due": "number",
    "payment_terms": "verbatim-string",
    "payment_details": "verbatim-string",
    "notes": "verbatim-string",
    "language": "string",
}


# ---------------------------------------------------------------- normalization & multi-page merge
import re  # noqa: E402

_NUMBER_FIELDS = {"subtotal", "discount", "shipping", "total", "amount_paid", "amount_due"}
_ITEM_NUMBERS = {"quantity", "unit_price", "tax_rate", "amount"}
_TAX_NUMBERS = {"rate", "amount"}
_PARTY_KEYS = list(_PARTY["properties"])
_CURRENCY_SYMBOLS = {"€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR", "$": "USD", "US$": "USD",
                     "DH": "MAD", "DHS": "MAD", "DIRHAM": "MAD", "DIRHAMS": "MAD", "CHF": "CHF",
                     "FCFA": "XOF", "CFA": "XOF", "R$": "BRL", "C$": "CAD", "A$": "AUD"}


def to_number(v):
    """'1 234,50 €' / '1,234.50' / '20%' -> float; anything unparseable -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    s = re.sub(r"[^\d,.\-]", "", str(v))
    if not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else s.replace(",", "")
    try:
        f = float(s)
    except ValueError:
        return None
    return int(f) if f.is_integer() and "." not in s else f


def _currency(v):
    if not v:
        return None
    s = str(v).strip().upper()
    if re.fullmatch(r"[A-Z]{3}", s):
        return s
    return _CURRENCY_SYMBOLS.get(s) or _CURRENCY_SYMBOLS.get(str(v).strip()) or s


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _party(v) -> dict:
    v = v if isinstance(v, dict) else {}
    return {k: (v.get(k) if not _empty(v.get(k)) else None) for k in _PARTY_KEYS}


def _line_item(it: dict) -> dict:
    item = {**{k: (None if _empty(it.get(k)) else it.get(k)) for k in _LINE_ITEM["properties"]},
            **{k: to_number(it.get(k)) for k in _ITEM_NUMBERS},
            "description": str(it.get("description") or "")}
    # Small models sometimes copy the quantity (or a number) into `unit`; a unit is a word.
    if item["unit"] is not None and to_number(item["unit"]) is not None and not re.search(r"[A-Za-z]", str(item["unit"])):
        item["unit"] = None
    return item


def normalize(data: dict) -> dict:
    """Coerce any provider's output to the INVOICE_SCHEMA shape (all keys present, numbers numeric)."""
    d = data if isinstance(data, dict) else {}
    out = {}
    for key in INVOICE_SCHEMA["properties"]:
        v = d.get(key)
        if key in ("vendor", "customer"):
            v = _party(v)
        elif key == "line_items":
            items = v if isinstance(v, list) else []
            v = [_line_item(it) for it in items if isinstance(it, dict) and any(not _empty(x) for x in it.values())]
        elif key == "taxes":
            taxes = v if isinstance(v, list) else []
            v = [{"label": str(t.get("label") or "Tax"), **{k: to_number(t.get(k)) for k in _TAX_NUMBERS}}
                 for t in taxes if isinstance(t, dict) and any(not _empty(x) for x in t.values())]
        elif key in _NUMBER_FIELDS:
            v = to_number(v)
        elif key == "currency":
            v = _currency(v)
        elif key == "document_type":
            v = v if v in INVOICE_SCHEMA["properties"]["document_type"]["enum"] else (None if v is None else "other")
        elif key == "confidence":
            v = v if v in ("high", "medium", "low") else None
        else:
            v = None if _empty(v) else v
        out[key] = v
    return out


# Totals and the tax summary usually sit on the last page; header fields on the first.
_LAST_WINS = {"subtotal", "taxes", "discount", "shipping", "total", "amount_paid", "amount_due"}


def merge_pages(results: list[dict]) -> dict:
    """Combine per-page extractions of one multi-page invoice."""
    results = [normalize(r) for r in results]
    if len(results) == 1:
        return results[0]
    out = {}
    for key in INVOICE_SCHEMA["properties"]:
        vals = [r[key] for r in results]
        if key == "line_items":
            out[key] = [it for v in vals for it in v]
        elif key in ("vendor", "customer"):
            out[key] = {k: next((v[k] for v in vals if not _empty(v[k])), None) for k in _PARTY_KEYS}
        elif key == "currency":
            # Trust the page that carries the total ("TOTAL (MAD)"); other pages may only guess.
            with_total = [r["currency"] for r in results if r["total"] is not None and r["currency"]]
            out[key] = with_total[-1] if with_total else next((v for v in vals if not _empty(v)), None)
        elif key in _LAST_WINS:
            out[key] = next((v for v in reversed(vals) if not _empty(v)), [] if key == "taxes" else None)
        else:
            out[key] = next((v for v in vals if not _empty(v)), None)
    return out
