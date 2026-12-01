"""ASGI middleware that adds baseline response security headers.

TPO-F90-NOSNIFF: responses carried no MIME-sniffing or framing defenses, so a
browser was free to sniff a JSON or PDF body into an executable type and to
frame the app in a parent page. Every response — including the 401/403/404/413
answers produced by the auth and upload-cap middleware — carries:

  * ``X-Content-Type-Options: nosniff`` — the declared Content-Type is
    authoritative; the browser must not sniff another type;
  * ``Referrer-Policy: no-referrer`` — no referrer (URLs carry workspace ids)
    is ever sent to third parties;
  * ``X-Frame-Options: DENY`` — the app is never embedded in a frame.

Pure ASGI (no BaseHTTPMiddleware): it wraps ``send`` and injects the headers
into the single ``http.response.start`` message, so it composes with the
existing BaseHTTPMiddleware layers and never buffers a body. It is added
OUTERMOST (after MCPPathCORSMiddleware) so every response, whatever produced
it, passes through it.
"""
from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
]


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {name.lower() for name, _ in headers}
                for name, value in _SECURITY_HEADERS:
                    if name not in existing:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, send_with_headers)
