"""TPO-SILENT-A-N1: a plan PDF with the PDF service configured but object
storage missing must answer 503, not 500.

With PDF_SERVICE_URL set (render mocked: no network) and the Garage keys
empty + TPO_ALLOW_NO_STORAGE false (the default), the REAL put_object raises
StorageNotConfiguredError inside generate_plan_pdf, BEFORE any PlanDocument
row or audit event is written. The route must catch it and answer 503
"file storage is not configured" (the same answer the upload route gives,
TPO-SILENT-7), not let the error escape as a 500.

Runs the PRODUCTION plan-PDF route + service with the database stubbed at
the boundary (tests/helpers/upload_harness.py): no network, no Postgres.
"""
from __future__ import annotations

from typing import Any

import pytest

import app.core.config as config_mod
import app.services.pdf as pdf_service
from app.integrations.garage import put_object
from app.models.tax_year import PlanDocument
from tests.helpers.upload_harness import AUTH
from tests.test_silent_pdf_not_configured import (
    PLAN_YEAR_ID,
    PdfFakeSession,
    _build_client,
)


def _settings() -> Any:
    # PDF service configured, storage NOT: the failure under test is the
    # missing Garage credentials, not the missing PDF service.
    return config_mod.Settings(
        _env_file=None,
        PDF_SERVICE_URL="https://pdf.example.invalid/render",
        GARAGE_ACCESS_KEY="",
        GARAGE_SECRET_KEY="",
        TPO_ALLOW_NO_STORAGE=False,
    )


async def _fake_render(_payload: Any, _settings: Any) -> bytes:
    return b"%PDF-1.4\n%%EOF"


def test_plan_pdf_route_503_storage_missing_no_row_no_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PDF URL set + empty keys + flag false: the route answers 503 with the
    storage detail and writes NEITHER a PlanDocument row NOR an audit event.
    render is mocked (the PDF service is not the thing under test); the
    storage boundary is the REAL put_object."""
    session = PdfFakeSession()
    client, added, audit_calls = _build_client(monkeypatch, session)
    monkeypatch.setattr(pdf_service, "render", _fake_render)
    # _build_client stubs put_object at the import site: restore the REAL
    # one, and make the route resolve settings with no Garage credentials.
    monkeypatch.setattr(pdf_service, "put_object", put_object)
    client.app.dependency_overrides[config_mod.get_settings] = _settings

    resp = client.post(f"/api/v1/plans/{PLAN_YEAR_ID}/pdf", headers=AUTH)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "file storage is not configured"
    assert not [row for row in added if isinstance(row, PlanDocument)]
    assert audit_calls == []
