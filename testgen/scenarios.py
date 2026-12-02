"""The edge cases. Each function returns one Spec; ids are stable so files and truth never drift."""
import random
from datetime import date

from .model import Line, Party, Spec, digits, fr_vat, ice, siren, siret

R = random.Random(2026)


def ma_vendor(name="Atlas Informatique SARL", city="Casablanca", **kw) -> Party:
    return Party(name, f"45 Boulevard Zerktouni, 3e étage\n20040 {city}, Maroc", ice=ice(R), if_number=digits(R, 8),
                 rc=f"{digits(R, 6)} {city}", patente=digits(R, 8), cnss=digits(R, 7), phone="+212 5 22 48 19 30",
                 email="compta@atlas-info.example.ma", **kw)


def ma_client(name="Société Marocaine des Eaux SA", city="Rabat", **kw) -> Party:
    return Party(name, f"Rue Oued Ziz, Agdal\n10090 {city}, Maroc", ice=ice(R), if_number=digits(R, 8),
                 rc=digits(R, 5), **kw)


def fr_party(name, city="Lyon") -> Party:
    s = siren(R)
    return Party(name, f"12 rue de la République\n69002 {city}, France", tax_id=siret(R, s), vat_number=fr_vat(s),
                 email="facturation@" + name.split()[0].lower() + ".example.fr")


IT = [Line("Ordinateur portable Dell Latitude 5450 i7/16Go/512Go", 3, 11900, 20, "u", "PC-DL-5450"),
      Line("Licence Microsoft 365 Business Standard (12 mois)", 10, 1490, 20, "lic", "LIC-M365-BS"),
      Line("Installation et configuration sur site", 1.5, 2400, 20, "jour", "SRV-INST")]


def s01():
    return Spec("01_fr_classic_ma", "Moroccan invoice, classic bordered layout, TVA 20 %, all five ids",
                number="FA-2026-0418", vendor=ma_vendor(), customer=ma_client(), lines=list(IT), po="BC-7781",
                due=date(2026, 12, 28), payment_terms="Virement 30 jours", words=True,
                payment_details="Attijariwafa bank — RIB 007 780 0001234567890123 45")


def s02():
    return Spec("02_fr_multi_rate", "Four Moroccan VAT rates (20/14/10/7) plus an exempt line; VAT summary table",
                number="FA-2026-0502", vendor=ma_vendor("Maghreb Distribution SA"), customer=ma_client(),
                lines=[Line("Transport routier Casablanca – Agadir", 2, 4800, 14, "voyage", "TRN-01"),
                       Line("Hébergement hôtelier (nuitées)", 6, 850, 10, "nuit", "HEB-02"),
                       Line("Eau minérale 1,5 L (pack de 6)", 40, 21.5, 7, "pack", "ALI-03"),
                       Line("Prestation de conseil", 2, 6000, 20, "jour", "CNS-04"),
                       Line("Formation professionnelle (exonérée)", 1, 3500, 0, "forfait", "FOR-05")],
                vat_note="Formation exonérée de TVA (article 91 du CGI)", payment_terms="Chèque à réception")


def s03():
    return Spec("03_fr_cash_stamp_deposit", "Cash payment: droit de timbre 0.25 %, deposit already paid, net à payer",
                number="FA-2026-1193", vendor=ma_vendor("Méditerranée Transit SA", "Tanger"), customer=ma_client(),
                lines=[Line("Manutention portuaire et dépotage conteneur 40'", 1, 4200, 20, "forfait", "MAN-04"),
                       Line("Transport national Tanger – Marrakech", 2, 6500, 14, "voyage", "TRN-02")],
                stamp_duty=True, deposit=8000, payment_terms="Espèces (droit de timbre 0,25 %)")


def s04():
    return Spec("04_fr_ras_withholding", "Consulting fees with retenue à la source 10 % (not on re-billed expenses)",
                number="FA-2026-0872", vendor=ma_vendor("Cabinet Conseil Maghreb SARL", "Rabat"), customer=ma_client(),
                lines=[Line("Audit fiscal et conformité comptable T4 2026", 1, 18000, 20, "mission", "AUD-FISC-Q4"),
                       Line("Assistance juridique — rédaction PV d'AG", 6, 1250, 20, "h", "JUR-SOC-03"),
                       Line("Frais de déplacement refacturés (débours)", 1, 2200, 20, "forfait", "DEB-OUA-01")],
                withholding_pct=10, payment_terms="Virement 30 jours")


def s05():
    return Spec("05_bilingual_ar_rtl", "French/Arabic labels, Arabic company names in logical order (shaped glyphs)",
                layout="bilingual", lang="ar-fr", number="FA-2026-0911",
                vendor=ma_vendor("Coopérative Agricole Souss", "Agadir", name_ar="تعاونية سوس الفلاحية"),
                customer=ma_client("Énergie Solaire du Sud SA", "Ouarzazate", name_ar="شركة الطاقة الشمسية للجنوب"),
                lines=[Line("Huile d'argan cosmétique 1 L", 24, 380, 20, "L", "ARG-1L",
                            desc2="زيت أركان تجميلي"),
                       Line("Amlou traditionnel 500 g", 60, 95, 20, "pot", "AML-500")])


def s06():
    s = s05()
    s.id, s.title = "06_bilingual_ar_visual", "Same as 05 but the PDF text layer stores Arabic in visual (reversed) order"
    s.number, s.effects = "FA-2026-0912", ["visual_arabic"]
    return s


def s07():
    v = fr_party("Studio Graphique Martin", "Nantes")
    v.vat_number = None
    return Spec("07_fr_auto_entrepreneur", "French micro-entrepreneur: no VAT, 'TVA non applicable, art. 293 B du CGI'",
                currency="EUR", cur_style="€", numfmt="fr_nbsp", number="2026-047", vendor=v,
                customer=fr_party("Boulangerie Dupont SARL", "Rennes"),
                lines=[Line("Création logo et charte graphique", 1, 1200, 0), Line("Déclinaison cartes de visite", 2, 150, 0)],
                vat_note="TVA non applicable, art. 293 B du CGI", payment_terms="Virement à 30 jours fin de mois")


def s08():
    return Spec("08_fr_intracom_reverse", "EU B2B reverse charge: VAT 0, 'Autoliquidation', both intra-EU VAT numbers",
                currency="EUR", cur_style="EUR", number="F2026-00321", vendor=fr_party("Logiciels Durand SAS"),
                customer=Party("Bauer Maschinenbau GmbH", "Industriestraße 4\n70565 Stuttgart, Deutschland",
                               vat_number="DE" + digits(R, 9)),
                lines=[Line("Licence logicielle annuelle", 1, 8400, 0), Line("Maintenance premium", 12, 150, 0)],
                vat_note="Autoliquidation — article 283-2 du CGI / Reverse charge, art. 196 Directive 2006/112/CE")


def s09():
    return Spec("09_en_us_letter", "US invoice: Letter size, mm/dd/yyyy, $ prefix, 1,234.56, sales tax, shipping",
                lang="en", currency="USD", cur_style="$", cur_prefix=True, numfmt="en", datefmt="mdy",
                number="INV-10442", issued=date(2026, 3, 4), due=date(2026, 4, 3), po="PO-55120",
                vendor=Party("Pinecrest Supply Co.", "1840 Market Street, Suite 300\nSan Francisco, CA 94103",
                             tax_id="94-" + digits(R, 7), phone="(415) 555-0142"),
                customer=Party("Harbor Dental Group LLC", "77 Ocean Ave\nSanta Cruz, CA 95060"),
                lines=[Line("Nitrile exam gloves, box of 100", 40, 12.49, 8.25, "box", "GLV-100"),
                       Line("Autoclave sterilization pouches", 12, 18.9, 8.25, "pack", "STR-PCH")],
                shipping=45, shipping_rate=8.25, payment_terms="Net 30")


def s10():
    return Spec("10_en_uk_gbp", "UK VAT invoice: GBP, 'December 2, 2026' dates, VAT 20 % and 5 %",
                lang="en", currency="GBP", cur_style="£", cur_prefix=True, numfmt="en", datefmt="long_en",
                number="UK-2026-118", issued=date(2026, 12, 2),
                vendor=Party("Thames Office Ltd", "22 Bankside\nLondon SE1 9TG", vat_number="GB" + digits(R, 9)),
                customer=Party("Kentish Bakery Ltd", "4 High Street\nCanterbury CT1 2JE"),
                lines=[Line("Ergonomic office chair", 4, 189, 20), Line("Children's car seat", 1, 120, 5)])


def s11():
    return Spec("11_de_number_format", "German invoice: 1.234,56 €, dd.mm.yyyy, USt. 19 % and 7 %",
                lang="de", currency="EUR", cur_style="€", numfmt="de", datefmt="dot", number="RE-2026-7719",
                vendor=Party("Müller Bürotechnik GmbH", "Hauptstraße 12\n10115 Berlin", vat_number="DE" + digits(R, 9)),
                customer=Party("Schmidt & Söhne KG", "Lindenweg 3\n80331 München"),
                lines=[Line("Laserdrucker Farbe", 2, 1249, 19), Line("Fachbuch Steuerrecht", 3, 64.9, 7)])


def s12():
    return Spec("12_discounts_free_shipping", "Line discounts %, global discount 5 %, shipping printed as free",
                number="FA-2026-0640", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Écran 27\" IPS QHD", 5, 3290, 20, "u", "ECR-27", disc_pct=10),
                       Line("Clavier sans fil AZERTY", 5, 420, 20, "u", "CLV-AZ", disc_pct=15),
                       Line("Câble HDMI 2 m", 10, 79, 20, "u", "CAB-HD")],
                global_disc_pct=5, shipping=0)


def s13():
    return Spec("13_prices_ttc", "Lines priced TTC (tax included); VAT computed back from TTC",
                number="FA-2026-0715", vendor=ma_vendor("Librairie Al Andalous"), customer=ma_client(),
                lines=[Line("Manuels scolaires lot primaire", 15, 264, 20, "lot"), Line("Cartables", 15, 180, 20, "u")],
                prices_ttc=True)


def s14():
    return Spec("14_credit_note", "Credit note (Avoir): negative amounts referring to an invoice",
                doc_type="credit_note", number="AV-2026-0031", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Retour : licence Microsoft 365 (non utilisée)", 2, 1490, 20, "lic", "LIC-M365-BS")],
                sign=-1, notes="Avoir sur facture FA-2026-0418", expect_status="validated")


def s15():
    return Spec("15_quote_devis", "Quote (Devis), not an invoice", doc_type="quote", number="DV-2026-0208",
                vendor=ma_vendor(), customer=ma_client(), lines=list(IT[:2]))


def s16():
    lines = [Line(f"Pièce détachée référence {1000 + i} — roulement à billes série {i % 7}", 1 + i % 4,
                  round(35 + i * 7.35, 2), 20, "u", f"PD-{1000 + i}") for i in range(58)]
    return Spec("16_multipage_58_lines", "58 lines over 3 pages: repeated header, carried subtotal ('Report')",
                number="FA-2026-1300", vendor=ma_vendor("Industrie Pièces Maroc SA"), customer=ma_client(),
                lines=lines)


def s17():
    return Spec("17_wrapped_rows", "Long descriptions with second lines and long codes that wrap",
                number="FA-2026-0877", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Audit fiscal & conformité comptable de l'exercice 2026, filiales incluses", 1, 18000, 20,
                            "mission", "AUD-FISC-2026-GRP-Q4", desc2="Mission forfaitaire — rapport et recommandations"),
                       Line("Assistance juridique & secrétariat des sociétés", 6, 1250, 20, "h", "JUR-SOC-03",
                            desc2="Rédaction PV d'assemblée générale et formalités au registre de commerce")])


def s18():
    return Spec("18_qty_price_one_cell", "Quantity and unit price printed in the same cell ('1 5 000,00')",
                number="FA-2026-0019", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Ordinateur portable HP ProBook", 1, 5000, 20), Line("Imprimante laser", 2, 1800, 20)],
                effects=["qty_price_cell"])


def s19():
    return Spec("19_text_columns_no_table", "No table lines at all: columns made of positioned text",
                layout="text", number="FA-2026-0333", vendor=ma_vendor("Imprimerie Najah"), customer=ma_client(),
                lines=[Line("Flyers A5 quadri recto-verso", 5000, 0.42, 20), Line("Affiches A2", 50, 18, 20),
                       Line("Livraison Casablanca", 1, 150, 20)], payment_terms="Virement")


def s20():
    return Spec("20_receipt_ticket", "80 mm cash register receipt, monospace, prices TTC", layout="receipt",
                doc_type="receipt", number="T-000482", vendor=ma_vendor("Carrefour Market Maarif"),
                customer=Party(""), prices_ttc=True, cur_style="DH",
                lines=[Line("LAIT CENTRALE 1L", 6, 7.5, 20), Line("PAIN COMPLET", 2, 12, 0),
                       Line("HUILE OLIVE 1L", 1, 89.9, 20), Line("CAFE MOULU 250G", 2, 39.5, 20)],
                payment_terms="CB **** 4417")


def s21():
    return Spec("21_decimal_quantities", "Decimal quantities (2.5 h, 0.75 t) and 3-decimal unit prices",
                number="FA-2026-0457", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Développement spécifique", 12.5, 650, 20, "h"), Line("Ciment CPJ 45", 0.75, 1480, 20, "t"),
                       Line("Gasoil (litres)", 213.4, 12.35, 10, "L")])


def s22():
    return Spec("22_stamp_watermark", "'PAYÉ' rubber stamp over the totals and a 'DUPLICATA' watermark",
                number="FA-2026-0601", vendor=ma_vendor(), customer=ma_client(), lines=list(IT[:2]),
                effects=["stamp", "watermark"])


def s23():
    s = s01()
    s.id, s.title, s.number, s.effects = "23_scan_skewed", "Scanned (image only, no text layer), 1-2.5° skew, speckle", "FA-2026-0423", ["scan"]
    return s


def s24():
    s = s02()
    s.id, s.title, s.number, s.effects = "24_photo_jpg", "Phone photo (JPEG): rotated 3-6°, uneven light, blur", "FA-2026-0524", ["photo"]
    return s


def s25():
    s = s12()
    s.id, s.title, s.number, s.effects = "25_rotated_page", "Page rotated 90° in the PDF", "FA-2026-0625", ["rotate90"]
    return s


def s26():
    s = s18()
    s.id, s.title, s.layout = "26_blank_template", "Blank template: XXXX, jj/mm/aaaa, 'Nom de la société'", "template"
    s.expect_status, s.expect_issues = "needs_review", ["blank_template"]
    return s


def s27():
    return Spec("27_total_math_error", "Vendor's own arithmetic error: printed total ≠ HT + TVA",
                number="FA-2026-0666", vendor=ma_vendor(), customer=ma_client(), lines=list(IT[:2]),
                total_override=56000, expect_status="needs_review", expect_issues=["total_math"])


def s28():
    v = ma_vendor()
    v.ice = v.ice[:-1]
    return Spec("28_invalid_ice", "Vendor ICE with 14 digits instead of 15", number="FA-2026-0028", vendor=v,
                customer=ma_client(), lines=list(IT[:1]), expect_issues=["tax_id_format"])


def s29():
    lines = [Line(f"Article {chr(65 + i % 26)}{i:03d} quincaillerie", 1 + i % 9, 12.5 + i, 20, "u") for i in range(40)]
    return Spec("29_tiny_dense", "6 pt font, 40 lines on one page", number="FA-2026-0040", vendor=ma_vendor(),
                customer=ma_client(), lines=lines, effects=["tiny"])


def s30():
    return Spec("30_landscape_9_columns", "A4 landscape, 9 columns incl. discount, unit, HT and TTC per line",
                layout="landscape", number="FA-2026-0930", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Serveur rack 2U", 2, 38500, 20, "u", "SRV-2U", disc_pct=8),
                       Line("Onduleur 3 kVA", 2, 9200, 20, "u", "UPS-3K", disc_pct=5),
                       Line("Câblage cat 6A (m)", 320, 14.5, 20, "m", "CAB-6A")])


def s31():
    return Spec("31_zero_and_rounding", "Free item (0,00), zero quantity line, half-cent rounding",
                number="FA-2026-0031", vendor=ma_vendor(), customer=ma_client(),
                lines=[Line("Abonnement mensuel", 3, 333.335, 20), Line("Mise en service (offerte)", 1, 0, 20),
                       Line("Option annulée", 0, 450, 20), Line("Frais de dossier", 1, 99.995, 20)])


def s32():
    return Spec("32_narrow_nbsp_currency_first", "Narrow no-break space thousands, currency before the amount",
                numfmt="fr_narrow", cur_style="MAD", cur_prefix=True, number="FA-2026-0032", vendor=ma_vendor(),
                customer=ma_client(), lines=list(IT))


def s33():
    return Spec("33_spanish_iva", "Spanish invoice: IVA 21 %, IRPF withholding 15 %, 'Total a pagar'",
                lang="es", currency="EUR", cur_style="€", numfmt="de", number="2026/A/0193",
                vendor=Party("Consultoría Ibérica SL", "Calle Mayor 10\n28013 Madrid", vat_number="ESB" + digits(R, 8)),
                customer=Party("Distribuciones Levante SA", "Avda. del Puerto 5\n46021 Valencia"),
                lines=[Line("Consultoría estratégica", 20, 95, 21, "h"), Line("Informe final", 1, 1500, 21)],
                withholding_pct=15)


def s34():
    return Spec("34_modern_long_dates", "Modern layout, totals on the left, '28 novembre 2026' dates, Dhs",
                layout="modern", datefmt="long_fr", cur_style="Dhs", number="FA/2026/1134",
                vendor=ma_vendor("Agence Digitale Marrakech"), customer=ma_client(),
                lines=[Line("Refonte site e-commerce", 1, 45000, 20), Line("Campagne publicitaire (3 mois)", 3, 7500, 20),
                       Line("Hébergement annuel", 1, 2400, 20)], due=date(2026, 12, 28))


ALL = [s01, s02, s03, s04, s05, s06, s07, s08, s09, s10, s11, s12, s13, s14, s15, s16, s17, s18, s19, s20,
       s21, s22, s23, s24, s25, s26, s27, s28, s29, s30, s31, s32, s33, s34]


def scenarios() -> list[Spec]:
    R.seed(2026)        # same random ids on every run
    return [f() for f in ALL]
