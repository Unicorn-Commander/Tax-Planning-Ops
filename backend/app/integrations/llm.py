"""LiteLLM gateway client (OpenAI-compatible).

Drives the OCR field-structuring step and the planning agents. Reaches the
suite gateway (unicorn-litellm) over the shared docker network. Degrades to
None when unconfigured so every caller can fall back gracefully.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from typing import Any

import httpx

from app.core.config import Settings

logger = logging.getLogger("tax_planning_ops.llm")


def describe_exc(exc: BaseException | None) -> str:
    """TPO-LOGLEAK-1b: log-safe exception text. str(exc) of an httpx error
    embeds the request URL (which can carry a key or token), so log only the
    type name and, for an HTTP status error, the status code."""
    if exc is None:
        return "None"
    name = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{name} status={exc.response.status_code}"
    return name

# A swap-on-demand backend (llama-swap) returns 502/503 for the first request
# while it cold-loads a model (~6s for the 35B vision model). Retry a couple
# times with backoff so async OCR jobs ride through the load instead of failing.
_RETRY_STATUS = {502, 503, 504}
_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = 4.0


def llm_enabled(settings: Settings) -> bool:
    return bool(settings.LLM_GATEWAY_URL)


# TPO-LOSTREPLY-FIX-3 (R2): client-supplied Idempotency-Key handling.
# Every TPO workspace shares ONE gateway key, so the raw client header must
# NEVER go to the gateway verbatim: two workspaces (or two tax years) that
# happen to send the same header value would be handed each other's cached
# narrative. Routes validate the header and namespace it per
# (route, workspace, tax year) before any LLM call.
_CLIENT_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")

CLIENT_KEY_ERROR = (
    "Idempotency-Key must be 1-128 characters of A-Z a-z 0-9 . _ : -"
)


def client_idempotency_key_is_valid(value: str) -> bool:
    """Strict fullmatch: 1-128 chars, only [A-Za-z0-9._:-]. Anything else is
    a 400 BEFORE the LLM call (0 billed attempts)."""
    return bool(_CLIENT_KEY_RE.fullmatch(value))


def namespaced_idempotency_key(
    route_name: str, workspace_id: object, tax_year_id: object, client_key: str
) -> str:
    """The gateway Idempotency-Key for one client key: first 32 hex of sha256
    over ``tpo:{route_name}:{workspace_id}:{tax_year_id}:{client_key}``.
    Stable for the same (route, workspace, tax year, key) — so a retry dedupes
    — and different across workspaces/tax years even when clients pick the
    same header value. The raw header never reaches the gateway."""
    seed = f"tpo:{route_name}:{workspace_id}:{tax_year_id}:{client_key}"
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


async def chat(
    settings: Settings,
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float = 0.0,
    max_tokens: int = 1500,
    base_url: str | None = None,
    no_think: bool = False,
    idempotency_key: str | None = None,
) -> str | None:
    """Single chat completion → assistant text, or None on any failure.

    `base_url` overrides the default gateway (e.g. for the vision tier on a
    different LiteLLM instance). `messages` content may be a string OR a list of
    OpenAI content parts (text + image_url) for vision calls.

    `idempotency_key` (TPO-LOSTREPLY-FIX-3): a caller-supplied key carried
    through as the gateway header so the gateway can dedupe a retried request.
    Callers that take the key from an untrusted client MUST pass the output of
    `namespaced_idempotency_key` (validated + workspace/tax-year scoped), not
    the raw header. When absent, one random uuid4 is generated per logical
    call below, exactly as before.
    """
    gateway = (base_url or settings.LLM_GATEWAY_URL).rstrip("/")
    if not gateway:
        return None
    url = gateway + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"
    payload: dict[str, Any] = {
        "model": model or settings.LLM_TEXT_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if no_think:
        # Qwen3 thinking off (llama.cpp --jinja honors this) → faster, clean
        # output. ~0.8s vs 1.4s for gemma4 on 1040 structuring, equally exact.
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    # TPO-F92-LLM-IDEM: one idempotency key per logical call, generated once
    # before the retry loop. Every attempt (first and retry) carries the SAME
    # key so a gateway that dedupes on Idempotency-Key sees one logical call,
    # not N. The key is a random uuid4 hex (32 chars), NOT derived from the
    # payload: a digest would collide across distinct calls with identical
    # bodies, silently dropping the second call's billing/response. A
    # caller-supplied key (client header, FIX-3) is used as given — the route
    # hands over the workspace-namespaced digest of it, never the raw header;
    # the no-payload-derived rule above still holds — the client sends a
    # random key per logical request it means to dedupe, never a digest of
    # the body.
    if not idempotency_key:
        idempotency_key = uuid.uuid4().hex
    headers["Idempotency-Key"] = idempotency_key
    last_exc: Exception | None = None
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with httpx.AsyncClient(timeout=settings.LLM_TIMEOUT_SECONDS) as client:
                resp = await client.post(url, json=payload, headers=headers)
                # Retry transient cold-load/swap responses with backoff.
                if resp.status_code in _RETRY_STATUS and attempt < _MAX_ATTEMPTS - 1:
                    logger.info(
                        "llm %s returned %s (cold-load?), retry %d/%d",
                        model, resp.status_code, attempt + 1, _MAX_ATTEMPTS - 1,
                    )
                    await asyncio.sleep(_BACKOFF_SECONDS)
                    continue
                resp.raise_for_status()
                data = resp.json()
            return str(data["choices"][0]["message"]["content"])
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            if exc.response.status_code in _RETRY_STATUS and attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_BACKOFF_SECONDS)
                continue
            break
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            # Connection reset / EOF (upstream restarting) — worth a retry.
            last_exc = exc
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_BACKOFF_SECONDS)
                continue
            break
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            last_exc = exc
            break
    logger.warning("llm chat failed (%s): %s", model, describe_exc(last_exc))
    return None


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def extract_json(text: str) -> Any | None:
    """Pull the first JSON value out of a model reply (handles <think> blocks,
    code fences, and leading prose)."""
    if not text:
        return None
    cleaned = _THINK.sub("", text).strip()
    fence = _FENCE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    # find the first balanced { } or [ ]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = cleaned.find(opener)
        if start == -1:
            continue
        depth = 0
        for i in range(start, len(cleaned)):
            if cleaned[i] == opener:
                depth += 1
            elif cleaned[i] == closer:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(cleaned[start : i + 1])
                    except ValueError:
                        break
    return None


def strip_think(text: str | None) -> str | None:
    """Remove a qwen3 <think>…</think> reasoning block, leaving clean prose.
    Used for human-facing narratives where the model reasons before answering."""
    if not text:
        return text
    return _THINK.sub("", text).strip()


async def chat_json(settings: Settings, messages: list[dict[str, Any]], **kw: Any) -> Any | None:
    reply = await chat(settings, messages, **kw)
    return extract_json(reply) if reply else None


def image_part(png_bytes: bytes) -> dict[str, Any]:
    """OpenAI vision content part from raw PNG bytes."""
    import base64

    b64 = base64.b64encode(png_bytes).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
