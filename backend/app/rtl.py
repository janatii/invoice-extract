"""Arabic text from PDF text layers: visual -> logical order.

Many PDF generators write Arabic glyphs left to right in *visual* order, so the text layer reads
"بونجلل ةيسمشلا ةقاطلا ةكرش" for "شركة الطاقة الشمسية للجنوب". Whether a page is in visual order is decided
per string from letters that only occur at one end of a word: ة (taa marbuta) ends words and the
article ال starts them, so words *starting* with ة or *ending* with لا mean the text is reversed.
Fixing a string reverses each Arabic run (letters, Arabic marks and the spaces between them); Latin
text and digits around it stay as they are. Presentation forms (U+FB50-FDFF, FE70-FEFF) are first
mapped to standard letters with NFKC. Limit: some fonts drop a letter from the plain lam-alef
ligature in their text layer ("الستحقاق" for "الاستحقاق"); that can't be recovered from the text.
"""
import re
import unicodedata

_PRES = re.compile(r"[ﭐ-﷿ﹰ-﻿]+")
_LETTER = r"؀-ٟٮ-ۿݐ-ݿ"          # Arabic letters and marks (no Arabic digits)
_RUN = re.compile(rf"[{_LETTER}](?:[{_LETTER}\s]*[{_LETTER}])?")
_WORD = re.compile(rf"[{_LETTER}]+")
# Lam + hamza-alef is always drawn as one ligature, whose text the PDF gives in logical order even inside
# reversed text: keep the pair together when reversing ("ءادلأا" -> "الأداء", not "األداء").
_UNIT = re.compile(r"ل[أإآ]|.", re.S)
_HAS = re.compile(rf"[{_LETTER}ﭐ-﷿ﹰ-﻿]")


def has_arabic(text: str | None) -> bool:
    return bool(text) and bool(_HAS.search(text))


def normalize_forms(text: str) -> str:
    return _PRES.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), text)


def score(text: str | None) -> int:
    """> 0: Arabic reads reversed (visual order); < 0: logical; 0: can't tell."""
    if not has_arabic(text):
        return 0
    visual = logical = 0
    for w in _WORD.findall(normalize_forms(text)):
        if len(w) < 2:
            continue
        visual += w.startswith("ة") + (w.endswith("لا") and len(w) > 3)
        logical += w.endswith("ة") + (w.startswith("ال") and len(w) > 3)
    return visual - logical


def is_visual(text: str | None) -> bool:
    return score(text) > 0


def fix_all(texts: list) -> list:
    """Fix each string on its own evidence; strings that give none follow the majority of the group
    (one PDF can mix both: free text in logical order, table cells in visual order)."""
    scores = [score(t) if isinstance(t, str) else 0 for t in texts]
    default = sum(scores) > 0
    return [fix(t, s > 0 if s else default) for t, s in zip(texts, scores)]


def fix(text, visual: bool):
    """Presentation forms -> letters; when `visual`, each Arabic run is reversed into logical order."""
    if not isinstance(text, str) or not has_arabic(text):
        return text
    text = normalize_forms(text)
    if visual:
        text = _RUN.sub(lambda m: "".join(_UNIT.findall(m.group(0))[::-1]), text)
    return text
