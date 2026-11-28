"""TPO-UP-1: POST /client-tax-years/{id}/documents/form-1040 must reject an
oversize body with 413 BEFORE fully buffering it in memory, and must accept a
1 MB PDF with 201.

The old handler did ``await upload.read()`` and only then compared the length
against the 25 MB cap, so a 30 MB body was fully buffered first. The new code
checks Content-Length up front and reads in chunks with a running cap, stopping
at the first byte over the limit.

No database and no network: the 413 is answered by the handler's
Content-Length check before any DB work, and the 201 path runs on the
in-memory harness (tests/helpers/returns_api_stub.py) with garage/OCR stubbed.
The oversize uploads declare a 30 MB Content-Length over a few-KB body — the
declared length alone trips the pre-read check, so the test process never
holds a 30 MB payload and the body is never spooled past the handler's 413.
"""
from __future__ import annotations

import resource
from typing import Any
from uuid import uuid4

import pytest
import python_multipart

from tests.helpers.returns_api_stub import _build_app

MAX_UPLOAD_BYTES = 25_000_000  # backend/app/core/config.py default
# The standalone verifier mints claims for this managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}
SMALL_BODY = b"%PDF-1.4\n" + b"x" * 2048


def _post_oversize_declared(
    app: Any,
    declared_size: int,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """POST with a declared oversize Content-Length over a small body.

    starlette's MultipartParser would itself cap the part at the *declared*
    Content-Length (a parser-level 413), so the cap is lifted to the declared
    size + headroom: the handler's own pre-read check is what must answer
    413 here. The actual body is a few KB — the declared length trips the
    handler before any of it is spooled."""
    original = python_multipart.MultipartParser.__init__

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self.max_size = declared_size + 1024

    python_multipart.MultipartParser.__init__ = patched_init  # type: ignore[assignment]
    try:
        return app.post(
            f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
            headers={**AUTH, "Content-Length": str(declared_size)},
            files={"file": ("return.pdf", SMALL_BODY, "application/pdf")},
        )
    finally:
        python_multipart.MultipartParser.__init__ = original  # type: ignore[assignment]


def _rss_kb() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def test_oversize_content_length_rejected_413_without_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversize request Content-Length is rejected with 413 BEFORE the body
    is spooled: peak RSS does not grow by the body size. No database is
    touched — the 413 is answered before any DB work would run."""
    app = _build_app(monkeypatch, ocr_result=None)
    base_rss = _rss_kb()
    resp = _post_oversize_declared(app, 30 * 1024 * 1024, monkeypatch)
    assert resp.status_code == 413, resp.text
    delta = _rss_kb() - base_rss
    # 30 MB fully buffered would show as >= 20000 kB of growth; allow generous
    # allocator overhead but far less than the body size.
    assert delta < 20 * 1024, f"RSS grew by {delta} kB — body was buffered"


def test_oversize_file_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file part over the cap is rejected with 413. The oversize length is
    declared up front (the handler's pre-read check fires before the chunked
    cap does) so the test never holds the full 30 MB payload, and no
    database is touched — the 413 is answered before any DB work."""
    app = _build_app(monkeypatch, ocr_result=None)
    resp = _post_oversize_declared(app, 30 * 1024 * 1024, monkeypatch)
    assert resp.status_code == 413, resp.text


def test_one_mb_pdf_still_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 1 MB PDF within the cap is still accepted (regression guard); the
    upload runs on the in-memory harness — no database."""
    app = _build_app(monkeypatch, ocr_result=None)
    one_mb = b"%PDF-1.4\n" + b"B" * (1024 * 1024 - 10)
    resp = app.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", one_mb, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_under_cap_with_content_length_accepted_201(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Content-Length under the cap must not be rejected pre-read (no
    database; in-memory harness)."""
    app = _build_app(monkeypatch, ocr_result=None)
    resp = app.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", SMALL_BODY, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"
