# testgen: synthetic invoices with ground truth

Generates invoices covering the edge cases the engine must handle, each with a JSON file holding the
exact values a perfect extraction returns, then runs the real pipeline on them and scores every field.

```powershell
# from the repo root, with the backend venv
.venv\Scripts\python -m testgen.generate            # -> testgen\out\*.pdf|jpg + *.json + index.json
.venv\Scripts\python -m testgen.generate 05 06      # only some scenarios (id prefixes)
.venv\Scripts\python -m testgen.generate --random 40 --seed 7   # hold-out set -> testgen\out_random_s7\
#   random mixes of country, layout, formats, discounts, shipping, timbre, RAS, deposit, credit notes and
#   effects; a new seed gives a new set the pipeline was never tuned on (evaluate.py --dir <folder>)

# score: runs stages 2-5 in-process with the model/OCR from the environment
cd backend
$env:PYTHONPATH = "..;."
$env:OPENAI_BASE_URL = "http://127.0.0.1:8083/v1"; $env:OPENAI_API_KEY = (Get-Content ..\..\llama.cpp\api-key.txt)
$env:OCR_BACKEND = "service"; $env:OCR_SERVICE_URL = "http://127.0.0.1:8091"
..\.venv\Scripts\python -m testgen.evaluate         # -> testgen\out\report.md + report.json
..\.venv\Scripts\python -m testgen.evaluate 03 16   # some scenarios only
# or through a running engine:  python -m testgen.evaluate --api http://host:8010 --key <BACKEND_API_KEY>
```

Fonts come from `C:\Windows\Fonts` (Arial for Latin + Arabic, Consolas for receipts); elsewhere set
`TESTGEN_FONT_DIR` to a folder with `arial.ttf`, `arialbd.ttf`, `consola.ttf`.

## Files

| File | Role |
|---|---|
| `model.py` | `Spec` (one invoice), ground truth computation (line amounts, VAT per rate, discount, shipping, stamp duty, RAS, deposit), number/date/currency formats, French amount in words, valid SIREN/SIRET/FR VAT/ICE generators |
| `scenarios.py` | The 34 edge cases (stable ids, seeded random identifiers) |
| `render.py` | Layouts (classic, modern, bilingual FR/AR, landscape, text-only columns, 80 mm receipt, blank template), pagination with carried subtotals, effects (stamp, watermark, scan, phone photo, 90° rotation, Arabic in visual order) |
| `generate.py` | Writes the files and their truth |
| `evaluate.py` | Runs the pipeline, compares field by field, writes the report |

## Scenarios

| Id | Edge case |
|---|---|
| 01 | Moroccan classic: TVA 20 %, ICE/IF/RC/Patente/CNSS, amount in words, due date, PO |
| 02 | Four Moroccan VAT rates + exempt line, VAT summary table |
| 03 | Cash: droit de timbre 0.25 %, deposit, net à payer |
| 04 | Retenue à la source 10 % on fees, not on re-billed expenses |
| 05 | Bilingual FR/AR, Arabic names (logical order, presentation forms in the text layer) |
| 06 | Same, Arabic stored in visual (reversed) order |
| 07 | French micro-entrepreneur, no VAT (art. 293 B), SIRET, € with no-break spaces |
| 08 | EU reverse charge (autoliquidation), intra-EU VAT numbers |
| 09 | US: Letter size, mm/dd/yyyy, $ prefix, sales tax 8.25 %, shipping |
| 10 | UK: £, "December 2, 2026", VAT 20 % + 5 % |
| 11 | German: 1.234,56 €, dd.mm.yyyy, 19 % + 7 % |
| 12 | Line discounts, global discount, free shipping |
| 13 | Prices TTC (VAT included) |
| 14 | Credit note (avoir), negative amounts |
| 15 | Quote (devis) |
| 16 | 58 lines over 3 pages, repeated header, carried subtotal |
| 17 | Long wrapped descriptions and codes |
| 18 | Quantity and unit price in one cell |
| 19 | No table lines: positioned text columns |
| 20 | 80 mm receipt, monospace, TTC |
| 21 | Decimal quantities, 3-decimal prices |
| 22 | PAYÉ stamp over the totals, DUPLICATA watermark |
| 23 | Scan: image only, skewed, speckled |
| 24 | Phone photo JPEG: rotated, shaded, blurred |
| 25 | Page rotated 90° |
| 26 | Blank template (expected: needs_review, blank_template) |
| 27 | Vendor arithmetic error (expected: needs_review, total_math) |
| 28 | 14-digit ICE (expected: tax_id_format warning) |
| 29 | 6 pt font, 40 lines |
| 30 | Landscape, 9 columns |
| 31 | Free item, zero quantity, half-cent rounding |
| 32 | Narrow no-break space thousands, currency before the amount |
| 33 | Spanish: IVA 21 %, IRPF withholding 15 % |
| 34 | Modern layout, totals on the left, long French dates, "Dhs" |

To add a case: write a function returning a `Spec` in `scenarios.py` and add it to `ALL`.
