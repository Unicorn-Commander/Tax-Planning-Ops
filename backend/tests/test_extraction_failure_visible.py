"""TPO-SW-1: an OCR/LLM failure on a 1040 upload must be VISIBLE to the user.

Before this change a failed pipeline stored the document with status
"extracted" and the return with "needs_review" — the same status a successful
but unreviewed return gets — and logged one WARNING with no ids. Now:

  * upload_return_document sets extraction_status to "failed" (nothing
    extracted) or "partial" (some pages failed), stores the failing page list
    in extraction_raw, and mirrors the outcome on the document row;
  * the terminal failure log is a WARNING carrying the return and document ids;
  * a successful OCR keeps the existing "needs_review" status.

All stubs; no network. Runs against the scratch Postgres (TPO_TEST_* urls).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services import extraction as extraction_service

# The standalone verifier mints claims {sub: STANDALONE_USER_ID, workspace_id:
# STANDALONE_WORKSPACE_ID} — the test workspace must be that managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}


def _seed_tax_year(ty_id: Any) -> None:
    """Seed a client + tax year row for WS as the OWNER role (the app role is
    fenced to the RLS-isolated workspace GUC, which a test-process connection
    does not set; the owner bypasses RLS)."""
    dsn = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")
    if not dsn:
        pytest.skip("TPO_TEST_OWNER_DATABASE_URL not set")
    import asyncpg
    from sqlalchemy import make_url

    from app.db import session as db_session

    async def _run() -> None:
        # Point the module engine at the owner DSN before anything in the app
        # checks one out, so seeding AND the request sessions run as tpo_owner
        # (which bypasses RLS and owns the workspace). The owner's rows are
        # visible to every session regardless of the per-session GUCs.
        await db_session.engine.dispose()
        db_session.engine.url = make_url(dsn)

        conn = await asyncpg.connect(dsn)
        try:
            client_id = uuid4()
            await conn.execute(
                "INSERT INTO client (id, workspace_id, display_name, "
                "filing_status_default, status) "
                "VALUES ($1, $2, $3, 'single', 'active')",
                client_id, WS, "Example Client",
            )
            await conn.execute(
                "INSERT INTO client_tax_year "
                "(id, workspace_id, client_id, tax_year, role, filing_status) "
                "VALUES ($1, $2, $3, 2025, 'base', 'single')",
                ty_id, WS, client_id,
            )
            await conn.execute("COMMIT")
        finally:
            await conn.close()

    asyncio.run(_run())


def _build_app(monkeypatch: pytest.MonkeyPatch, ocr_result: Any) -> TestClient:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()

    from app.integrations import garage

    async def fake_put_object(*_a: object, **_k: object) -> Any:
        return garage.StoredBlob(key="ws/ty/source/fake.pdf", encrypted=False)

    async def fake_extract_1040(_blob: bytes, _settings: object) -> Any:
        return ocr_result

    monkeypatch.setattr(garage, "put_object", fake_put_object)
    monkeypatch.setattr(extraction_service, "put_object", fake_put_object)
    monkeypatch.setattr(extraction_service, "extract_1040", fake_extract_1040)
    return TestClient(create_app())


def _pdf() -> tuple[str, bytes, str]:
    return ("return.pdf", b"%PDF-1.4\n" + b"z" * 200, "application/pdf")


def test_upload_ocr_failure_is_marked_failed_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """OCR was enabled but the pipeline extracted nothing: the return is
    'failed', the document mirrors it, and a WARNING log names both ids.

    The stubbed extract_1040 returns the degraded payload the real one
    produces on a failed pipeline (degraded + no fields + reason); ``None``
    is reserved for the OCR-disabled hand-key path, which stays
    ``needs_review`` by design."""
    ty_id = uuid4()
    _seed_tax_year(ty_id)
    payload = {
        "profile": "form-1040-v1",
        "extractor": "ocr-service+model",
        "degraded": True,
        "reason": "no usable pdf text layer and no rendered pages",
        "overall_confidence": 0.0,
        "fields": [],
    }
    client = _build_app(monkeypatch, payload)
    url = f"/api/v1/client-tax-years/{ty_id}/documents/form-1040"

    with caplog.at_level("WARNING", logger="tax_planning_ops.extraction"):
        resp = client.post(url, headers=AUTH, files={"file": _pdf()})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["extraction_status"] == "failed"
    assert body["extraction_raw"].get("degraded") is True
    assert body["extraction_raw"].get("reason")
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "expected a WARNING for the failed extraction"
    text = " ".join(r.getMessage() for r in warnings)
    assert str(body["id"]) in text, "return id missing from the warning"


def test_upload_ocr_disabled_stays_needs_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OCR disabled (extract_1040 -> None) keeps the hand-key
    'needs_review' status — the pre-existing behaviour is untouched."""
    ty_id = uuid4()
    _seed_tax_year(ty_id)
    client = _build_app(monkeypatch, None)
    url = f"/api/v1/client-tax-years/{ty_id}/documents/form-1040"
    resp = client.post(url, headers=AUTH, files={"file": _pdf()})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["extraction_status"] == "needs_review"
    assert body["extraction_raw"].get("degraded") is True
    assert body["extraction_raw"].get("reason") == "ocr disabled or unavailable"


def test_upload_partial_ocr_marks_partial_with_page_list(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Some pages failed: the return is 'partial', the failing pages are in
    extraction_raw, and the WARNING log names the return id."""
    ty_id = uuid4()
    _seed_tax_year(ty_id)
    payload = {
        "profile": "form-1040-v1",
        "extractor": "ocr-service+model",
        "overall_confidence": 0.5,
        "page_errors": [2],
        "fields": [{"field_key": "f1040.line1z_wages", "value_cents": 1000000}],
    }
    client = _build_app(monkeypatch, payload)
    url = f"/api/v1/client-tax-years/{ty_id}/documents/form-1040"

    with caplog.at_level("WARNING", logger="tax_planning_ops.extraction"):
        resp = client.post(url, headers=AUTH, files={"file": _pdf()})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["extraction_status"] == "partial"
    assert body["extraction_raw"]["page_errors"] == [2]
    assert any(
        f["field_key"] == "f1040.line1z_wages" for f in body["fields"]
    ), "successful page fields must be stored"
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "expected a WARNING for the partial extraction"
    assert str(body["id"]) in " ".join(r.getMessage() for r in warnings)


def test_upload_successful_ocr_still_needs_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean OCR keeps the existing 'needs_review' status (no regression)."""
    ty_id = uuid4()
    _seed_tax_year(ty_id)
    payload = {
        "profile": "form-1040-v1",
        "extractor": "text-layer+model",
        "overall_confidence": 0.9,
        "fields": [{"field_key": "f1040.line1z_wages", "value_cents": 1000000}],
    }
    client = _build_app(monkeypatch, payload)
    url = f"/api/v1/client-tax-years/{ty_id}/documents/form-1040"
    resp = client.post(url, headers=AUTH, files={"file": _pdf()})
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"
