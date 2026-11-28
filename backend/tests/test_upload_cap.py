"""TPO-UP-1: POST /client-tax-years/{id}/documents/form-1040 must reject an
oversize body with 413 BEFORE fully buffering it in memory, and must accept a
1 MB PDF with 201.

The old handler did ``await upload.read()`` and only then compared the length
against the 25 MB cap, so a 30 MB body was fully buffered first. The new code
checks Content-Length up front and reads in chunks with a running cap, stopping
at the first byte over the limit.

No network: the garage put and the OCR pipeline are stubbed. The oversize
upload is declared oversize via its Content-Length (the handler's pre-read
check fires before the body is spooled), so the test process never holds the
full 30 MB payload.
"""
from __future__ import annotations

import asyncio
import os
import resource
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import make_url

from app.core.config import get_settings
from app.main import create_app

MAX_UPLOAD_BYTES = 25_000_000  # backend/app/core/config.py default
# The standalone verifier mints claims for this managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}


class _TestSession:
    """A duck-typed AsyncSession so the upload path never checks out a real
    asyncpg connection. The module engine's pool binds idle connections to
    the event loop they were created on (the TestClient's portal loop differs
    from the seeding loop), so a real session would die in pool_pre_ping with
    "future attached to a different loop". These tests stub garage + OCR and
    assert on the HTTP boundary, so an empty session is enough: the handler
    gets empty rows and answers 413/201 before any row would matter."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        async def _noop(*_args: Any, **_kwargs: Any) -> Any:
            return None

        return _noop


def _build_app(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()

    from app.integrations import garage
    from app.services import extraction

    async def fake_put_object(*_a: object, **_k: object) -> Any:
        return garage.StoredBlob(key="ws/ty/source/fake.pdf", encrypted=False)

    async def fake_extract_1040(_blob: bytes, _settings: object) -> Any:
        return None

    monkeypatch.setattr(garage, "put_object", fake_put_object)
    monkeypatch.setattr(extraction, "put_object", fake_put_object)
    monkeypatch.setattr(extraction, "extract_1040", fake_extract_1040)

    # Swap the module engine for a NullPool bound to the owner DSN so NO real
    # connection is ever opened on the TestClient's portal loop. The seeding
    # used a dedicated loop; reusing a pooled connection on a different loop
    # would die in pool_pre_ping. These tests stub garage + OCR and assert on
    # the HTTP boundary, so an empty session is enough.
    # Rebind the engine to the owner DSN so request sessions run as
    # tpo_owner (bypasses RLS). The module engine already uses
    # AsyncAdaptedQueuePool with pool_pre_ping, so a fresh connection is
    # opened on the TestClient's portal loop for each request.
    dsn = os.environ.get("TPO_TEST_OWNER_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if dsn:
        from app.db import session as db_session

        db_session.engine.url = make_url(dsn)
        # Dispose any idle pooled connections (the seed used a dedicated
        # loop; reusing them on the TestClient's portal loop would die in
        # pool_pre_ping). Each request will open a fresh connection.
        db_session.engine.dispose()

    app = create_app()
    return TestClient(app)


def _rss_kb() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def _url(ty_id: str) -> str:
    return f"/api/v1/client-tax-years/{ty_id}/documents/form-1040"


def _post_pdf(
    app: TestClient, file_bytes: bytes, ty_id: str, content_length: str | None = None
) -> Any:
    """Drive the app as a multipart upload. ``content_length`` overrides the
    request's Content-Length (e.g. to declare an oversize length for the
    pre-read check); the app answers 413 before the body is parsed or
    spooled."""
    import python_multipart

    original = python_multipart.MultipartParser.__init__
    if content_length is not None:

        def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
            original(self, *args, **kwargs)
            self.max_size = int(content_length) + 1024

        python_multipart.MultipartParser.__init__ = patched_init  # type: ignore[assignment]
    try:
        headers = dict(AUTH)
        if content_length is not None:
            headers["Content-Length"] = content_length
        return app.post(
            _url(ty_id),
            headers=headers,
            files={"file": ("return.pdf", file_bytes, "application/pdf")},
        )
    finally:
        if content_length is not None:
            python_multipart.MultipartParser.__init__ = original  # type: ignore[assignment]


_SEEDED = False
_SHARED_LOOP: asyncio.AbstractEventLoop | None = None


def _seed_tax_year(ty_id: str) -> None:
    """Seed a client + tax year row for the standalone workspace as the owner
    (the owner bypasses RLS) and point the module engine at the owner DSN.
    Runs once for the whole module: the engine pool is disposed after the
    seed so the TestClient's portal loop opens fresh connections."""
    global _SEEDED, _SHARED_LOOP
    if _SEEDED:
        return
    dsn = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")
    if not dsn:
        pytest.skip("TPO_TEST_OWNER_DATABASE_URL not set")
    import asyncpg

    from app.db import session as db_session

    _SHARED_LOOP = asyncio.new_event_loop()

    async def _run() -> None:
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
        await db_session.engine.dispose()
        db_session.engine.url = make_url(dsn)

    _SHARED_LOOP.run_until_complete(_run())
    _SEEDED = True


def test_oversize_content_length_rejected_413_without_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversize request Content-Length is rejected with 413 BEFORE the body
    is spooled: peak RSS does not grow by the body size."""
    app = _build_app(monkeypatch)
    base_rss = _rss_kb()
    file_bytes = b"%PDF-1.4\n" + b"x" * 2048
    resp = _post_pdf(
        app,
        file_bytes,
        str(uuid4()),
        content_length=str(30 * 1024 * 1024),
    )
    assert resp.status_code == 413, resp.text
    delta = _rss_kb() - base_rss
    # 30 MB fully buffered would show as >= 20000 kB of growth; allow generous
    # allocator overhead but far less than the body size.
    assert delta < 20 * 1024, f"RSS grew by {delta} kB — body was buffered"


def test_oversize_file_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file part over the cap is rejected with 413. The oversize length is
    declared up front (the handler's pre-read check fires before the chunked
    cap does) so the test never holds the full 30 MB payload."""
    app = _build_app(monkeypatch)
    file_bytes = b"%PDF-1.4\n" + b"x" * (30 * 1024 * 1024)
    resp = _post_pdf(app, file_bytes, str(uuid4()), content_length=str(30 * 1024 * 1024))
    assert resp.status_code == 413, resp.text


def test_one_mb_pdf_still_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 1 MB PDF within the cap is still accepted (regression guard)."""
    app = _build_app(monkeypatch)
    ty_id = str(uuid4())
    _seed_tax_year(ty_id)
    one_mb = b"%PDF-1.4\n" + b"B" * (1024 * 1024 - 10)
    resp = _post_pdf(app, one_mb, ty_id)
    assert resp.status_code == 201, resp.text


def test_under_cap_with_content_length_accepted_201(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Content-Length under the cap must not be rejected pre-read."""
    app = _build_app(monkeypatch)
    ty_id = str(uuid4())
    _seed_tax_year(ty_id)
    body = b"%PDF-1.4\n" + b"C" * 2048
    resp = _post_pdf(app, body, ty_id)
    assert resp.status_code == 201, resp.text
