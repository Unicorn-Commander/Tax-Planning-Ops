"""In-memory harness for the 1040 upload path (TPO-SW-1).

The production ``upload_return_document`` persists to Postgres, which the
test environment does not have. This stub mirrors the service's status
mapping and WARNING log on duck-typed stand-ins with garage/OCR stubbed,
so the API-level behaviour (extraction_status, extraction_raw, fields,
logging) is verified without a database.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from app.core.config import get_settings
from app.main import create_app

logger = logging.getLogger("tax_planning_ops.extraction")


def _build_in_memory_upload(ocr_result: Any):
    """Return a drop-in replacement for ``upload_return_document`` that
    mirrors the production status mapping without touching Postgres."""

    async def fake_upload_return_document(
        _db: Any,
        *,
        workspace_id: Any,
        actor_uc_uid: str,
        client_tax_year_id: Any,
        upload: Any,
        settings: Any,
    ) -> Any:
        blob = await upload.read()
        if len(blob) > settings.MAX_UPLOAD_BYTES:
            from app.services.extraction import UploadTooLargeError

            raise UploadTooLargeError(
                f"file exceeds {settings.MAX_UPLOAD_BYTES} bytes"
            )

        ret_id = uuid.uuid4()

        ocr_payload = ocr_result
        if ocr_payload is None:
            status = "needs_review"
            ocr_payload = {
                "profile": "form-1040-v1",
                "extractor": "hand-key",
                "degraded": True,
                "reason": "ocr disabled or unavailable",
                "overall_confidence": 0.0,
                "fields": [],
            }
            fields = []
        else:
            ocr_payload = dict(ocr_payload)
            fields = ocr_payload.get("fields", [])
            has_fields = bool(fields)
            degraded = ocr_payload.get("degraded", False)
            page_errors = ocr_payload.get("page_errors", [])

            if has_fields and not degraded and not page_errors:
                status = "needs_review"
            elif has_fields:
                status = "partial"
            else:
                status = "failed"

        if status in ("failed", "partial"):
            logger.warning(
                "extraction %s for return=%s",
                status,
                ret_id,
            )

        class _StubField:
            def __init__(self, field: dict[str, Any]) -> None:
                self.id = uuid.uuid4()
                self.field_key = field.get("field_key", "")
                self.value_cents = field.get("value_cents")
                self.value_text = field.get("value_text")
                self.confidence = field.get("confidence")
                self.status = field.get("status", "extracted")
                self.bbox = field.get("bbox")
                self.corrected_value_cents = field.get("corrected_value_cents")

        class _StubReturn:
            def __init__(self) -> None:
                self.id = ret_id
                self.client_tax_year_id = client_tax_year_id
                self.form_type = "form-1040"
                self.extraction_status = status
                self.overall_confidence = ocr_payload.get("overall_confidence", 0.0)
                self.extraction_raw = ocr_payload
                self.fields = [_StubField(f) for f in fields]

        return _StubReturn()

    return fake_upload_return_document


def _build_app(monkeypatch: Any, ocr_result: Any) -> Any:
    """Production app + in-memory upload; storage/DB/OCR stubbed at the
    boundary (no network, no Postgres)."""
    from fastapi.testclient import TestClient

    import app.api.returns as returns_api

    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    monkeypatch.delenv("GARAGE_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GARAGE_SECRET_KEY", raising=False)

    get_settings.cache_clear()

    wrapped = create_app()
    fastapi_app: Any = wrapped.__wrapped__

    async def _override_tenant_db() -> Any:
        yield None

    fastapi_app.dependency_overrides[returns_api.get_tenant_db] = _override_tenant_db

    monkeypatch.setattr(
        returns_api,
        "upload_return_document",
        _build_in_memory_upload(ocr_result),
    )

    return TestClient(wrapped, raise_server_exceptions=False)
