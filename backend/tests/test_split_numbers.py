"""FA-2026-1193: table detection cut "6 500,00 DH" into "6" | "500,00 DH"; stamp duty 0,25 % became 25 %."""
from types import SimpleNamespace as NS

from app import layout
from app.schema import normalize, to_rate


def _table(cells_x, y=100):
    return NS(rows=[NS(cells=[(x0, y, x1, y + 10) for x0, x1 in cells_x])])


def _word(text, x0, x1, y=100.5):
    return (x0, y, x1, y + 9.5, text, 0, 0, 0)


def test_thousands_split_is_rejoined():
    t = _table([(0, 40), (40, 60), (60, 120)])
    words = [_word("2", 10, 15), _word("6", 50, 55), _word("500,00", 57.6, 80), _word("DH", 82, 92)]
    assert layout._join_split_numbers(t, [["2", "6", "500,00 DH"]], words) == [["2", "", "6 500,00 DH"]]


def test_real_column_gap_is_kept():
    # quantity 2 and unit price 500,00 in their own columns: 20 pt apart
    t = _table([(0, 40), (40, 120)])
    words = [_word("2", 30, 35), _word("500,00", 55, 80)]
    assert layout._join_split_numbers(t, [["2", "500,00 DH"]], words) == [["2", "500,00 DH"]]


def test_non_numeric_neighbour_is_kept():
    t = _table([(0, 40), (40, 120)])
    words = [_word("2", 30, 35), _word("voyages", 37.6, 70)]
    assert layout._join_split_numbers(t, [["2", "voyages"]], words) == [["2", "voyages"]]


def test_rate_fraction_rule_only_applies_to_text():
    assert to_rate("0,20") == 20            # printed as a fraction
    assert to_rate("0,25%") == 0.25         # stamp duty
    assert to_rate(0.25) == 0.25            # already converted: not again
    assert normalize({"taxes": [{"label": "Droit de timbre", "rate": 0.25, "amount": 59.15}]})["taxes"][0]["rate"] == 0.25


def test_stamp_duty_recovered_from_totals_table():
    from app import repair
    doc = {"pages": [{"page": 1, "blocks": [{"id": "p1-t3", "type": "table", "bbox": [0, 0, 1, 1], "rows": [
        ["Total HT", "21 000,00 DH"], ["Total TVA (20% / 14% / 0%)", "2 660,00 DH"],
        ["Droit de Timbre Fiscal (0,25%)", "59,15 DH"], ["Total Général TTC", "23 719,15 DH"]]}]}]}
    data = {"taxes": [{"label": "TVA (20%)", "rate": 20, "base": 4200, "amount": 840}]}
    sources = {}
    issues = repair.stamp_duty_from_text(data, sources, doc, "fr")
    assert data["taxes"][1] == {"label": "Droit de Timbre Fiscal (0,25%)", "rate": 0.25, "base": None, "amount": 59.15}
    assert issues[0]["code"] == "stamp_duty_from_text" and sources["taxes[1].amount"]["evidence"][0]["row"] == 2
    assert repair.stamp_duty_from_text(data, sources, doc, "fr") == []   # already there: not added twice


def test_clipped_first_letters_are_restored():
    # cell box starts at x=56, text at x=51: extraction gives "ociété" / "uartier"
    t = _table([(56, 300)])
    t.rows = [NS(cells=[(56, 170, 300, 230)])]
    words = [_word("Société", 51, 90, 173), _word("Marocaine", 93, 140, 173),
             _word("Quartier", 51, 92, 188), _word("Sidi", 95, 115, 188)]
    out = layout._restore_clipped_words(t, [["ociété Marocaine\nuartier Sidi"]], words)
    assert out == [["Société Marocaine\nQuartier Sidi"]]
