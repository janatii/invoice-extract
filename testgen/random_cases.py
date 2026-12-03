"""Random invoices from the same building blocks as the hand-written scenarios: a hold-out set that the
pipeline was never tuned on. Same seed -> same files and truth.

    python -m testgen.generate --random 30 --seed 7      # -> testgen/out_random/
"""
import random
from datetime import date, timedelta

from .model import Line, Party, Spec, digits, fr_vat, ice, siren, siret

MA_CITIES = ["Casablanca", "Rabat", "Tanger", "Fès", "Marrakech", "Agadir", "Oujda", "Kénitra", "Meknès", "Tétouan"]
MA_VENDORS = ["Atlas Informatique SARL", "Sahara Logistique SA", "Bureau Plus Maroc SARL", "Rif Matériaux SARL",
              "Oasis Agro SA", "Nord Electric SARL", "Imprimerie Al Amal", "Clinique Vétérinaire Anfa",
              "Garage Moderne Hay Riad", "Cabinet Benali Expertise", "TechnoServ Maroc SARL", "Hôtel Les Palmiers SA"]
MA_CLIENTS = ["Société Marocaine des Eaux SA", "Groupe Chaabi Distribution", "Office Régional de Tourisme",
              "Lycée Ibn Khaldoun", "Coopérative Laitière Al Wifaq", "Ciments du Sud SA", "Banque Populaire Agence 12"]
NAMES_AR = ["شركة الأطلس للمعلوميات", "تعاونية الوفاق للحليب", "شركة الصحراء للوجستيك", "مطبعة الأمل"]

CATALOG = {
    "fr": [("Ordinateur portable 14\" i5/16Go", "u", 6900), ("Ramette papier A4 80 g", "rame", 42.5),
           ("Cartouche toner noir HP 59A", "u", 1150), ("Prestation de maintenance informatique", "h", 450),
           ("Location véhicule utilitaire", "jour", 690), ("Ciment CPJ 45 (sac 50 kg)", "sac", 78),
           ("Fer à béton Ø12 (barre 12 m)", "barre", 96.4), ("Formation Excel avancé", "jour", 3200),
           ("Nettoyage des locaux (mensuel)", "mois", 5400), ("Repas d'affaires", "couvert", 185),
           ("Hébergement chambre double", "nuit", 920), ("Abonnement fibre 200 Mb/s", "mois", 499),
           ("Peinture acrylique blanche 20 L", "seau", 615.75), ("Conseil juridique", "h", 1250),
           ("Transport Casablanca – Fès", "voyage", 3800), ("Chaise de bureau ergonomique", "u", 1890)],
    "en": [("Laptop 14\" i5 16GB", "pc", 899), ("Printer paper A4, case", "case", 42.5), ("IT support", "hr", 95),
           ("Van rental", "day", 120), ("Consulting services", "hr", 150), ("Office chair", "ea", 239.99),
           ("Cloud hosting (monthly)", "mo", 79), ("Training workshop", "day", 1200), ("Catering", "pers", 24.5)],
    "de": [("Notebook 14 Zoll", "Stk", 849), ("Kopierpapier A4", "Karton", 38.9), ("IT-Support", "Std", 95),
           ("Fachbuch Steuerrecht", "Stk", 64.9), ("Bürostuhl", "Stk", 279), ("Wartungsvertrag", "Monat", 150)],
    "es": [("Portátil 14 pulgadas", "ud", 799), ("Papel A4 caja", "caja", 36.9), ("Consultoría", "h", 85),
           ("Informe técnico", "ud", 1200), ("Silla de oficina", "ud", 219)],
}

LOCALES = {
    # lang, currency, (cur_style, prefix) options, numfmts, datefmts, VAT rates, number pattern
    "ma": ("fr", "MAD", [("DH", False), ("MAD", False), ("Dhs", False), ("MAD", True)],
           ["fr", "fr_nbsp", "fr_narrow"], ["dmy", "long_fr", "dmon"], [20, 20, 20, 14, 10, 7], "FA-2026-{n:04d}"),
    "ar": ("ar-fr", "MAD", [("DH", False)], ["fr"], ["dmy"], [20, 20, 14, 10], "FA-2026-{n:04d}"),
    "fr": ("fr", "EUR", [("€", False), ("EUR", False)], ["fr_nbsp", "fr"], ["dmy", "long_fr"], [20, 20, 10, 5.5],
           "F{n:05d}"),
    "us": ("en", "USD", [("$", True)], ["en"], ["mdy", "long_en", "iso"], [8.25, 7.5, 6.35], "INV-{n:05d}"),
    "uk": ("en", "GBP", [("£", True)], ["en"], ["long_en", "dmy"], [20, 20, 5], "INV-{n:04d}"),
    "de": ("de", "EUR", [("€", False)], ["de"], ["dot", "dmy"], [19, 19, 7], "RE-2026-{n:04d}"),
    "es": ("es", "EUR", [("€", False)], ["de"], ["dmy"], [21, 21, 10], "2026/A/{n:04d}"),
}


def _ma_party(R, name, city, vendor):
    p = Party(name, f"{R.randint(1, 250)} {R.choice(['Boulevard Zerktouni', 'Avenue Hassan II', 'Rue Ibn Sina', 'Zone industrielle lot'])} "
                    f"{R.randint(2, 90)}\n{R.randint(10, 90)}000 {city}, Maroc",
              ice=ice(R), if_number=digits(R, 8))
    if vendor:
        p.rc, p.patente = f"{digits(R, 6)} {city}", digits(R, 8)
        if R.random() < 0.6:
            p.cnss = digits(R, 7)
        p.phone = f"+212 5 {R.randint(20, 39)} {R.randint(10, 99)} {R.randint(10, 99)} {R.randint(10, 99)}"
    return p


def _party(R, loc, vendor):
    if loc in ("ma", "ar"):
        names = MA_VENDORS if vendor else MA_CLIENTS
        p = _ma_party(R, R.choice(names), R.choice(MA_CITIES), vendor)
        if loc == "ar":
            p.name_ar = R.choice(NAMES_AR)
        return p
    if loc == "fr":
        s = siren(R)
        return Party(R.choice(["Durand Conseil SAS", "Atelier Moreau SARL", "Bureautique Lefèvre"]) if vendor else
                     R.choice(["Boulangerie Petit SARL", "Mairie de Vienne", "Clinique du Parc SA"]),
                     f"{R.randint(1, 99)} rue Victor Hugo\n{R.randint(10, 95)}000 {R.choice(['Lyon', 'Lille', 'Nantes'])}, France",
                     tax_id=siret(R, s), vat_number=fr_vat(s))
    if loc == "us":
        return Party(R.choice(["Pinecrest Supply Co.", "Blue River Tech LLC"]) if vendor else
                     R.choice(["Harbor Dental Group", "Oak Valley School District"]),
                     f"{R.randint(100, 9999)} Main Street\nAustin, TX 787{R.randint(10, 99)}",
                     tax_id=f"{R.randint(10, 99)}-{digits(R, 7)}" if vendor else None)
    if loc == "uk":
        return Party(R.choice(["Thames Office Ltd", "Pennine Tools Ltd"]) if vendor else "Kentish Bakery Ltd",
                     f"{R.randint(1, 200)} High Street\nLeeds LS1 {R.randint(1, 9)}AB",
                     vat_number=("GB" + digits(R, 9)) if vendor else None)
    if loc == "de":
        return Party(R.choice(["Müller Bürotechnik GmbH", "Schneider IT KG"]) if vendor else "Schmidt & Söhne KG",
                     f"Hauptstraße {R.randint(1, 120)}\n{R.randint(10, 99)}115 Berlin",
                     vat_number=("DE" + digits(R, 9)) if vendor else None)
    return Party(R.choice(["Consultoría Ibérica SL", "Soluciones Norte SA"]) if vendor else "Distribuciones Levante SA",
                 f"Calle Mayor {R.randint(1, 80)}\n280{R.randint(10, 99)} Madrid",
                 vat_number=("ESB" + digits(R, 8)) if vendor else None)


def random_spec(i: int, R: random.Random, prefix: str = "r") -> Spec:
    loc = R.choice(["ma"] * 6 + ["ar", "fr", "us", "uk", "de", "es"])
    lang, currency, curs, numfmts, datefmts, rates, numpat = LOCALES[loc]
    cur_style, cur_prefix = R.choice(curs)
    cat = CATALOG["fr" if lang in ("fr", "ar-fr") else lang]
    feats = []

    n_lines = R.choice([1, 2, 3, 3, 4, 5, 6, 8, 12, 25])
    multi_rate = loc != "ar" and R.random() < 0.3
    lines = []
    for item, unit, price in R.sample(cat, min(n_lines, len(cat))) + [R.choice(cat) for _ in range(max(0, n_lines - len(cat)))]:
        qty = R.choice([1, 1, 2, 3, 5, 10, 12, 24, 100]) if R.random() < 0.8 else round(R.uniform(0.25, 40), R.choice([1, 2]))
        price = round(price * R.uniform(0.7, 1.4), 2)
        rate = R.choice(rates) if multi_rate else rates[0]
        disc = R.choice([5, 10, 15, 20]) if R.random() < 0.12 else None
        lines.append(Line(item, qty, price, rate, unit, f"{item[:3].upper()}-{R.randint(10, 999)}", disc_pct=disc))
    if multi_rate:
        feats.append("multi-rate")
    if any(l.disc_pct for l in lines):
        feats.append("line-disc")

    layout = "bilingual" if loc == "ar" else R.choice(["classic"] * 4 + ["modern"] * 2 + ["landscape", "text"])
    if layout == "text" and n_lines > 8:
        layout = "classic"
    if layout == "text":          # the text-column layout has no discount column
        for l in lines:
            l.disc_pct = None
        feats = [f for f in feats if f != "line-disc"]
    kw = {}
    if loc in ("ma", "fr") and R.random() < 0.15 and not any(l.disc_pct for l in lines):
        kw["prices_ttc"] = True
        feats.append("ttc")
    if not kw.get("prices_ttc"):
        if R.random() < 0.15:
            kw["global_disc_pct"] = R.choice([2, 3, 5, 10])
            feats.append("global-disc")
        if R.random() < 0.15:
            kw["shipping"] = R.choice([0, 45, 150, 300])
            kw["shipping_rate"] = rates[0]
            feats.append("shipping")
    if loc == "ma" and R.random() < 0.15:
        kw["stamp_duty"] = True
        feats.append("timbre")
    if loc in ("ma", "es") and R.random() < 0.15 and not kw.get("prices_ttc"):
        kw["withholding_pct"] = 10 if loc == "ma" else 15
        feats.append("ras")
    if R.random() < 0.1:
        kw["deposit"] = R.choice([500, 1000, 2000])
        feats.append("deposit")
    if loc in ("ma", "ar") and R.random() < 0.3:
        kw["words"] = True

    doc_type, sign = "invoice", 1
    if R.random() < 0.08 and not kw.get("stamp_duty") and not kw.get("withholding_pct") and not kw.get("deposit"):
        doc_type, sign = "credit_note", -1
        feats.append("avoir")

    effects = []
    e = R.choice([None] * 7 + ["stamp", "watermark", "scan", "photo", "rotate90", "tiny"])
    if e == "tiny" and n_lines < 12:
        e = None
    if e == "photo" and n_lines > 12:   # a photo is one page
        e = None
    if e:
        effects.append(e)
        feats.append(e)

    issued = date(2026, 1, 1) + timedelta(days=R.randint(0, 340))
    vendor, customer = _party(R, loc, True), _party(R, loc, False)
    if loc == "ar":   # bilingual layout prints Arabic descriptions only as a second line sometimes
        if R.random() < 0.5:
            lines[0].desc2 = "منتوج محلي"
    sid = f"{prefix}{i:03d}_{loc}_{layout}" + ("_" + "-".join(feats[:3]) if feats else "")
    return Spec(sid, f"Random {loc}/{layout}: " + (", ".join(feats) or "plain"),
                lang=lang, layout=layout, numfmt=R.choice(numfmts), datefmt=R.choice(datefmts),
                currency=currency, cur_style=cur_style, cur_prefix=cur_prefix, doc_type=doc_type, sign=sign,
                number=numpat.format(n=R.randint(1, 9999)) if doc_type == "invoice" else f"AV-2026-{R.randint(1, 999):04d}",
                issued=issued, due=issued + timedelta(days=30) if R.random() < 0.6 else None,
                po=f"BC-{R.randint(1000, 9999)}" if R.random() < 0.4 else None,
                vendor=vendor, customer=customer, lines=lines, effects=effects,
                payment_terms=R.choice([None, "Virement 30 jours", "Chèque à réception", "Net 30"]),
                expect_status="validated", **kw)


def random_scenarios(n: int, seed: int) -> list[Spec]:
    R = random.Random(seed)
    prefix = "r" if seed == 7 else f"s{seed}r"     # seed 7 kept its first names; others can't collide
    return [random_spec(i, R, prefix) for i in range(1, n + 1)]
