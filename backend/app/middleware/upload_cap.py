"""ASGI middleware that refuses oversized return uploads before anything else.

TPO-UP-1 (R3/R4/R5): the 413 must come BEFORE multipart parsing and before the
tenant database dependency — but AFTER JWT auth (R5-2: an unauthenticated
caller must not be able to make the server buffer a body) and INSIDE the CORS
middleware (a refused upload still carries the Access-Control-* headers). It
is therefore a pure ASGI middleware (no BaseHTTPMiddleware) nested
CORS -> JWTAuth -> UploadCap -> routes, scoped to the one upload route and
method (matched with and without ``root_path`` and with a trailing slash):

  * a Content-Length header that is negative, non-numeric or duplicated with
    different values is a 400 (same JSON error shape as the route);
  * a declared Content-Length larger than the cap + a named framing allowance
    is refused from the headers alone — the body is never read;
  * whatever the header says, the received bytes are ALWAYS counted against
    the same limit (R5-1: a short declared length, or none at all, must not
    let a longer body through). The body is buffered up to the limit before
    the app is invoked — so a refused body never reaches the multipart parser
    or the tenant DB dependency — and on the first byte past the limit the
    413 goes out and reading stops (the rest is never consumed).

Exactly one response is ever produced (never a second ``http.response.start``),
and an exception or client disconnect while reading the body is answered here
(400, dropped if the client is gone) instead of surfacing as a 500 — the gate
sits inside JWTAuth's BaseHTTPMiddleware, which turns "app returned with no
response" into a 500. The 413/400 bodies are the same JSON shape the route
itself raises.
"""
from __future__ import annotations

import json
import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("tax_planning_ops.upload_cap")

# Multipart framing overhead that may sit on top of the file itself: the
# boundary delimiter, the per-part header block (name, filename,
# Content-Type) and the closing boundary. The FILE cap (MAX_UPLOAD_BYTES) is
# enforced on the file bytes themselves by the upload service; this allowance
# only keeps a file of exactly the cap from being refused by the body-level
# gate (the gate bounds memory, the service enforces the exact file cap).
UPLOAD_FRAMING_ALLOWANCE_BYTES = 64 * 1024

_UPLOAD_PREFIX = "/api/v1/client-tax-years/"
_UPLOAD_SUFFIX = "/documents/form-1040"


class _InvalidContentLengthError(Exception):
    """Content-Length present but not a single non-negative integer."""


def _error_body(detail: str) -> bytes:
    return json.dumps({"detail": detail}).encode("utf-8")


def _declared_length(scope: Scope) -> int | None:
    """Strict Content-Length parse: ``None`` when absent, the single declared
    value when every header agrees on one non-negative integer, otherwise
    ``_InvalidContentLengthError`` (negative, non-numeric, or duplicated with
    different values)."""
    values = [v for k, v in scope.get("headers") or [] if k == b"content-length"]
    if not values:
        return None
    parsed: set[int] = set()
    for raw in values:
        try:
            value = int(raw.strip())
        except ValueError:
            raise _InvalidContentLengthError from None
        if value < 0:
            raise _InvalidContentLengthError
        parsed.add(value)
    if len(parsed) != 1:
        raise _InvalidContentLengthError
    return parsed.pop()


class UploadCapMiddleware:
    """Route-scoped upload-size gate (see module docstring)."""

    def __init__(self, app: ASGIApp, *, cap: int) -> None:
        self.app = app
        self.cap = cap
        self.allowed = cap + UPLOAD_FRAMING_ALLOWANCE_BYTES

    @staticmethod
    def _is_upload_route(scope: Scope) -> bool:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            return False
        root = scope.get("root_path") or ""
        path = scope.get("path", "")
        # Match with and without root_path (servers differ on whether the
        # scope path already carries it) and with a trailing slash.
        candidates = [path]
        if root and path.startswith(root):
            candidates.append(path[len(root) :])
        for candidate in candidates:
            candidate = candidate.rstrip("/")
            if candidate.startswith(_UPLOAD_PREFIX) and candidate.endswith(_UPLOAD_SUFFIX):
                return True
        return False

    async def _respond(self, status: int, body: bytes, send: Send) -> None:
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("latin-1")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        except Exception:  # noqa: BLE001 - client already gone; nothing to do.
            logger.debug("upload-cap response could not be delivered (client gone?)")

    async def _respond_413(self, send: Send) -> None:
        await self._respond(413, _error_body(f"file exceeds {self.cap} bytes"), send)

    @staticmethod
    def _replay(chunks: list[bytes]) -> Receive:
        """A ``receive`` that yields the buffered body then reports disconnect."""
        state = {"i": 0}

        async def receive() -> Message:
            i = state["i"]
            if i < len(chunks):
                state["i"] = i + 1
                return {
                    "type": "http.request",
                    "body": chunks[i],
                    "more_body": i + 1 < len(chunks),
                }
            return {"type": "http.disconnect"}

        return receive

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_upload_route(scope):
            await self.app(scope, receive, send)
            return

        try:
            declared = _declared_length(scope)
        except _InvalidContentLengthError:
            await self._respond(400, _error_body("invalid Content-Length header"), send)
            return
        if declared is not None and declared > self.allowed:
            # Fast refusal from the headers: the body is never read.
            await self._respond_413(send)
            return

        # R5-1: ALWAYS count the received bytes against the limit, whatever
        # Content-Length claims (a short declared length with a longer body
        # must not pass). Buffer up to the limit BEFORE the app runs, so a
        # refused body never reaches the parser or the tenant DB dependency.
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                message = await receive()
            except Exception:  # noqa: BLE001 - transport error / disconnect.
                # Never surface a receive failure as a 500 (and never return
                # with no response: the gate sits inside JWTAuth's
                # BaseHTTPMiddleware, which would turn that into a 500). The
                # body could not be read: 400 framing failure, dropped if the
                # client is already gone.
                logger.debug("upload-cap stopped reading (receive error)")
                await self._respond(400, _error_body("could not read request body"), send)
                return
            if message["type"] == "http.disconnect":
                # Client went away mid-upload: same treatment, the send is a
                # no-op against a dead transport.
                await self._respond(400, _error_body("could not read request body"), send)
                return
            if message["type"] != "http.request":
                continue
            body = message.get("body", b"")
            total += len(body)
            if total > self.allowed:
                # First byte past the cap: answer once and stop reading.
                await self._respond_413(send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        # Body complete and within the gate: hand it to the app unchanged.
        await self.app(scope, self._replay(chunks), send)


def create_upload_cap_middleware(app: ASGIApp, *, cap: int) -> ASGIApp:
    """Wrap ``app`` directly with the gate (used by tests that drive the raw
    ASGI app; production wires it via ``app.add_middleware``)."""
    return UploadCapMiddleware(app, cap=cap)
