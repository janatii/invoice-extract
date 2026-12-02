"""Moroccan invoices (Moroccan and French suppliers): identifiers, currency, VAT rates, droit de timbre."""
import copy

import pytest

from app import config, repair, verification
from app.schema import currency_code, normalize

ICE = "001525426000041"

BASE = {
    "document_type": "invoice", "invoice_number": "FA-2026-118", "invoice_date": "2026-11-02", "currency": "MAD",
    "language": "fr", "vendor": {"name": "Atlas Informatique SARL", "ice": ICE, "if_number": "40123456",
                                 "rc": "123456 Casablanca", "patente": "34567890", "cnss": "1234567"},
    "customer": {"name": "Société Chérifienne de Distribution", "ice": "002233445000067"},
    "line_items": [{"quantity": 2, "unit_price": 500, "amount": 1000, "tax_rate": 20}],
    "subtotal": 1000, "taxes": [{"label": "TVA 20 %", "rate": 20, "base": 1000, "amount": 200}], "total": 1200,
}


def _verify(**changes):
    d = copy.deepcopy(BASE)
    for k, v in changes.items():
        if "." in k:
            party, key = k.split(".")
            d[party] = {**d[party], key: v}
        else:
            d[k] = v
    return verification.verify(normalize(d), {}, None, invoice_id=None, cfg=config.load())


def _codes(v, severity=None):
    return {i["code"] for i in v["issues"] if severity is None or i["severity"] == severity}


@pytest.mark.parametrize("raw", ["DH", "DHS", "Dhs.", "D.H", "MAD", "Dirhams", "د.م"])
def test_dirham_spellings(raw):
    assert currency_code(raw) == "MAD"


def test_legacy_ice_in_tax_id_moves_to_ice():
    v = normalize({"vendor": {"tax_id": f"ICE {ICE}"}})["vendor"]
    assert v["ice"] == f"ICE {ICE}" and v["tax_id"] is None


def test_moroccan_invoice_checks_pass():
    v = _verify()
    assert v["checks"]["tax_id_format"] == "pass" and v["checks"]["total_math"] == "pass"
    assert "ice_missing" not in _codes(v) and "vat_rate_known" not in _codes(v)


@pytest.mark.parametrize("rate", [20, 14, 10, 7])
def test_moroccan_vat_rates_known(rate):
    amount = 1000 * rate / 100
    v = _verify(taxes=[{"label": f"TVA {rate} %", "rate": rate, "base": 1000, "amount": amount}], total=1000 + amount,
                line_items=[])
    assert "vat_rate_known" not in _codes(v)


def test_french_rate_on_moroccan_invoice_flagged():
    v = _verify(taxes=[{"label": "TVA 5,5 %", "rate": 5.5, "base": 1000, "amount": 55}], total=1055, line_items=[])
    assert "vat_rate_known" in _codes(v, "warning")


def test_bad_ice_is_an_error_bad_if_a_warning():
    assert "tax_id_format" in _codes(_verify(**{"vendor.ice": "00152542600004"}), "error")       # 14 digits
    v = _verify(**{"vendor.if_number": "12"})
    assert any(i["code"] == "tax_id_format" and i["severity"] == "warning" for i in v["issues"])


def test_missing_vendor_ice_warned_on_moroccan_invoice():
    v = _verify(**{"vendor.ice": None, "vendor.if_number": None})
    assert "ice_missing" in _codes(v, "warning")


def test_siren_checksum_only_an_error_for_french_parties():
    # 9-digit id on a Moroccan or foreign vendor: informational, not an error
    v = _verify(**{"vendor.tax_id": "742984102"})
    assert "tax_id_format" not in _codes(v, "error") and "tax_id_unrecognized" in _codes(v, "info")
    # French supplier billing a Moroccan client: SIREN checksum applies
    fr = _verify(currency="EUR", **{"vendor.ice": None, "vendor.if_number": None, "vendor.rc": None,
                                    "vendor.patente": None, "vendor.cnss": None, "vendor.tax_id": "742984102",
                                    "vendor.vat_number": "FR40742984102"})
    assert "tax_id_format" in _codes(fr, "error")


def test_droit_de_timbre_reconciles():
    taxes = [{"label": "TVA 20 %", "rate": 20, "base": 1000, "amount": 200},
             {"label": "Droit de timbre", "rate": 0.25, "base": None, "amount": 3}]
    v = _verify(taxes=taxes, total=1203)
    assert v["checks"]["total_math"] == "pass" and v["checks"]["vat_math"] == "pass"
    assert v["checks"]["timbre_math"] == "pass" and "vat_rate_known" not in _codes(v)
    bad = _verify(taxes=[taxes[0], {**taxes[1], "amount": 30}], total=1230)
    assert bad["checks"]["timbre_math"] == "fail"


def test_moroccan_exemption_mention():
    v = _verify(taxes=[], total=1000, notes="Exonéré de TVA en vertu de l'article 92 du CGI")
    assert v["checks"]["total_math"] == "pass" and "vat_exempt" in _codes(v)


def test_summary_line_classification_moroccan_labels():
    assert repair.classify_summary_line("Droit de timbre", False) == "tax"
    assert repair.classify_summary_line("TVA 14%", True) == "tax"
    assert repair.classify_summary_line("Transport", False) == "shipping"
    assert repair.classify_summary_line("Remise 5%", False) == "discount"
    assert repair.classify_summary_line("Retenue à la source", False) == "withholding"
    assert repair.classify_summary_line("Net à payer", False) == "summary"


def test_us_ein_is_not_a_french_siren():
    # real sample: US vendor "74-2984102" with 8.25 % sales tax in USD
    v = _verify(currency="USD", language="en", taxes=[{"label": "Sales Tax", "rate": 8.25, "base": 1000, "amount": 82.5}],
                total=1082.5, line_items=[], vendor={"name": "Vanguard Systems Supply Co.", "tax_id": "74-2984102"},
                customer={"name": "C"})
    assert "tax_id_format" not in _codes(v, "error") and "vat_rate_known" not in _codes(v)


def test_german_register_number_not_croatian_vat():
    kind, ok, msg = verification.check_tax_id("HRB 148920")
    assert ok is None and "German" in msg


def test_non_ice_moved_to_tax_id():
    d = normalize({"customer": {"name": "C", "ice": "91-4820193"}})
    issues = repair.fix_ids(d, {})
    assert d["customer"]["tax_id"] == "91-4820193" and d["customer"]["ice"] is None and issues
