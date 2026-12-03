"""Stage 4b, deterministic repairs of the model output, run between extraction and verification.

The model reads; these rules fix known structural slips without inventing values. A repair only uses
what is printed (the model's own original strings, or text found in the document), keeps the printed
original in `sources`, and is reported as an issue so the reviewer sees what changed:

    quantity/unit shift   "8 hrs" or "2" landed in unit with quantity null -> quantity 8, unit "hr"
    quantity from row     quantity missing, but the cited row prints n with n x unit_price = amount
    taxes[] pollution     only statutory taxes stay; shipping/freight and discount lines move to their
                          fields; subtotal/total/other lines are dropped
    explicit 0 shipping   "Shipping: $0.00" / "FREE" printed but left null -> 0 (null when not printed)
    stamps                PAID / RECEIVED / COPY... glued to invoice_number, purchase_order; a due date
                          read from a RECEIVED stamp is cleared
    unsupported values    optional fields (due_date, purchase_order, tax ids) that appear nowhere in the
                          document text are cleared instead of being kept as likely hallucinations
"""
import copy
import re

from . import layout
from .schema import clean_text, to_number

# ---------------------------------------------------------------- quantity / unit

UNIT_ALIASES = {
    "hr": ["h", "hr", "hrs", "hour", "hours", "heure", "heures", "hre", "hres"],
    "day": ["day", "days", "j", "jour", "jours", "jr", "jrs"],
    "month": ["mo", "mth", "month", "months", "mois"],
    "pc": ["pc", "pcs", "pce", "pces", "piece", "pieces", "pièce", "pièces"],
    "unit": ["u", "un", "unit", "units", "unité", "unités", "unite", "unites", "ea", "each"],
    "kg": ["kg", "kgs", "kilo", "kilos"],
    "l": ["l", "lt", "litre", "litres", "liter", "liters"],
    "m2": ["m2", "m²", "sqm"],
    "set": ["set", "sets", "lot", "lots"],
}
_UNIT = {alias: canon for canon, aliases in UNIT_ALIASES.items() for alias in aliases}
_NUM = r"[-+]?\d+(?:[.,]\d+)?"


def normalize_unit(u: str | None) -> str | None:
    """'hrs' -> 'hr', 'Pcs.' -> 'pc'; unknown units are kept as printed (trimmed)."""
    u = clean_text(u)
    if not u:
        return None
    key = u.lower().rstrip(".").strip()
    return _UNIT.get(key, u)


def split_quantity(text: str | None) -> tuple[str | None, str | None]:
    """'8 hrs' -> ('8', 'hrs'), '2' -> ('2', None), 'hrs' -> (None, 'hrs'), '2x' -> ('2', None).
    Anything else (several numbers, numbers inside words) -> (None, None): left alone."""
    t = clean_text(text)
    if not t:
        return None, None
    t = re.sub(r"^[x×]\s*|\s*[x×]$", "", t, flags=re.I)
    m = re.fullmatch(rf"({_NUM})\s*([^\d\s][^\d]*)?", t)
    if m:
        return m.group(1), clean_text(m.group(2))
    if not re.search(r"\d", t):
        return None, t
    return None, None


def _fix_item(item: dict, orig: dict, lang: str | None) -> str | None:
    """Mutates item; returns a description of the repair, or None."""
    q_num, q_unit = split_quantity(orig.get("quantity"))
    u_num, u_unit = split_quantity(orig.get("unit"))
    before = (item.get("quantity"), item.get("unit"))
    if q_num is not None:
        qty, unit = q_num, q_unit or u_unit
    elif u_num is not None and (not clean_text(orig.get("quantity")) or (q_unit and not u_unit)):
        qty, unit = u_num, u_unit or q_unit          # quantity printed in the unit column
    else:                                            # nothing to move; keep what normalization read
        qty, unit = before[0], u_unit or q_unit or before[1]
    item["quantity"] = to_number(qty, lang) if isinstance(qty, str) else qty
    item["unit"] = normalize_unit(unit)
    if (item["quantity"], item["unit"]) == before:
        return None
    return f"quantity/unit {orig.get('quantity')!r}/{orig.get('unit')!r} -> {item['quantity']}/{item['unit']!r}"


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.011, abs(b) * 0.002)


def _quantity_from_row(item: dict, src: dict, lang: str | None):
    """Quantity missing: find n in the cited row text with n x unit_price = amount."""
    p, a = item.get("unit_price"), item.get("amount")
    if not isinstance(p, (int, float)) or not isinstance(a, (int, float)) or not p:
        return None
    text = " ".join(e.get("text") or "" for e in src.get("evidence") or [])
    for cell in re.split(r"\s*\|\s*", text):
        n = to_number(cell, lang) if re.fullmatch(rf"{_NUM}\s*[^\d|]{{0,8}}", cell.strip()) else None
        if isinstance(n, (int, float)) and n > 0 and not _close(n, p) and not _close(n, a) and _close(n * p, a):
            return n
    return None


def _unglue_quantity(item: dict) -> str | None:
    """Quantity and unit price printed in one cell ("1 5 000,00") read as one number (15 000): when
    q x p doesn't give the amount but q x (p without its leading q digits) does, split them."""
    q, p, a, rate = item.get("quantity"), item.get("unit_price"), item.get("amount"), item.get("tax_rate") or 0
    if not all(isinstance(x, (int, float)) and x > 0 for x in (q, p, a)) or not float(q).is_integer():
        return None
    ok = lambda price: any(_close(q * price * f, a) for f in (1, 1 + rate / 100))  # noqa: E731
    if ok(p):
        return None
    qs, whole = str(int(q)), f"{p:.2f}"
    digits, cents = whole.split(".")
    if not digits.startswith(qs) or len(digits) <= len(qs):
        return None
    rest = float(digits[len(qs):] + "." + cents)
    if rest > 0 and ok(rest):
        item["unit_price"] = int(rest) if rest.is_integer() else rest
        return f"unit price {p:g} -> {rest:g} (quantity {qs} was glued to it)"
    return None


# ---------------------------------------------------------------- blank templates / placeholders

_PLACEHOLDER = re.compile(
    r"^\s*(?:[xX#*_.\-]\s*){3,}$"                                    # XXXX, xxx, ----, ____
    r"|^\s*(?:jj|dd)\s*[/.\-]\s*mm\s*[/.\-]\s*(?:aaaa|yyyy|aa|yy)\s*$"  # jj/mm/aaaa, dd/mm/yyyy
    r"|^\s*mm\s*[/.\-]\s*(?:jj|dd)\s*[/.\-]\s*(?:aaaa|yyyy)\s*$"
    r"|^\s*(?:nom\s+de\s+(?:la\s+soci[ée]t[ée]|l['’]entreprise)|nom\s+et\s+pr[ée]nom\b.*|raison\s+sociale"
    r"|votre\s+(?:soci[ée]t[ée]|entreprise|nom)|company\s+name|your\s+(?:company|name)|client\s+name"
    r"|customer\s+name|logo|lorem\s+ipsum.*)\s*$", re.I)
_LABEL_ONLY = re.compile(r"[^\W\d_][\w°'’ .()/-]*?\s*:", re.U)


def is_placeholder(v) -> bool:
    if not isinstance(v, str) or not v.strip():
        return False
    if _PLACEHOLDER.match(v):
        return True
    rest = _LABEL_ONLY.sub("", v)     # "Adresse : Ville : Tél :" is labels with nothing filled in
    return ":" in v and not re.sub(r"[\s,;•|]+", "", rest)


def clear_placeholders(data: dict, sources: dict) -> list[dict]:
    """Template text left in place of values ("XXXX", "jj/mm/aaaa", "Nom de la société", "Adresse :
    Ville :") is cleared; with several of them the document is reported as a blank template."""
    found = []
    paths = ([k for k in ("invoice_number", "purchase_order", "payment_terms", "payment_details", "notes",
                          "invoice_date", "due_date")]
             + [f"{p}.{k}" for p in ("vendor", "customer") for k in (data.get(p) or {})])
    for path in paths:
        party, _, key = path.rpartition(".")
        holder = data.get(party) if party else data
        if not isinstance(holder, dict):
            continue
        src = sources.get(path) or {}
        orig = src.get("original_value")
        value = holder.get(key)
        if is_placeholder(value) or (value is None and is_placeholder(orig)):
            found.append((path, orig if orig is not None else value))
            holder[key] = None
            if src:
                src["normalized_value"] = None
                src.setdefault("repairs", []).append("template placeholder cleared")
    if not found:
        return []
    shown = ", ".join(f"{p} '{v}'" for p, v in found[:6])
    issues = [{"code": "placeholder_cleared", "severity": "warning", "fields": [p for p, _ in found],
               "message": f"Template placeholders, not values; cleared: {shown}"}]
    if len(found) >= 3:
        issues.append({"code": "blank_template", "severity": "error", "fields": [],
                       "message": "This looks like a blank invoice template (unfilled placeholders), not a real invoice"})
    return issues


_NUMERIC_COLS = ("quantity", "unit_price", "amount")


def _no_numbers(it: dict, orig: dict) -> bool:
    return all(it.get(k) is None and not clean_text(orig.get(k)) for k in _NUMERIC_COLS)


def _join(a: str | None, b: str | None, sep: str) -> str | None:
    a, b = clean_text(a), clean_text(b)
    if not a or not b:
        return a or b
    return a + b if a.endswith(("-", "/")) else a + sep + b


def merge_continuation_rows(data: dict, sources: dict) -> list[dict]:
    """A row with no quantity, unit price or amount after a real item is the wrapped second line of that
    item ("AUD-FISC-" / "Q4", a subtitle): fold its reference and description into the item above."""
    items = data.get("line_items") or []
    if len(items) < 2:
        return []
    old_src = {i: sources.get(f"line_items[{i}]") or {} for i in range(len(items))}
    kept, kept_src, issues = [], [], []
    for i, it in enumerate(items):
        src = old_src[i]
        orig = src.get("original_value") if isinstance(src.get("original_value"), dict) else {}
        if kept and _no_numbers(it, orig) and (it.get("reference") or it.get("description")):
            prev, psrc = kept[-1], kept_src[-1]
            prev["reference"] = _join(prev.get("reference"), it.get("reference"), " ")
            prev["description"] = _join(prev.get("description"), it.get("description"), " — ")
            psrc.setdefault("evidence", []).extend(src.get("evidence") or [])
            psrc.setdefault("cited", []).extend(src.get("cited") or [])
            psrc.setdefault("repairs", []).append(f"merged wrapped row {i + 1}")
            psrc["normalized_value"] = dict(prev)
            issues.append({"code": "merged_continuation_row", "severity": "info",
                           "fields": [f"line_items[{len(kept) - 1}]"],
                           "message": f"Row {i + 1} had no quantity, price or amount: merged into line {len(kept)}"})
            continue
        kept.append(it)
        kept_src.append(src)
    if issues:
        for k in [k for k in sources if k.startswith("line_items[")]:
            del sources[k]
        for i, s in enumerate(kept_src):
            if s:
                sources[f"line_items[{i}]"] = s
        data["line_items"] = kept
    return issues


def fix_line_items(data: dict, sources: dict, lang: str | None) -> list[dict]:
    issues = []
    for i, it in enumerate(data.get("line_items") or []):
        src = sources.get(f"line_items[{i}]") or {}
        orig = src.get("original_value") if isinstance(src.get("original_value"), dict) else {}
        msg = _fix_item(it, orig, lang)
        if it.get("quantity") is None:
            n = _quantity_from_row(it, src, lang)
            if n is not None:
                it["quantity"] = n
                msg = f"quantity {n} read from the row (× unit price = amount)"
        unglued = _unglue_quantity(it)
        if unglued:
            msg = unglued
        if msg:
            src.setdefault("repairs", []).append(msg)
            src["normalized_value"] = dict(it)
            issues.append({"code": "repaired_quantity_unit", "severity": "info", "fields": [f"line_items[{i}]"],
                           "message": f"Line {i + 1}: {msg}"})
    return issues


# ---------------------------------------------------------------- taxes / shipping / discount

_TAX = re.compile(r"\b(t\.?v\.?a|vat|tax(e|es)?|gst|hst|pst|qst|tps|tvq|iva|mwst|ust|igst|cgst|sgst|"
                  r"sales\s+tax|excise|accises?|droits?\s+de\s+timbre)\b", re.I)
_SHIP = re.compile(r"\b(shipping|freight|delivery|carriage|postage|s\s*&\s*h|handling|frais\s+de\s+port|port|portes|"
                   r"env[íi]o|gastos\s+de\s+env[íi]o|versand(?:kosten)?|lieferung|"
                   r"livraison|transport|exp[ée]dition|fret)\b", re.I)
_DISC = re.compile(r"\b(discount|remise|rabais|ristourne|escompte|r[ée]duction|promo(tion)?|coupon|rebate)\b", re.I)
_WITHHOLD = re.compile(r"\b(retenue\s+(?:à|a)\s+la\s+source|retenue|r\.?a\.?s|withholding|withheld|"
                       r"pr[ée]compte)\b|اقتطاع|حجز\s+في\s+المنبع", re.I)
_SUMMARY = re.compile(r"\b(sub-?\s?total|total|net|balance|amount\s+due|montant|deposit|acompte|paid|pay[ée]|"
                      r"solde|reste)\b", re.I)


def classify_summary_line(label: str | None, has_rate: bool) -> str:
    """-> withholding | tax | shipping | discount | summary | other"""
    s = label or ""
    if _WITHHOLD.search(s):
        return "withholding"
    if _TAX.search(s) or re.search(r"zero[- ]rated|exempt|exon[ée]r", s, re.I):
        return "tax"
    if _SHIP.search(s):
        return "shipping"
    if _DISC.search(s):
        return "discount"
    if _SUMMARY.search(s):
        return "summary"
    return "tax" if has_rate else "other"   # a rated line ("Sales | 8.25 %", "Intra-EU zero-rated") is a tax


def _move(data: dict, sources: dict, field: str, value, src: dict | None, label: str, issues: list):
    value = abs(value) if isinstance(value, (int, float)) else value
    if value is None:
        return
    if data.get(field) is None:
        data[field] = value
        sources[field] = {**copy.deepcopy(src or {}), "normalized_value": value, "moved_from_taxes": label}
        issues.append({"code": f"{field}_from_taxes", "severity": "info", "fields": [field],
                       "message": f"'{label}' was listed as a tax; moved to {field} ({value:g})"})
    elif not _close(data[field], value):
        issues.append({"code": f"{field}_conflict", "severity": "warning", "fields": [field],
                       "message": f"'{label}' ({value:g}) was listed as a tax and differs from {field} {data[field]:g}"})


def clean_taxes(data: dict, sources: dict) -> list[dict]:
    issues, kept = [], []
    for i, t in enumerate(data.get("taxes") or []):
        label = (sources.get(f"taxes[{i}].label") or {}).get("original_value") or t.get("label")
        if label == "Tax" and not (sources.get(f"taxes[{i}].label") or {}).get("original_value"):
            label = ""   # placeholder added by normalize()
        kind = classify_summary_line(label, t.get("rate") is not None)
        amount_src = sources.get(f"taxes[{i}].amount")
        if kind == "tax":
            kept.append(i)
        elif kind == "withholding":
            _move(data, sources, "withholding_tax", t.get("amount"), amount_src, label, issues)
        elif kind in ("shipping", "discount"):
            _move(data, sources, kind, t.get("amount") if t.get("amount") is not None else t.get("base"),
                  amount_src, label, issues)
        else:
            issues.append({"code": "taxes_non_statutory", "severity": "warning" if kind == "other" else "info",
                           "fields": ["taxes"],
                           "message": f"Removed '{label}' from taxes: not a statutory tax"
                                      + (f" (amount {t['amount']:g})" if isinstance(t.get("amount"), (int, float)) else "")})
    if len(kept) != len(data.get("taxes") or []):
        old = data.get("taxes") or []
        moved = {}
        for new, oldi in enumerate(kept):
            for k in ("label", "rate", "base", "amount"):
                if f"taxes[{oldi}].{k}" in sources:
                    moved[f"taxes[{new}].{k}"] = sources[f"taxes[{oldi}].{k}"]
        for k in [k for k in sources if k.startswith("taxes[")]:
            del sources[k]
        sources.update(moved)
        data["taxes"] = [old[i] for i in kept]
    return issues


_CUR = r"(?:[$€£]|EUR|USD|GBP|CHF|MAD|DHS?|CAD)"
_AMOUNT = (rf"(?:{_CUR}\s*)?\(?-?\d{{1,3}}(?:[ .,\u202f\u00a0]?\d{{3}})*[.,]\d{{2}}(?![\d.,/])\)?(?:\s*{_CUR})?"
           rf"|{_CUR}\s*\d+(?![\d.,/])|\d+\s*{_CUR}")
_SHIP_AMOUNT = re.compile(rf"{_SHIP.pattern}[^|:\d\n]{{0,25}}?[:|\-–]?\s*(?P<amt>{_AMOUNT}|free|gratuite?|offerte?)", re.I)


def shipping_from_text(document: dict, lang: str | None) -> tuple[float | None, dict | None]:
    """Shipping printed in the totals area ("Shipping: $0.00", "Frais de port | 0,00 €", "Livraison offerte").
    Text blocks and short table rows only: a line-item table row is not a shipping summary."""
    for pg in reversed(document.get("pages", [])):
        for b in pg.get("blocks", []):
            if b["type"] == "table":
                lines = [(" | ".join(r), r_i) for r_i, r in enumerate(b.get("rows") or [])
                         if sum(bool(c.strip()) for c in r) <= 3]
            else:
                lines = [(b.get("text") or "", None)]
            for text, row in lines:
                m = _SHIP_AMOUNT.search(text)
                if not m:
                    continue
                printed = m.group("amt")
                value = 0 if re.fullmatch(r"free|gratuite?|offerte?", printed, re.I) else to_number(printed, lang)
                if value is None:
                    continue
                ev = {"page": pg["page"], "block": b["id"], "bbox": b.get("bbox"), "text": text}
                if row is not None:
                    ev["row"] = row
                return abs(value), {"original_value": printed.strip(), "normalized_value": abs(value),
                                    "evidence": [ev], "cited": [b["id"]], "recovered_from_text": True}
    return None, None


_TIMBRE_LABEL = re.compile(r"droits?\s+de\s+timbre|timbre\s+fiscal", re.I)
_AMOUNT_RE = re.compile(_AMOUNT, re.I)


def stamp_duty_from_text(data: dict, sources: dict, document: dict, lang: str | None) -> list[dict]:
    """Droit de timbre printed in the totals ("Droit de Timbre Fiscal (0,25%) | 59,15 DH") but missing
    from taxes: add it, so the total adds up and the reviewer sees it."""
    taxes = data.setdefault("taxes", [])
    if any(re.search(r"timbre", t.get("label") or "", re.I) for t in taxes):
        return []
    for pg in reversed(document.get("pages", [])):
        for b in pg.get("blocks", []):
            if b["type"] == "table":
                lines = [(" | ".join(r), r_i) for r_i, r in enumerate(b.get("rows") or [])
                         if sum(bool(c.strip()) for c in r) <= 3]
            else:
                lines = [(b.get("text") or "", None)]
            for text, row in lines:
                m = _TIMBRE_LABEL.search(text)
                if not m:
                    continue
                rest = text[m.start():]
                amounts = [a for a in _AMOUNT_RE.finditer(rest) if not re.match(r"\s*%", rest[a.end():])]
                amount = to_number(amounts[-1].group(0), lang) if amounts else None
                if not amount:
                    continue
                printed = amounts[-1].group(0).strip()
                label = clean_text(rest[:amounts[-1].start()].strip(" |:-–"))
                rate_m = re.search(r"(\d+(?:[.,]\d+)?)\s*%", label)
                rate = to_number(rate_m.group(1), lang) if rate_m else None
                i = len(taxes)
                taxes.append({"label": label, "rate": rate, "base": None, "amount": abs(amount)})
                ev = {"page": pg["page"], "block": b["id"], "bbox": b.get("bbox"), "text": text}
                if row is not None:
                    ev["row"] = row
                for k, orig, val in (("label", label, label), ("rate", rate_m.group(0) if rate_m else None, rate),
                                     ("amount", printed, abs(amount))):
                    sources[f"taxes[{i}].{k}"] = {"original_value": orig, "normalized_value": val, "evidence": [ev],
                                                  "cited": [b["id"]], "recovered_from_text": True}
                return [{"code": "stamp_duty_from_text", "severity": "info", "fields": [f"taxes[{i}].amount"],
                         "message": f"'{label}' ({abs(amount):g}) is printed but was not extracted; added to taxes"}]
    return []


def fix_discount_sign(data: dict, sources: dict) -> list[dict]:
    """Invoice-level discount is an amount subtracted from the subtotal: printed "-620.00" -> 620."""
    d = data.get("discount")
    if isinstance(d, (int, float)) and d < 0:
        data["discount"] = -d
        if "discount" in sources:
            sources["discount"]["normalized_value"] = -d
    return []


def fix_shipping(data: dict, sources: dict, document: dict, lang: str | None) -> list[dict]:
    if data.get("shipping") is not None:
        return []
    value, src = shipping_from_text(document, lang)
    if value is None:
        return []   # not printed: stays null
    data["shipping"] = value
    sources["shipping"] = src
    return [{"code": "shipping_from_text", "severity": "info", "fields": ["shipping"],
             "message": f"Shipping printed as '{src['original_value']}' on page {src['evidence'][0]['page']}; "
                        f"set to {value:g}"}]


# ---------------------------------------------------------------- stamps and annotations

STAMP_WORDS = (r"paid|pay[ée]e?|acquitt[ée]e?|received|re[çc]ue?|copy|copie|duplicate|duplicata|original|void|"
               r"annul[ée]e?|approved|approuv[ée]e?|entered|posted|scanned|confidential|draft|brouillon")
_STAMP_EDGE = re.compile(rf"^(?:(?:{STAMP_WORDS})\b[\s:\-–/]*)+|(?:[\s:\-–/]*\b(?:{STAMP_WORDS}))+$", re.I)
_STAMP_ONLY = re.compile(rf"^\W*(?:{STAMP_WORDS})(?:\W+(?:{STAMP_WORDS}))*\W*$", re.I)
_RECEIVED = re.compile(r"\b(received|re[çc]ue?|entered|posted|scanned)\b", re.I)


def stamps_in(document: dict) -> list[tuple[int, str]]:
    """Short text blocks that are only stamp words ("PAID", "COPY", "REÇU LE")."""
    out = []
    for pg in document.get("pages", []):
        for b in pg.get("blocks", []):
            t = (b.get("text") or "").strip()
            if t and len(t) <= 40 and (_STAMP_ONLY.match(t) or re.match(rf"^\W*(?:{STAMP_WORDS})\b.{{0,25}}$", t, re.I)
                                      and _RECEIVED.search(t)):
                out.append((pg["page"], t))
    return out


def fix_stamps(data: dict, sources: dict, document: dict) -> list[dict]:
    issues = []
    for k in ("invoice_number", "purchase_order"):
        v = data.get(k)
        if not v:
            continue
        cleaned = clean_text(_STAMP_EDGE.sub("", v))
        if cleaned and cleaned != v and re.search(r"\d", cleaned):
            data[k] = cleaned
            if k in sources:
                sources[k]["normalized_value"] = cleaned
                sources[k].setdefault("repairs", []).append("stamp text removed")
            issues.append({"code": "stamp_removed", "severity": "info", "fields": [k],
                           "message": f"{k.replace('_', ' ').capitalize()} '{v}' contained stamp text; kept '{cleaned}'"})
    due_orig = (sources.get("due_date") or {}).get("original_value")
    if data.get("due_date") and due_orig and _RECEIVED.search(due_orig):
        issues.append({"code": "due_date_from_stamp", "severity": "warning", "fields": ["due_date"],
                       "message": f"Due date '{due_orig}' was read from a received/entry stamp; cleared"})
        data["due_date"] = None
        sources["due_date"]["normalized_value"] = None
    amt_orig = (sources.get("amount_due") or {}).get("original_value")
    if amt_orig and re.search(rf"\b({STAMP_WORDS})\b", amt_orig, re.I):
        issues.append({"code": "stamp_overlap", "severity": "warning", "fields": ["amount_due"],
                       "message": f"Amount due '{amt_orig}' overlaps a stamp; check the digits"})
    found = stamps_in(document)
    if found:
        issues.append({"code": "stamp_detected", "severity": "info", "fields": [],
                       "message": "Stamp/annotation on the document: "
                                  + ", ".join(f"'{t}' (page {p})" for p, t in found[:5])})
    return issues


# ---------------------------------------------------------------- identifiers

_ID_LABEL = re.compile(r"^\s*(?:siret|siren|rcs|ice|i\.?f\.?|r\.?c\.?|patente|cnss|ein|tin|vat(?:\s+(?:no|number))?|"
                       r"n°\s*tva|tva|company\s+no\.?|reg(?:istration)?\.?\s*no\.?|ust-?id(?:nr)?\.?|nif|cif)"
                       r"\s*[:.#n°]*\s+(?=\S*\d)", re.I)


def fix_ids(data: dict, sources: dict) -> list[dict]:
    """An 'ICE' that isn't 15 digits (a US EIN, a SIREN...) goes to tax_id when that is empty."""
    issues = []
    for party in ("vendor", "customer"):
        p = data.get(party) or {}
        for k in ("ice", "if_number", "rc", "patente", "cnss", "tax_id", "vat_number"):
            v = p.get(k)
            if isinstance(v, str):
                cleaned = _ID_LABEL.sub("", v).strip()
                if cleaned and cleaned != v.strip():
                    p[k] = cleaned
                    if f"{party}.{k}" in sources:
                        sources[f"{party}.{k}"]["normalized_value"] = cleaned
        ice = p.get("ice")
        if ice and len(re.sub(r"\D", "", ice)) != 15 and not p.get("tax_id"):
            p["tax_id"], p["ice"] = ice, None
            if f"{party}.ice" in sources:
                sources[f"{party}.tax_id"] = {**sources.pop(f"{party}.ice"), "moved_from": f"{party}.ice"}
            issues.append({"code": "ice_moved", "severity": "info", "fields": [f"{party}.tax_id"],
                           "message": f"{party.title()} id '{ice}' is not a 15-digit ICE; kept as tax id"})
    return issues


# ---------------------------------------------------------------- unsupported optional values

OPTIONAL_CHECKED = ["due_date", "purchase_order"] + [f"{p}.{k}" for p in ("vendor", "customer") for k in
                                                     ("ice", "if_number", "rc", "patente", "cnss", "tax_id", "vat_number")]


def drop_unsupported(data: dict, sources: dict, document: dict) -> list[dict]:
    """Optional fields whose printed value appears nowhere in the document text are cleared (kept in sources
    for the reviewer). Only when every page has text; mandatory fields are left to verification."""
    from .verification import _evidence_status
    if not layout.has_full_text(document):
        return []
    text = layout.full_text(document)
    dropped = []
    for path in OPTIONAL_CHECKED:
        head, _, sub = path.partition(".")
        holder = data.get(head) if sub else data
        key = sub or head
        if not isinstance(holder, dict) or holder.get(key) in (None, ""):
            continue
        src = sources.get(path)
        if src and _evidence_status(src, text, True) == "not_found":
            holder[key] = None
            src["normalized_value"] = None
            src["dropped_unsupported"] = True
            dropped.append(path)
    if not dropped:
        return []
    return [{"code": "unsupported_value_dropped", "severity": "warning", "fields": dropped,
             "message": "Not printed on the document, cleared (originals kept in sources): " + ", ".join(dropped)}]


def _base_printed(base: float, src: dict | None, document: dict | None) -> bool:
    """The base value really appears in the document (the model cites evidence even for values it made up)."""
    if document is None:
        return bool(src and src.get("evidence"))
    from .verification import _found
    return _found((src or {}).get("original_value") or base, layout.full_text(document))


def infer_tax_bases(data: dict, sources: dict, document: dict | None = None) -> list[dict]:
    """Missing base of a rated tax line: amount / rate (TVA 20 % of 5 540 -> base 27 700). A base the
    model filled in that isn't printed anywhere and doesn't match the amount (often the subtotal before
    a global discount, or a TTC total) is replaced the same way."""
    filled = []
    for i, t in enumerate(data.get("taxes") or []):
        rate, amount, base = t.get("rate"), t.get("amount"), t.get("base")
        if (isinstance(base, (int, float)) and isinstance(rate, (int, float)) and rate > 0
                and isinstance(amount, (int, float)) and not _base_printed(base, sources.get(f"taxes[{i}].base"), document)
                and abs(base * rate / 100 - amount) > max(0.02, abs(amount) * 0.002)):
            t["base"] = None
        if t.get("base") is None and isinstance(rate, (int, float)) and rate > 0 and isinstance(amount, (int, float)):
            t["base"] = round(abs(amount) * 100 / rate, 2)
            sources[f"taxes[{i}].base"] = {"original_value": None, "normalized_value": t["base"], "evidence": [],
                                           "cited": [], "inferred_from": f"taxes[{i}].amount / rate"}
            filled.append(f"taxes[{i}].base")
    if not filled:
        return []
    return [{"code": "tax_base_inferred", "severity": "info", "fields": filled,
             "message": "Tax base not printed; computed as amount / rate"}]


def fix_ttc_subtotal(data: dict, sources: dict) -> list[dict]:
    """Receipts print only the TTC total and "dont TVA" lines: a subtotal equal to the total while taxes
    are listed is the TTC amount, so the HT subtotal is total - taxes."""
    sub, total = data.get("subtotal"), data.get("total")
    vat = sum(t.get("amount") or 0 for t in data.get("taxes") or [])
    if (isinstance(sub, (int, float)) and isinstance(total, (int, float)) and vat > 0 and abs(sub - total) < 0.01
            and not data.get("shipping") and not data.get("discount")):
        data["subtotal"] = round(total - vat, 2)
        if "subtotal" in sources:
            sources["subtotal"]["normalized_value"] = data["subtotal"]
            sources["subtotal"].setdefault("repairs", []).append("TTC amount; subtotal = total - VAT")
        return [{"code": "subtotal_was_ttc", "severity": "info", "fields": ["subtotal"],
                 "message": f"Subtotal {sub:g} equals the total incl. VAT (taxes included, 'dont TVA'); "
                            f"HT subtotal set to {data['subtotal']:g}"}]
    return []


# ---------------------------------------------------------------- VAT summary table

def _in_text(x: float, text: str) -> bool:
    from .verification import _found
    return any(_found(f"{v:.2f}", text) for v in (x, -x))


def fix_vat_summary(data: dict, sources: dict, document: dict) -> list[dict]:
    """Multi-rate invoices print a "rate | base | VAT" table next to the totals; the model mixes its
    columns. Per rated VAT line:
      - amount equal to the base: one of them was copied from the other column. Keep the reading
        whose missing value (base x rate, or amount / rate) is printed on the document.
      - the same rate twice: keep the line whose base x rate gives its amount."""
    taxes = data.get("taxes") or []
    text = layout.full_text(document) if document else ""
    fixed, dropped = [], []
    for i, t in enumerate(taxes):
        rate, base, amount = t.get("rate"), t.get("base"), t.get("amount")
        if not (isinstance(rate, (int, float)) and 0 < rate < 100 and isinstance(base, (int, float))
                and isinstance(amount, (int, float)) and base and abs(base - amount) < 0.01):
            continue
        as_amount, as_base = round(base * rate / 100, 2), round(amount * 100 / rate, 2)
        if text and _in_text(as_amount, text):
            t["amount"] = as_amount
            fixed.append(f"taxes[{i}].amount")
        elif text and _in_text(as_base, text):
            t["base"] = as_base
            fixed.append(f"taxes[{i}].base")
    by_rate: dict = {}
    for i, t in enumerate(taxes):
        if isinstance(t.get("rate"), (int, float)) and t["rate"] > 0 and not re.search(r"timbre|stamp", t.get("label") or "", re.I):
            by_rate.setdefault(t["rate"], []).append(i)
    drop = set()
    for rate, idx in by_rate.items():
        if len(idx) < 2:
            continue
        good = [i for i in idx if isinstance(taxes[i].get("base"), (int, float)) and isinstance(taxes[i].get("amount"), (int, float))
                and abs(taxes[i]["base"] * rate / 100 - taxes[i]["amount"]) <= max(0.02, abs(taxes[i]["amount"]) * 0.002)]
        keep = good[0] if good else idx[0]
        drop |= {i for i in idx if i != keep}
    if drop:
        data["taxes"] = [t for i, t in enumerate(taxes) if i not in drop]
        dropped = [f"{taxes[i].get('rate'):g} %" for i in sorted(drop)]
        # sources are keyed by index: rebuild them for the kept lines
        moved = {}
        for new, old in enumerate(i for i in range(len(taxes)) if i not in drop):
            for k in [k for k in sources if k.startswith(f"taxes[{old}]")]:
                moved[k.replace(f"taxes[{old}]", f"taxes[{new}]", 1)] = sources[k]
        for k in [k for k in sources if k.startswith("taxes[")]:
            del sources[k]
        sources.update(moved)
    issues = []
    if fixed:
        issues.append({"code": "vat_columns_fixed", "severity": "info", "fields": fixed,
                       "message": "VAT amount and base were the same number; corrected from the VAT summary table"})
    if dropped:
        issues.append({"code": "vat_duplicate_dropped", "severity": "info", "fields": ["taxes"],
                       "message": "Same VAT rate listed twice (totals and summary table); kept the consistent line: "
                                  + ", ".join(dropped)})
    return issues


def fill_amount_due(data: dict, sources: dict) -> list[dict]:
    """No "net à payer" read (credit notes often print only the total): nothing deducted -> amount due = total."""
    if data.get("amount_due") is None and isinstance(data.get("total"), (int, float)) and not any(
            data.get(k) for k in ("amount_paid", "withholding_tax", "deposit")):
        data["amount_due"] = data["total"]
        return [{"code": "amount_due_from_total", "severity": "info", "fields": ["amount_due"],
                 "message": "Amount due not printed separately; equal to the total"}]
    return []


def shipping_out_of_subtotal(data: dict, sources: dict) -> list[dict]:
    """Shipping read from the totals but also added into the subtotal: subtotal = lines (net of discounts)."""
    ship, sub = data.get("shipping"), data.get("subtotal")
    amounts = [it.get("amount") for it in data.get("line_items") or []]
    if not ship or not isinstance(sub, (int, float)) or not amounts or any(not isinstance(a, (int, float)) for a in amounts):
        return []
    lines = round(sum(amounts), 2)
    if abs(lines + ship - sub) <= 0.02 and abs(lines - sub) > 0.02:
        data["subtotal"] = lines
        return [{"code": "shipping_out_of_subtotal", "severity": "info", "fields": ["subtotal"],
                 "message": f"Subtotal {sub:g} included shipping {ship:g}; set to the line total {lines:g}"}]
    return []


_CARRY = re.compile(r"\b(report(?:é|e)?|à\s+reporter|a\s+reporter|carried\s+forward|brought\s+forward|"
                    r"[üu]bertrag|suma\s+y\s+sigue|suma\s+anterior|transporte)\b", re.I)


def _carried_amount(value: float, document: dict | None) -> bool:
    """The value is printed in a text block or table row that says it is carried to/from another page."""
    from .verification import _found
    for pg in (document or {}).get("pages", []):
        for b in pg.get("blocks", []):
            rows = [" ".join(r) for r in b.get("rows", [])] if b["type"] == "table" else [b.get("text") or ""]
            for t in rows:
                if _CARRY.search(t) and any(_found(f"{v:.2f}", t) for v in (value, -value)):
                    return True
    return False


def reconcile_totals(data: dict, sources: dict, document: dict | None = None) -> list[dict]:
    """Subtotal or discount that breaks "subtotal - discount + shipping + taxes = total" while another
    reading fits exactly:
      - subtotal = sum of the lines: on multi-page invoices the model often takes the amount carried
        to the next page ("Report", "Carried forward") instead of the final subtotal;
      - discount = subtotal x discount %: "Remise globale (2 %)" read as a discount of 2."""
    def num(k):
        v = data.get(k)
        return v if isinstance(v, (int, float)) else None
    sub, total = num("subtotal"), num("total")
    if sub is None or total is None:
        return []
    disc, ship = num("discount") or 0, num("shipping") or 0
    vat = sum(t.get("amount") or 0 for t in data.get("taxes") or [] if isinstance(t.get("amount"), (int, float)))
    sign = -1 if total < 0 else 1

    def fits(s, d):
        return abs(sign * (abs(s) - abs(d) + abs(ship) + abs(vat)) - total) <= max(0.03, abs(total) * 0.0005)
    if fits(sub, disc):
        return []
    amounts = [it.get("amount") for it in data.get("line_items") or []]
    lines = round(abs(sum(amounts)), 2) * sign if amounts and all(isinstance(a, (int, float)) for a in amounts) else None
    candidates = []
    carried = lines is not None and _carried_amount(sub, document)   # never mask a plain misread
    if carried:
        candidates.append(("subtotal", lines, disc))
    if 0 < abs(disc) < 100:
        candidates.append(("discount", sub, round(abs(sub) * abs(disc) / 100, 2)))
        if carried:
            candidates.append(("both", lines, round(abs(lines) * abs(disc) / 100, 2)))
    for what, s, d in candidates:
        if fits(s, d):
            msgs, fields = [], []
            if s != sub:
                data["subtotal"] = s
                if "subtotal" in sources:
                    sources["subtotal"]["normalized_value"] = s
                msgs.append(f"subtotal {sub:g} -> {s:g} (sum of the lines; the first value is likely a carried-forward amount)")
                fields.append("subtotal")
            if d != disc:
                data["discount"] = d
                if "discount" in sources:
                    sources["discount"]["normalized_value"] = d
                msgs.append(f"discount {disc:g} % -> {d:g}")
                fields.append("discount")
            return [{"code": "totals_reconciled", "severity": "info", "fields": fields,
                     "message": "Totals made consistent: " + "; ".join(msgs)}]
    return []


# ---------------------------------------------------------------- entry point

def apply(data: dict, sources: dict, document: dict, lang: str | None = None) -> list[dict]:
    """Mutates data and sources in place; returns the issues to show the reviewer."""
    issues = clear_placeholders(data, sources)
    issues += merge_continuation_rows(data, sources)
    issues += fix_line_items(data, sources, lang)
    issues += clean_taxes(data, sources)
    issues += stamp_duty_from_text(data, sources, document, lang)
    issues += fix_vat_summary(data, sources, document)
    issues += infer_tax_bases(data, sources, document)
    issues += fix_ttc_subtotal(data, sources)
    issues += fix_discount_sign(data, sources)
    issues += fix_shipping(data, sources, document, lang)
    issues += shipping_out_of_subtotal(data, sources)
    issues += reconcile_totals(data, sources, document)
    issues += fill_amount_due(data, sources)
    issues += fix_stamps(data, sources, document)
    issues += fix_ids(data, sources)
    issues += drop_unsupported(data, sources, document)
    return issues
