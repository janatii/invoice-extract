# Improvements backlog

Ideas discussed on 2026-12-03, kept for later. Nothing here is implemented yet. Measure every
change with `testgen` (accuracy and time) before keeping it.

## 1. Extraction speed

Where an invoice's time goes (median 18 s alone, 25 s with 3 in parallel):

| Step | Runs on | Share |
|---|---|---|
| Model extraction (Qwen3-VL-8B) | GPU on the PC | ~80–90 % |
| OCR / layout (PaddleOCR) for scans and photos | GPU on the PC | most of the rest |
| PDF reading, page images (PyMuPDF) | Pi | tens of ms |
| Repair rules, verification, DB, API | Pi | a few ms |

Options, best first:

1. **Smaller model input.** Fewer image tokens per page, for example a lower page resolution when
   the PDF already has a text layer (most digital invoices). Likely the biggest single gain.
2. **Shorter prompt and output.** Generation time grows with the tokens the model writes; ask for
   fewer optional fields.
3. **Skip the model for easy fields.** Invoice number, dates and IDs can often be read straight from
   the text layer with rules, leaving fewer and shorter model calls.
4. **Prompt caching.** Reuse the processing of the fixed instructions between calls (llama.cpp
   supports it).
5. **Faster model setup.** Smaller or more quantized model, or speculative decoding; check accuracy
   on testgen.
6. **More GPU.** The only way to scale far past 3 extractions in parallel. A 4th slot on the
   current RX 7900 XTX gains little (2 → 3 slots gave +28 % throughput, not +50 %), and the card
   slows down once less than 2 GiB is free.

## 2. Rewriting the backend in Go: not worth it

- Go could only speed up the non-GPU part, which is well under 1 % of an invoice's time.
- It would lose PyMuPDF (table detection, text positions, rendering; no good Go equivalent),
  Pillow and LangGraph, and risk bringing back fixed bugs (Arabic order, number splitting,
  carried-forward subtotals...).
- The only gain: about 100–200 MB less RAM on the Pi. Only relevant if memory gets tight.

## 3. Object storage (S3-like) for the originals

Today: originals in `~/containers/invoice-extract/data/uploads/` on the Pi (97 files, 93 MB on
2026-12-03), everything else in Postgres (volume `invoice-extract_pgdata`). The two must be backed
up together.

An S3 container on the same Pi gains almost nothing: same disk, so no extra durability, no speed
gain, and it costs RAM (MinIO ~150–300 MB, Garage ~50 MB). Since 2025 MinIO's free edition has
dropped most of its admin interface and is AGPL; Garage or SeaweedFS fit a Pi better.

It becomes worth it when:

1. extraction workers run on another machine (e.g. the GPU PC) and need the originals;
2. an off-site copy is wanted (Garage can copy to a second machine, or use S3/R2 directly);
3. it's sold as a hosted service;
4. it's installed on-prem at customers (offer local folder or S3 in settings).

`backend/app/storage.py` already has the right interface, so adding an S3 option is about a day.

**Do first instead:** an off-site backup of `data/uploads` plus a daily Postgres dump, for example
with `restic` to another machine or a cloud bucket. That covers the real risk: losing the Pi's SSD.

## 4. Fairness between accounts

All accounts share one queue, strictly oldest first (`take_next_job` in `backend/app/db.py`). One
account uploading 100 invoices makes the next account wait for all of them (~18 min at 3 in
parallel). Capacity is about 5–6 invoices a minute in total.

1. **Fair ordering:** take the next job from the account that has waited longest. A small change
   to the one query. Recommended first.
2. **Cap in-flight invoices per account**, e.g. at most 2 of the 3 workers.
3. **Paid plans first.**
4. **More GPU** for real capacity.

## 5. Extraction accuracy: open issues

From the random hold-out sets (`python -m testgen.generate --random 40 --seed N`); the last run
(seed 11, commit 5e41006, 2026-12-03) scored 97.8 % of fields, 33/40 invoices fully correct.
Next fixes, in order: rotated multi-page (s11r005), multi-rate summary table (s11r006, r013, r027),
text-column labels (s11r021, r032).

- **VAT summary table on multi-rate invoices** (single page): wrong subtotal or missed global
  discount. Main remaining weakness.
- **Rotated page that runs onto a second page:** lines scrambled, dates missing. The rotation fix
  only handles single pages properly.
- **Text-column layout:** due date and PO number sometimes missing, unit prices sometimes empty.
- **Small checks:** stamp-duty check doesn't recognise its own base on some invoices; receipts
  give 0 as the base of the 0 % VAT line.

Always check on a fresh seed, not one already used for tuning.

## 6. Housekeeping on the Pi

- Old Docker volumes `invoice-extract_kafka-data` and `kafka_kafka-data` (from Kafka) can be
  deleted after checking nothing uses them.
- `/data/invoices.db` (32 KB) looks like a leftover SQLite file from before Postgres.
- A stray untracked file named `[backend` sits in `~/containers/invoice-extract`.
