"""TPO-UP-1 (R4-2): the exact upload cap is on the FILE bytes, not the whole
multipart body.

The body-level gate (app.middleware.upload_cap) bounds memory with a 64 KiB
framing allowance; the EXACT MAX_UPLOAD_BYTES cap is enforced by the production
upload service's chunked read with a running cap. So a file of exactly
MAX_UPLOAD_BYTES is accepted (201) and one byte more is rejected (413) — even
though the multipart body of the accepted file is slightly larger than the cap
because of the boundary + part headers framing.

Runs the PRODUCTION handler + service with storage, database and OCR stubbed at
the boundary (tests/helpers/upload_harness.py): no network, no Postgres.
"""
from __future__ import annotations

import pytest

from tests.helpers.upload_harness import AUTH, MAX_UPLOAD_BYTES, build_client, upload_path


def test_file_exactly_at_cap_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file of EXACTLY MAX_UPLOAD_BYTES is accepted — the multipart body is
    larger than the cap (framing), so a whole-body comparison would wrongly
    reject it; the file-bytes cap accepts it."""
    client = build_client(monkeypatch, ocr_result=None)
    file_bytes = b"%PDF-1.4\n" + b"C" * (MAX_UPLOAD_BYTES - 9)
    assert len(file_bytes) == MAX_UPLOAD_BYTES
    resp = client.post(
        upload_path(), headers=AUTH, files={"file": ("return.pdf", file_bytes, "application/pdf")}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_file_one_byte_over_cap_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file of MAX_UPLOAD_BYTES + 1 is 413 (the running cap in the production
    service, not a whole-multipart comparison)."""
    client = build_client(monkeypatch, ocr_result=None)
    file_bytes = b"%PDF-1.4\n" + b"D" * (MAX_UPLOAD_BYTES - 9 + 1)
    assert len(file_bytes) == MAX_UPLOAD_BYTES + 1
    resp = client.post(
        upload_path(), headers=AUTH, files={"file": ("return.pdf", file_bytes, "application/pdf")}
    )
    assert resp.status_code == 413, resp.text
    assert "file exceeds" in resp.text
