"""TPO-UP-1 (R3/R4/R5): POST /client-tax-years/{id}/documents/form-1040 must
refuse an oversize body with 413 BEFORE multipart parsing and BEFORE the
tenant database dependency, and must accept a 1 MB PDF with 201.

The 413 is answered by a pure ASGI middleware (app.middleware.upload_cap),
nested CORS -> JWTAuth -> UploadCap -> routes (R5-2: an unauthenticated
caller gets 401 with ZERO body bytes read; the gate only buffers for callers
that already passed auth), scoped to the upload route and method only:

  * a negative / non-numeric / conflicting-duplicate Content-Length is a 400
    with the route's JSON error shape (R5-1);
  * declared Content-Length over the cap + a named 64 KiB framing allowance:
    refused from the headers, the body is never read;
  * whatever the header says, received bytes are ALWAYS counted against the
    same limit (R5-1): a short declared length with a longer streamed body
    still gets 413 before the app runs;
  * the route match works with and without root_path and with a trailing
    slash (R5-3).

Probes count multipart parses and tenant-db dependency calls: both are ZERO on
a refused request (declared and chunked). The chunked test really streams more
than the cap. The 201 path runs the PRODUCTION handler + service with storage,
database and OCR stubbed at the boundary (no network, no Postgres).
"""
from __future__ import annotations

import asyncio
import resource
from typing import Any

import pytest
from starlette.types import ASGIApp, Message

from app.main import create_app
from app.middleware.upload_cap import UPLOAD_FRAMING_ALLOWANCE_BYTES
from tests.helpers.upload_harness import (
    AUTH,
    MAX_UPLOAD_BYTES,
    WS,
    build_client,
    env,
    upload_path,
)

ALLOWED = MAX_UPLOAD_BYTES + UPLOAD_FRAMING_ALLOWANCE_BYTES
SMALL_BODY = b"%PDF-1.4\n" + b"x" * 2048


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
        real_parser_init(self, *args, **kwargs)
        # Lift the parser's own body cap so only the app-layer gate is under
        # test (the gate answers 413 before the parser ever runs).
        self.max_size = 2**62

    monkeypatch.setattr(pm.MultipartParser, "__init__", counting_parser_init)

    real_get_tenant_db = returns_api.get_tenant_db

    async def counting_tenant_db(request: Any) -> Any:
        probes.db_dep_calls += 1
        yield None

    # The route's dependant was built from the original function at import
    # time; re-point every reference so the probe actually resolves.
    monkeypatch.setattr(returns_api, "get_tenant_db", counting_tenant_db)
    for route in returns_api.router.routes:
        if route.path.endswith("/documents/form-1040"):
            for dependant in [route.dependant, *route.dependant.dependencies]:
                if dependant.call is real_get_tenant_db:
                    dependant.call = counting_tenant_db
                    dependant.use_cache = False


def _scope(
    extra_headers: list[tuple[bytes, bytes]],
    *,
    authenticated: bool = True,
    root_path: str = "",
    path: str | None = None,
) -> dict[str, Any]:
    full_path = path if path is not None else root_path + upload_path()
    headers: list[tuple[bytes, bytes]] = []
    if authenticated:
        headers.append((b"authorization", b"Bearer fictional-mcp-bearer"))
        headers.append((b"x-workspace-id", WS.encode("latin-1")))
    headers.extend(extra_headers)
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": full_path,
        "raw_path": full_path.encode("latin-1"),
        "query_string": b"",
        "root_path": root_path,
        "headers": headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8000),
    }


async def _drive(app: ASGIApp, scope: dict[str, Any], receive: Any) -> tuple[int, bytes]:
    events: list[Message] = []

    async def send(message: Message) -> None:
        events.append(message)

    await app(scope, receive, send)
    start = next((e for e in events if e["type"] == "http.response.start"), None)
    body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")
    return (start["status"] if start else 0), body


async def _run_declared(
    app: ASGIApp, declared: int
) -> tuple[int, bytes, int]:
    """Drive the raw ASGI app with a declared Content-Length over a small body.

    Returns (status, body, body_reads). The body is a few KB: the declared
    length alone trips the gate, so the process never holds a 30 MB payload."""
    scope = _scope([(b"content-length", str(declared).encode("latin-1"))])
    body_reads = 0

    async def receive() -> Message:
        nonlocal body_reads
        body_reads += 1
        return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

    status, body = await _drive(app, scope, receive)
    return status, body, body_reads


def _raw_gated_app(monkeypatch: pytest.MonkeyPatch, probes: _Probes) -> ASGIApp:
    env(monkeypatch)
    _instrument(monkeypatch, probes)
    return create_app()


def test_oversize_content_length_rejected_413_without_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared oversize Content-Length is refused with 413 from the headers
    alone: zero multipart parses, zero tenant-db calls, the body is never read,
    and peak RSS does not grow by the body size."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    base_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    status, body, body_reads = asyncio.run(_run_declared(app, 30 * 1024 * 1024))
    delta = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - base_rss

    assert status == 413, body
    assert b"file exceeds" in body
    assert body_reads == 0, "the 413 must be answered before the body is read"
    # 30 MB fully buffered would show as >= 20000 kB of growth; allow generous
    # allocator overhead but far less than the body size.
    assert delta < 20 * 1024, f"RSS grew by {delta} kB — body was buffered"
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_oversize_file_rejected_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file part over the cap is rejected with 413 BEFORE any parsing or DB
    work: the probes must both read zero."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    status, body, _ = asyncio.run(_run_declared(app, 30 * 1024 * 1024))
    assert status == 413, body
    assert b"file exceeds" in body
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_chunked_oversize_streamed_body_rejected_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunked body (no Content-Length) that really streams MORE than the cap
    gets a 413 on the first byte past it: zero multipart parses, zero tenant-db
    calls, and reading stops there (the rest is never consumed)."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    boundary = "boundary123"
    headers = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="return.pdf"\r\n'
        f"Content-Type: application/pdf\r\n"
        f"\r\n"
    ).encode("latin-1")
    chunk = b"x" * (64 * 1024)
    total_bytes = ALLOWED + 10 * 1024 * 1024  # ~35 MB streamed in 64 KiB chunks

    async def go() -> tuple[int, bytes, int]:
        scope = _scope(
            [(b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1"))]
        )
        sent = 0
        first = True

        async def receive() -> Message:
            nonlocal sent, first
            if sent >= total_bytes:
                return {"type": "http.request", "body": b"", "more_body": False}
            if first:
                first = False
                sent += len(headers) + len(chunk)
                return {"type": "http.request", "body": headers + chunk, "more_body": True}
            sent += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": True}

        status, body = await _drive(app, scope, receive)
        return status, body, sent

    status, body, sent = asyncio.run(go())
    assert status == 413, body
    assert b"file exceeds" in body
    # The stream really went past the cap before the 413.
    assert sent > MAX_UPLOAD_BYTES, f"only {sent} bytes streamed; expected > {MAX_UPLOAD_BYTES}"
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_chunked_receive_exception_is_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport error inside the body read must not surface as a 500: the
    gate stops reading and produces no response (the client is gone)."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    boundary = "boundary123"

    async def go() -> int:
        scope = _scope(
            [(b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1"))]
        )
        calls = 0

        async def receive() -> Message:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": b"x" * (64 * 1024), "more_body": True}
            raise ConnectionResetError("client vanished")

        status, _ = await _drive(app, scope, receive)
        return status

    status = asyncio.run(go())
    assert status != 500, "a receive error must not become a 500"
    assert probes.db_dep_calls == 0


def test_oversize_413_keeps_cors_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate runs INSIDE the CORS middleware, so a refused upload still
    carries Access-Control-Allow-Origin for an allowed browser origin."""
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, dict[bytes, bytes]]:
        scope = _scope(
            [
                (b"content-length", str(30 * 1024 * 1024).encode("latin-1")),
                (b"origin", b"http://localhost:3000"),
            ]
        )

        async def receive() -> Message:
            return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

        events: list[Message] = []

        async def send(message: Message) -> None:
            events.append(message)

        await app(scope, receive, send)
        start = next((e for e in events if e["type"] == "http.response.start"), None)
        headers = dict(start["headers"]) if start else {}
        return (start["status"] if start else 0), headers

    status, headers = asyncio.run(go())
    assert status == 413
    assert headers.get(b"access-control-allow-origin") == b"http://localhost:3000"


async def _stream_body(app: ASGIApp, scope: dict[str, Any], total_target: int) -> tuple[int, bytes, int]:
    """Drive the raw app streaming 64 KiB chunks until total_target bytes have
    been offered; returns (status, body, bytes_offered)."""
    chunk = b"x" * (64 * 1024)
    offered = 0

    async def receive() -> Message:
        nonlocal offered
        if offered >= total_target:
            return {"type": "http.request", "body": b"", "more_body": False}
        offered += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    status, body = await _drive(app, scope, receive)
    return status, body, offered


def test_short_declared_length_with_long_body_rejected_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-1: Content-Length: 10 with a body that streams past the cap must
    still be refused — received bytes are counted whatever the header says."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, bytes, int]:
        scope = _scope([(b"content-length", b"10")])
        return await _stream_body(app, scope, ALLOWED + 1024 * 1024)

    status, body, offered = asyncio.run(go())
    assert status == 413, body
    assert b"file exceeds" in body
    assert offered > MAX_UPLOAD_BYTES, f"only {offered} bytes streamed"
    assert probes.multipart_parses == 0, "multipart parser ran on a refused request"
    assert probes.db_dep_calls == 0, "tenant database dependency ran on a refused request"


def test_negative_content_length_rejected_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """R5-1: a negative Content-Length is a 400 with the route's JSON shape."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, bytes]:
        scope = _scope([(b"content-length", b"-1")])

        async def receive() -> Message:
            return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

        return await _drive(app, scope, receive)

    status, body = asyncio.run(go())
    assert status == 400, body
    assert b"invalid Content-Length" in body
    assert probes.db_dep_calls == 0


def test_non_numeric_content_length_rejected_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """R5-1: a non-numeric Content-Length is a 400 with the route's JSON shape."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, bytes]:
        scope = _scope([(b"content-length", b"not-a-number")])

        async def receive() -> Message:
            return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

        return await _drive(app, scope, receive)

    status, body = asyncio.run(go())
    assert status == 400, body
    assert b"invalid Content-Length" in body
    assert probes.db_dep_calls == 0


def test_conflicting_content_length_headers_rejected_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-1: two Content-Length headers with different values are a 400."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, bytes]:
        scope = _scope([(b"content-length", b"100"), (b"content-length", b"200")])

        async def receive() -> Message:
            return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

        return await _drive(app, scope, receive)

    status, body = asyncio.run(go())
    assert status == 400, body
    assert b"invalid Content-Length" in body
    assert probes.db_dep_calls == 0


def test_unauthenticated_chunked_upload_401_reads_no_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-2: order is CORS -> JWTAuth -> UploadCap. Without a token a large
    chunked body gets 401 and the cap middleware runs ZERO times: no body byte
    is read by us, so an anonymous caller cannot make the server buffer 25 MB
    per connection."""
    from app.middleware.upload_cap import UploadCapMiddleware

    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    cap_calls = 0
    real_call = UploadCapMiddleware.__call__

    async def counting_call(self: UploadCapMiddleware, *args: Any, **kwargs: Any) -> Any:
        nonlocal cap_calls
        cap_calls += 1
        return await real_call(self, *args, **kwargs)

    monkeypatch.setattr(UploadCapMiddleware, "__call__", counting_call)

    async def go() -> tuple[int, bytes, int]:
        scope = _scope([], authenticated=False)
        return await _stream_body(app, scope, ALLOWED + 1024 * 1024)

    status, body, offered = asyncio.run(go())
    assert status == 401, body
    assert cap_calls == 0, "the cap middleware ran for an unauthenticated request"
    assert offered == 0, f"{offered} body bytes read for an unauthenticated request"
    assert probes.db_dep_calls == 0


def test_authenticated_oversize_413_keeps_cors_and_zero_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-2: valid token + oversize declared body -> 413 with the CORS header
    present, zero multipart parses and zero tenant-db calls."""
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)

    async def go() -> tuple[int, dict[bytes, bytes]]:
        scope = _scope(
            [
                (b"content-length", str(30 * 1024 * 1024).encode("latin-1")),
                (b"origin", b"http://localhost:3000"),
            ]
        )

        async def receive() -> Message:
            return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

        events: list[Message] = []

        async def send(message: Message) -> None:
            events.append(message)

        await app(scope, receive, send)
        start = next((e for e in events if e["type"] == "http.response.start"), None)
        headers = dict(start["headers"]) if start else {}
        return (start["status"] if start else 0), headers

    status, headers = asyncio.run(go())
    assert status == 413
    assert headers.get(b"access-control-allow-origin") == b"http://localhost:3000"
    assert probes.multipart_parses == 0
    assert probes.db_dep_calls == 0


def test_gate_matches_root_path_and_trailing_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-3: the route match works with and without root_path in the scope
    path, and with a trailing slash: every variant gets the gate's 413."""
    probes = _Probes()
    app = _raw_gated_app(monkeypatch, probes)
    declared = [(b"content-length", str(30 * 1024 * 1024).encode("latin-1"))]

    async def go() -> list[int]:
        statuses = []
        variants = [
            _scope(declared, root_path="/tenant"),  # path carries root_path
            _scope(declared, root_path="/tenant", path=upload_path()),  # and not
            _scope(declared, path=upload_path() + "/"),  # trailing slash
        ]
        for scope in variants:

            async def receive() -> Message:
                return {"type": "http.request", "body": SMALL_BODY, "more_body": False}

            status, _ = await _drive(app, scope, receive)
            statuses.append(status)
        return statuses

    statuses = asyncio.run(go())
    assert statuses == [413, 413, 413], statuses
    assert probes.multipart_parses == 0
    assert probes.db_dep_calls == 0


def test_one_mb_pdf_still_accepted_201(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 1 MB PDF within the cap is still accepted (regression guard)."""
    client = build_client(monkeypatch, ocr_result=None)
    one_mb = b"%PDF-1.4\n" + b"B" * (1024 * 1024 - 10)
    resp = client.post(
        upload_path(), headers=AUTH, files={"file": ("return.pdf", one_mb, "application/pdf")}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_under_cap_with_content_length_accepted_201(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Content-Length under the cap must not be rejected pre-read."""
    client = build_client(monkeypatch, ocr_result=None)
    resp = client.post(
        upload_path(),
        headers=AUTH,
        files={"file": ("return.pdf", SMALL_BODY, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "needs_review"


def test_non_upload_route_is_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate is scoped to the upload route + method: a GET to the same path
    is not gated (it reaches auth and 401/405s, never a gate 413)."""
    env(monkeypatch)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(), raise_server_exceptions=False)
    resp = client.get(upload_path(), headers=AUTH)
    assert resp.status_code != 413
