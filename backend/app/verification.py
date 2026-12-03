"""Stage 5, verification: deterministic checks that don't trust the model.

Each check passes, fails or is skipped (not enough data). Issues have a severity:
    error    sends the invoice to human review
    warning  shown to the reviewer, lowers confidence
    info     context only
Field confidence (0..1) combines evidence (was the printed value found where the model said?),
the checks the field took part in, and page quality. The invoice is `validated` when there is no
error and every mandatory field reaches the review threshold, otherwise `needs_review`.

Tax calculations differ between invoices (discount before/after tax, shipping taxed or not, lines
before or after tax, exemptions), so each arithmetic check accepts any of the valid formulas,
within a rounding tolerance.
"""
import re
from datetime import date, timedelta

from . import db, layout
from .schema import currency_in_text

# Standard + reduced VAT rates (%) by country.
VAT_RATES = {
    "FR": {20, 10, 5.5, 2.1, 0, 8.5, 1.75, 1.05, 13},  # incl. Corsica / overseas departments
    "MA": {20, 14, 10, 7, 0},
    "GB": {20, 5, 0}, "BE": {21, 12, 6, 0}, "DE": {19, 7, 0}, "ES": {21, 10, 4, 0},
    "IT": {22, 10, 5, 4, 0}, "LU": {17, 16, 14, 13, 8, 7, 3, 0}, "NL": {21, 9, 0}, "PT": {23, 13, 6, 0},
    "CH": {8.1, 3.8, 2.6, 0}, "IE": {23, 13.5, 9, 4.8, 0},
}
_TIMBRE = re.compile(r"timbre", re.I)   # Moroccan droit de timbre: 0.25 % of the TTC amount on cash payments
_EXEMPTION = re.compile(r"exon[ée]r|suspension\s+de\s+(la\s+)?tva|en\s+suspension|art(icle)?\.?\s*9[12]\b|293\s*b|auto-?liquidation|reverse\s+charge|tva\s+non\s+applicable|"
                        r"vat\s+exempt|exempt(ed)?\s+from\s+vat|art(icle)?\.?\s*262|hors\s+champ", re.I)
_ISO_CURRENCIES = {"EUR", "USD", "GBP", "CHF", "MAD", "CAD", "AUD", "JPY", "CNY", "INR", "XOF", "XAF", "TND",
                   "DZD", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON", "BGN", "TRY", "AED", "SAR", "BRL",
                   "MXN", "ZAR", "SGD", "HKD", "NZD", "QAR", "EGP"}
_EU_VAT = {
    "DE": r"\d{9}", "BE": r"[01]\d{9}", "ES": r"[A-Z0-9]\d{7}[A-Z0-9]", "IT": r"\d{11}", "NL": r"\d{9}B\d{2}",
    "LU": r"\d{8}", "PT": r"\d{9}", "AT": r"U\d{8}", "IE": r"\d{7}[A-Z]{1,2}|\d[A-Z+*]\d{5}[A-Z]",
    "DK": r"\d{8}", "FI": r"\d{8}", "SE": r"\d{12}", "PL": r"\d{10}", "CZ": r"\d{8,10}", "EL": r"\d{9}",
    "RO": r"\d{2,10}", "HU": r"\d{8}", "SK": r"\d{10}", "SI": r"\d{8}", "HR": r"\d{11}", "BG": r"\d{9,10}",
    "EE": r"\d{9}", "LV": r"\d{11}", "LT": r"\d{9}|\d{12}", "CY": r"\d{8}[A-Z]", "MT": r"\d{8}",
}


def _close(a: float, b: float, n: int = 1) -> bool:
    """Equal within rounding: a cent per summed term, or 0.2 % of the amount."""
    return abs(a - b) <= max(0.011 * max(1, n), abs(b) * 0.002)


def _digit_hint(expected: list[float], printed: float) -> str:
    """' (looks like a dropped or extra digit: 450 vs 4500)' when printed is ~10x off one candidate."""
    for c in expected:
        for f in (10, 0.1, 100, 0.01):
            if c and _close(c * f, printed):
                return f" (looks like a dropped or extra digit: {_money(c)} vs {_money(printed)}; check the scan)"
    return ""


def _page_of(sources: dict, path: str) -> int | None:
    pages = [e.get("page") for e in (sources.get(path) or {}).get("evidence") or [] if e.get("page")]
    return pages[0] if pages else None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _money(v) -> str:
    return f"{v:,.2f}".replace(",", " ") if isinstance(v, (int, float)) else str(v)


class _Report:
    def __init__(self):
        self.issues: list[dict] = []
        self.checks: dict[str, str] = {}
        self.good: dict[str, int] = {}   # field -> passed checks
        self.bad: dict[str, int] = {}    # field -> failed checks

    def check(self, name: str, ok: bool | None, fields: list[str], message: str | None = None,
              severity: str = "error", code: str | None = None):
        if ok is None:
            self.checks.setdefault(name, "skip")
            return
        if ok:
            if self.checks.get(name) != "fail":
                self.checks[name] = "pass"
            for f in fields:
                self.good[f] = self.good.get(f, 0) + 1
        else:
            self.checks[name] = "fail"
            for f in fields:
                self.bad[f] = self.bad.get(f, 0) + 1
            self.issue(code or name, severity, message or name, fields)

    def issue(self, code: str, severity: str, message: str, fields: list[str] | None = None, **extra):
        self.issues.append({"code": code, "severity": severity, "message": message, "fields": fields or [], **extra})


# ---------------------------------------------------------------- tax ids

# Moroccan identifiers: digits only, after removing spaces/dots.
MA_IDS = {"ice": (r"\d{15}", "ICE"), "if_number": (r"\d{6,8}", "IF"), "cnss": (r"\d{7,9}", "CNSS"),
          "patente": (r"\d{7,9}", "Patente"), "rc": (r"\d{1,7}", "RC")}
MA_ID_HELP = {"ice": "15 digits", "if_number": "6 to 8 digits", "cnss": "7 to 9 digits", "patente": "7 to 9 digits",
              "rc": "a number of up to 7 digits (city optional)"}


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def check_tax_id(value: str | None) -> tuple[str | None, bool | None, str]:
    """-> (kind, valid, message). valid None = format not recognized."""
    if not value:
        return None, None, ""
    if re.match(r"\s*HR[AB]\s*\d", str(value), re.I):   # German Handelsregister, not a Croatian VAT number
        return None, None, f"German commercial register number: {value}"
    v = re.sub(r"[\s.\-/]", "", str(value).upper())
    v = re.sub(r"^(SIRET|SIREN|ICE|TVA|VAT|NO|N°|NUMÉRO|NUMERO|:)+", "", v)
    if re.fullmatch(r"\d{14}", v):
        ok = _luhn(v) or (v.startswith("356000000") and sum(map(int, v)) % 5 == 0)  # La Poste
        return "SIRET", ok, "" if ok else f"SIRET {v} fails its checksum"
    if re.fullmatch(r"\d{9}", v):
        ok = _luhn(v)
        return "SIREN", ok, "" if ok else f"SIREN {v} fails its checksum"
    if re.fullmatch(r"\d{15}", v):
        return "ICE", True, ""  # Moroccan company id: 15 digits
    m = re.fullmatch(r"FR([0-9A-Z]{2})(\d{9})", v)
    if m:
        key, siren = m.groups()
        if key.isdigit():
            ok = int(key) == (12 + 3 * (int(siren) % 97)) % 97
            return "VAT FR", ok, "" if ok else f"French VAT number {v}: key {key} does not match SIREN {siren}"
        return "VAT FR", _luhn(siren), "" if _luhn(siren) else f"French VAT number {v}: invalid SIREN"
    if re.fullmatch(r"(GB|XI)(\d{9}|\d{12}|GD\d{3}|HA\d{3})", v):
        return "VAT GB", True, ""
    if re.fullmatch(r"CHE\d{9}(MWST|TVA|IVA)?", v):
        return "VAT CH", True, ""
    cc = v[:2]
    if cc in _EU_VAT:
        ok = bool(re.fullmatch(_EU_VAT[cc], v[2:]))
        return f"VAT {cc}", ok, "" if ok else f"{v} does not match the {cc} VAT number format"
    digits = re.findall(r"\d{9,14}", v)  # e.g. "RCSPARISB123456789"
    if digits and len(digits[0]) in (9, 14):
        return check_tax_id(digits[0])
    return None, None, f"Unrecognized tax id format: {value}"


def _party_country(p: dict) -> str | None:
    """MA when the party prints an ICE, FR for a French VAT number / SIREN / SIRET, else None."""
    if p.get("ice") or p.get("if_number"):
        return "MA"
    for v in (p.get("vat_number"), p.get("tax_id")):
        kind, ok, _ = check_tax_id(v)
        if kind and kind.startswith("VAT "):
            return kind[4:]
        if kind in ("SIREN", "SIRET") and ok:
            return "FR"
    return None


def _country(data: dict) -> str | None:
    vendor = data.get("vendor") or {}
    if vendor.get("ice") or vendor.get("if_number"):
        return "MA"
    for v in (vendor.get("vat_number"), vendor.get("tax_id")):
        kind, ok, _ = check_tax_id(v)
        if kind and kind.startswith("VAT ") and ok:
            return kind[4:]
        if kind in ("SIREN", "SIRET") and ok:   # an invalid 9-digit id (US EIN...) says nothing
            return "FR"
        if kind == "ICE":
            return "MA"
    cur, lang = data.get("currency"), (data.get("language") or "")
    return {"MAD": "MA", "GBP": "GB", "CHF": "CH"}.get(cur) or ("FR" if cur == "EUR" and lang.startswith("fr") else None)


# ---------------------------------------------------------------- evidence

def _canon(s: str) -> str:
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def _found(original, text: str | None) -> bool:
    if original is None or not text:
        return False
    o, t = _canon(original), _canon(text)
    if o and o in t:
        return True
    od = re.sub(r"\D", "", o)
    if len(od) >= 3 and not re.search(r"[a-z]{3,}", o):  # numbers/dates printed differently, same line
        # per line / table cell: digits run together across the whole document match almost anything
        if any(od in re.sub(r"\D", "", part) for part in re.split(r"\n| \| ", str(text))):
            return True
    if not re.search(r"[^\W\d_]{3,}", o):
        return False  # numbers/dates/ids: matched above or not at all ("2026" alone proves nothing)
    ow = [w for w in re.split(r"\W+", o) if len(w) > 2]
    return bool(ow) and sum(w in t for w in ow) / len(ow) >= 0.8  # multi-line names/addresses


def _evidence_status(src: dict | None, full: str, have_text: bool) -> str:
    if not src or src.get("original_value") in (None, "", {}):
        return "none"
    original = src["original_value"]
    if isinstance(original, dict):  # line item: description and amount must appear in the cited row
        keys = [v for k, v in original.items() if v and k in ("description", "amount")]
        cited = " ".join(e.get("text") or "" for e in src.get("evidence") or [])
        if keys and all(_found(k, cited) for k in keys):
            return "matched"
        if keys and all(_found(k, full) for k in keys):
            return "found_elsewhere"
        return "not_found" if have_text else "unverifiable"
    cited = " ".join(e.get("text") or "" for e in src.get("evidence") or [])
    if _found(original, cited):
        return "matched"
    if _found(original, full):
        return "found_elsewhere"
    return "not_found" if have_text else "unverifiable"


# Unverifiable (no text to check against) stays just under the default threshold: such a field passes
# only if an arithmetic check backs it up.
_BASE = {"matched": 0.9, "found_elsewhere": 0.75, "unverifiable": 0.55, "not_found": 0.3}


# ---------------------------------------------------------------- checks

def _mandatory(doc_type: str) -> list[str]:
    if doc_type == "receipt":
        return ["invoice_date", "vendor.name", "total"]
    return ["invoice_number", "invoice_date", "vendor.name", "total"]


def _arithmetic(r: _Report, d: dict, sources: dict, text: str):
    items = d.get("line_items") or []
    sub, total = _num(d.get("subtotal")), _num(d.get("total"))
    disc, ship = abs(_num(d.get("discount")) or 0), _num(d.get("shipping")) or 0   # discounts print as -620 or 620
    all_taxes = d.get("taxes") or []
    tax_sum = sum(_num(t.get("amount")) or 0 for t in all_taxes)
    timbres = [(i, t) for i, t in enumerate(all_taxes) if _TIMBRE.search(t.get("label") or "")]
    taxes = [t for t in all_taxes if not _TIMBRE.search(t.get("label") or "")]   # VAT lines only

    # line: quantity x unit price (- discount) = amount
    for i, it in enumerate(items):
        q, p, a = _num(it.get("quantity")), _num(it.get("unit_price")), _num(it.get("amount"))
        if None in (q, p, a):
            continue
        if a < 0 <= q * p:   # credit note: "2 x 1 490,00 = -2 980,00"
            a = -a
        dsc, rate = _num(it.get("discount")), _num(it.get("tax_rate"))
        dsc = abs(dsc) if dsc else dsc   # "−€50.00" and "50.00" are the same line discount
        pct = (sources.get(f"line_items[{i}]") or {}).get("discount_percent")
        cands = [q * p]
        if dsc:
            if pct or dsc < 100:
                cands.append(q * p * (1 - dsc / 100))
            if not pct:
                cands += [q * p - dsc, q * (p - dsc)]
        if rate:
            cands += [c * (1 + rate / 100) for c in list(cands)]
        ok = any(_close(c, a) for c in cands)
        page = _page_of(sources, f"line_items[{i}]")
        r.check("line_math", ok, [f"line_items[{i}]"],
                f"Line {i + 1}{f' (page {page})' if page else ''}: {q} × {_money(p)} ≠ {_money(a)}"
                + ("" if ok else _digit_hint(cands, a)))

    # quantity/unit shift or cut-off columns: values the line math needs are missing
    no_qty = [i for i, it in enumerate(items) if _num(it.get("quantity")) is None
              and _num(it.get("unit_price")) is not None and _num(it.get("amount")) is not None]
    if no_qty:
        r.issue("line_quantity_missing", "warning",
                f"Quantity missing on line(s) {', '.join(str(i + 1) for i in no_qty[:10])}: "
                "quantity × unit price = amount can't be checked", [f"line_items[{i}]" for i in no_qty])
    described = [i for i, it in enumerate(items) if it.get("description")]
    no_amount = [i for i in described if _num(items[i].get("amount")) is None]
    if len(no_amount) >= 2 and len(no_amount) * 2 >= len(described):
        r.issue("column_missing", "warning",
                f"Line amount missing on {len(no_amount)} of {len(described)} lines: the rightmost column may be "
                "cut off (tilted, curved or cropped page)", [f"line_items[{i}]" for i in no_amount])

    # subtotal vs sum of line amounts
    amounts = [_num(it.get("amount")) for it in items]
    if items and all(a is not None for a in amounts):
        s = sum(amounts)
        targets = [x for x in (sub, sub + disc if sub is not None else None, total,
                               total - ship if total is not None else None) if x is not None]
        if targets:
            ok = any(_close(abs(s), abs(t), len(amounts)) for t in targets)   # credit notes: signs vary
            r.check("subtotal_vs_lines", ok, ["subtotal"] + [f"line_items[{i}]" for i in range(len(items))],
                    f"Sum of line amounts {_money(s)} does not match "
                    + " or ".join(f"{n} {_money(x)}" for n, x in (("subtotal", sub), ("total", total)) if x is not None)
                    + ("" if ok else _digit_hint([s], targets[0])))
        else:
            r.check("subtotal_vs_lines", None, [])
    else:
        r.check("subtotal_vs_lines", None, [])
        if items:
            r.issue("lines_incomplete", "info", "Some line items have no amount; line sum not checked.")

    # droit de timbre = 0.25 % (or the printed rate) of the amount including VAT
    for i, t in timbres:
        amount = _num(t.get("amount"))
        if amount is None or sub is None:
            continue
        vat = sum(_num(x.get("amount")) or 0 for x in taxes)
        rate = _num(t.get("rate")) or 0.25
        rates = {rate, rate / 100, 0.25}   # "0,25" without % is read as a fraction (25 %) by to_rate
        bases = [_num(t.get("base"))] if _num(t.get("base")) is not None else             [sub + vat, sub - disc + vat, sub - disc + ship + vat] + ([total - amount] if total is not None else [])
        r.check("timbre_math", any(_close(b * x / 100, amount) for b in bases for x in rates), [f"taxes[{i}].amount"],
                f"Droit de timbre {_money(amount)} ≠ {rate:g} % of {_money(bases[0])}", severity="warning")

    # VAT per rate: base x rate = amount
    idx = {id(t): i for i, t in enumerate(all_taxes)}
    for t in taxes:
        i = idx[id(t)]
        rate, amount, base = _num(t.get("rate")), _num(t.get("amount")), _num(t.get("base"))
        if rate is None or amount is None:
            r.check("vat_math", None, [])
            continue
        bases = [base] if base is not None else []
        if base is not None and len(taxes) == 1:
            # the printed "Total HT" copied as base, VAT applied after the global discount / on shipping
            bases += [base - disc, base + ship, base - disc + ship]
        if base is None:
            if len(taxes) == 1 and sub is not None:
                bases += [sub, sub - disc, sub + ship, sub - disc + ship]
            per_rate = [_num(it.get("amount")) for it in items if _num(it.get("tax_rate")) == rate]
            if per_rate and all(x is not None for x in per_rate):
                bases.append(sum(per_rate))
        if not bases:
            r.check("vat_math", None, [])
            continue
        ok = any(_close(abs(b * rate / 100), abs(amount)) for b in bases)   # credit notes: signs vary
        r.check("vat_math", ok, [f"taxes[{i}].amount", f"taxes[{i}].rate"] + ([f"taxes[{i}].base"] if base is not None else []),
                f"VAT {rate:g} %: {_money(bases[0])} × {rate:g} % = {_money(bases[0] * rate / 100)}, "
                f"invoice says {_money(amount)}")

    # VAT bases vs subtotal
    bases = [_num(t.get("base")) for t in taxes]
    if taxes and all(b is not None for b in bases) and sub is not None:
        s = sum(bases)
        ok = any(_close(abs(s), abs(x), len(bases)) for x in (sub, sub - disc, sub + ship, sub - disc + ship))
        r.check("vat_bases_vs_subtotal", ok, ["subtotal"] + [f"taxes[{idx[id(t)]}].base" for t in taxes],
                f"VAT bases add up to {_money(s)}, subtotal is {_money(sub)}", severity="warning")
    else:
        r.check("vat_bases_vs_subtotal", None, [])

    # total = subtotal (- discount) (+ shipping) + taxes
    if sub is None and taxes and all(b is not None for b in bases):
        sub = sum(bases)
    mentions = " ".join([text or ""] + [str(d.get(k) or "") for k in ("notes", "payment_terms")])
    exempt = bool(_EXEMPTION.search(mentions)) or (taxes and all((_num(t.get("rate")) or 0) == 0 for t in taxes))
    if total is not None and sub is not None:
        cands = [sub + tax_sum, sub - disc + tax_sum, sub + ship + tax_sum, sub - disc + ship + tax_sum]
        ok = any(_close(c, total) for c in cands)
        if not ok and not taxes and not exempt and total > sub:
            msg = (f"Total {_money(total)} is above subtotal {_money(sub)} but no tax lines were extracted "
                   "and no exemption is mentioned")
        else:
            msg = (f"Subtotal {_money(sub)} + taxes {_money(tax_sum)}"
                   + (f" - discount {_money(disc)}" if disc else "") + (f" + shipping {_money(ship)}" if ship else "")
                   + f" does not give total {_money(total)}")
        if not ok:
            msg += _digit_hint(cands, total)
        r.check("total_math", ok, ["total", "subtotal"] + [f"taxes[{i}].amount" for i in range(len(all_taxes))], msg)
    else:
        r.check("total_math", None, [])
    if not taxes and exempt:
        r.issue("vat_exempt", "info", "VAT exemption or reverse charge mentioned on the invoice.")

    # amount due = total - withholding at source (RAS) - amount paid
    due, paid = _num(d.get("amount_due")), _num(d.get("amount_paid"))
    wh = abs(_num(d.get("withholding_tax")) or 0)
    if due is not None and total is not None:
        net = total - wh
        ok = any(_close(due, c) for c in (net - (paid or 0), 0.0 if paid and _close(paid, net) else net))
        r.check("amount_due", ok, ["amount_due", "total", "amount_paid"] + (["withholding_tax"] if wh else []),
                f"Amount due {_money(due)} ≠ total {_money(total)}"
                + (f" - withholding {_money(wh)}" if wh else "")
                + f" - paid {_money(paid or 0)} (deposit or credit?)",
                severity="warning")
    else:
        r.check("amount_due", None, [])


def _tax_rules(r: _Report, d: dict):
    country = _country(d)
    if country and country in VAT_RATES:
        for i, t in enumerate(d.get("taxes") or []):
            rate = _num(t.get("rate"))
            if rate is not None and not _TIMBRE.search(t.get("label") or ""):
                r.check("vat_rate_known", rate in VAT_RATES[country], [f"taxes[{i}].rate"],
                        f"VAT rate {rate:g} % is not a {country} rate ({', '.join(f'{x:g}' for x in sorted(VAT_RATES[country]))})",
                        severity="warning")
        for i, it in enumerate(d.get("line_items") or []):
            rate = _num(it.get("tax_rate"))
            if rate is not None and rate not in VAT_RATES[country]:
                r.check("vat_rate_known", False, [f"line_items[{i}]"],
                        f"Line {i + 1}: VAT rate {rate:g} % is not a {country} rate", severity="warning")
    else:
        r.check("vat_rate_known", None, [])

    for party, sev in (("vendor", "error"), ("customer", "warning")):
        p = d.get(party) or {}
        french = _party_country(p) == "FR" or (party == "vendor" and country == "FR")
        for key in ("tax_id", "vat_number"):
            v = p.get(key)
            if not v:
                continue
            kind, ok, msg = check_tax_id(v)
            if ok is None:
                r.check("tax_id_format", None, [])
                r.issue("tax_id_unrecognized", "info", f"{party.title()} {key}: {msg}", [f"{party}.{key}"])
            elif not ok and kind in ("SIREN", "SIRET") and not french:
                # a 9/14-digit id on a non-French party (Moroccan, US...) is not necessarily a SIREN/SIRET
                r.check("tax_id_format", None, [])
                r.issue("tax_id_unrecognized", "info", f"{party.title()} {key} {v}: not a valid SIREN/SIRET "
                        "(fine if it is not a French id)", [f"{party}.{key}"])
            else:
                r.check("tax_id_format", ok, [f"{party}.{key}"], f"{party.title()} {msg}", severity=sev)
        for key, (pattern, label) in MA_IDS.items():
            v = p.get(key)
            if not v:
                continue
            digits = re.sub(r"\D", "", v)
            ok = bool(re.fullmatch(pattern, digits))
            r.check("tax_id_format", ok, [f"{party}.{key}"], f"{party.title()} {label} '{v}' should be {MA_ID_HELP[key]}",
                    severity=sev if key == "ice" else "warning")
    if country == "MA" or _party_country(d.get("vendor") or {}) == "MA":
        if not (d.get("vendor") or {}).get("ice"):
            r.issue("ice_missing", "warning", "Vendor ICE missing (mandatory on Moroccan invoices)", ["vendor.ice"])
    def _id(p):
        return re.sub(r"\W", "", (p.get("ice") or p.get("vat_number") or p.get("tax_id") or "").upper())
    vt, ct = _id(d.get("vendor") or {}), _id(d.get("customer") or {})
    if vt and ct:
        r.check("parties_distinct", vt != ct, ["vendor.tax_id", "customer.tax_id"],
                "Vendor and customer have the same tax id: parties swapped or misread", code="conflict_parties")
    vn, cn = _canon((d.get("vendor") or {}).get("name") or ""), _canon((d.get("customer") or {}).get("name") or "")
    if vn and cn and vn == cn:
        r.issue("conflict_parties", "warning", "Vendor and customer have the same name", ["vendor.name", "customer.name"])


def _currency_rules(r: _Report, d: dict, sources: dict):
    cur = d.get("currency")
    if not cur:
        r.issue("currency_missing", "warning", "No currency found on the invoice", ["currency"])
        r.check("currency", None, [])
        return
    if cur not in _ISO_CURRENCIES:
        r.issue("currency_unknown", "warning", f"Currency '{cur}' is not a known ISO 4217 code", ["currency"])
    conflicts = []
    for path, src in sources.items():
        orig = src.get("original_value")
        if isinstance(orig, dict):
            orig = " ".join(str(orig.get(k) or "") for k in ("unit_price", "amount"))
        if not isinstance(orig, str) or path == "currency" or not re.search(r"\d", orig):
            continue
        seen = currency_in_text(orig)
        if seen and seen != cur:
            conflicts.append(path)
    r.check("currency", not conflicts, ["currency"] + conflicts,
            f"Amounts printed in another currency than {cur}: {', '.join(conflicts[:5])}", code="conflict_currency")


def _date_rules(r: _Report, d: dict, sources: dict):
    for k in ("invoice_date", "due_date"):
        orig = (sources.get(k) or {}).get("original_value")
        if orig and not d.get(k) and str(orig).strip().lower() not in ("null", "none", "n/a"):
            r.check("dates", False, [k], f"{k.replace('_', ' ').capitalize()} '{orig}' could not be read as a date")
    inv, due = d.get("invoice_date"), d.get("due_date")
    try:
        inv_d = date.fromisoformat(inv) if inv else None
        due_d = date.fromisoformat(due) if due else None
    except ValueError:
        return
    if inv_d:
        if inv_d > date.today() + timedelta(days=1):
            r.check("dates", False, ["invoice_date"], f"Invoice date {inv} is in the future", severity="warning")
        elif inv_d < date.today() - timedelta(days=3650):
            r.check("dates", False, ["invoice_date"], f"Invoice date {inv} is more than 10 years old", severity="warning")
        else:
            r.check("dates", True, ["invoice_date"])
    if inv_d and due_d:
        r.check("dates", due_d >= inv_d, ["due_date", "invoice_date"], f"Due date {due} is before invoice date {inv}",
                severity="warning")


def quality_issues(document: dict) -> list[dict]:
    out = []
    names = {"blurry": "looks blurry", "low_contrast": "has low contrast", "low_resolution": "has low resolution"}
    for pg in document.get("pages", []):
        q = pg.get("quality") or {}
        for f in q.get("flags") or []:
            out.append({"code": f"quality_{f}", "severity": "warning", "page": pg["page"], "fields": [],
                        "message": f"Page {pg['page']} {names.get(f, f)} (blur {q.get('blur')}, contrast {q.get('contrast')})"})
        if pg.get("orientation"):
            out.append({"code": "rotated", "severity": "info", "page": pg["page"], "fields": [],
                        "message": f"Page {pg['page']} text is rotated {pg['orientation']}°"})
    return out


# ---------------------------------------------------------------- entry point

def verify(data: dict, sources: dict, document: dict | None, *, invoice_id: int | None, cfg: dict,
           extra_issues: list[dict] | None = None, human_fields: set[str] | None = None) -> dict:
    document = document or {"pages": []}
    human_fields = human_fields or set()
    r = _Report()
    text = layout.full_text(document)
    have_text = layout.has_full_text(document)
    doc_type = data.get("document_type") or "invoice"
    threshold = float(cfg.get("review_threshold") or 0.6)

    if doc_type == "other":
        r.issue("not_invoice", "error", "The document does not look like an invoice or receipt", ["document_type"])
    elif doc_type == "quote":
        r.issue("quote", "warning", "The document is a quote (devis), not an invoice", ["document_type"])

    flat = {
        **{k: data.get(k) for k in ("invoice_number", "invoice_date", "due_date", "purchase_order", "currency",
                                     "subtotal", "discount", "shipping", "total", "amount_paid", "amount_due",
                                     "payment_terms", "payment_details", "notes")},
        **{f"{p}.{k}": v for p in ("vendor", "customer") for k, v in (data.get(p) or {}).items()},
    }
    for i, t in enumerate(data.get("taxes") or []):
        flat.update({f"taxes[{i}].{k}": v for k, v in t.items()})
    for i, it in enumerate(data.get("line_items") or []):
        flat[f"line_items[{i}]"] = it if any(v is not None for v in it.values()) else None

    mandatory = _mandatory(doc_type)
    for f in mandatory:
        missing = flat.get(f) in (None, "")
        r.check("mandatory_fields", not missing, [f] if missing else [], f"Missing mandatory field: {f}")

    _arithmetic(r, data, sources, text)
    _tax_rules(r, data)
    _currency_rules(r, data, sources)
    _date_rules(r, data, sources)

    if invoice_id is not None and data.get("invoice_number"):
        vendor = data.get("vendor") or {}
        dups = db.find_duplicates(data["invoice_number"], vendor.get("ice") or vendor.get("vat_number") or vendor.get("tax_id"),
                                  vendor.get("name"), invoice_id)
        r.check("duplicate_invoice", not dups, ["invoice_number"],
                f"Possible duplicate: invoice number {data['invoice_number']} from the same supplier already "
                f"exists (#{', #'.join(map(str, dups))})", code="duplicate_invoice")

    # evidence + confidence per field
    page_flags = {pg["page"]: len((pg.get("quality") or {}).get("flags") or []) for pg in document.get("pages", [])}
    confidence, evidence = {}, {}
    not_found = []
    for path, value in flat.items():
        if value in (None, ""):
            if path in mandatory:
                confidence[path] = 0.0
            continue
        if path in human_fields:
            confidence[path], evidence[path] = 1.0, "human"
            continue
        src = sources.get(path)
        st = _evidence_status(src, text, have_text) if src else "unverifiable"
        evidence[path] = st
        c = _BASE.get(st, 0.55)
        if src and src.get("inferred_from"):
            c = min(c, 0.7)
        c += 0.1 * min(2, r.good.get(path, 0)) - 0.35 * min(2, r.bad.get(path, 0))
        pages = {e.get("page") for e in (src or {}).get("evidence") or [] if e.get("page")}
        c -= 0.1 * min(2, max((page_flags.get(p, 0) for p in pages), default=0))
        confidence[path] = round(max(0.0, min(1.0, c)), 2)
        if st == "not_found":
            not_found.append(path)
    if not_found:
        r.issue("evidence_not_found", "warning",
                "Not found in the document text (possible misread or invented value): " + ", ".join(not_found[:8])
                + (f" and {len(not_found) - 8} more" if len(not_found) > 8 else ""), not_found)

    for iss in extra_issues or []:
        r.issues.append({"fields": [], **iss})

    low = [f for f in mandatory if confidence.get(f, 0) < threshold]
    errors = [i for i in r.issues if i["severity"] == "error"]
    if low:
        r.issue("low_confidence", "error" if not errors else "warning",
                f"Low confidence on mandatory field(s): {', '.join(low)}", low)
        errors = [i for i in r.issues if i["severity"] == "error"]
    values = [confidence[f] for f in confidence]
    mand = [confidence.get(f, 0.0) for f in mandatory]
    overall = round(0.5 * (sum(values) / len(values) if values else 0) + 0.5 * (min(mand) if mand else 0), 2)
    order = {"error": 0, "warning": 1, "info": 2}
    r.issues.sort(key=lambda i: order.get(i["severity"], 3))
    return {
        "status": "needs_review" if errors else "validated",
        "confidence": overall,
        "errors": len(errors),
        "warnings": sum(1 for i in r.issues if i["severity"] == "warning"),
        "issues": r.issues,
        "checks": r.checks,
        "field_confidence": confidence,
        "evidence": evidence,
        "threshold": threshold,
    }
