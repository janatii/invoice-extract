"""Facture.pdf (blank template): placeholders kept as values, "1 5 000,00" read as 15 000."""
from app import repair


def test_placeholders_cleared_and_template_reported():
    data = {"invoice_number": "XXXX", "purchase_order": "xxx", "invoice_date": None, "notes": "Garantie 1 an",
            "vendor": {"name": "Nom de la société", "address": "Adresse : Ville :", "phone": None},
            "customer": {"name": "Nom et prénom de l'adhérent (N° PPR)", "address": "Rue 5, Rabat"}}
    sources = {"invoice_date": {"original_value": "jj/mm/aaaa", "normalized_value": None},
               "vendor.name": {"original_value": "Nom de la société", "normalized_value": "Nom de la société"}}
    issues = repair.clear_placeholders(data, sources)
    assert data["invoice_number"] is None and data["purchase_order"] is None
    assert data["vendor"]["name"] is None and data["vendor"]["address"] is None and data["customer"]["name"] is None
    assert data["customer"]["address"] == "Rue 5, Rabat" and data["notes"] == "Garantie 1 an"
    assert sources["vendor.name"]["original_value"] == "Nom de la société"     # original kept for the reviewer
    assert {"placeholder_cleared", "blank_template"} == {i["code"] for i in issues}
    assert next(i for i in issues if i["code"] == "blank_template")["severity"] == "error"


def test_real_invoice_has_no_placeholders():
    data = {"invoice_number": "FA-2026-0872", "vendor": {"name": "Cabinet Conseil", "phone": "Tél : +212 5 37 70"}}
    assert repair.clear_placeholders(data, {}) == []


def test_quantity_glued_to_unit_price():
    it = {"quantity": 1, "unit_price": 15000.0, "amount": 6000.0, "tax_rate": 20}
    assert repair._unglue_quantity(it) and it["unit_price"] == 5000
    ok = {"quantity": 1, "unit_price": 5000.0, "amount": 5000.0, "tax_rate": 20}
    assert repair._unglue_quantity(ok) is None and ok["unit_price"] == 5000
    other = {"quantity": 2, "unit_price": 15000.0, "amount": 6000.0, "tax_rate": None}
    assert repair._unglue_quantity(other) is None and other["unit_price"] == 15000
