"""Regression tests for review remarks on INV-883459:

    Issue 5   line-item quantity/unit column shift on multi-page tables
    Issue 6   summary lines polluting taxes[], shipping 0 vs null
    Section 4 noisy/scanned invoices: skew, low contrast digits, stamps, graceful degradation

Documents are built by hand in the stage 3 shape (no OCR or model needed); header/items are what the
model would return. Each case runs assemble -> repair -> verify, like extraction.run.
"""
import io

import pytest
from PIL import Image

from app import config, documents, extraction, layout, repair, verification
from app.documents import Page
from app.providers import Result
from fixtures import photo_png


def tx(bid, text):
    return {"id": bid, "type": "text", "bbox": [0.1, 0.1, 0.5, 0.12], "text": text}


def tb(bid, rows):
    return {"id": bid, "type": "table", "bbox": [0.05, 0.3, 0.95, 0.6], "rows": rows, "row_bboxes": None}


def doc(*pages):
    return {"pages": [{"page": i, "kind": "scanned", "source": "paddleocr", "blocks": blocks}
                      for i, blocks in enumerate(pages, 1)]}


def F(value=None, *src):
    return {"value": value, "source": list(src)}


HEADER_ROW = ["Description", "Qty", "Unit", "Rate", "Amount"]


def inv_doc(page1_extra=(), page2_extra=(), shipping_line="Shipping $0.00", rows2=None):
    """INV-883459: a 2-page US invoice whose line-item table continues on page 2 without its header."""
    p1 = [tx("p1-b1", "ACME Consulting LLC"), tx("p1-b2", "INVOICE # INV-883459"), tx("p1-b3", "Date: 11/02/2026"),
          tx("p1-b4", "Bill to: Northwind Traders"),
          tb("p1-t1", [HEADER_ROW, ["Consulting", "8 hrs", "", "$150.00", "$1,200.00"]]), *page1_extra]
    p2 = [tb("p2-t1", rows2 or [["Design review", "", "2", "$300.00", "$600.00"],
                                ["Widgets", "", "10 pcs", "$5.00", "$50.00"]]),
          tx("p2-b1", "Subtotal $1,850.00"), *([tx("p2-b2", shipping_line)] if shipping_line else []),
          tx("p2-b3", "Sales Tax 8% $148.00"), tx("p2-b4", "Total $1,998.00"), *page2_extra]
    return doc(p1, p2)


def header(**over):
    empty = F()
    party = lambda **kw: {k: kw.get(k, empty) for k in  # noqa: E731
                          ["name", "address", "tax_id", "vat_number", "email", "phone", "iban"]}
    h = {"document_type": "invoice", "language": "en",
         "invoice_number": F("INV-883459", "p1-b2"), "invoice_date": F("11/02/2026", "p1-b3"),
         "due_date": empty, "purchase_order": empty, "currency": F("$", "p2-b4"),
         "vendor": party(name=F("ACME Consulting LLC", "p1-b1")),
         "customer": party(name=F("Northwind Traders", "p1-b4")),
         "subtotal": F("$1,850.00", "p2-b1"),
         "taxes": [{"label": F("Sales Tax", "p2-b3"), "rate": F("8%", "p2-b3"), "base": empty,
                    "amount": F("$148.00", "p2-b3")}],
         "discount": empty, "shipping": empty, "total": F("$1,998.00", "p2-b4"),
         "amount_paid": empty, "amount_due": empty, "payment_terms": empty, "payment_details": empty, "notes": empty}
    h.update(over)
    return h


def item(desc, qty, unit, price, amount, src):
    return {"reference": None, "description": desc, "quantity": qty, "unit": unit, "unit_price": price,
            "discount": None, "tax_rate": None, "amount": amount, "source": [src]}


# what the model returned in the regression: page-2 quantities shifted into `unit`
SHIFTED_ITEMS = [item("Consulting", None, "8 hrs", "$150.00", "$1,200.00", "p1-t1:r1"),
                 item("Design review", None, "2", "$300.00", "$600.00", "p2-t1:r0"),
                 item("Widgets", None, "10 pcs", "$5.00", "$50.00", "p2-t1:r1")]


def run(h, items, document):
    data, sources = extraction.assemble(h, items, document)
    issues = repair.apply(data, sources, document, data.get("language"))
    v = verification.verify(data, sources, document, invoice_id=None, cfg=config.load(), extra_issues=issues)
    return data, sources, v


def codes(v):
    return {i["code"] for i in v["issues"]}


# ---------------------------------------------------------------- Issue 5: quantity / unit

@pytest.mark.parametrize("raw,expected", [
    ("8 hrs", ("8", "hrs")), ("2", ("2", None)), ("10 pcs", ("10", "pcs")), ("1,5 h", ("1,5", "h")),
    ("hrs", (None, "hrs")), ("2x", ("2", None)), ("x 3", ("3", None)), (None, (None, None)),
    ("3 x 2", (None, None)),
])
def test_split_quantity(raw, expected):
    assert repair.split_quantity(raw) == expected


@pytest.mark.parametrize("raw,expected", [("hrs", "hr"), ("Hours", "hr"), ("pcs", "pc"), ("Pcs.", "pc"),
                                          ("pièces", "pc"), ("jours", "day"), ("ea", "unit"), ("box", "box")])
def test_normalize_unit(raw, expected):
    assert repair.normalize_unit(raw) == expected


def test_multipage_quantity_unit_shift_repaired_and_reconciled():
    data, sources, v = run(header(), SHIFTED_ITEMS, inv_doc())
    assert [(i["quantity"], i["unit"]) for i in data["line_items"]] == [(8, "hr"), (2, None), (10, "pc")]
    for it in data["line_items"]:
        assert isinstance(it["quantity"], (int, float)) and it["quantity"] * it["unit_price"] == it["amount"]
    assert v["checks"]["line_math"] == "pass" and v["checks"]["subtotal_vs_lines"] == "pass"
    assert "repaired_quantity_unit" in codes(v)
    assert sources["line_items[1]"]["original_value"]["unit"] == "2"   # printed value kept for the reviewer


def test_quantity_in_its_own_column_with_unit_word():
    data, _, _ = run(header(), [item("Consulting", "8 hrs", None, "$150.00", "$1,200.00", "p1-t1:r1")], inv_doc())
    assert (data["line_items"][0]["quantity"], data["line_items"][0]["unit"]) == (8, "hr")


def test_quantity_swapped_with_unit():
    data, _, _ = run(header(), [item("Consulting", "hrs", "8", "$150.00", "$1,200.00", "p1-t1:r1")], inv_doc())
    assert (data["line_items"][0]["quantity"], data["line_items"][0]["unit"]) == (8, "hr")


def test_quantity_recovered_from_cited_row():
    d = inv_doc(rows2=[["Design review", "2", "", "$300.00", "$600.00"]])
    data, _, v = run(header(), [item("Design review", None, None, "$300.00", "$600.00", "p2-t1:r0")], d)
    assert data["line_items"][0]["quantity"] == 2 and "line_quantity_missing" not in codes(v)


def test_quantity_left_null_and_flagged_when_not_printed():
    d = inv_doc(rows2=[["Design review", "", "", "$300.00", "$600.00"]])
    data, _, v = run(header(), [item("Design review", None, None, "$300.00", "$600.00", "p2-t1:r0")], d)
    assert data["line_items"][0]["quantity"] is None and "line_quantity_missing" in codes(v)


def test_line_math_failure_names_the_page():
    items = [item("Design review", "2", None, "$300.00", "$650.00", "p2-t1:r0")]
    _, _, v = run(header(), items, inv_doc())
    msg = next(i["message"] for i in v["issues"] if i["code"] == "line_math")
    assert "(page 2)" in msg


def test_continuation_table_gets_header_columns_in_prompt():
    text = layout.prompt_text(inv_doc(), [2])
    assert "[p2-t1] TABLE (continues p1-t1 without a header: r0 is a data row; columns: | Description | Qty" in text
    assert "continues" not in layout.prompt_text(inv_doc(), [1])


def test_line_item_chunks_carry_header_to_later_pages(monkeypatch):
    prompts = []

    def call(parts, cfg, *, system, schema, name, instruction, max_tokens):
        prompts.append((name, "\n".join(p["text"] for p in parts if p["type"] == "text")))
        return Result({"line_items": []} if name == "invoice_line_items" else header(), "{}", "fake", 1, 1)

    monkeypatch.setitem(extraction.PROVIDERS, "openai_compatible", call)
    monkeypatch.setattr(extraction, "CHUNK_CHARS", 50)  # one page per chunk
    extraction.extract([Page(1, "scanned"), Page(2, "scanned")], inv_doc(), {"provider": "openai_compatible"})
    item_prompts = [p for n, p in prompts if n == "invoice_line_items"]
    assert len(item_prompts) == 2 and "continues p1-t1" in item_prompts[1] and "Page 1" not in item_prompts[1]


# ---------------------------------------------------------------- Issue 6: taxes / shipping

def test_summary_lines_routed_out_of_taxes():
    taxes = [{"label": F("Sales Tax", "p2-b3"), "rate": F("8%", "p2-b3"), "base": F(), "amount": F("$148.00", "p2-b3")},
             {"label": F("Shipping & Handling", "p2-b2"), "rate": F(), "base": F(), "amount": F("$0.00", "p2-b2")},
             {"label": F("Discount", "p2-b5"), "rate": F(), "base": F(), "amount": F("-$10.00", "p2-b5")},
             {"label": F("Subtotal", "p2-b1"), "rate": F(), "base": F(), "amount": F("$1,850.00", "p2-b1")}]
    d = inv_doc(page2_extra=[tx("p2-b5", "Discount -$10.00")])
    data, sources, v = run(header(taxes=taxes), SHIFTED_ITEMS, d)
    assert [t["label"] for t in data["taxes"]] == ["Sales Tax"]
    assert data["shipping"] == 0 and data["discount"] == 10
    assert sources["taxes[0].amount"]["original_value"] == "$148.00" and "taxes[1].amount" not in sources
    assert {"shipping_from_taxes", "discount_from_taxes", "taxes_non_statutory"} <= codes(v)


def test_vat_variants_stay_in_taxes():
    for label in ("TVA 20 %", "VAT", "GST", "HST 13%", "Total TVA", "Tax on shipping"):
        assert repair.classify_summary_line(label, True) == "tax", label
    for label, kind in (("Freight", "shipping"), ("Frais de port", "shipping"), ("Livraison", "shipping"),
                        ("Remise 5 %", "discount"), ("Sub-total", "summary"), ("Amount due", "summary"),
                        ("Fuel surcharge", "other")):
        assert repair.classify_summary_line(label, False) == kind, label


def test_rated_line_with_odd_label_stays_a_tax():
    # real multipage sample: the label cell is split, "Sales | Tax (8.25% WA State)"
    assert repair.classify_summary_line("Sales", True) == "tax"
    assert repair.classify_summary_line("Intra-EU Zero-Rated", True) == "tax"
    assert repair.classify_summary_line("Freight & Handling", True) == "shipping"


def test_negative_discounts_reconcile():
    # real sample: discount printed "-$620.00" (invoice) and "−€50.00" (line)
    h = header(discount=F("-$100.00", "p2-b5"), subtotal=F("$1,850.00", "p2-b1"),
               taxes=[{"label": F("Sales Tax", "p2-b3"), "rate": F("8%", "p2-b3"), "base": F(),
                       "amount": F("$140.00", "p2-b3")}], total=F("$1,890.00", "p2-b4"))
    items = [item("Consulting", "8 hrs", None, "$150.00", "$1,200.00", "p1-t1:r1"),
             {**item("Design review", "2", None, "$300.00", "$550.00", "p2-t1:r0"), "discount": "−$50.00"},
             item("Widgets", "10 pcs", None, "$5.00", "$50.00", "p2-t1:r1")]
    d = inv_doc(page2_extra=[tx("p2-b5", "Discount -$100.00")])
    data, _, v = run(h, items, d)
    assert data["discount"] == 100
    assert v["checks"]["line_math"] == "pass" and v["checks"]["total_math"] == "pass"


def test_shipping_explicit_zero_recovered_from_text():
    data, sources, v = run(header(), SHIFTED_ITEMS, inv_doc())
    assert data["shipping"] == 0
    assert sources["shipping"]["evidence"][0]["page"] == 2 and sources["shipping"]["original_value"] == "$0.00"
    assert v["checks"]["total_math"] == "pass"


@pytest.mark.parametrize("line,expected", [("Shipping: FREE", 0), ("Frais de port | 0,00 €", 0),
                                           ("Freight charges $25.00", 25), ("Livraison offerte", 0),
                                           ("Delivery date: 15.03.2026", None), ("Ship to: 12 Main St", None)])
def test_shipping_line_variants(line, expected):
    value, _ = repair.shipping_from_text(doc([tx("p1-b1", line)]), "en")
    assert value == expected


def test_shipping_null_when_not_printed():
    data, _, _ = run(header(), SHIFTED_ITEMS, inv_doc(shipping_line=None))
    assert data["shipping"] is None


def test_shipping_line_item_is_not_a_shipping_summary():
    d = doc([tb("p1-t1", [HEADER_ROW, ["Freight", "1", "", "$25.00", "$25.00"]])])
    assert repair.shipping_from_text(d, "en") == (None, None)


# ---------------------------------------------------------------- Section 4.1: skew, rotation, perspective

def _tilted(angle: float) -> bytes:
    img = Image.open(io.BytesIO(photo_png())).convert("RGB").rotate(angle, expand=True, fillcolor=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_skew_detected_and_straightened():
    assert documents.skew_angle(photo_png()) == 0.0
    assert abs(documents.skew_angle(_tilted(-4)) - 4) <= 0.5
    pages = documents.load_pages(_tilted(3), "image/png", {"deskew": "true"})
    assert abs(pages[0].info["deskew"] + 3) <= 0.5
    assert "deskew_sizes" not in pages[0].summary()
    assert "deskew" not in documents.load_pages(_tilted(3), "image/png", {"deskew": "false"})[0].info


def test_ocr_boxes_mapped_back_to_the_original_page():
    w0, h0, angle = 1000, 1400, 4.0
    img = Image.new("L", (w0, h0), 255)
    img.paste(0, (600, 300, 800, 340))                      # a dark "word" on the tilted original
    straight = img.rotate(angle, expand=True, fillcolor=255)
    ys, xs = (lambda a: (a < 128).nonzero())(__import__("numpy").asarray(straight))
    w1, h1 = straight.size
    box = [xs.min() / w1, ys.min() / h1, xs.max() / w1, ys.max() / h1]   # where OCR sees it after deskew
    back = layout.unskew_box(box, angle, [w0, h0], [w1, h1])
    cx, cy = (back[0] + back[2]) / 2 * w0, (back[1] + back[3]) / 2 * h0
    assert abs(cx - 700) < 3 and abs(cy - 320) < 3                         # same place on the original
    assert back[0] * w0 <= 601 and back[2] * w0 >= 799 and back[1] * h0 <= 301 and back[3] * h0 >= 339


def test_cut_off_rightmost_column_flagged():
    items = [item(d, "1", None, None, None, "p1-t1:r1") for d in ("Consulting", "Design review", "Widgets")]
    _, _, v = run(header(), items, inv_doc())
    assert "column_missing" in codes(v)


# ---------------------------------------------------------------- Section 4.2: low contrast / misread digits

def test_dropped_digit_hinted_on_line_and_total():
    items = [item("Consulting", "3", None, "$150.00", "$4,500.00", "p1-t1:r1")]
    d = inv_doc(page1_extra=[tx("p1-b9", "Consulting 3 $150.00 $4,500.00")])
    _, _, v = run(header(subtotal=F("$450.00", "p2-b1"), taxes=[], total=F("$4,500.00", "p2-b4")), items, d)
    line = next(i for i in v["issues"] if i["code"] == "line_math")
    assert "dropped or extra digit" in line["message"] and "450.00 vs 4 500.00" in line["message"]
    total = next(i for i in v["issues"] if i["code"] == "total_math")
    assert "dropped or extra digit" in total["message"] and v["status"] == "needs_review"


# ---------------------------------------------------------------- Section 4.3: stamps, annotations

def test_stamps_do_not_pollute_key_fields():
    d = inv_doc(page1_extra=[tx("p1-b8", "PAID"), tx("p1-b10", "RECEIVED Nov 14 2026")])
    h = header(invoice_number=F("INV-883459 PAID", "p1-b2"), due_date=F("RECEIVED Nov 14 2026", "p1-b10"),
               amount_due=F("$1,998.00 PAID", "p2-b4"))
    data, sources, v = run(h, SHIFTED_ITEMS, d)
    assert data["invoice_number"] == "INV-883459"
    assert sources["invoice_number"]["original_value"] == "INV-883459 PAID"
    assert data["due_date"] is None and data["amount_paid"] is None
    assert data["amount_due"] == 1998
    assert {"stamp_removed", "due_date_from_stamp", "stamp_overlap", "stamp_detected"} <= codes(v)
    assert "PAID" in next(i["message"] for i in v["issues"] if i["code"] == "stamp_detected")


def test_stamp_word_alone_is_not_stripped_to_nothing():
    data, _, _ = run(header(invoice_number=F("COPY", "p1-b2")), SHIFTED_ITEMS, inv_doc())
    assert data["invoice_number"] == "COPY"   # nothing usable left: verification decides


# ---------------------------------------------------------------- Section 4.4: graceful degradation

def test_absent_fields_stay_null_and_clean_invoice_validates():
    data, _, v = run(header(), SHIFTED_ITEMS, inv_doc())
    assert data["due_date"] is None and data["purchase_order"] is None and data["vendor"]["tax_id"] is None
    assert v["status"] == "validated", v["issues"]
    for check in ("line_math", "subtotal_vs_lines", "vat_math", "total_math"):
        assert v["checks"][check] == "pass", check


def test_hallucinated_optional_fields_are_cleared():
    h = header(due_date=F("12/02/2026", "p1-b3"), purchase_order=F("PO-5555", "p1-b2"))
    h["vendor"]["tax_id"] = F("12-3456789", "p1-b1")
    data, sources, v = run(h, SHIFTED_ITEMS, inv_doc())
    assert data["due_date"] is None and data["purchase_order"] is None and data["vendor"]["tax_id"] is None
    assert sources["purchase_order"]["original_value"] == "PO-5555" and sources["purchase_order"]["dropped_unsupported"]
    issue = next(i for i in v["issues"] if i["code"] == "unsupported_value_dropped")
    assert set(issue["fields"]) == {"due_date", "purchase_order", "vendor.tax_id"}


def test_printed_optional_fields_are_kept():
    d = inv_doc(page1_extra=[tx("p1-b11", "Due: 12/02/2026  PO: PO-5555")])
    h = header(due_date=F("12/02/2026", "p1-b11"), purchase_order=F("PO-5555", "p1-b11"))
    data, _, v = run(h, SHIFTED_ITEMS, d)
    assert data["due_date"] == "2026-12-02" and data["purchase_order"] == "PO-5555"
    assert "unsupported_value_dropped" not in codes(v)


def test_no_text_layer_nothing_dropped():
    d = {"pages": [{"page": 1, "kind": "scanned", "source": "image", "blocks": []}]}
    h = header(due_date=F("12/02/2026", "p1-image"))
    data, _, _ = run(h, [], d)
    assert data["due_date"] == "2026-12-02"   # can't check against text: left to review
