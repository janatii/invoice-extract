"""FA-2026-0872 defects: Arabic visual order, wrapped table rows, withholding at source (RAS), language."""
import copy

from app import config, repair, rtl, verification
from app.schema import language_code, normalize, to_number

LOGICAL = "شركة الطاقة الشمسية للجنوب"
VISUAL = "بونجلل ةيسمشلا ةقاطلا ةكرش"


# ---- 1. Arabic / BiDi
def test_visual_arabic_is_detected_and_reversed():
    assert rtl.is_visual(VISUAL) and not rtl.is_visual(LOGICAL)
    assert rtl.fix(VISUAL, True) == LOGICAL
    assert rtl.fix("ةيبساحم ةقباطمو ةيئابج ةعجارم", True) == "مراجعة جبائية ومطابقة محاسبية"
    assert rtl.fix("ءادلأا ةقيرط", True) == "طريقة الأداء"          # lam-hamza ligature kept as a unit
    assert rtl.fix_all(["Date / خيراتلا", "Total 12", "Code"]) == ["Date / التاريخ", "Total 12", "Code"]


def test_mixed_line_keeps_latin_text_and_digits():
    line = f"Énergie Solaire du Sud SA ({VISUAL}) 45000"
    assert rtl.fix(line, True) == f"Énergie Solaire du Sud SA ({LOGICAL}) 45000"


def test_logical_text_untouched_and_presentation_forms_normalized():
    assert rtl.fix(LOGICAL, False) == LOGICAL
    fixed = rtl.fix("Client ﺷﺮﻛﺔ", False)      # شركة in presentation forms
    assert fixed == "Client شركة"
    assert rtl.fix("Total 100,00", True) == "Total 100,00"


# ---- 2. wrapped rows
def _items_with_sources(items):
    data = {"line_items": items}
    sources = {f"line_items[{i}]": {"original_value": dict(it), "evidence": [{"block": f"b{i}"}], "cited": [f"b{i}"]}
               for i, it in enumerate(items)}
    return data, sources


def _row(ref, desc, q=None, unit=None, p=None, a=None):
    return {"reference": ref, "description": desc, "quantity": q, "unit": unit, "unit_price": p, "discount": None,
            "tax_rate": None, "amount": a}


def test_continuation_row_is_merged_upward():
    data, sources = _items_with_sources([
        _row("AUD-FISC-", "Audit Fiscal & Conformité Comptable", 1, "mission", 18000, 18000),
        _row("Q4", "T4 2026 — Mission forfaitaire"),
        _row("JUR-SOC-03", "Assistance Juridique", 6, "hr", 1250, 7500),
    ])
    issues = repair.merge_continuation_rows(data, sources)
    items = data["line_items"]
    assert len(items) == 2 and [i["code"] for i in issues] == ["merged_continuation_row"]
    assert items[0]["reference"] == "AUD-FISC-Q4"
    assert items[0]["description"] == "Audit Fiscal & Conformité Comptable — T4 2026 — Mission forfaitaire"
    assert items[0]["amount"] == 18000
    assert sources["line_items[0]"]["cited"] == ["b0", "b1"]
    assert sources["line_items[1]"]["original_value"]["reference"] == "JUR-SOC-03"
    assert "line_items[2]" not in sources


def test_leading_section_header_is_kept():
    data, sources = _items_with_sources([_row(None, "Prestations"), _row("A", "x", 1, None, 10, 10)])
    assert repair.merge_continuation_rows(data, sources) == [] and len(data["line_items"]) == 2


def test_quantity_string_is_not_a_continuation():
    data, sources = _items_with_sources([_row("A", "x", 1, None, 10, 10), _row("B", "y")])
    sources["line_items[1]"]["original_value"]["quantity"] = "2 jours"
    assert repair.merge_continuation_rows(data, sources) == []


# ---- 3. RAS
INVOICE = {
    "document_type": "invoice", "invoice_number": "FA-2026-0872", "invoice_date": "2026-12-01", "currency": "MAD",
    "language": "fr", "vendor": {"name": "Cabinet Conseil Maghreb", "ice": "001948271000084"},
    "customer": {"name": "Énergie Solaire du Sud SA", "ice": "002481920000037"},
    "line_items": [_row("AUD-FISC-Q4", "Audit", 1, "mission", 18000, 18000), _row("JUR", "Jur", 6, "hr", 1250, 7500),
                   _row("DEP", "Dep", 2, "day", 1100, 2200)],
    "subtotal": 27700, "total": 33240, "amount_due": 30690,
    "taxes": [{"label": "TVA (20,0%)", "rate": 20, "base": None, "amount": 5540},
              {"label": "Retenue à la source RAS (10% honoraires)", "rate": 10, "base": None, "amount": -2550}],
}


def test_ras_moves_out_of_taxes_and_balances():
    data = normalize(copy.deepcopy(INVOICE))
    sources = {}
    issues = repair.clean_taxes(data, sources) + repair.infer_tax_bases(data, sources)
    assert data["withholding_tax"] == 2550 and len(data["taxes"]) == 1
    assert data["taxes"][0]["base"] == 27700
    assert {"withholding_tax_from_taxes", "tax_base_inferred"} <= {i["code"] for i in issues}
    v = verification.verify(data, sources, None, invoice_id=None, cfg=config.load())
    assert v["checks"]["total_math"] == "pass" and v["checks"]["amount_due"] == "pass"


def test_amount_due_still_flags_gap_without_withholding():
    data = normalize({**copy.deepcopy(INVOICE), "taxes": INVOICE["taxes"][:1]})
    v = verification.verify(data, {}, None, invoice_id=None, cfg=config.load())
    assert v["checks"]["amount_due"] == "fail"


def test_withholding_printed_negative_is_stored_positive():
    assert normalize({"withholding_tax": "-2 550,00"})["withholding_tax"] == 2550


# ---- 4. language
def test_language_codes():
    assert language_code("French (with Arabic labels)") == "fr"
    assert language_code("Français") == "fr"
    assert language_code("fr-FR") == "fr"
    assert language_code("English") == "en"
    assert language_code("Arabic and French") == "ar"
    assert language_code(None) is None
    assert to_number("1.250", language_code("French (with Arabic labels)")) == 1250
