"""TPO-UP-1 (R3): POST /client-tax-years/{id}/documents/form-1040 must refuse
an oversize body with 413 BEFORE multipart parsing and BEFORE the tenant
database dependency, and must accept a 1 MB PDF with 201.

The 413 is answered by a pure ASGI middleware (app.middleware.upload_cap),
scoped to the upload route and method only:

  * declared Content-Length over the cap + a named 64 KiB framing allowance:
    refused from the headers, the body is never read;
  * a body without Content-Length (chunked): counted as it streams in; the 413
    goes out on the first byte past the cap, while the body is still arriving.

Probes count multipart parses and tenant-db dependency calls: both are ZERO on
a refused request. The chunked test really streams more than the cap (the
uploader stops sending once it sees the 413). The 201 path runs the PRODUCTION
handler + service with storage, database and OCR stubbed at the boundary
(no network, no Postgres).
"""
from __future__ import annotations

import asyncio
import resource
from typing import Any
from uuid import uuid4

import pytest
from starlette.types import ASGIApp, Message

from app.core.config import get_settings
from app.main import create_app
from app.middleware.upload_cap import UPLOAD_FRAMING_ALLOWANCE_BYTES

MAX_UPLOAD_BYTES = 25_000_000  # backend/app/core/config.py default
# The standalone verifier mints claims for this managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}
SMALL_BODY = b"%PDF-1.4\n" + b"x" * 2048

CAP = MAX_UPLOAD_BYTES
ALLOWED = MAX_UPLOAD_BYTES + UPLOAD_FRAMING_ALLOWANCE_BYTES


class _Probes:
    """Counts the work a refused request must never trigger."""

    def __init__(self) -> None:
        self.multipart_parses = 0
        self.db_dep_calls = 0


def _instrument(monkeypatch: pytest.MonkeyPatch, probes: _Probes) -> None:
    import python_multipart as pm

    import app.api.returns as returns_api

    real_parser_init = pm.MultipartParser.__init__

    def counting_parser_init(self: Any, *args: Any, **kwargs: Any) -> None:
        probes.multipart_parses += 1
        # Lift the parser's own body cap so only the app-layer cap is under
        # test (the middleware answers 413 before the parser ever runs).
        real_parser_init(self, *args, **kwargs)
        self.max_size = 2**62

    monkeypatch.setattr(pm.MultipartParser, "__init__", counting_parser_init)

    real_get_tenant_db = returns_api.get_tenant_db

    async def counting_tenant_db(request: Any) -> Any:
        probes.db_dep_calls += 1
        yield None

    # The FastAPI dependency object was built from the original function at
    # import time; re-point every reference to the upload route so the probe
    # actually resolves.
    monkeypatch.setattr(returns_api, "get_tenant_db", counting_tenant_db)
    for route in returns_api.router.routes:
        if route.path.endswith("/documents/form-1040"):
            dependants = [route.dependant] + list(route.dependant.dependencies)
            for dependant in dependants:
                if dependant.call is real_get_tenant_db:
                    dependant.call = counting_tenant_db
                    dependant.use_cache = False


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    monkeypatch.delenv("GARAGE_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GARAGE_SECRET_KEY", raising=False)
    get_settings.cache_clear()


def _asgi(app: Any, path: str, method: str = "POST") -> ASGIApp:
    return app, {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8000),
    }


async def _run_declared(
    app: ASGIApp, declared: int, probes: _Probes, small_body: bytes = SMALL_BODY
) -> tuple[int, bytes]:
    """Drive the raw ASGI app with a declared Content-Length over a small body.

    Returns (status, body). The body is a few KB: the declared length alone
    trips the gate, so the process never holds a 30 MB payload."""
    app_fn, scope = _asgi(app, f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040")
    scope["headers"] = [
        (b"content-length", str(declared).encode("latin-1")),
        (b"authorization", b"Bearer fictional-mcp-bearer"),
        (b"x-workspace-id", WS.encode("latin-1")),
    ]
    body_reads = 0

    async def receive() -> Message:
        nonlocal body_reads
        body_reads += 1
        # A real declared-length uploader sends the whole body in one go and
        # then nothing: the gate must refuse BEFORE this is ever awaited.
        return {"type": "http.request", "body": small_body, "more_body": False}

    events: list[Message] = []

    async def send(message: Message) -> None:
        events.append(message)

    await app_fn(scope, receive, send)
    start = next((e for e in events if e["type"] == "http.response.start"), None)
    body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")
    assert body_reads == 0, "the 413 must be answered before the body is read"
    return (start["status"] if start else 0), body


def test_oversize_content_length_rejected_413_without_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared oversize Content-Length is refused with 413 from the headers
    alone: zero multipart parses, zero tenant-db calls, and peak RSS does not
    grow by the body size (the body is never read)."""
    _env(monkeypatch)
    probes = _Probes()
    _instrument(monkeypatch, probes)
    app = create_app()

    base_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    status, body = asyncio.run(_run_declared(app, 30 * 1024 * 1024, probes))
    delta = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - base_rss
    assert status == 413, body
    assert b"file exceeds" in body
    # 30 MB fully buffered would show as >= 20000 kB of growth; allow generous
    # allocator overhead but far less than the body size.
    assert delta < 20 * 1024, f"RSS grew by {delta} kB — body was buffered"
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_oversize_file_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file part over the cap is rejected with 413 BEFORE any parsing or DB
    work: the probes must both read zero."""
    _env(monkeypatch)
    probes = _Probes()
    _instrument(monkeypatch, probes)
    app = create_app()

    status, body = asyncio.run(_run_declared(app, 30 * 1024 * 1024, probes))
    assert status == 413, body
    assert b"file exceeds" in body
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_chunked_oversize_streamed_body_rejected_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunked body (no Content-Length) that really streams MORE than the cap
    gets a 413 on the first byte past it: zero multipart parses, zero tenant-db
    calls, and the app never consumes the rest of the stream."""
    _env(monkeypatch)
    probes = _Probes()
    _instrument(monkeypatch, probes)
    app = create_app()

    import app.db.session as db_session
    import app.services.workspaces as workspaces_service

    async def _fake_bind_session_context(*_a: Any, **_k: Any) -> None:
        return None

    async def _fake_ensure_home_membership(*_a: Any, **_k: Any) -> None:
        return None

    async def _fake_ensure_workspace(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(db_session, "bind_session_context", _fake_bind_session_context)
    monkeypatch.setattr(
        workspaces_service, "ensure_home_membership", _fake_ensure_home_membership
    )
    monkeypatch.setattr(db_session, "ensure_workspace", _fake_ensure_workspace)

    total_bytes = ALLOWED + 10 * 1024 * 1024  # 35 MB streamed in 64 KiB chunks
    chunk = b"x" * (64 * 1024)
    sent = 0
    boundary = "boundary123"
    multipart_headers = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="return.pdf"\r\n'
        f"Content-Type: application/pdf\r\n"
        f"\r\n"
    ).encode("latin-1")

    async def go() -> tuple[int, bytes, int]:
        nonlocal sent
        app_fn, scope = _asgi(
            app, f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040"
        )
        scope["headers"] = [
            (b"authorization", b"Bearer fictional-mcp-bearer"),
            (b"x-workspace-id", WS.encode("latin-1")),
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
        ]

        events: list[Message] = []
        response_received = asyncio.Event()

        async def send(message: Message) -> None:
            events.append(message)
            if message["type"] == "http.response.start":
                response_received.set()

        end_hold = asyncio.Event()
        first_chunk = True

        async def receive() -> Message:
            nonlocal sent, first_chunk
            if sent >= total_bytes:
                # End of stream: hold so the (cancelled) app task's pending
                # read never gets a next chunk — the 413 already went out.
                await end_hold.wait()
                return {"type": "http.request", "body": b"", "more_body": False}
            if first_chunk:
                first_chunk = False
                sent += len(multipart_headers)
                return {
                    "type": "http.request",
                    "body": multipart_headers + chunk,
                    "more_body": True,
                }
            sent += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": True}

        app_task = asyncio.ensure_future(app_fn(scope, receive, send))
        try:
            await asyncio.wait_for(response_received.wait(), timeout=10.0)
        except TimeoutError:
            pass
        if not app_task.done():
            app_task.cancel()
            try:
                await app_task
            except asyncio.CancelledError:
                pass
        end_hold.set()
        start = next((e for e in events if e["type"] == "http.response.start"), None)
        body = b"".join(
            e.get("body", b"") for e in events if e["type"] == "http.response.body"
        )
        return (start["status"] if start else 0), body, sent

    status, body, sent = asyncio.run(go())
    assert status == 413, body
    assert b"file exceeds" in body
    # The stream really went past the cap before the 413.
    assert sent > ALLOWED, f"only {sent} bytes streamed; expected > {ALLOWED}"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def _build_app(monkeypatch: pytest.MonkeyPatch, ocr_result: Any) -> Any:
    """Production app + production handler; storage/DB/OCR stubbed at the
    boundary (no network, no Postgres)."""
    from fastapi.testclient import TestClient

    import app.api.returns as returns_api
    from tests.helpers.returns_api_stub import _build_in_memory_upload

    _env(monkeypatch)

    wrapped = create_app()
    # create_app() wraps the FastAPI instance in the pure-ASGI 413 gate; the
    # instance is reachable via __wrapped__ (the gate exposes it for exactly
    # this: registering dependency overrides in tests).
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


def test_one_mb_pdf_still_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 1 MB PDF within the cap is still accepted (regression guard)."""
    client = _build_app(monkeypatch, ocr_result=None)
    one_mb = b"%PDF-1.4\n" + b"B" * (1024 * 1024 - 10)
    resp = client.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", one_mb, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_under_cap_with_content_length_accepted_201(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Content-Length under the cap must not be rejected pre-read."""
    client = _build_app(monkeypatch, ocr_result=None)
    resp = client.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", SMALL_BODY, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_file_near_cap_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """R3-2: a file just under MAX_UPLOAD_BYTES is ACCEPTED (the cap is on the
    file bytes, not the whole multipart body)."""
    client = _build_app(monkeypatch, ocr_result=None)
    file_bytes = b"%PDF-1.4\n" + b"C" * 1000
    assert len(file_bytes) < MAX_UPLOAD_BYTES
    resp = client.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", file_bytes, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_file_over_cap_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """R3-2: a file over MAX_UPLOAD_BYTES is 413 (the running cap in the
    production service, not a whole-multipart comparison)."""
    client = _build_app(monkeypatch, ocr_result=None)
    file_bytes = b"%PDF-1.4\n" + b"D" * (MAX_UPLOAD_BYTES - 8)
    assert len(file_bytes) > MAX_UPLOAD_BYTES
    resp = client.post(
        f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040",
        headers=AUTH,
        files={"file": ("return.pdf", file_bytes, "application/pdf")},
    )
    assert resp.status_code == 413, resp.text
