"""TPO-SILENT-7: uploads must not pretend to be stored when Garage has no
credentials.

With GARAGE_ACCESS_KEY / GARAGE_SECRET_KEY empty and TPO_ALLOW_NO_STORAGE
false (the default), put_object raises StorageNotConfiguredError and the
upload route answers 503 "file storage is not configured" BEFORE any
ExtractedReturn row or audit event is written. With the dev opt-out true,
the old no-op behaviour is kept and a single WARNING is logged per process.

Runs the PRODUCTION handler + service with the database, OCR and audit
stubbed at the boundary (tests/helpers/upload_harness.py): no network, no
Postgres. The storage boundary is the REAL put_object.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.integrations.garage import (
    StorageNotConfiguredError,
    put_object,
)
from tests.helpers.upload_harness import AUTH, FakeSession, build_client, upload_path

import app.api.returns as returns_api
import app.core.config as config_mod
import app.services.extraction as extraction_service
from app.models.tax_year import ExtractedReturn


def _settings(allow: bool) -> Any:
    return config_mod.Settings(
        _env_file=None,
        GARAGE_ACCESS_KEY="",
        GARAGE_SECRET_KEY="",
        TPO_ALLOW_NO_STORAGE=allow,
    )


async def test_put_object_raises_without_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty keys + flag false: put_object raises the typed error instead of
    returning a StoredBlob as if the bytes were stored."""
    monkeypatch.setenv("TPO_ALLOW_NO_STORAGE", "false")
    with pytest.raises(StorageNotConfiguredError):
        await put_object(
            key="fictional/blob.pdf",
            data=b"x",
            content_type="application/pdf",
            settings=_settings(False),
        )


def _client_with_real_put(monkeypatch: pytest.MonkeyPatch, allow: bool) -> Any:
    client = build_client(monkeypatch, ocr_result=None)
    settings = _settings(allow)
    # build_client stubbed put_object at the import site: restore the REAL
    # one, and make the route resolve the unconfigured settings.
    monkeypatch.setattr(extraction_service, "put_object", put_object)
    client.app.dependency_overrides[config_mod.get_settings] = lambda: settings
    return client


def _session_recording(added: list[Any]) -> Any:
    async def _override_tenant_db() -> Any:
        session = FakeSession()
        original_add = session.add

        def _record(obj: Any) -> None:
            added.append(obj)
            original_add(obj)

        session.add = _record
        yield session

    return _override_tenant_db


def _recording_audit(audit_calls: list[Any]) -> Any:
    async def _audit(*_args: Any, **_kwargs: Any) -> None:
        audit_calls.append(_kwargs)

    return _audit


def test_upload_route_503_no_row_no_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty keys + flag false: the upload route answers 503 with the clear
    detail and writes NEITHER an ExtractedReturn row NOR an audit event."""
    added: list[Any] = []
    audit_calls: list[Any] = []
    client = _client_with_real_put(monkeypatch, allow=False)
    client.app.dependency_overrides[returns_api.get_tenant_db] = _session_recording(added)
    monkeypatch.setattr(extraction_service, "append_audit_event", _recording_audit(audit_calls))

    resp = client.post(
        upload_path(),
        headers=AUTH,
        files={"file": ("return.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "file storage is not configured"
    assert not [row for row in added if isinstance(row, ExtractedReturn)]
    assert audit_calls == []


def test_upload_route_old_behaviour_when_flag_true(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Empty keys + flag true: the upload goes through exactly as before
    (the old no-op storage) and ONE warning is logged per process."""
    import app.integrations.garage as garage_mod

    client = _client_with_real_put(monkeypatch, allow=True)
    # A fresh process: the one-per-process warning has not fired yet.
    garage_mod._NO_STORAGE_WARNED = False

    with caplog.at_level(logging.WARNING, logger="tax_planning_ops.garage"):
        resp = client.post(
            upload_path(),
            headers=AUTH,
            files={"file": ("return.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
        )
    assert resp.status_code == 201, resp.text
    warnings = [
        record
        for record in caplog.records
        if record.name == "tax_planning_ops.garage"
        and record.levelno == logging.WARNING
        and "TPO_ALLOW_NO_STORAGE" in record.getMessage()
    ]
    assert len(warnings) == 1
