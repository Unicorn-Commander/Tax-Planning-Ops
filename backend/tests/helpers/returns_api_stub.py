"""DB-less harness for the 1040 upload API tests (TPO-UP-1 / TPO-SW-1).

CI's plain ``pytest`` step runs with NO database, so these tests must open no
Postgres connection and run no Postgres-only SQL (the real ``get_tenant_db``
binds ``set_config`` GUCs and the models use postgresql UUID/JSONB columns that
do not round-trip through in-memory SQLite). The harness therefore:

  * builds the app via the same env as the other API tests (STANDALONE_MODE
    mints the auth claims, no network);
  * overrides ``get_tenant_db`` with a no-op dependency (the upload flow the
    tests exercise never needs a real tenant session);
  * monkeypatches ``upload_return_document`` at its import site
    (``app.api.returns``) with an in-memory implementation that mirrors the
    real service line for line — chunked read with the running cap, the PDF
    header check, the OCR status mapping, the WARNING log carrying the return
    id — but stores the result in a module-level dict and never touches a DB;
  * monkeypatches ``extract_1040`` (OCR) with a stub returning the test's
    payload (None = OCR-disabled hand-key path), and stubs garage ``put_object``
    and ``append_audit_event`` so no network / boto3 / DB is involved.

The 413 is answered by the handler's Content-Length check BEFORE the db
dependency or the upload service run; the 201 path runs entirely in memory.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import app.api.returns as returns_api
from app.core.config import Settings, get_settings
from app.main import create_app
from app.schemas.auth import AuthContext
from app.services import audit as audit_service
from app.services import extraction as extraction_service
from app.services.extraction import (
    _UPLOAD_CHUNK_SIZE,
    CANONICAL_1040_FIELD_KEYS,
    UploadTooLargeError,
)

logger = logging.getLogger("tax_planning_ops.extraction")

_RETURNS: dict[UUID, Any] = {}


class _InMemoryExtractedReturn:
    """Duck-typed stand-in shaped exactly like ExtractedReturnRead reads."""

    def __init__(
        self,
        *,
        id: UUID,
        client_tax_year_id: UUID,
        form_type: str,
        extraction_status: str,
        overall_confidence: float,
        extraction_raw: dict[str, Any],
        fields: list[Any],
    ) -> None:
        self.id = id
        self.client_tax_year_id = client_tax_year_id
        self.form_type = form_type
        self.extraction_status = extraction_status
        self.overall_confidence = overall_confidence
        self.extraction_raw = extraction_raw
        self.fields = fields


class _InMemoryField:
    def __init__(self, *, field_key: str, value_cents: Any, value_text: Any,
                 confidence: float, status: str, bbox: Any) -> None:
        self.id = uuid4()
        self.field_key = field_key
        self.value_cents = value_cents
        self.value_text = value_text
        self.confidence = confidence
        self.status = status
        self.bbox = bbox
        self.corrected_value_cents = None


async def _in_memory_put_object(
    *, key: str, data: bytes, content_type: str, settings: Settings
) -> Any:
    from app.integrations.garage import StoredBlob

    return StoredBlob(key=key, encrypted=False)


async def _fake_append_audit(*_args: Any, **_kwargs: Any) -> None:
    return None


def _build_in_memory_upload(ocr_result: Any) -> Any:
    """Build the in-memory stand-in for upload_return_document.

    Mirrors app.services.extraction.upload_return_document exactly (same cap,
    same status mapping, same WARNING log) but stores in _RETURNS instead of
    the DB, and returns the read-shaped stand-in the endpoint serializes.
    """

    async def upload_return_document(
        db: Any,
        *,
        workspace_id: UUID,
        actor_uc_uid: str,
        client_tax_year_id: UUID,
        upload: Any,
        settings: Settings,
    ) -> Any:
        parts: list[bytes] = []
        size = 0
        while True:
            chunk = await upload.read(_UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.MAX_UPLOAD_BYTES:
                raise UploadTooLargeError(
                    f"file exceeds {settings.MAX_UPLOAD_BYTES} bytes"
                )
            parts.append(chunk)
        blob = b"".join(parts)
        if not blob.startswith(b"%PDF"):
            raise ValueError("uploaded file is not a valid PDF (missing %PDF header)")

        ocr_payload = ocr_result  # resolved stub value (None = OCR disabled)
        seen_keys: set[str] = set()
        if ocr_payload is None:
            extraction_status = "needs_review"
            extraction_raw = {
                "degraded": True,
                "reason": "ocr disabled or unavailable",
            }
            overall_confidence = 0.0
        else:
            degraded = bool(ocr_payload.get("degraded"))
            page_errors = list(ocr_payload.get("page_errors") or [])
            if degraded and not ocr_payload.get("fields"):
                extraction_status = "failed"
            elif degraded or page_errors:
                extraction_status = "partial"
            else:
                extraction_status = "needs_review"
            extraction_raw = ocr_payload
            overall_confidence = float(ocr_payload.get("overall_confidence", 0))
            for field in ocr_payload.get("fields", []):
                key = str(field["field_key"])
                seen_keys.add(key)
        return_id = uuid4()
        fields: list[Any] = []
        if ocr_payload is not None:
            for field in ocr_payload.get("fields", []):
                key = str(field["field_key"])
                fields.append(
                    _InMemoryField(
                        field_key=key,
                        value_cents=field.get("value_cents"),
                        value_text=field.get("value_text"),
                        confidence=float(field.get("confidence", 0)),
                        status="auto",
                        bbox=field.get("bbox"),
                    )
                )
        for key in CANONICAL_1040_FIELD_KEYS:
            if key in seen_keys:
                continue
            fields.append(
                _InMemoryField(
                    field_key=key,
                    value_cents=None,
                    value_text=None,
                    confidence=0.0,
                    status="missing",
                    bbox=None,
                )
            )
        if extraction_status != "needs_review":
            logger.warning(
                "1040 upload %s for tax year %s: extraction %s%s",
                return_id,
                client_tax_year_id,
                extraction_status,
                f" (pages failed: {page_errors})" if ocr_payload is not None else "",
            )
        row = _InMemoryExtractedReturn(
            id=return_id,
            client_tax_year_id=client_tax_year_id,
            form_type="1040",
            extraction_status=extraction_status,
            overall_confidence=overall_confidence,
            extraction_raw=extraction_raw,
            fields=fields,
        )
        _RETURNS[return_id] = row
        return row

    return upload_return_document


def _build_app(monkeypatch: pytest.MonkeyPatch, ocr_result: Any) -> TestClient:
    """Build the app with no external database. ``ocr_result`` is what the
    stubbed ``extract_1040`` returns (None = OCR disabled hand-key path)."""
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    # No garage credentials: the real put_object short-circuits to unencrypted.
    monkeypatch.delenv("GARAGE_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GARAGE_SECRET_KEY", raising=False)
    get_settings.cache_clear()

    _RETURNS.clear()

    # Garage stub: never import boto3 / never hit the network.
    monkeypatch.setattr(extraction_service, "put_object", _in_memory_put_object)

    # OCR stub: return the test's payload (None = OCR disabled).
    async def _fake_extract_1040(_blob: bytes, _settings: Settings) -> Any:
        return ocr_result

    monkeypatch.setattr(extraction_service, "extract_1040", _fake_extract_1040)

    # Audit stub: no-op.
    monkeypatch.setattr(audit_service, "append_audit_event", _fake_append_audit)

    # Replace the upload service at its import site so the endpoint runs the
    # in-memory flow (no DB, no garage, no OCR network).
    monkeypatch.setattr(
        returns_api,
        "upload_return_document",
        _build_in_memory_upload(ocr_result),
    )

    # The real get_tenant_db runs Postgres-only set_config GUCs; the upload
    # flow the tests exercise never needs a real tenant session, so no-op it.
    async def _override_tenant_db(request: Request) -> Any:
        ctx = getattr(request.state, "auth_context", None)
        if not isinstance(ctx, AuthContext):
            raise AssertionError("no auth context on request")
        yield None

    app = create_app()
    app.dependency_overrides[returns_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)
