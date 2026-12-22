"""TPO-MA-3 T2: PATCH /api/v1/plans/{id}/assumptions types the VALUES.

The allowlist validated key NAMES but left every value as Any, so on head
78815b2: {"wages_cents_delta_cents": 1999.99} was accepted and int() silently
truncated it at services/plans.py:65 while the snapshot inputs and the audit
payload kept the original 1999.99 (a money audit that disagrees with the
calculation); {"wages_cents_delta_cents": true} added one cent; a non-numeric
value raised inside the service and answered 500 instead of 422.

Every cents and *_delta_cents value must now be a strict integer (not bool,
not float, not string), refused with 422 at the request boundary before
anything merges or persists. None stays valid only for the nullable engine
fields (e.g. clearing the short/long capital-gain split).

No database, no network: the tenant DB dependency is a fake whose ``get``
answers None, so a request that passes body validation reaches the service
and answers 404 - that is the "accepted" signal here.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.plans as plans_api
from app.main import create_app
from tests.helpers.upload_harness import AUTH, env


class _MissingPlanDb:
    """Answers every lookup as "no row": valid bodies 404, not 422."""

    async def get(self, _model: Any, _pk: Any) -> Any:
        return None


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield _MissingPlanDb()

    app.dependency_overrides[plans_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def _patch(client: TestClient, assumptions: dict[str, Any]) -> Any:
    return client.patch(
        f"/api/v1/plans/{uuid4()}/assumptions",
        headers=AUTH,
        json={"assumptions": assumptions},
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("wages_cents_delta_cents", 1999.99),  # silently truncated by int()
        ("wages_cents_delta_cents", True),  # bool adds one cent
        ("wages_cents_delta_cents", "500"),  # numeric string
        ("wages_cents", "abc"),  # raised inside the service: was a 500
        ("wages_cents", 1000.5),  # fractional direct value
        ("wages_cents", True),  # bool direct value
        ("reconciliation_tolerance_cents", None),  # non-nullable engine field
    ],
)
def test_non_strict_int_value_refused_with_422(
    monkeypatch: pytest.MonkeyPatch, key: str, value: Any
) -> None:
    client = _client(monkeypatch)
    resp = _patch(client, {key: value})
    assert resp.status_code == 422, resp.text
    assert key in str(resp.json()["detail"])


def test_strict_int_values_still_pass_body_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = _patch(
        client,
        {"wages_cents": 1000000, "wages_cents_delta_cents": 1999},
    )
    # Not a body error: it reaches the (fake) service and 404s on the row.
    assert resp.status_code == 404, resp.text


def test_null_allowed_only_for_nullable_engine_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    # Clearing the short/long split is legitimate: int | None in the engine.
    resp = _patch(client, {"net_short_term_capital_gain_cents": None})
    assert resp.status_code == 404, resp.text
