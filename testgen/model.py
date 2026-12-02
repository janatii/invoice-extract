"""Invoice spec -> ground truth, plus number/date/id formatting in many conventions.

A scenario describes an invoice (parties, lines, taxes, quirks). `truth(spec)` computes what a perfect
extraction must return, in the engine's own `data` schema, so the evaluator can compare field by field.
"""
import random
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal


def money(x) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- spec

@dataclass
class Party:
    name: str
    address: str = ""
    ice: str | None = None
    if_number: str | None = None
    rc: str | None = None
    patente: str | None = None
    cnss: str | None = None
    tax_id: str | None = None        # SIREN/SIRET or other company id
    vat_number: str | None = None
    email: str | None = None
    phone: str | None = None
    iban: str | None = None
    name_ar: str | None = None       # printed next to the name on bilingual invoices


@dataclass
class Line:
    desc: str
    qty: float
    price: float                     # unit price HT (or TTC when spec.prices_ttc)
    rate: float = 20                 # VAT %
    unit: str | None = None
    ref: str | None = None
    disc_pct: float | None = None    # line discount %
    desc2: str | None = None         # second line (wrapped detail / subtitle)


@dataclass
class Spec:
    id: str
    title: str                       # what the scenario tests
    lang: str = "fr"                 # fr | en | es | de | ar-fr
    layout: str = "classic"          # classic | modern | text | receipt | bilingual | landscape | template
    numfmt: str = "fr"               # fr | fr_nbsp | fr_narrow | en | de | ch
    datefmt: str = "dmy"             # dmy | mdy | iso | long_fr | long_en | dmon
    currency: str = "MAD"
    cur_style: str = "DH"            # how the currency is printed: DH | MAD | Dhs | € | EUR | $ | £ | prefix forms
    cur_prefix: bool = False
    doc_type: str = "invoice"        # invoice | credit_note | quote | receipt
    number: str = "FA-2026-0001"
    issued: date = date(2026, 11, 28)
    due: date | None = None
    po: str | None = None
    vendor: Party = None
    customer: Party = None
    lines: list = field(default_factory=list)
    prices_ttc: bool = False
    global_disc_pct: float | None = None
    shipping: float | None = None    # HT, taxed at shipping_rate; 0 = printed as free
    shipping_rate: float = 20
    stamp_duty: bool = False         # Moroccan droit de timbre 0.25 % of TTC (cash payments)
    withholding_pct: float | None = None   # RAS on services (lines with rate>0 and ref not starting DEB-)
    deposit: float | None = None
    vat_note: str | None = None      # exemption / reverse charge mention
    payment_terms: str | None = None
    payment_details: str | None = None
    words: bool = False              # amount in words (Moroccan habit)
    effects: list = field(default_factory=list)  # stamp | watermark | scan | photo | rotate90 | visual_arabic ...
    total_override: float | None = None  # print a wrong total on purpose
    expect_status: str = "validated"
    expect_issues: list = field(default_factory=list)
    notes: str = ""
    sign: int = 1                    # -1 for credit notes


# ---------------------------------------------------------------- ground truth

def compute(spec: Spec) -> dict:
    """Line amounts, VAT summary per rate and totals, rounded like a real invoicing tool."""
    lines, bases = [], {}
    for ln in spec.lines:
        gross = ln.qty * ln.price
        if ln.disc_pct:
            gross *= 1 - ln.disc_pct / 100
        amount = money(gross)
        ht = money(amount / (1 + ln.rate / 100)) if spec.prices_ttc else amount
        lines.append({"line": ln, "amount": amount * spec.sign, "ht": ht})
        bases[ln.rate] = bases.get(ln.rate, 0) + ht
    subtotal = money(sum(x["ht"] for x in lines))
    disc = money(subtotal * spec.global_disc_pct / 100) if spec.global_disc_pct else None
    if disc:
        bases = {r: b * (1 - spec.global_disc_pct / 100) for r, b in bases.items()}
    if spec.shipping:
        bases[spec.shipping_rate] = bases.get(spec.shipping_rate, 0) + spec.shipping
    taxes = []
    for rate in sorted(bases, reverse=True):
        base = money(bases[rate])
        taxes.append({"rate": rate, "base": base, "amount": money(base * rate / 100)})
    if spec.vat_note and all(t["rate"] == 0 for t in taxes):
        taxes = [] if "293" in spec.vat_note or "autoliq" in spec.vat_note.lower() or "reverse" in spec.vat_note.lower() else taxes
    vat = money(sum(t["amount"] for t in taxes))
    total = money(subtotal - (disc or 0) + (spec.shipping or 0) + vat)
    stamp = money(total * 0.0025) if spec.stamp_duty else None
    if stamp:
        total = money(total + stamp)
    wh_base = money(sum(x["ht"] for x in lines if x["line"].rate > 0 and not (x["line"].ref or "").startswith("DEB")))
    wh = money(wh_base * spec.withholding_pct / 100) if spec.withholding_pct else None
    due = money(total - (wh or 0) - (spec.deposit or 0))
    s = spec.sign
    return {"lines": lines, "subtotal": subtotal * s, "discount": disc, "taxes": taxes, "vat": vat * s,
            "stamp": stamp, "total": total * s, "withholding": wh, "wh_base": wh_base, "deposit": spec.deposit,
            "due": due * s}


def truth(spec: Spec) -> dict:
    c = compute(spec)
    s = spec.sign
    taxes = [{"rate": t["rate"], "base": t["base"] * s, "amount": t["amount"] * s} for t in c["taxes"]]
    if c["stamp"]:
        taxes.append({"rate": 0.25, "base": None, "amount": c["stamp"]})

    def party(p: Party | None) -> dict:
        p = p or Party("")
        name = f"{p.name} ({p.name_ar})" if p.name_ar else p.name
        return {"name": name or None, "ice": p.ice, "if_number": p.if_number, "rc": p.rc, "patente": p.patente,
                "cnss": p.cnss, "tax_id": p.tax_id, "vat_number": p.vat_number}

    vendor, customer = party(spec.vendor), party(spec.customer)
    number, issued, po = spec.number, spec.issued.isoformat(), spec.po
    subtotal = c["subtotal"]
    # Only what the layout actually prints can be expected back.
    if spec.layout == "text":
        vendor = {**{k: None for k in vendor}, "name": vendor["name"], "ice": vendor["ice"], "if_number": vendor["if_number"]}
        customer = {**{k: None for k in customer}, "name": customer["name"], "ice": customer["ice"]}
    elif spec.layout == "receipt":
        vendor = {**{k: None for k in vendor}, "name": vendor["name"].upper(), "ice": vendor["ice"]}
        customer = {k: None for k in customer}
        subtotal = None          # a ticket prints the TTC total and "dont TVA" only
    elif spec.layout == "template":
        vendor = {k: None for k in vendor}
        customer = {k: None for k in customer}
        number = issued = po = None
    if spec.vendor and spec.vendor.ice and len(spec.vendor.ice) != 15:
        vendor = {**vendor, "ice": None, "tax_id": spec.vendor.ice}   # engine keeps it as tax id (ice_moved)

    return {
        "document_type": {"invoice": "invoice", "credit_note": "credit_note", "quote": "quote",
                          "receipt": "receipt"}[spec.doc_type],
        "invoice_number": number, "invoice_date": issued,
        "due_date": spec.due.isoformat() if spec.due else None, "purchase_order": po,
        "currency": spec.currency, "language": spec.lang.split("-")[-1] if spec.lang != "ar-fr" else "fr",
        "vendor": vendor, "customer": customer,
        "line_items": [{"reference": x["line"].ref, "quantity": x["line"].qty * (1 if s > 0 else 1),
                        "unit_price": x["line"].price, "amount": x["amount"]} for x in c["lines"]],
        "subtotal": subtotal, "discount": c["discount"],
        "shipping": spec.shipping if spec.shipping is not None else None,
        "taxes": taxes, "total": spec.total_override if spec.total_override is not None else c["total"],
        "withholding_tax": c["withholding"], "amount_paid": c["deposit"], "amount_due": c["due"],
        "expect": {"status": spec.expect_status, "issues": spec.expect_issues},
    }


# ---------------------------------------------------------------- formatting

NBSP, NNBSP = " ", " "


def fmt_num(x: float, style: str, decimals: int = 2) -> str:
    neg = x < 0
    s = f"{abs(x):,.{decimals}f}"            # 1,234.56
    if style == "en":
        out = s
    elif style == "de":
        out = s.replace(",", "X").replace(".", ",").replace("X", ".")
    elif style == "ch":
        out = s.replace(",", "'")
    else:
        sep = {"fr": " ", "fr_nbsp": NBSP, "fr_narrow": NNBSP}.get(style, " ")
        out = s.replace(",", "X").replace(".", ",").replace("X", sep)
    return ("−" if style == "fr_narrow" else "-") + out if neg else out


def fmt_money(x: float, spec: Spec) -> str:
    n = fmt_num(x, spec.numfmt)
    if spec.cur_prefix:
        return f"{spec.cur_style}{'' if spec.cur_style in '$£€' else ' '}{n}"
    return f"{n} {spec.cur_style}"


def fmt_qty(q: float, spec: Spec) -> str:
    if float(q).is_integer():
        return str(int(q))
    return fmt_num(q, spec.numfmt, 2).rstrip("0").rstrip(",.")


MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
             "novembre", "décembre"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December"]


def fmt_date(d: date, style: str) -> str:
    return {"dmy": f"{d:%d/%m/%Y}", "mdy": f"{d:%m/%d/%Y}", "iso": d.isoformat(),
            "long_fr": f"{d.day} {MONTHS_FR[d.month - 1]} {d.year}",
            "long_en": f"{MONTHS_EN[d.month - 1]} {d.day}, {d.year}",
            "dmon": f"{d.day:02d}-{MONTHS_EN[d.month - 1][:3]}-{d.year}",
            "dot": f"{d:%d.%m.%Y}"}[style]


_UNITS = ["zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf", "dix", "onze", "douze",
          "treize", "quatorze", "quinze", "seize"]
_TENS = {20: "vingt", 30: "trente", 40: "quarante", 50: "cinquante", 60: "soixante"}


def words_fr(n: int) -> str:
    """Integer -> French words (Moroccan "arrêtée à la somme de ..." line)."""
    if n < 17:
        return _UNITS[n]
    if n < 20:
        return "dix-" + _UNITS[n - 10]
    if n < 70:
        t, u = divmod(n, 10)
        return _TENS[t * 10] + ("" if u == 0 else " et un" if u == 1 else "-" + _UNITS[u])
    if n < 80:
        return "soixante" + (" et onze" if n == 71 else "-" + words_fr(n - 60))
    if n < 100:
        return "quatre-vingt" + ("s" if n == 80 else "-" + words_fr(n - 80))
    if n < 1000:
        h, r = divmod(n, 100)
        head = "cent" if h == 1 else _UNITS[h] + " cent" + ("s" if r == 0 else "")
        return head + ("" if r == 0 else " " + words_fr(r))
    if n < 1_000_000:
        t, r = divmod(n, 1000)
        head = "mille" if t == 1 else words_fr(t) + " mille"
        return head + ("" if r == 0 else " " + words_fr(r))
    m, r = divmod(n, 1_000_000)
    return words_fr(m) + " million" + ("s" if m > 1 else "") + ("" if r == 0 else " " + words_fr(r))


# ---------------------------------------------------------------- identifiers

def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def siren(rng: random.Random) -> str:
    while True:
        s = "".join(str(rng.randint(0, 9)) for _ in range(9))
        if s[0] != "0" and luhn_ok(s):
            return s


def siret(rng: random.Random, sir: str) -> str:
    while True:
        s = sir + "".join(str(rng.randint(0, 9)) for _ in range(5))
        if luhn_ok(s):
            return s


def fr_vat(sir: str) -> str:
    return f"FR{(12 + 3 * (int(sir) % 97)) % 97:02d}{sir}"


def ice(rng: random.Random, digits: int = 15) -> str:
    return "00" + "".join(str(rng.randint(0, 9)) for _ in range(digits - 2))


def digits(rng: random.Random, n: int) -> str:
    return str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(n - 1))
