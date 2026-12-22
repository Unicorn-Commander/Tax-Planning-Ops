"""TPO-MA-1: PUT /api/v1/admin/tax-bracket-sets refuses a body workspace_id.

The write path always scopes to the caller's workspace (auth context;
services/tax_config.py::upsert_bracket_set ignores any body value). The schema
used to declare ``workspace_id`` and silently drop it, so a body carrying it
looked like it was stored. The field is gone and extra body fields are a 422.

No database, no network: the tenant DB dependency is overridden; the body
validation fires before any query runs (a request that passes validation hits
the fake DB and answers 500 — that is the "accepted" signal here).
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.admin as admin_api
from app.main import create_app
from tests.helpers.upload_harness import AUTH, env

SET_URL = "/api/v1/admin/tax-bracket-sets"

FULL_AUX: dict[str, Any] = {
    "niit": {"threshold_cents": 20000000, "rate": "0.0380"},
    "additional_medicare": {"threshold_cents": 20000000, "rate": "0.0090"},
    "capital_loss_limit_cents": 300000,
    "ltcg_brackets": [
        {"lower_bound_cents": 0, "upper_bound_cents": 4835000, "rate": "0.0000"}
    ],
    "safe_harbor": {
        "current_year_rate": "0.9000",
        "prior_year_rate": "1.0000",
        "high_agi_prior_year_rate": "1.1000",
        "high_agi_threshold_cents": 15000000,
    },
    "quarterly_due_dates": ["2026-04-15", "2026-06-15", "2026-09-15", "2027-01-15"],
}


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield object()

    app.dependency_overrides[admin_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def _body(**extra: Any) -> dict[str, Any]:
    return {
        **extra,
        "tax_year": 2026,
        "jurisdiction": "federal",
        "filing_status": "single",
        "standard_deduction_cents": 1610000,
        "auxiliary_schedules": FULL_AUX,
        "rows": [
            {
                "lower_bound_cents": 0,
                "upper_bound_cents": 1240000,
                "rate": "0.1000",
                "ordinal": 0,
            },
            {
                "lower_bound_cents": 1240000,
                "upper_bound_cents": None,
                "rate": "0.3700",
                "ordinal": 1,
            },
        ],
    }


def test_put_refuses_workspace_id_in_body(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    resp = client.put(
        SET_URL, headers=AUTH, json=_body(workspace_id=str(uuid4()))
    )
    assert resp.status_code == 422, resp.text
    detail = str(resp.json()["detail"])
    assert "workspace_id" in detail


def test_put_still_accepts_the_valid_body_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A body WITHOUT workspace_id passes validation: it reaches the (fake) DB
    # layer and answers 500, not a 422 body error.
    client = _client(monkeypatch)
    resp = client.put(SET_URL, headers=AUTH, json=_body())
    assert resp.status_code != 422, resp.text


def test_put_refuses_any_other_extra_body_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = client.put(SET_URL, headers=AUTH, json=_body(typo_jurisdiction="federal"))
    assert resp.status_code == 422, resp.text
    assert "typo_jurisdiction" in str(resp.json()["detail"])
