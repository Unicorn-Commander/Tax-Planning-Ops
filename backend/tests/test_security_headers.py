"""TPO-F90-NOSNIFF: every response carries the baseline security headers.

The app answered with no MIME-sniffing or framing defenses: a browser could
sniff a JSON or PDF body into an executable type and frame the app in a
parent page. The SecurityHeadersMiddleware (outermost ASGI layer) adds
``X-Content-Type-Options: nosniff``, ``Referrer-Policy: no-referrer`` and
``X-Frame-Options: DENY`` to every HTTP response — including the 401 the
auth middleware produces, which the test asserts on without any credentials.
No database, no network.
"""
from __future__ import annotations

import pytest

from tests.helpers.upload_harness import env


def _app(monkeypatch: pytest.MonkeyPatch):
    from app.main import create_app

    env(monkeypatch)
    return create_app()


def test_livez_carries_security_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(_app(monkeypatch), raise_server_exceptions=False)
    resp = client.get("/api/v1/livez")
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["x-frame-options"] == "DENY"


def test_unauthenticated_response_carries_security_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 401 produced by the auth middleware (inside the outermost header
    layer) carries the headers too — a refused request is not a hole."""
    from fastapi.testclient import TestClient

    client = TestClient(_app(monkeypatch), raise_server_exceptions=False)
    resp = client.get("/api/v1/clients")
    assert resp.status_code == 401
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["x-frame-options"] == "DENY"
