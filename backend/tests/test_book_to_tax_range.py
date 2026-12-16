"""TPO-MSD2-T2: the M-1 book-to-tax endpoint range-checks the adjustment.

The frontend used to send `parseFloat(text) || 0` (bad text became $0); the
page now refuses bad input client-side, but the backend is the real gate:
BookToTaxAdjustmentIn takes an integer count of cents inside a sane bound
(+/- $1,000,000,000) and refuses NaN, infinity, floats, strings and absurd
magnitudes with 422 - it never coerces or narrows.

No database: the tenant DB dependency is overridden and the service function
is captured, so a passing request never opens a connection.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.entities as entities_api
from app.main import create_app
from app.schemas.entity import M1_MAX_ADJUSTMENT_CENTS
from tests.helpers.upload_harness import AUTH, env

BASE = "/api/v1/clients/tax-years/{ty}/business-entities/{ent}/book-to-tax-adjustment"


def _client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, Any]]:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield object()

    app.dependency_overrides[entities_api.get_tenant_db] = _override_tenant_db

    seen: dict[str, Any] = {}

    async def _fake_set(_db: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"ok": True, "adjustment_cents": kwargs["adjustment_cents"]}

    monkeypatch.setattr(entities_api, "set_book_to_tax_adjustment", _fake_set)
    return TestClient(app, raise_server_exceptions=False), seen


def _url() -> str:
    return BASE.format(ty=uuid4(), ent=uuid4())


def _post(client: TestClient, body: Any) -> Any:
    return client.post(_url(), json=body, headers=AUTH)


def test_valid_adjustment_is_stored_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    client, seen = _client(monkeypatch)
    resp = _post(client, {"book_to_tax_adjustment_cents": 120000})
    assert resp.status_code == 200, resp.text
    assert seen["adjustment_cents"] == 120000


def test_bound_edges_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _seen = _client(monkeypatch)
    for value in (M1_MAX_ADJUSTMENT_CENTS, -M1_MAX_ADJUSTMENT_CENTS, 0):
        resp = _post(client, {"book_to_tax_adjustment_cents": value})
        assert resp.status_code == 200, f"{value}: {resp.text}"


def test_magnitude_beyond_the_bound_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    client, seen = _client(monkeypatch)
    for value in (M1_MAX_ADJUSTMENT_CENTS + 1, -M1_MAX_ADJUSTMENT_CENTS - 1, 10**14):
        resp = _post(client, {"book_to_tax_adjustment_cents": value})
        assert resp.status_code == 422, f"{value}: {resp.text}"
    assert "adjustment_cents" not in seen


def test_float_text_and_strings_are_422(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _seen = _client(monkeypatch)
    for value in ("1000", "12.50", 12.5):
        resp = _post(client, {"book_to_tax_adjustment_cents": value})
        assert resp.status_code == 422, f"{value!r}: {resp.text}"


def test_nan_and_infinity_are_422(monkeypatch: pytest.MonkeyPatch) -> None:
    """JSON permits NaN/Infinity; starlette parses them. The endpoint's
    strict-JSON dependency refuses them with 422 BEFORE model validation,
    whose error response echoes the input value - FastAPI's default handler
    renders with allow_nan=False, so an echoed NaN would become a 500."""
    client, seen = _client(monkeypatch)
    for literal in ("NaN", "Infinity", "-Infinity"):
        resp = client.post(
            _url(),
            content=f'{{"book_to_tax_adjustment_cents": {literal}}}',
            headers={**AUTH, "Content-Type": "application/json"},
        )
        assert resp.status_code == 422, f"{literal}: {resp.text}"
    assert "adjustment_cents" not in seen
