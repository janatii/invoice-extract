# Invoice Extract

Upload invoice/receipt images or PDFs → structured JSON, stored in SQLite. Uploads go onto a Kafka
queue. A pool of workers (configurable count = max extractions at once) runs the AI model:

- **Local (default): NuExtract 2.0 2B** on llama-server (`start-nuextract.ps1`, port 8081). Any other
  OpenAI-compatible vision server works too (Ollama, LM Studio, vLLM) with prompt style `generic`.
- **Anthropic (Claude)**: `claude-opus-5-5` by default, with structured outputs.

## Run

```powershell
cd C:\Users\janatii\invoice-extract
.\start-nuextract.ps1        # model server (4 slots); separate window
.\run.ps1                    # app + embedded workers on 0.0.0.0:8010
```

- Public: https://invoices.janatii.net (NPM proxy host 22 on rpi4, access list `janati`: password required).
- LAN: http://192.168.100.21:8010 (**no login**). Port 8000 is avoided: NPM host 21 (`agg.janatii.net`, no auth) points at PC:8000.

Kafka runs on the Pi 5: `~/containers/kafka` on `192.168.100.133:9092` (single-node KRaft,
`kafka/compose.yaml`). Set in `.env` (`KAFKA_BOOTSTRAP_SERVERS`).

Fresh setup: `python -m venv .venv; .venv\Scripts\pip install -r requirements.txt; copy .env.example .env`.

## Docker (rpi5)

Built on the target host from the repo (`Dockerfile`, `compose.yaml`; base image `python:3.12-slim`, multi-arch):

```bash
git clone <repo> invoice-extract && cd invoice-extract
cp .env.example .env     # OPENAI_BASE_URL=http://192.168.100.21:8081/v1, KAFKA_BOOTSTRAP_SERVERS=192.168.100.115:9092
docker compose up -d --build
```

- Data: `./data` is mounted at `/data` (`DATA_DIR`). It is gitignored; to keep history, copy `data/` from the PC.
- Model server: on the PC, run `.\start-nuextract.ps1 -BindHost 0.0.0.0` so the Pi can reach it (allow port 8081 in the Windows firewall).
- Settings saved in the UI override `.env`. If you copied `data/`, the saved Base URL is `localhost:...`, so change it in Settings to the PC's LAN address.
- Separate workers: set `EMBEDDED_WORKERS=false`, then run `docker compose --profile workers up -d --scale worker=2`.
- Behind NPM: point the proxy host at `<rpi5>:8010`.

## Pipeline

```
upload ─▶ FastAPI: save file, row status=queued ─▶ Kafka topic "invoice-extract" (N partitions)
                                                          │  consumer group, 1 job per worker at a time
                                                          ▼
                       worker: split into pages ─▶ route each page ─▶ model ─▶ merge ─▶ SQLite (ok/error)
```

**Per-page routing** (`app/documents.py`):

| Input | Detected as | Sent to the model |
|---|---|---|
| JPG/PNG/WebP/TIFF | `image` | the image (photos never have a text layer) |
| PDF page with < 50 chars of text | `scanned` | page rendered at `PDF_DPI` (200) |
| PDF page that is one full-page image + an invisible OCR layer (GlyphLess font or render-mode-3 text) | `scanned_ocr` | rendered page; the OCR text is ignored (it can hold 0/O, 1/l errors) |
| PDF page with a real text layer | `digital` | layout-preserving text (`get_text(sort=True)`), plus the page image if `PDF_DIGITAL_MODE=text+image` |

The decision is made per page, so mixed PDFs (digital pages + scanned attachments) are handled.
Local models get one request per page and the results are merged: header fields come from the first
page that has them, totals/taxes from the last, line items are concatenated, and the currency comes
from the page with the total. Claude gets all pages in one request.

**NuExtract specifics:** it takes a template (`NUEXTRACT_TEMPLATE` in `app/schema.py`) instead of
instructions. The app sends it as `chat_template_kwargs.template`, so llama-server must run with
`--jinja`. Temperature is 0. Its output is normalized to the same JSON shape as Claude's (numbers
parsed, currency symbols → ISO codes). NuExtract has no `confidence` field, so that comes back `null`.

**Parallelism:** `workers` (Settings page, or `EXTRACT_WORKERS`) sets how many extractions run at once.
The topic gets that many partitions, and Kafka gives each partition to only one consumer in the group,
so the cap holds even with extra worker processes (`python -m app.worker`, also from another machine
with `EMBEDDED_WORKERS=false` on the web app). Changes apply within ~5 s without a restart. Keep
llama-server's slots (`-Slots`) ≥ workers, or requests just wait inside the model server.
Partitions can only grow: lowering workers leaves extra partitions, which the remaining workers share.

Measured (6 test documents, NuExtract Q8 on the 7900 XTX): 1 worker 36 s, 4 workers 18 s; 5–9 s per document.

## Files

| File | Purpose |
|---|---|
| `app/documents.py` | Upload → pages; digital/scanned/scanned_ocr detection |
| `app/extraction.py` | Job: route pages, call provider, merge, save |
| `app/providers.py` | Claude + OpenAI-compatible (NuExtract / generic prompt styles) |
| `app/schema.py` | JSON schema, Claude prompt, NuExtract template, normalization, page merge |
| `app/kafka_queue.py` | Topic management, producer (round-robin over partitions) |
| `app/worker.py` | Worker pool (Kafka consumers), auto-scales to the `workers` setting |
| `app/db.py` | SQLite: `invoices` (status queued/processing/ok/error, pages_json) and `settings` |
| `app/main.py` | REST API, starts embedded workers |
| `kafka/compose.yaml` | Kafka broker (deployed on rpi5) |

## API

| Method | Path | |
|---|---|---|
| POST | `/api/extract` | multipart `files` (images/PDFs) → 202 + records with status `queued` |
| GET | `/api/invoices?q=` / `?ids=1,2` | list/search, or poll specific jobs |
| GET | `/api/invoices/{id}` | full record incl. `data` (invoice JSON) and `pages` (routing) |
| PUT | `/api/invoices/{id}` | replace `data` with corrected JSON |
| POST | `/api/invoices/{id}/reextract` | queue again with the current model |
| DELETE | `/api/invoices/{id}` | delete record + file |
| GET | `/api/invoices/{id}/image` | original file |
| GET | `/api/queue` | workers, running/queued counts, Kafka health |
| GET/PUT | `/api/settings` | config (keys masked; Kafka settings are env-only) |

## Notes

- Delivery is at-least-once: a worker commits its Kafka offset only after the job is saved. If a worker
  dies mid-job, the job is redone (jobs are idempotent). Crashed workers leave the group after 15 s.
- API keys saved in the UI are stored in plain text in `data/invoices.db`.
- The app has no auth of its own: nginx basic auth protects the public URL, and anyone on the LAN can use port 8010 directly. Kafka is a plain-text listener open to the LAN.
