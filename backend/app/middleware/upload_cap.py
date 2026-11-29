"""ASGI middleware that refuses oversized return uploads before anything else.

TPO-UP-1 (R3/R4): the 413 must come BEFORE multipart parsing, before the
tenant database dependency and before auth reads a database — but it must NOT
skip CORS. It is therefore a pure ASGI middleware (no BaseHTTPMiddleware)
added INSIDE the CORS middleware and OUTSIDE the auth middleware, scoped to
the one upload route and method:

  * a declared Content-Length larger than the cap + a named framing allowance
    is refused from the headers alone — the body is never read;
  * a body WITHOUT Content-Length (chunked) is read here with a running cap
    BEFORE the app is invoked, so a refused body never reaches the multipart
    parser or the tenant DB dependency; on the first byte past the cap the 413
    goes out and reading stops (the rest is never consumed).

Exactly one response is ever produced (never a second ``http.response.start``),
and an exception or client disconnect while reading the body is handled here
instead of surfacing as a 500. The 413 body is the same JSON the route itself
raises.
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


def _too_large_body(cap: int) -> bytes:
    return json.dumps({"detail": f"file exceeds {cap} bytes"}).encode("utf-8")


def _declared_length(scope: Scope) -> int | None:
    for key, value in scope.get("headers") or []:
        if key == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class UploadCapMiddleware:
    """Route-scoped upload-size gate (see module docstring)."""

    def __init__(self, app: ASGIApp, *, cap: int) -> None:
        self.app = app
        self.cap = cap
        self.allowed = cap + UPLOAD_FRAMING_ALLOWANCE_BYTES

    @staticmethod
    def _is_upload_route(scope: Scope) -> bool:
        path = scope.get("path", "")
        return (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and path.startswith(_UPLOAD_PREFIX)
            and path.endswith(_UPLOAD_SUFFIX)
        )

    async def _respond_413(self, send: Send) -> None:
        body = _too_large_body(self.cap)
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("latin-1")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        except Exception:  # noqa: BLE001 - client already gone; nothing to do.
            logger.debug("upload-cap 413 could not be delivered (client gone?)")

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

        declared = _declared_length(scope)
        if declared is not None and declared > self.allowed:
            # Refuse from the headers: the body is never read.
            await self._respond_413(send)
            return
        if declared is not None:
            # Declared and within the gate: the declared length bounds memory
            # and the upload service enforces the exact file cap. Pass through.
            await self.app(scope, receive, send)
            return

        # No Content-Length (chunked): read with a running cap BEFORE the app
        # runs, so a refused body never reaches the parser or the DB dependency.
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                message = await receive()
            except Exception:  # noqa: BLE001 - transport error / disconnect.
                # Never surface a receive failure as a 500: the client is gone
                # or the transport broke; there is nothing to answer.
                logger.debug("upload-cap stopped reading (receive error)")
                return
            if message["type"] == "http.disconnect":
                return  # client went away mid-upload; nothing to answer.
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
