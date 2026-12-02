"""Spec -> PDF. Several layouts (HTML through PyMuPDF, or raw positioned text), then effects.

Layouts
  classic    bordered tables, vendor top-left, client box, totals bottom-right, legal footer
  modern     colour banner, borderless zebra table, totals on the left
  bilingual  French/Arabic labels, Arabic names (RTL), Moroccan ids
  landscape  A4 landscape, 9 columns (ref, désignation, qté, unité, PU, remise, TVA, HT, TTC)
  text       no table at all: columns made of positioned text (no ruling lines for table detection)
  receipt    80 mm ticket, monospace, prices TTC
  template   classic layout with placeholders instead of values (blank form)
Multi-page: any HTML layout paginates its line items, repeats the table header and carries a
"report" subtotal from page to page.
"""
import html
import io
import math
import os
import random

import pymupdf
from PIL import Image, ImageDraw, ImageFilter

from .model import Spec, compute, fmt_date, fmt_money, fmt_num, fmt_qty, words_fr

FONT_DIR = os.getenv("TESTGEN_FONT_DIR", "C:/Windows/Fonts")
A4, LETTER = (595, 842), (612, 792)

L = {
    "fr": dict(invoice="FACTURE", credit_note="AVOIR", quote="DEVIS", receipt="TICKET DE CAISSE", no="N°",
               date="Date", due="Échéance", po="Bon de commande", client="Client", ref="Réf.",
               desc="Désignation", qty="Qté", unit="Unité", pu="P.U. HT", pu_ttc="P.U. TTC", disc="Remise",
               vat="TVA", ht="Total HT", ttc="Total TTC", sub="Total HT", gdisc="Remise globale",
               ship="Frais de port", free="Offerts", vat_sum="Montant TVA", base="Base HT", stamp="Droit de timbre (0,25%)",
               total="Total TTC", wh="Retenue à la source", deposit="Acompte versé", due_amt="Net à payer",
               terms="Règlement", bank="Coordonnées bancaires", carry="Report", cont="Suite page",
               page="Page", words="Arrêtée la présente facture à la somme de", rate="Taux"),
    "en": dict(invoice="INVOICE", credit_note="CREDIT NOTE", quote="QUOTATION", receipt="RECEIPT", no="No.",
               date="Invoice date", due="Due date", po="PO number", client="Bill to", ref="SKU",
               desc="Description", qty="Qty", unit="Unit", pu="Unit price", pu_ttc="Unit price", disc="Disc.",
               vat="Tax", ht="Amount", ttc="Total", sub="Subtotal", gdisc="Discount", ship="Shipping",
               free="FREE", vat_sum="Tax amount", base="Taxable", stamp="Stamp duty", total="Total",
               wh="Withholding tax", deposit="Deposit paid", due_amt="Amount due", terms="Payment terms",
               bank="Bank details", carry="Carried forward", cont="Continued on page", page="Page",
               words="Amount in words", rate="Rate"),
    "es": dict(invoice="FACTURA", credit_note="FACTURA RECTIFICATIVA", quote="PRESUPUESTO", receipt="TIQUE",
               no="N.º", date="Fecha", due="Vencimiento", po="Pedido", client="Cliente", ref="Ref.",
               desc="Concepto", qty="Cant.", unit="Ud.", pu="Precio", pu_ttc="Precio", disc="Dto.", vat="IVA",
               ht="Importe", ttc="Total", sub="Base imponible", gdisc="Descuento", ship="Portes",
               free="Gratis", vat_sum="Cuota IVA", base="Base", stamp="Timbre", total="Total factura",
               wh="Retención IRPF", deposit="Anticipo", due_amt="Total a pagar", terms="Forma de pago",
               bank="Datos bancarios", carry="Suma anterior", cont="Sigue en página", page="Página",
               words="Importe en letra", rate="Tipo"),
    "de": dict(invoice="RECHNUNG", credit_note="GUTSCHRIFT", quote="ANGEBOT", receipt="BELEG", no="Nr.",
               date="Rechnungsdatum", due="Fällig am", po="Bestellnummer", client="Rechnungsempfänger",
               ref="Art.-Nr.", desc="Bezeichnung", qty="Menge", unit="Einheit", pu="Einzelpreis",
               pu_ttc="Einzelpreis", disc="Rabatt", vat="USt.", ht="Gesamt", ttc="Brutto", sub="Nettobetrag",
               gdisc="Rabatt", ship="Versand", free="kostenlos", vat_sum="USt.-Betrag", base="Netto",
               stamp="Stempel", total="Gesamtbetrag", wh="Quellensteuer", deposit="Anzahlung",
               due_amt="Zahlbetrag", terms="Zahlungsbedingungen", bank="Bankverbindung", carry="Übertrag",
               cont="Fortsetzung Seite", page="Seite", words="In Worten", rate="Satz"),
}
AR = dict(invoice="فاتورة", client="الزبون", date="التاريخ", due="تاريخ الاستحقاق", desc="البيان", qty="الكمية",
          pu="ثمن الوحدة", ht="المجموع", total="المجموع مع الرسوم", vat="الضريبة على القيمة المضافة",
          due_amt="المبلغ الواجب أداؤه", terms="طريقة الأداء", wh="الاقتطاع من المنبع", sub="المجموع دون رسوم")

PALETTES = [("#1f3a5f", "#e8eef6"), ("#6b2d5c", "#f5e9f2"), ("#0f5132", "#e6f2ec"), ("#7a3e00", "#fbefe3")]


def fmt_rate(r: float, spec: Spec) -> str:
    """20 -> "20", 8.25 -> "8,25" / "8.25", 5.5 -> "5,5": every printed digit kept."""
    if float(r).is_integer():
        return str(int(r))
    return fmt_num(r, spec.numfmt, 2).rstrip("0")


def esc(s) -> str:
    return html.escape(str(s)) if s is not None else ""


def _labels(spec: Spec) -> dict:
    return L.get(spec.lang.split("-")[-1] if spec.lang != "ar-fr" else "fr", L["fr"])


# ---------------------------------------------------------------- HTML pieces

def _party_html(p, spec, lab, bilingual=False, placeholder=False) -> str:
    if placeholder:
        return ("<b>Nom de la société</b><br>Adresse :<br>Ville :<br>ICE : XXXXXXXXXXXXXXX<br>Tél :")
    name = esc(p.name)
    if p.name_ar:
        ar = p.name_ar[::-1] if "visual_arabic" in spec.effects else p.name_ar
        name += f" (<span dir='{'ltr' if 'visual_arabic' in spec.effects else 'rtl'}'>{esc(ar)}</span>)"
    rows = [f"<b>{name}</b>", esc(p.address).replace("\n", "<br>")]
    ids = []
    for label, v in (("ICE", p.ice), ("IF", p.if_number), ("RC", p.rc), ("Patente", p.patente), ("CNSS", p.cnss),
                     ("SIRET" if p.tax_id and len(p.tax_id) == 14 else "SIREN" if p.tax_id and len(p.tax_id) == 9
                      else "Company No.", p.tax_id),
                     ("N° TVA" if spec.lang.startswith("fr") else "VAT No.", p.vat_number)):
        if v:
            ids.append(f"{label} : {esc(v)}")
    if ids:
        rows.append(" • ".join(ids))
    contact = " • ".join(x for x in (p.phone and f"Tél : {esc(p.phone)}", p.email and esc(p.email)) if x)
    if contact:
        rows.append(contact)
    return "<br>".join(r for r in rows if r)


def _items_header(spec, lab, cols) -> str:
    names = {"ref": lab["ref"], "desc": lab["desc"], "qty": lab["qty"], "unit": lab["unit"],
             "pu": lab["pu_ttc"] if spec.prices_ttc else lab["pu"], "disc": lab["disc"], "vat": lab["vat"],
             "ht": lab["ttc"] if spec.prices_ttc else lab["ht"], "ttc": lab["ttc"], "qtypu": f"{lab['qty']} {lab['pu']}"}
    if spec.layout == "bilingual":
        for k, ar in (("desc", AR["desc"]), ("qty", AR["qty"]), ("pu", AR["pu"]), ("ht", AR["ht"])):
            names[k] = f"{names[k]} / <span dir='rtl'>{ar}</span>"
    return "<tr>" + "".join(f"<th class='{c}'>{names[c]}</th>" for c in cols) + "</tr>"


def _item_row(x, spec, cols, zebra=False) -> str:
    ln = x["line"]
    desc = esc(ln.desc) + (f"<br><span class='sub'>{esc(ln.desc2)}</span>" if ln.desc2 else "")
    cells = {"ref": esc(ln.ref or ""), "desc": desc, "qty": fmt_qty(ln.qty, spec), "unit": esc(ln.unit or ""),
             "pu": fmt_money(ln.price, spec), "disc": f"{fmt_num(ln.disc_pct, spec.numfmt, 0)} %" if ln.disc_pct else "",
             "vat": f"{fmt_rate(ln.rate, spec)}%",
             "ht": fmt_money(x["amount"], spec),
             "ttc": fmt_money(x["amount"] * (1 + ln.rate / 100), spec),
             "qtypu": f"{fmt_qty(ln.qty, spec)} {fmt_num(ln.price, spec.numfmt)}"}
    if "visual_arabic" in spec.effects and ln.desc2 and any("\u0600" <= c <= "\u06ff" for c in ln.desc2):
        cells["desc"] = esc(ln.desc) + f"<br><span class='sub' dir='ltr'>{esc(ln.desc2[::-1])}</span>"
    return f"<tr class='{'z' if zebra else ''}'>" + "".join(f"<td class='{c}'>{cells[c]}</td>" for c in cols) + "</tr>"


def _totals_rows(spec, lab, c) -> list[tuple[str, str]]:
    rows = [(lab["sub"], fmt_money(c["subtotal"], spec))]
    if c["discount"]:
        rows.append((f"{lab['gdisc']} ({fmt_num(spec.global_disc_pct, spec.numfmt, 0)}%)", fmt_money(-c["discount"], spec)))
    if spec.shipping is not None:
        rows.append((lab["ship"], lab["free"] if spec.shipping == 0 else fmt_money(spec.shipping, spec)))
    if c["taxes"]:
        for t in c["taxes"]:
            rate = fmt_rate(t["rate"], spec)
            rows.append((f"{lab['vat']} {rate}%", fmt_money(t["amount"] * spec.sign, spec)))
    elif spec.vat_note:
        rows.append((lab["vat"], fmt_money(0, spec)))
    if c["stamp"]:
        rows.append((lab["stamp"], fmt_money(c["stamp"], spec)))
    total = spec.total_override if spec.total_override is not None else c["total"]
    rows.append((f"<b>{lab['total']}</b>", f"<b>{fmt_money(total, spec)}</b>"))
    if c["withholding"]:
        rows.append((f"{lab['wh']} ({fmt_num(spec.withholding_pct, spec.numfmt, 0)}%)", fmt_money(-c["withholding"], spec)))
    if c["deposit"]:
        rows.append((lab["deposit"], fmt_money(c["deposit"], spec)))
    if c["withholding"] or c["deposit"] or spec.doc_type == "invoice":
        rows.append((f"<b>{lab['due_amt']}</b>", f"<b>{fmt_money(c['due'], spec)}</b>"))
    if spec.layout == "bilingual":
        ar = {lab["sub"]: AR["sub"], f"<b>{lab['total']}</b>": AR["total"], f"<b>{lab['due_amt']}</b>": AR["due_amt"]}
        rows = [(f"{k} / <span dir='rtl'>{ar[k]}</span>" if k in ar else k, v) for k, v in rows]
    return rows


CSS = """
@font-face {font-family: F; src: url(arial.ttf);}
@font-face {font-family: F; src: url(arialbd.ttf); font-weight: bold;}
@font-face {font-family: M; src: url(consola.ttf);}
* {font-family: F;}
body {font-size: %(fs)spx; color: #222;}
table {border-collapse: collapse;}
.items, .row {width: 100%%;}
.items th {background: %(head)s; color: #fff; padding: 3px; font-size: %(fs)spx; text-align: left;}
.items td {padding: 3px; vertical-align: top;}
.bord td, .bord th {border: 1px solid #555;}
.qty, .pu, .ht, .ttc, .vat, .disc, .qtypu {text-align: right;}
.sub {color: #666; font-size: %(fss)spx;}
.z td {background: %(light)s;}
.box {border: 1px solid #888; padding: 6px;}
.tot td {padding: 2px 4px;} .tot td.v {text-align: right;}
h1 {font-size: 20px; color: %(head)s; margin: 0;}
.small {font-size: %(fss)spx; color: #555;}
"""


def _html_pages(spec: Spec, per_page: int) -> tuple[list[str], str]:
    lab, c = _labels(spec), compute(spec)
    rng = random.Random(spec.id)
    head, light = PALETTES[rng.randrange(len(PALETTES))]
    if spec.layout == "classic" or spec.layout == "template":
        head, light = "#333333", "#f2f2f2"
    tiny = "tiny" in spec.effects
    css = CSS % {"fs": 6 if tiny else 9, "fss": 5 if tiny else 7.5, "head": head, "light": light}
    cols = {"landscape": ["ref", "desc", "qty", "unit", "pu", "disc", "vat", "ht", "ttc"],
            "modern": ["desc", "qty", "pu", "vat", "ht"]}.get(spec.layout, ["ref", "desc", "qty", "pu", "vat", "ht"])
    if "qty_price_cell" in spec.effects:
        cols = ["desc", "qtypu", "vat", "ht"]
    if any(ln.disc_pct for ln in spec.lines) and "disc" not in cols:
        cols.insert(cols.index("pu") + 1 if "pu" in cols else 2, "disc")
    if any(ln.unit for ln in spec.lines) and "unit" not in cols and "qty" in cols:
        cols.insert(cols.index("qty") + 1, "unit")
    title = lab[spec.doc_type] + (f" / <span dir='rtl'>{AR['invoice']}</span>" if spec.layout == "bilingual" else "")
    placeholder = spec.layout == "template"
    meta = [(f"{lab[spec.doc_type].title()} {lab['no']}", "XXXX" if placeholder else spec.number),
            (lab["date"], "jj/mm/aaaa" if placeholder else fmt_date(spec.issued, spec.datefmt))]
    if spec.due:
        meta.append((lab["due"], fmt_date(spec.due, spec.datefmt)))
    if spec.po or placeholder:
        meta.append((lab["po"], "xxx" if placeholder else spec.po))
    if spec.layout == "bilingual":
        ar = {lab["date"]: AR["date"], lab["due"]: AR["due"]}
        meta = [(f"{k} / <span dir='rtl'>{ar[k]}</span>" if k in ar else k, v) for k, v in meta]
    meta_html = "<table class='bord'>" + "".join(f"<tr><td>{k}</td><td>{esc(v)}</td></tr>" for k, v in meta) + "</table>"
    vendor = _party_html(spec.vendor, spec, lab, placeholder=placeholder)
    client_label = lab["client"] + (f" / <span dir='rtl'>{AR['client']}</span>" if spec.layout == "bilingual" else "")
    customer = ("<b>Nom et prénom du client</b><br>Adresse : Ville : Tél :" if placeholder
                else _party_html(spec.customer, spec, lab))
    if spec.layout == "modern":
        header = (f"<table class='row'><tr><td style='background:{head};color:#fff;padding:10px'><h1 style='color:#fff'>{title}</h1>"
                  f"{vendor}</td></tr></table><br><table class='row'><tr><td style='width:55%'><div class='small'>{client_label}</div>"
                  f"{customer}</td><td>{meta_html}</td></tr></table><br>")
    else:
        header = (f"<table class='row'><tr><td style='width:55%'>{vendor}</td><td style='width:45%;text-align:right'><h1>{title}</h1></td></tr></table>"
                  f"<br><table class='row'><tr><td style='width:50%' class='box'><div class='small'>{client_label}</div>{customer}</td>"
                  f"<td style='width:4%'></td><td>{meta_html}</td></tr></table><br>")
    table_cls = "items bord" if spec.layout in ("classic", "bilingual", "landscape", "template") else "items"
    rows = c["lines"]
    chunks = [rows[i:i + per_page] for i in range(0, len(rows), per_page)] or [[]]
    pages, carried = [], 0.0
    for pi, chunk in enumerate(chunks, 1):
        body = header if pi == 1 else (f"<table class='row'><tr><td><b>{esc(spec.vendor.name)}</b> — {lab[spec.doc_type]} "
                                       f"{esc(spec.number)}</td><td style='text-align:right'>{lab['page']} {pi}/{len(chunks)}"
                                       f"</td></tr></table><br>")
        trs = [_items_header(spec, lab, cols)]
        if pi > 1:
            trs.append(f"<tr><td colspan='{len(cols) - 1}'><i>{lab['carry']}</i></td>"
                       f"<td class='ht'><i>{fmt_money(carried, spec)}</i></td></tr>")
        trs += [_item_row(x, spec, cols, zebra=spec.layout == "modern" and k % 2 == 1) for k, x in enumerate(chunk)]
        carried += sum(x["amount"] for x in chunk)
        body += f"<table class='{table_cls}'>" + "".join(trs) + "</table><br>"
        if pi < len(chunks):
            body += (f"<p style='text-align:right'><i>{lab['carry']} : {fmt_money(carried, spec)} — {lab['cont']} "
                     f"{pi + 1}</i></p>")
        else:
            tot = "".join(f"<tr><td>{k}</td><td class='v'>{v}</td></tr>" for k, v in _totals_rows(spec, lab, c))
            vat_tbl = ""
            if len(c["taxes"]) > 1:
                vat_tbl = (f"<table class='bord'><tr><th>{lab['rate']}</th><th>{lab['base']}</th><th>{lab['vat_sum']}</th></tr>"
                           + "".join(f"<tr><td>{lab['vat']} {fmt_num(t['rate'], spec.numfmt, 0)}%</td>"
                                     f"<td class='pu'>{fmt_money(t['base'], spec)}</td><td class='pu'>"
                                     f"{fmt_money(t['amount'], spec)}</td></tr>" for t in c["taxes"]) + "</table>")
            left = vat_tbl + (f"<p class='small'>{esc(spec.vat_note)}</p>" if spec.vat_note else "")
            if spec.payment_terms:
                left += f"<p><b>{lab['terms']} :</b> {esc(spec.payment_terms)}</p>"
            if spec.payment_details:
                left += f"<p class='small'><b>{lab['bank']} :</b> {esc(spec.payment_details)}</p>"
            totals = f"<table class='tot bord'>{tot}</table>"
            if spec.layout == "modern":
                body += f"<table class='row'><tr><td style='width:48%'>{totals}</td><td style='width:4%'></td><td>{left}</td></tr></table>"
            else:
                body += f"<table class='row'><tr><td style='width:52%'>{left}</td><td style='width:4%'></td><td>{totals}</td></tr></table>"
            if spec.words:
                n = int(abs(c["due"]))
                cents = round((abs(c["due"]) - n) * 100)
                body += (f"<p class='small'>{lab['words']} : <b>{words_fr(n).upper()} DIRHAMS"
                         + (f" ET {words_fr(cents).upper()} CENTIMES" if cents else "") + " TTC</b></p>")
        v = spec.vendor
        legal = " • ".join(f"{k} {x}" for k, x in (("ICE", v.ice), ("IF", v.if_number), ("RC", v.rc),
                                                     ("SIRET", v.tax_id), ("TVA", v.vat_number)) if x)
        body += f"<p class='small' style='text-align:center'>{esc(v.name)} {('• ' + legal) if legal else ''} — {lab['page']} {pi}/{len(chunks)}</p>"
        pages.append(body)
    return pages, css


def _render_html(spec: Spec, size, per_page: int) -> pymupdf.Document:
    pages, css = _html_pages(spec, per_page)
    doc = pymupdf.open()
    arch = pymupdf.Archive(FONT_DIR)
    for body in pages:
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_htmlbox(pymupdf.Rect(36, 36, size[0] - 36, size[1] - 30), body, css=css, archive=arch,
                            scale_low=0.5)
    return doc


def _font(name="arial.ttf"):
    return os.path.join(FONT_DIR, name)


def _render_text(spec: Spec) -> pymupdf.Document:
    """Columns of positioned text, no table borders, amounts right-aligned by measuring them."""
    lab, c = _labels(spec), compute(spec)
    doc = pymupdf.open()
    page = doc.new_page(width=A4[0], height=A4[1])
    fnt = pymupdf.Font(fontfile=_font())
    fb = pymupdf.Font(fontfile=_font("arialbd.ttf"))
    page.insert_font(fontname="F", fontfile=_font())
    page.insert_font(fontname="B", fontfile=_font("arialbd.ttf"))

    def text(x, y, s, size=9, bold=False, right=False):
        if right:
            x -= (fb if bold else fnt).text_length(s, size)
        page.insert_text((x, y), s, fontname="B" if bold else "F", fontsize=size)

    y = 60
    text(40, y, spec.vendor.name, 13, True)
    text(555, y, lab[spec.doc_type], 18, True, right=True)
    for line in spec.vendor.address.split("\n"):
        y += 13
        text(40, y, line)
    y += 13
    text(40, y, f"ICE {spec.vendor.ice}  IF {spec.vendor.if_number}" if spec.vendor.ice else (spec.vendor.tax_id or ""))
    text(555, 90, f"{lab['no']} {spec.number}", 10, right=True)
    text(555, 104, f"{lab['date']} : {fmt_date(spec.issued, spec.datefmt)}", 9, right=True)
    y = 150
    text(40, y, lab["client"].upper(), 8, True)
    text(40, y + 14, spec.customer.name, 10, True)
    for k, line in enumerate(spec.customer.address.split("\n")):
        text(40, y + 28 + 13 * k, line)
    if spec.customer.ice:
        text(40, y + 28 + 13 * (k + 1), f"ICE : {spec.customer.ice}")
    y = 250
    xs = {"desc": 40, "qty": 360, "pu": 450, "ht": 555}
    text(xs["desc"], y, lab["desc"], 9, True)
    text(xs["qty"], y, lab["qty"], 9, True, right=True)
    text(xs["pu"], y, lab["pu"], 9, True, right=True)
    text(xs["ht"], y, lab["ht"], 9, True, right=True)
    for x in c["lines"]:
        y += 18
        ln = x["line"]
        text(xs["desc"], y, ln.desc)
        text(xs["qty"], y, fmt_qty(ln.qty, spec), right=True)
        text(xs["pu"], y, fmt_money(ln.price, spec), right=True)
        text(xs["ht"], y, fmt_money(x["amount"], spec), right=True)
    y += 30
    for k, v in _totals_rows(spec, lab, c):
        bold = k.startswith("<b>")
        text(430, y, k.replace("<b>", "").replace("</b>", ""), 9, bold, right=True)
        text(555, y, v.replace("<b>", "").replace("</b>", ""), 9, bold, right=True)
        y += 15
    if spec.payment_terms:
        text(40, y + 20, f"{lab['terms']} : {spec.payment_terms}")
    return doc


def _render_receipt(spec: Spec) -> pymupdf.Document:
    lab, c = _labels(spec), compute(spec)
    w = 227  # 80 mm
    lines = [spec.vendor.name.upper(), *spec.vendor.address.split("\n"), f"ICE {spec.vendor.ice}" if spec.vendor.ice else "",
             "-" * 32, f"{lab['receipt']} {spec.number}", fmt_date(spec.issued, spec.datefmt) + " 14:32", "-" * 32]
    for x in c["lines"]:
        ln = x["line"]
        lines.append(ln.desc[:32])
        right = fmt_num(x["amount"], spec.numfmt)
        left = f"  {fmt_qty(ln.qty, spec)} x {fmt_num(ln.price, spec.numfmt)}"
        lines.append(left + " " * max(1, 32 - len(left) - len(right)) + right)
    lines.append("-" * 32)
    for t in c["taxes"]:
        left, right = f"dont TVA {fmt_num(t['rate'], spec.numfmt, 0)}%", fmt_num(t["amount"], spec.numfmt)
        lines.append(left + " " * max(1, 32 - len(left) - len(right)) + right)
    left, right = f"TOTAL {spec.cur_style}", fmt_num(c["total"], spec.numfmt)
    lines += [left + " " * max(1, 32 - len(left) - len(right)) + right, "-" * 32, spec.payment_terms or "", "MERCI DE VOTRE VISITE"]
    h = 40 + 11 * len(lines)
    doc = pymupdf.open()
    page = doc.new_page(width=w, height=h)
    page.insert_font(fontname="M", fontfile=_font("consola.ttf"))
    for k, s in enumerate(lines):
        page.insert_text((10, 25 + 11 * k), s, fontname="M", fontsize=8.5)
    return doc


# ---------------------------------------------------------------- effects

def _stamp(page: pymupdf.Page, text: str, color=(0.8, 0.1, 0.1)):
    r = page.rect
    hits = page.search_for("payer") or page.search_for("due") or page.search_for("Total")
    if hits:   # over the totals, like a real stamp
        h = hits[-1]
        box = pymupdf.Rect(h.x0 - 30, h.y0 - 55, h.x0 + 190, h.y0 + 25)
    else:
        box = pymupdf.Rect(r.width * 0.55, r.height * 0.62, r.width * 0.95, r.height * 0.72)
    page.draw_rect(box, color=color, width=2.5, morph=(box.tl, pymupdf.Matrix(-12)))
    page.insert_textbox(box, text, fontsize=22, color=color, align=1, morph=(box.tl, pymupdf.Matrix(-12)))


def _watermark(page: pymupdf.Page, text: str):
    r = page.rect
    page.insert_text((r.width * 0.15, r.height * 0.6), text, fontsize=80, color=(0.85, 0.85, 0.85),
                     morph=(pymupdf.Point(r.width * 0.15, r.height * 0.6), pymupdf.Matrix(-35)), overlay=False)


def _raster(doc: pymupdf.Document, dpi: int) -> list[Image.Image]:
    return [Image.open(io.BytesIO(p.get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB") for p in doc]


def _scan(img: Image.Image, rng: random.Random, angle: float) -> Image.Image:
    img = img.convert("L").rotate(angle, expand=True, fillcolor=255, resample=Image.BICUBIC)
    px = img.load()
    for _ in range(img.width * img.height // 400):   # speckle
        px[rng.randrange(img.width), rng.randrange(img.height)] = rng.choice((0, 90, 200))
    return img.filter(ImageFilter.GaussianBlur(0.4)).convert("RGB")


def _photo(img: Image.Image, rng: random.Random) -> Image.Image:
    img = img.rotate(rng.uniform(3, 6), expand=True, fillcolor=(70, 60, 50), resample=Image.BICUBIC)
    w, h = img.size
    shade = Image.new("L", (w, h))
    d = ImageDraw.Draw(shade)
    for i in range(0, w, 8):   # light falling off to one side
        d.rectangle([i, 0, i + 8, h], fill=int(255 - 70 * i / w))
    dark = Image.new("RGB", (w, h), (20, 15, 10))
    img = Image.composite(img, dark, shade)
    return img.filter(ImageFilter.GaussianBlur(1.1)).resize((int(w * 0.8), int(h * 0.8)))


def _images_to_pdf(images: list[Image.Image], jpeg_quality=70) -> bytes:
    doc = pymupdf.open()
    for img in images:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=jpeg_quality)
        page = doc.new_page(width=img.width * 72 / 150, height=img.height * 72 / 150)
        page.insert_image(page.rect, stream=buf.getvalue())
    return doc.tobytes()


def render(spec: Spec) -> tuple[bytes, str]:
    """-> (file bytes, extension: pdf | jpg)."""
    per_page = 22 if "tiny" not in spec.effects else 45
    if spec.layout == "text":
        doc = _render_text(spec)
    elif spec.layout == "receipt":
        doc = _render_receipt(spec)
    else:
        size = LETTER if spec.lang == "en" and spec.currency == "USD" else A4
        if spec.layout == "landscape":
            size = (A4[1], A4[0])
            per_page = 12
        doc = _render_html(spec, size, per_page)
    rng = random.Random(spec.id)
    for page in doc:
        if "watermark" in spec.effects:
            _watermark(page, "DUPLICATA")
    if "stamp" in spec.effects:
        _stamp(doc[-1], "PAYÉ / PAID\n" + fmt_date(spec.issued, "dmy"))
    if "rotate90" in spec.effects:
        for page in doc:
            page.set_rotation(90)
    if "scan" in spec.effects:
        return _images_to_pdf([_scan(i, rng, rng.choice((-1, 1)) * rng.uniform(1.2, 2.5)) for i in _raster(doc, 150)]), "pdf"
    if "photo" in spec.effects:
        img = _photo(_raster(doc, 130)[0], rng)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=72)
        return buf.getvalue(), "jpg"
    return doc.tobytes(garbage=3, deflate=True), "pdf"
