"""ASGI middleware that refuses oversized return uploads before anything else.

TPO-UP-1 (R3): the 413 must come BEFORE multipart parsing and before the
tenant database dependency. A pure ASGI middleware (no BaseHTTPMiddleware) is
scoped to the one upload route and method:

  * a declared Content-Length larger than the cap + a named framing allowance
    is refused from the headers alone — the body is never read;
  * a body WITHOUT Content-Length (chunked) is counted as it streams in; the
    413 goes out on the first byte past the cap, while the body is still
    arriving, so the uploader stops and the rest never reaches the app.

The 413 body is the same JSON the route itself raises.
"""
from __future__ import annotations

import asyncio
import json
import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("tax_planning_ops.upload_cap")

# Multipart framing overhead that may sit on top of the file itself: the
# boundary delimiter, the per-part header block (name, filename,
# Content-Type) and the closing boundary. The FILE cap (MAX_UPLOAD_BYTES) is
# enforced on the file bytes themselves by the handler; this allowance only
# keeps a file of exactly the cap from being refused by the body-level check.
UPLOAD_FRAMING_ALLOWANCE_BYTES = 64 * 1024


def _too_large_body(cap: int) -> bytes:
    return json.dumps({"detail": f"file exceeds {cap} bytes"}).encode("utf-8")


def create_upload_cap_middleware(app: ASGIApp, cap: int) -> ASGIApp:
    """Wrap ``app`` with the route-scoped upload-size gate.

    Only ``POST /api/v1/client-tax-years/{id}/documents/form-1040`` is gated;
    every other scope passes through untouched.
    """
    allowed = cap + UPLOAD_FRAMING_ALLOWANCE_BYTES

    def _is_upload_route(scope: Scope) -> bool:
        path = scope.get("path", "")
        return (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and path.startswith("/api/v1/client-tax-years/")
            and path.endswith("/documents/form-1040")
        )

    async def __call__(scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_upload_route(scope):
            await app(scope, receive, send)
            return

        async def send_413() -> None:
            body = _too_large_body(cap)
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

        declared: int | None = None
        for key, value in scope.get("headers") or []:
            if key == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
        if declared is not None and declared > allowed:
            # Refuse from the headers: the body is never read.
            await send_413()
            return

        # Unannounced body (chunked): no size is known until the stream ends,
        # and the uploader stops as soon as it sees a response — so the 413
        # must go out DURING the stream. The app's first body read passes
        # through here; when the running total passes the cap, drop the app,
        # answer 413, and swallow the rest of the body.
        total = 0
        over = asyncio.Event()

        async def counting_receive() -> Message:
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > allowed:
                    over.set()
            return message

        app_task = asyncio.ensure_future(app(scope, counting_receive, send))
        over_task = asyncio.ensure_future(over.wait())
        try:
            await asyncio.wait(
                {app_task, over_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if not over.is_set():
                # The app answered (2xx/4xx/...) without passing the cap.
                await app_task
                return
            # First byte past the cap: drop the app, answer, swallow the rest.
            if not app_task.done():
                app_task.cancel()
            await send_413()
            # Swallow the rest of the body so the connection can close cleanly.
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    break
                if not message.get("more_body", False):
                    break
            if not app_task.cancelled():
                try:
                    await app_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("cancelled upload task raised: %s", exc)
        finally:
            if not app_task.done() and not app_task.cancelled():
                app_task.cancel()
            if not over_task.done():
                over_task.cancel()

    # Expose the wrapped FastAPI instance so tests can reach its
    # ``dependency_overrides`` (the 413 gate itself needs none).
    __call__.__wrapped__ = app  # type: ignore[attr-defined]
    return __call__
