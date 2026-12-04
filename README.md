# Invoice Extract (Paperlift)

Two projects in one repository, each with its own Docker image, built together by `compose.yaml`:

| Project | What it is | Deploy alone? |
|---|---|---|
| `backend/` | The extraction engine described below: FastAPI API, queue workers, stages 1-5, review data. No users, plans or web pages. | Yes: on-premise API (`docker compose up -d backend`) |
| `web/` | Paperlift: public site (FR), sign-up/login, accounts with a plan and an invoice counter, and the app UI (upload, review, history, account, admin). Calls the engine over HTTP. | Needs an engine at `BACKEND_URL` |

**How they talk:** `web` forwards the browser's `/api/*` calls to the engine with `X-API-Key: $BACKEND_API_KEY`
and `X-Owner: user-<id>`. The engine tags uploads with that owner and only shows each owner its own rows
(lists, counts, duplicate checks, single-invoice calls). Without `X-Owner` a call sees everything (admin
tools, or an on-premise install used without accounts). Engine-wide endpoints (settings, queue,
corrections) are only forwarded for admin accounts.

**Plans and counter** (`web/webapp/plans.py`): `free` = 10 invoices for the account's life; `essentiel` 300 and
`pro` 1 500 per calendar month; `entreprise` and `onprem` unlimited. An upload first reserves its files from
the allowance (atomic), then gives back every file the engine refused, flagged as duplicate, or couldn't
queue. Re-extracting is free. Users ask for another plan from the Compte tab; an admin applies it in
Admin > Comptes (no online payment). The first account created is admin; `ADMIN_EMAILS` adds more.

**Validation and webhooks.** Each upload carries a review policy (`X-Review-Policy`): `always` = every
invoice waits in the review queue until approved, `never` = validated at once without verification
(issues stay visible), `auto` = the checks decide (engine default, setting `review_policy`). Accounts pick
`always`/`never` with the *Vérification avant validation* switch (Compte tab, on by default). When an
invoice becomes `validated` (auto, a save under `never`/`auto`, or Approve) the engine POSTs an
`invoice.validated` event, HMAC-signed (`X-Signature`), to its `webhook_url` setting. In compose that is
`web`'s `/internal/engine-events`, which checks the signature and relays the event to the owning account's
webhook URL (Compte tab), re-signed with that account's secret: `X-Facturo-Timestamp: <unix s>` and `X-Facturo-Signature: sha256=<HMAC-SHA256 of "<timestamp>.<body>">` (receivers reject old timestamps to stop replays). On top of the signature each account can add receiver authentication in Compte > Webhook et authentification: Bearer token, HTTP Basic, a custom header, or OAuth2 client credentials (token fetched from the account's token URL, cached until it expires, dropped on a 401/403). Secrets are masked in the UI, and token URLs pass the same public-address check as webhook URLs. Deliveries are rows in `accounts_webhook_deliveries` sent by a background loop, so retries survive a restart: a 2xx answer (204 included) = sent; an error or a timeout (10 s) is retried after 10 s, 1 min, 2 min, 5 min and 10 min, then marked `error`. The History tab shows each invoice's webhook status with an *Envoyer* button (enabled on errors and on validated invoices never sent, greyed out once sent) that resends today's data once. Account webhook URLs must resolve to public addresses
(`ALLOW_PRIVATE_WEBHOOKS=true` for on-premise). An engine-only install can point `webhook_url` straight at
its own system.

**Developer docs** for customers wiring their ERP: `/docs` (signed-in accounts; French `web/static/docs.html` at `/docs/fr`, English `docs.en.html` at `/docs/en`, `/docs` remembers the reader's FR/EN choice in a `docs_lang` cookie; the rest of the app stays French): events, headers, full payload reference, signature verification in Python/PHP/Node.js/C#, authentication options, retries, idempotency, a CGNC purchase-entry mapping, testing and troubleshooting. Linked from the app's top bar and the webhook tab.

**Web settings** (`.env`): `MARKETING`, `SIGNUP_ENABLED`, `DEFAULT_PLAN`, `ADMIN_EMAILS`, `COOKIE_SECURE`.
On-premise with the UI: `MARKETING=false SIGNUP_ENABLED=false DEFAULT_PLAN=onprem` (the first account is
admin and creates the others). From a shell: `python add_user.py <admin|user> <email> <password|-> [--plan onprem]`
(in `web/`, or `docker compose exec web python add_user.py admin admin@exemple.ma -`; an existing e-mail gets
its role and password reset). Accounts live in `accounts_*` tables (same PostgreSQL in compose, SQLite in
`web/data` locally); the engine never reads them.

The rest of this file describes the engine (`backend/`).

Invoices (PDF or photo) → validated, evidence-backed JSON. Built for **Moroccan invoices from Moroccan
and French suppliers** (French, sometimes Arabic/English labels, DH/MAD or EUR); other countries work
with generic checks. Five stages, no supplier templates: OCR reads the document, the LLM interprets it,
Python checks it, and anything uncertain goes to a human review queue.

Parties carry Moroccan identifiers (`ice`, `if_number`, `rc`, `patente`, `cnss`) and French ones
(`tax_id` = SIREN/SIRET, `vat_number` = TVA intracom.). Older results with an ICE in `tax_id` are moved
to `ice` when loaded. The review UI uses the French labels (Raison sociale, Total HT, Net à payer...).

```
 1 INGESTION        FastAPI upload · type from bytes · integrity · SHA-256 duplicates · metadata
        │           → original stored (data/uploads), row queued (status=queued + processing id); a worker claims it
 2 PREPROCESSING    PyMuPDF, per page: digital → native text, word boxes, tables
        │           scanned → rendered at its own resolution (150-300 dpi) · quality + orientation
 3 UNDERSTANDING    scans/photos → PaddleOCR-VL 1.6 pipeline: blocks, reading order, tables, boxes
        │           → one id-tagged representation for every page ([p1-b3], [p1-t1] rows r0, r1...)
 4 EXTRACTION       Qwen3-VL-8B-Instruct, strict JSON schema (constrained decoding), two passes:
        │           header + totals, then line items in page-aware chunks · values as printed + ids
        │           → Python normalizes (1 250,50 € → 1250.5, 15/03/2026 → 2026-03-15) and keeps both
 5 VERIFICATION     evidence · arithmetic · VAT rules · tax ids · duplicates · currency · dates
        │           → confidence per field → validated | needs_review
        ▼
    PostgreSQL · API · review queue (corrections stored for evaluation / fine-tuning)
```

## Where things run

| Piece | Host | Start |
|---|---|---|
| Web (site, accounts, UI) + engine (API, embedded workers) + PostgreSQL | rpi5, Docker (one compose stack) | `docker compose up -d --build --remove-orphans` |
| Qwen3-VL-8B (stage 4) | PC, llama-server `:8083` (GGUF + mmproj, LAN, needs the API key) | GPU monitor → **Invoice** tab |
| PaddleOCR-VL 1.6 (stage 3 recognition) | PC, llama-server `:8082` (local only) | GPU monitor → Invoice tab (or `.\start-paddleocr-vl.ps1`) |
| OCR service (stage 3 layout + orchestration) | PC `:8091` (LAN) | GPU monitor → Invoice tab (or `.\start-ocr-service.ps1 -BindHost 0.0.0.0`) |

The GPU monitor's Invoice tab (http://192.168.100.21:8090/#invoice) starts/stops the three GPU-side parts
together, each on its own port next to the main llama-server (8080, the Pi apps' server), and shows the
`.env` lines for the app. Settings: `llama.cpp\invoice-stack.json`. Logs: `llama.cpp\invoice-*.log`.
Measured 2026-11-30: Qwen3-VL Q8 at 32k uses 14.1 GB, PaddleOCR-VL 2.1 GB on the XTX; a scanned one-page
invoice takes ~30 s end to end, a digital one ~16 s.

The GPU is an AMD RX 7900 XTX, so inference is llama.cpp (Vulkan) with GGUF models instead of
vLLM/Transformers; the app only speaks the OpenAI-compatible API, so either works. Qwen3-VL-8B
(Q4-Q8, ~5-9 GB) and PaddleOCR-VL (~1-2 GB) fit on the 24 GB card together. Start with 1 worker
(`EXTRACT_WORKERS=1`) and measure before raising it.

## Run

**rpi5 (Docker):**
```bash
git pull && cp -n .env.example .env   # set POSTGRES_PASSWORD, BACKEND_API_KEY, OPENAI_API_KEY (llama-server key), URLs
docker compose up -d --build --remove-orphans   # --remove-orphans drops the old single `app` container
# one-off, to bring over the old SQLite history (copy the PC's data/ folder next to compose.yaml first):
docker compose run --rm backend python -m app.migrate_sqlite /data/invoices.db
```
Site + app on `http://<rpi5>:8010` (the `web` service; the engine has no host port), so the NPM proxy host
keeps working. The web app has its own logins now: the NPM basic-auth access list can be removed, and
`COOKIE_SECURE=true` belongs in `.env` behind HTTPS. Engine settings saved in Admin > Moteur override
`.env`. Invoices from before the split have no owner: they are visible to no account (only to engine
calls without `X-Owner`); assign them with `UPDATE invoices SET owner='user-1' WHERE owner IS NULL;`.

**PC (stage 3 OCR, once):**
```powershell
python -m venv ocr_service\.venv; ocr_service\.venv\Scripts\pip install -r ocr_service\requirements.txt
.\start-paddleocr-vl.ps1                       # window 1 (add -Device none for CPU)
.\start-ocr-service.ps1 -BindHost 0.0.0.0      # window 2; first run downloads the layout model
```
Allow ports 8080/8091 from the rpi5 in the Windows firewall.

**Local development (PC, SQLite):** `.\backend\run.ps1` (engine on :8010, data in `data/`), then
`.\web\run.ps1` (site + app on http://127.0.0.1:8000, accounts in `web\data\accounts.db`).

## Stages in detail

**1 Ingestion** (`app/ingest.py`, `main.py`): the type comes from the bytes. PDFs must open, not be
password-protected, have 1..`PDF_MAX_PAGES` pages that all load; images must decode. Repaired PDFs
are accepted with a warning. An identical file (same SHA-256) is rejected as a duplicate (pass
`?allow_duplicates=true` to force). Each queued job carries a processing id; re-extracting issues a
new one and workers skip stale messages. `attempts` counts runs.

**2 Preprocessing** (`app/documents.py`): each page is `digital` (native text, word boxes, tables
via `find_tables`), `scanned`, or `scanned_ocr` (scan with an invisible OCR layer, re-read by our OCR).
Scans are rendered at the embedded image's resolution clamped to 150-300 dpi. Rendered pages and
photos are deskewed (tilts up to 10°, projection profile; `DESKEW=false` turns it off) so table rows
stay aligned and the rightmost columns aren't lost, then get blur (Laplacian variance), contrast
(1st-99th percentile) and resolution flags; text direction is recorded. OCR boxes from a deskewed
page are mapped back onto the original page for the review UI.

**3 Understanding** (`app/layout.py`, `ocr_service/`): every page becomes blocks with ids, type,
reading order and boxes (fractions of the page), tables keep rows/cells. `OCR_BACKEND=service` uses
the PaddleOCR-VL pipeline (PP-DocLayout + PaddleOCR-VL via llama-server); `vl` calls PaddleOCR-VL
directly (text only, no boxes); `none` sends page images only. OCR failures fall back to image-only
with a warning instead of failing the job. `PADDLEOCR_UNWARP=true` on the OCR service turns on UVDoc
unwarping for curved/perspective photos (slower; its boxes no longer match the original page exactly).
A table that continues on the next page without its header row is shown to the model with the
columns of the last header (`(continues p1-t1 ...; columns: | ... |)`), so cells don't shift columns.
The representation is saved as soon as OCR finishes. Re-extracting the same file (same SHA-256)
reuses every page that was OCR'd successfully and only re-OCRs pages that failed; both model passes
always run again together (a failed run keeps no half-finished extraction).

**4 Extraction** (`app/extraction.py`, `schema.py`, `providers.py`): pass 1 = header, parties, VAT
breakdown, totals; pass 2 = line items, chunked by pages (~12k chars) and merged. The model copies
values exactly as printed and cites block ids (`p1-b3`, `p1-t1:r2`, `p2-image`); constrained output
via `response_format: json_schema`. Python resolves ids to page + box (word-level on digital pages)
and normalizes numbers/dates/currencies. `sources[path] = {original_value, normalized_value,
evidence}`; `data` has the normalized values.

**4b Repairs** (`app/repair.py`), deterministic, only from printed text; each repair keeps the printed
original in `sources` and adds an issue for the reviewer:

| Repair | Example |
|---|---|
| quantity/unit column shift | quantity null, unit `"8 hrs"` → quantity 8, unit `hr` (`hrs→hr`, `pcs→pc`, `jours→day`...) |
| quantity from the cited row | quantity missing, row prints n with n × unit price = amount |
| taxes[] keeps statutory taxes only | `Shipping`/`Freight` → `shipping`, `Discount`/`Remise` → `discount`, subtotal/total/fees dropped |
| explicit zero shipping | `Shipping: $0.00` / `FREE` / `Livraison offerte` printed → 0; not printed → null |
| stamps | `INV-883459 PAID` → `INV-883459`; a due date read from a RECEIVED stamp is cleared |
| unsupported optional values | due date, PO, tax ids found nowhere in the text are cleared (only when every page has text) |

**5 Verification** (`app/verification.py`), deterministic:

| Check | Severity on failure |
|---|---|
| line: qty × unit price (− discount %/amount) = amount, with page; hints a dropped/extra digit (450 vs 4500) | error |
| quantity missing on a priced line · line amounts missing on most lines (cut-off column) | warning |
| sum of lines = subtotal (or subtotal + discount, or total for TTC lines) | error |
| VAT per rate: base × rate = amount (base from the invoice, the subtotal, or lines at that rate) | error |
| VAT bases add up to the subtotal | warning |
| total = subtotal (− discount) (+ shipping) + VAT; exemptions (293 B, autoliquidation, reverse charge) | error |
| amount due = total − paid | warning |
| VAT rate is valid for the supplier's country (FR, MA, GB, BE, DE, ES, IT, ...) | warning |
| supplier ICE (15 digits) · IF, RC, Patente, CNSS formats | error · warning |
| supplier SIREN/SIRET (Luhn) and FR VAT key when the party is French; EU/UK VAT formats | error (customer: warning; non-French 9/14-digit ids: info) |
| vendor ICE missing on a Moroccan invoice (MAD, or vendor with ICE/IF) | warning |
| droit de timbre = 0,25 % of the TTC amount; Moroccan VAT rates 20/14/10/7 %; exemptions (art. 91/92, suspension) | warning / — |
| same invoice number from the same supplier already stored | error |
| amounts printed in another currency than the invoice currency | error |
| mandatory fields (number, date, supplier, total) · unreadable/future/inverted dates | error / warning |
| vendor and customer with the same tax id | error |
| value not found in the document text (misread or invented) | warning |
| page blurry / low contrast / low resolution, OCR failed, PDF repaired | warning |

Arithmetic accepts any valid formula within a rounding tolerance (a cent per summed term or 0.2 %).
Field confidence = evidence (matched in cited block 0.9, elsewhere 0.75, unverifiable 0.55, not found
0.3) ± checks it took part in − page quality. `validated` needs no errors and every mandatory field
≥ `REVIEW_THRESHOLD` (0.6); otherwise `needs_review`.

**Human review** (UI → Review tab): document on the left with highlighted source boxes, fields with
confidence and the printed value on the right, validation issues on top. Save re-runs the checks;
Approve marks the invoice `validated`. Every change is stored in `corrections` (model value vs.
corrected value, reviewer from the proxy's basic-auth user): `GET /api/corrections`.

## API

**Public API for customers (`web/`, `/v1`).** Accounts create API clients in Compte > API (table
`accounts_api_clients`; token `pl_<client id>_<secret>` shown once, only its sha256 stored, revocable).
Calls send `Authorization: Bearer <token>` (or `X-API-Key`), no cookie, no CSRF header:
`POST /v1/invoices` (multipart `file`/`files`, same quota as the app), `GET /v1/invoices[?status=&q=]`,
`GET /v1/invoices/{id}` (status, checks, key fields), `GET /v1/invoices/{id}/data` (invoice JSON +
validation; 409 `not_ready` while running), `POST /v1/invoices/{id}/validate` (optional
`{"data": ..., "approve": true|false}`: save corrections, re-check, approve), `GET /v1/usage`. Reviewer
recorded as `email (API: client name)`. Documented in the developer docs (`/docs#api`, FR and EN).


Engine API (`backend/`). With `BACKEND_API_KEY` set every `/api` call needs `X-API-Key` (or
`Authorization: Bearer`); `X-Owner` scopes a call to one tenant.

| Method | Path | |
|---|---|---|
| GET | `/health` | liveness (no key needed) |
| GET | `/api/counts` | invoices per status (the caller's tenant) |
| POST | `/api/extract[?allow_duplicates=true]` | multipart `files` → per file: queued record, or `rejected`/`duplicate` |
| GET | `/api/invoices?q=&status=needs_review` / `?ids=1,2` | list/search/poll |
| GET | `/api/invoices/{id}` | `data`, `sources` (original/normalized/evidence), `validation`, `document`, `pages` |
| PUT | `/api/invoices/{id}` | `{"data": {...}}` reviewer edits → checks re-run, corrections logged |
| POST | `/api/invoices/{id}/approve` | mark validated |
| POST | `/api/invoices/{id}/reextract` | new processing id, queued again |
| DELETE | `/api/invoices/{id}` | record + file + corrections |
| GET | `/api/invoices/{id}/image`, `/page/{n}` | original file, PNG page render |
| GET | `/api/corrections[?invoice_id=]` | human corrections dataset |
| GET | `/api/queue` | workers, status counts, queue health, database |
| GET/PUT | `/api/settings` | config (keys masked; the database is env-only) |
| GET | `/metrics` | Prometheus: jobs by outcome, job and per-stage durations, uploads, reviews |

## Tests

```powershell
.venv\Scripts\pip install -r backend\requirements-dev.txt -r web\requirements-dev.txt
cd backend; ..\.venv\Scripts\python -m pytest     # engine, SQLite ($env:TEST_PG=1 for PostgreSQL)
cd ..\web;  ..\.venv\Scripts\python -m pytest     # accounts, quota, proxy (fake engine), same TEST_PG switch
cd ..\backend
$env:OCR_SERVICE_URL="http://127.0.0.1:8091"; .venv\Scripts\python -m pytest tests\test_ocr_live.py
```
Synthetic French invoices (digital, scanned, blurry photo) and a fake model that cites real block ids.
`tests/test_morocco.py` covers Moroccan ids, dirham spellings, MA VAT rates, droit de timbre and exemptions.
`tests/test_noisy.py` covers the INV-883459 review remarks: multi-page quantity/unit shift, taxes[] and
shipping mapping, skew, misread digits, stamps, and absent fields staying null.

## Files

| File | Purpose |
|---|---|
| `backend/tests/test_owner.py` | Tenant isolation (X-Owner) and the API key |
| `web/webapp/` | Paperlift: `main.py` (pages, auth, admin, engine proxy + quota), `db.py` (accounts, sessions, counter), `plans.py` |
| `web/static/` | Site (`index.html`), `inscription.html`, `connexion.html`, app (`app.html`, `js/app.js`), styles |
| `app/ingest.py` | Stage 1: type, integrity, SHA-256, metadata |
| `app/documents.py` | Stage 2: page kinds, adaptive render DPI, quality, orientation |
| `app/layout.py` | Stage 3: native/OCR layout representation, prompt text, evidence lookup |
| `app/extraction.py` | Stage 4 orchestration: two passes, chunking, evidence + normalization, job runner |
| `app/schema.py` | Data model, extraction schemas and prompts (Moroccan/French terms), FR/EN normalization |
| `app/providers.py` | OpenAI-compatible (llama.cpp/vLLM/...) and Anthropic calls |
| `app/repair.py` | Stage 4b: deterministic repairs (qty/unit, taxes/shipping, stamps, unsupported values) |
| `app/verification.py` | Stage 5: checks, tax ids, confidence, review decision |
| `app/db.py` | PostgreSQL (DATABASE_URL) or SQLite: invoices, corrections, settings |
| `app/storage.py` | Original-file storage (local folder; MinIO/S3 would implement the same interface) |
| `app/metrics.py` | Prometheus metrics |
| `app/migrate_sqlite.py` | One-off SQLite → PostgreSQL copy |
| `app/jobqueue.py`, `app/worker.py` | Job queue in the database (SKIP LOCKED claims, heartbeats) and auto-scaling worker pool |
| `ocr_service/server.py` | PaddleOCR-VL pipeline as an HTTP service (runs on the GPU PC) |

## Notes

- The queue is the `invoices` table itself (2026-12-02, replaced Kafka to save ~600 MB of RAM): workers claim the oldest
  `queued` row with `FOR UPDATE SKIP LOCKED`; a running job sends a heartbeat every 10 s, and rows silent for 60 s go back
  to the queue (error after 3 attempts). The uploads folder stays the file store
  (behind `storage.py`, so MinIO can be added if several machines need the files).
- Delivery is at-least-once; jobs are idempotent, and a re-queued invoice gets a new processing id so stale runs stop.
- API keys saved in the UI are stored in plain text in the database.
- Logins, sessions (HttpOnly cookie, scrypt password hashes) and plans live in `web/`. The engine is
  only reachable on the compose network and checks `BACKEND_API_KEY`; the PC's model/OCR ports are still
  open to the LAN. PostgreSQL publishes no host port.
- Engine file paths in the table above are relative to `backend/` (`app/...` = `backend/app/...`).
