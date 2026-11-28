"""TPO-SW-1: an OCR/LLM failure on a 1040 upload must be VISIBLE to the user.

Before this change a failed pipeline stored the document with status
"extracted" and the return with "needs_review" — the same status a successful
but unreviewed return gets — and logged one WARNING with no ids. Now:

  * upload_return_document sets extraction_status to "failed" (nothing
    extracted) or "partial" (some pages failed), stores the failing page list
    in extraction_raw, and mirrors the outcome on the document row;
  * the terminal failure log is a WARNING carrying the return and document ids;
  * a successful OCR keeps the existing "needs_review" status.

No database and no network: the upload runs on the in-memory harness
(tests/helpers/returns_api_stub.py), which mirrors the service's status
mapping and WARNING log on duck-typed stand-ins with garage/OCR stubbed.
"""
from __future__ import annotations

import logging
from uuid import uuid4

import pytest

from tests.helpers.returns_api_stub import _build_app

# The standalone verifier mints claims {sub: STANDALONE_USER_ID, workspace_id:
# STANDALONE_WORKSPACE_ID} — the test workspace must be that managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}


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
    ``needs_review`` by design. Runs DB-free on the in-memory harness."""
    ty_id = uuid4()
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
    'needs_review' status — the pre-existing behaviour is untouched.
    Runs DB-free on the in-memory harness."""
    ty_id = uuid4()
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
    extraction_raw, and the WARNING log names the return id. Runs DB-free on
    the in-memory harness."""
    ty_id = uuid4()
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
    """A clean OCR keeps the existing 'needs_review' status (no regression).
    Runs DB-free on the in-memory harness."""
    ty_id = uuid4()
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
