"""Settings: defaults from environment (.env), overridable at runtime from the UI (stored in SQLite)."""
import os

from dotenv import load_dotenv

from . import db

load_dotenv()

SECRET_KEYS = {"anthropic_api_key", "openai_api_key", "webhook_secret"}
# Infrastructure settings: environment only, not editable from the UI.
ENV_ONLY = {"kafka_bootstrap_servers", "kafka_topic", "kafka_group"}
EMBEDDED_WORKERS = os.getenv("EMBEDDED_WORKERS", "true").lower() in ("1", "true", "yes")

# key -> (env var, default)
FIELDS = {
    "provider":               ("EXTRACT_PROVIDER", "openai_compatible"),  # openai_compatible | anthropic
    # Stage 4 model, local (or remote) OpenAI-compatible: llama.cpp server, Ollama, LM Studio, vLLM...
    "openai_base_url":        ("OPENAI_BASE_URL", "http://localhost:8080/v1"),
    "openai_api_key":         ("OPENAI_API_KEY", ""),
    "openai_model":           ("OPENAI_MODEL", "Qwen3-VL-8B-Instruct"),
    "openai_response_format": ("OPENAI_RESPONSE_FORMAT", "json_schema"),  # json_schema | json_object | none
    "openai_max_tokens":      ("OPENAI_MAX_TOKENS", "8192"),
    # Stage 4 model, Anthropic / Claude (optional)
    "anthropic_api_key":      ("ANTHROPIC_API_KEY", ""),
    "anthropic_model":        ("ANTHROPIC_MODEL", "claude-opus-5-5"),
    "anthropic_effort":       ("ANTHROPIC_EFFORT", "medium"),             # low | medium | high | xhigh | max
    "anthropic_base_url":     ("ANTHROPIC_BASE_URL", ""),
    # Stage 3: document understanding (OCR + layout) for scanned pages and photos
    "ocr_backend":            ("OCR_BACKEND", "none"),       # service | vl | none
    "ocr_service_url":        ("OCR_SERVICE_URL", "http://localhost:8091"),   # ocr_service/ (PaddleOCR-VL pipeline)
    "ocr_vl_base_url":        ("OCR_VL_BASE_URL", "http://localhost:8082/v1"),  # PaddleOCR-VL llama-server (text only)
    "ocr_vl_model":           ("OCR_VL_MODEL", "PaddleOCR-VL-1.6"),
    # Queue (Kafka) and parallelism
    "workers":                 ("EXTRACT_WORKERS", "1"),       # max extractions running at once
    "kafka_bootstrap_servers": ("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
    "kafka_topic":             ("KAFKA_TOPIC", "invoice-extract"),
    "kafka_group":             ("KAFKA_GROUP", "invoice-extract-workers"),
    # Stages 1-2: ingestion and preprocessing
    "max_image_side":         ("MAX_IMAGE_SIDE", "2000"),
    "pdf_dpi":                ("PDF_DPI", "200"),            # fallback render DPI; scans use their own resolution (150-300)
    "pdf_digital_mode":       ("PDF_DIGITAL_MODE", "text"),  # text | text+image
    "pdf_max_pages":          ("PDF_MAX_PAGES", "20"),
    "deskew":                 ("DESKEW", "true"),            # straighten tilted scans/photos before OCR
    "max_images_per_request": ("MAX_IMAGES_PER_REQUEST", "4"),
    "request_timeout":        ("REQUEST_TIMEOUT", "300"),
    # Stage 5: verification
    "review_threshold":       ("REVIEW_THRESHOLD", "0.6"),   # mandatory field confidence below this -> review
    # Default review policy when the caller sends no X-Review-Policy: auto | always | never (app/webhooks.py)
    "review_policy":          ("REVIEW_POLICY", "auto"),
    # invoice.validated events (app/webhooks.py): POSTed here, signed with the secret
    "webhook_url":            ("WEBHOOK_URL", ""),
    "webhook_secret":         ("WEBHOOK_SECRET", ""),
}


def load() -> dict:
    cfg = {k: os.getenv(env, default) for k, (env, default) in FIELDS.items()}
    stored = db.get_settings()
    for k, v in stored.items():
        if k in FIELDS and k not in ENV_ONLY and v not in (None, ""):
            cfg[k] = v
    return cfg


def public(cfg: dict) -> dict:
    """Settings safe to send to the browser: secrets are masked."""
    out = dict(cfg)
    for k in SECRET_KEYS:
        v = out.get(k) or ""
        out[k] = ("••••" + v[-4:]) if len(v) > 8 else ("••••" if v else "")
    return out


def update(values: dict) -> None:
    clean = {}
    for k, v in values.items():
        if k not in FIELDS or k in ENV_ONLY:
            continue
        if k == "workers":
            v = str(max(1, min(32, int(v))))
        if k in SECRET_KEYS and isinstance(v, str) and v.startswith("••••"):
            continue  # unchanged masked value
        clean[k] = v
    db.put_settings(clean)
