"""Model providers. Each takes content parts for one request and returns a Result.

A part is {"type": "image", "data": <b64>, "media": "image/png"} or {"type": "text", "text": "..."}.
"""
import base64
import io
import json
import re
from dataclasses import dataclass

import anthropic
import httpx
from PIL import Image, ImageOps

from .schema import INVOICE_SCHEMA, NUEXTRACT_TEMPLATE, SYSTEM_PROMPT

# Models that accept server-side refusal fallbacks.
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class ExtractionError(Exception):
    def __init__(self, msg: str, raw: str | None = None):
        super().__init__(msg)
        self.raw = raw


@dataclass
class Result:
    data: dict
    raw: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def image_part(data: bytes, max_side: int) -> dict:
    """Fix EXIF rotation, downscale, re-encode -> image part."""
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        img.convert("RGBA").save(buf, format="PNG", optimize=True)
        media = "image/png"
        if buf.tell() > 4_500_000:  # keep under API per-image limits
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=90)
            media = "image/jpeg"
    else:
        img.convert("RGB").save(buf, format="JPEG", quality=90)
        media = "image/jpeg"
    return {"type": "image", "data": base64.standard_b64encode(buf.getvalue()).decode("ascii"), "media": media}


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def parse_json(text: str) -> dict:
    """Parse model output; tolerates ```json fences and surrounding prose (local models)."""
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start == -1 or end <= start:
            raise ExtractionError("Model did not return JSON", raw=text)
        try:
            obj = json.loads(t[start:end + 1])
        except json.JSONDecodeError as e:
            raise ExtractionError(f"Invalid JSON from model: {e}", raw=text)
    if not isinstance(obj, dict):
        raise ExtractionError("Model returned JSON that is not an object", raw=text)
    return obj


def _instruction(parts: list[dict]) -> str:
    has_img = any(p["type"] == "image" for p in parts)
    has_txt = any(p["type"] == "text" for p in parts)
    if has_img and has_txt:
        return ("Extract the invoice data. Where both are given for a page, the text layer has the exact "
                "characters and the image shows the layout.")
    return "Extract the invoice data from this image." if has_img else "Extract the invoice data from this text."


# ---------------------------------------------------------------- Anthropic (Claude)

def extract_anthropic(parts: list[dict], cfg: dict) -> Result:
    if not cfg.get("anthropic_api_key"):
        raise ExtractionError("Anthropic API key is not set (Settings or ANTHROPIC_API_KEY).")
    client = anthropic.Anthropic(
        api_key=cfg["anthropic_api_key"],
        base_url=cfg.get("anthropic_base_url") or None,
        timeout=float(cfg.get("request_timeout") or 300),
    )
    model = cfg.get("anthropic_model") or "claude-opus-5-5"
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": p["media"], "data": p["data"]}}
        if p["type"] == "image" else {"type": "text", "text": p["text"]}
        for p in parts
    ] + [{"type": "text", "text": _instruction(parts)}]
    params = dict(
        model=model,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        output_config={
            "effort": cfg.get("anthropic_effort") or "medium",
            "format": {"type": "json_schema", "schema": INVOICE_SCHEMA},
        },
        messages=[{"role": "user", "content": content}],
    )
    try:
        if model in _FALLBACK_MODELS:
            resp = client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
        else:
            resp = client.messages.create(**params)
    except anthropic.AuthenticationError:
        raise ExtractionError("Anthropic: invalid API key.")
    except anthropic.NotFoundError as e:
        raise ExtractionError(f"Anthropic: model or endpoint not found ({e.message}).")
    except anthropic.RateLimitError:
        raise ExtractionError("Anthropic: rate limited, try again shortly.")
    except anthropic.BadRequestError as e:
        raise ExtractionError(f"Anthropic: bad request ({e.message}).")
    except anthropic.APIStatusError as e:
        raise ExtractionError(f"Anthropic API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise ExtractionError("Anthropic: could not connect.")

    text = "".join(b.text for b in resp.content if b.type == "text")
    if resp.stop_reason == "refusal":
        raise ExtractionError("Model declined the request.", raw=text)
    if resp.stop_reason == "max_tokens":
        raise ExtractionError("Output hit max_tokens before the JSON was complete.", raw=text)
    return Result(parse_json(text), text, resp.model,
                  resp.usage.input_tokens, resp.usage.output_tokens)


# ---------------------------------------------------------------- OpenAI-compatible (local)

def _oai_content(parts: list[dict]) -> list[dict]:
    return [
        {"type": "image_url", "image_url": {"url": f"data:{p['media']};base64,{p['data']}"}}
        if p["type"] == "image" else {"type": "text", "text": p["text"]}
        for p in parts
    ]


def _body_generic(parts: list[dict], cfg: dict) -> dict:
    fmt = cfg.get("openai_response_format") or "json_schema"
    system = SYSTEM_PROMPT
    if fmt != "json_schema":  # schema not enforced: put it in the prompt
        system += "\n\nJSON schema:\n" + json.dumps(INVOICE_SCHEMA)
    body = {"messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": _oai_content(parts) + [{"type": "text", "text": _instruction(parts)}]},
    ]}
    if fmt == "json_schema":
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": "invoice", "strict": True, "schema": INVOICE_SCHEMA}}
    elif fmt == "json_object":
        body["response_format"] = {"type": "json_object"}
    return body


def _body_nuextract(parts: list[dict], cfg: dict) -> dict:
    """NuExtract 2.0: no system prompt or instructions. The chat template builds
    '# Template: ... # Context: <document>' from the `template` kwarg (llama-server needs --jinja).
    Image first, then text: llama.cpp joins them into one context."""
    parts = sorted(parts, key=lambda p: p["type"] != "image")
    return {
        "messages": [{"role": "user", "content": _oai_content(parts)}],
        "chat_template_kwargs": {"template": json.dumps(NUEXTRACT_TEMPLATE, indent=4)},
    }


def extract_openai_compatible(parts: list[dict], cfg: dict) -> Result:
    base = (cfg.get("openai_base_url") or "").rstrip("/")
    if not base:
        raise ExtractionError("OpenAI-compatible base URL is not set.")
    model = cfg.get("openai_model") or "local-model"
    headers = {"Content-Type": "application/json"}
    if cfg.get("openai_api_key"):
        headers["Authorization"] = f"Bearer {cfg['openai_api_key']}"

    style = cfg.get("openai_prompt_style") or "nuextract"
    body = _body_nuextract(parts, cfg) if style == "nuextract" else _body_generic(parts, cfg)
    body.update(model=model, temperature=0, max_tokens=int(cfg.get("openai_max_tokens") or 8192))

    try:
        r = httpx.post(f"{base}/chat/completions", json=body, headers=headers,
                       timeout=float(cfg.get("request_timeout") or 300))
    except httpx.HTTPError as e:
        raise ExtractionError(f"Could not reach {base}: {e}")
    if r.status_code >= 400:
        raise ExtractionError(f"Model server returned {r.status_code}: {r.text[:500]}")
    j = r.json()
    try:
        choice = j["choices"][0]
        text = choice["message"].get("content") or ""
    except (KeyError, IndexError):
        raise ExtractionError("Unexpected response shape from model server.", raw=r.text[:2000])
    if choice.get("finish_reason") == "length":
        raise ExtractionError("Output hit max_tokens before the JSON was complete.", raw=text)
    usage = j.get("usage") or {}
    served = j.get("model") or model
    if "/" in served or "\\" in served:  # llama-server reports the GGUF path
        served = re.split(r"[\\/]", served)[-1].removesuffix(".gguf")
    return Result(parse_json(text), text, served,
                  usage.get("prompt_tokens"), usage.get("completion_tokens"))


PROVIDERS = {
    "anthropic": extract_anthropic,
    "openai_compatible": extract_openai_compatible,
}
