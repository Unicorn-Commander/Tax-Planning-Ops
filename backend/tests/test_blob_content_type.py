"""TPO-F90-BLOB: the stored blob is always application/pdf.

The upload service used to pass the client's multipart Content-Type through
to object storage (``upload.content_type or "application/pdf"``). A caller
uploading a valid PDF with a ``Content-Type: text/html`` part header (allowed
by the route's 415 gate? no — the gate only accepts pdf/octet-stream/None,
but the stored metadata still echoed whatever the client sent, and a
``None`` part fell back to the same default) could tag a PDF with an
arbitrary MIME type that a browser honoring download metadata could render.
The blob is a PDF (the service validates the %PDF header), so it is stored
as ``application/pdf`` unconditionally.

Runs the PRODUCTION handler + service with storage, database and OCR stubbed
at the boundary (tests/helpers/upload_harness.py): no network, no Postgres.
The stubbed put_object records the content_type it was called with.
"""
from __future__ import annotations

from typing import Any

import pytest

from tests.helpers.upload_harness import AUTH, build_client, upload_path


def _client_with_recording_put(
    monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, Any]]
) -> Any:
    client = build_client(monkeypatch, ocr_result=None)
    import app.services.extraction as extraction_service

    from app.integrations.garage import StoredBlob

    async def _recording_put_object(**kwargs: Any) -> StoredBlob:
        seen.append(kwargs)
        return StoredBlob(key="fictional/blob.pdf", encrypted=False)

    monkeypatch.setattr(extraction_service, "put_object", _recording_put_object)
    return client


def test_pdf_part_header_stored_as_application_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part with Content-Type application/pdf is stored as application/pdf."""
    seen: list[dict[str, Any]] = []
    client = _client_with_recording_put(monkeypatch, seen)
    resp = client.post(
        upload_path(),
        headers=AUTH,
        files={"file": ("return.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert len(seen) == 1
    assert seen[0]["content_type"] == "application/pdf"


def test_octet_stream_part_header_stored_as_application_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part with Content-Type application/octet-stream (accepted by the
    415 gate) is still stored as application/pdf — the blob is a PDF, not
    whatever the client claimed."""
    seen: list[dict[str, Any]] = []
    client = _client_with_recording_put(monkeypatch, seen)
    resp = client.post(
        upload_path(),
        headers=AUTH,
        files={"file": ("return.pdf", b"%PDF-1.4\n%%EOF", "application/octet-stream")},
    )
    assert resp.status_code == 201, resp.text
    assert len(seen) == 1
    assert seen[0]["content_type"] == "application/pdf"


def test_non_pdf_part_header_rejected_before_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part with a non-PDF Content-Type is 415 at the route and never
    reaches storage (no put_object call)."""
    seen: list[dict[str, Any]] = []
    client = _client_with_recording_put(monkeypatch, seen)
    resp = client.post(
        upload_path(),
        headers=AUTH,
        files={"file": ("return.pdf", b"%PDF-1.4\n%%EOF", "text/html")},
    )
    assert resp.status_code == 415, resp.text
    assert seen == []
