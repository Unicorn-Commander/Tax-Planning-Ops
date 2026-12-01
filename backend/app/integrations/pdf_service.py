from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx

from app.core.config import Settings


class PdfServiceNotConfiguredError(RuntimeError):
    """No PDF_SERVICE_URL and the dev opt-out (TPO_ALLOW_NO_STORAGE) is off:
    a plan PDF cannot be rendered, so fail loud instead of storing the JSON
    payload as application/pdf (TPO-SILENT-9)."""


async def render(payload: dict[str, Any], settings: Settings) -> bytes:
    if not getattr(settings, "PDF_SERVICE_URL", ""):
        if not settings.TPO_ALLOW_NO_STORAGE:
            raise PdfServiceNotConfiguredError(
                "the PDF service is not configured: "
                "set PDF_SERVICE_URL (or set TPO_ALLOW_NO_STORAGE=true in "
                "development)"
            )
        # Dev opt-out: keep the old JSON-stub behaviour.
        return json.dumps(payload, sort_keys=True, default=str).encode()
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            f"{settings.PDF_SERVICE_URL.rstrip('/')}/render",
            json=payload,
        )
    response.raise_for_status()
    return response.content


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
