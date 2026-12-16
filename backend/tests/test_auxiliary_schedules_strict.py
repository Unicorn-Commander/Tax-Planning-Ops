"""TPO-MSD2-T1: a partial auxiliary_schedules payload never silently zeroes NIIT.

A firm override PUT to /api/v1/admin/tax-bracket-sets used to accept any dict
(schemas/tax_config.py), and services/tax_config.py::_auxiliary_from_json
defaulted every missing auxiliary key: a payload that only carried
ltcg_brackets silently set the NIIT rate to 0, the Additional Medicare rate to
0 and the capital-loss limit to 0 (removing the $3,000 cap). Two gates now:

  * WRITE: the PUT refuses an incomplete or misspelled auxiliary_schedules
    with 422 and a message naming the missing keys;
  * READ: a legacy stored row that predates the gate refuses to compute
    (configuration error) instead of computing with zeros.

No database, no network: the tenant DB dependency is overridden; the
validation fires before any query runs.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.admin as admin_api
from app.db.session import get_tenant_db
from app.main import create_app
from app.models.tax_config import TaxBracketSet
from app.models.tax_year import ClientTaxYear
from app.services.tax_config import (
    TaxBracketConfigError,
    _auxiliary_from_json,
    find_auxiliary_problems,
    to_engine_config,
    validate_auxiliary_schedules,
)
from tests.helpers.upload_harness import AUTH, env

SET_URL = "/api/v1/admin/tax-bracket-sets"

FULL_AUX: dict[str, Any] = {
    "niit": {"threshold_cents": 20000000, "rate": "0.0380"},
    "additional_medicare": {"threshold_cents": 20000000, "rate": "0.0090"},
    "capital_loss_limit_cents": 300000,
    "ltcg_brackets": [
        {"lower_bound_cents": 0, "upper_bound_cents": 4835000, "rate": "0.0000"}
    ],
    "qbi": {"enabled": True, "limit_rate": "0.2000"},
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


def _put(client: TestClient, auxiliary_schedules: dict[str, Any]) -> Any:
    return client.put(
        SET_URL,
        headers=AUTH,
        json={
            "tax_year": 2026,
            "jurisdiction": "federal",
            "filing_status": "single",
            "standard_deduction_cents": 1610000,
            "auxiliary_schedules": auxiliary_schedules,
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
        },
    )


# ---- WRITE gate: PUT refuses partial payloads, naming the missing keys ----


def test_put_refuses_aux_without_niit_and_capital_loss_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    partial = {"ltcg_brackets": FULL_AUX["ltcg_brackets"]}
    resp = _put(client, partial)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "niit" in detail
    assert "additional_medicare" in detail
    assert "capital_loss_limit_cents" in detail


def test_put_refuses_misspelled_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    misspelled = {
        "niit": {"threshold_cents": 20000000, "rate": "0.0380"},
        "addl_medicare": {"threshold_cents": 20000000, "rate": "0.0090"},
        "capital_loss_limit": 300000,
    }
    resp = _put(client, misspelled)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "additional_medicare" in detail
    assert "capital_loss_limit_cents" in detail


def test_put_refuses_aux_missing_rate_inside_niit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    partial = dict(FULL_AUX)
    partial["niit"] = {"threshold_cents": 20000000}
    resp = _put(client, partial)
    assert resp.status_code == 422, resp.text
    assert "niit.rate" in resp.json()["detail"]


def test_put_refuses_wrong_types(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    bad = dict(FULL_AUX)
    bad["capital_loss_limit_cents"] = "three thousand"
    resp = _put(client, bad)
    assert resp.status_code == 422, resp.text
    assert "capital_loss_limit_cents" in resp.json()["detail"]


# ---- validate_auxiliary_schedules accepts complete payloads ----


def test_complete_auxiliary_payload_validates() -> None:
    validate_auxiliary_schedules(dict(FULL_AUX))
    # Numeric rate and a zero capital-loss limit are types/values that parse;
    # ltcg_brackets must be present and non-empty (empty = silent 0% LTCG).
    validate_auxiliary_schedules(
        {
            "niit": {"threshold_cents": 0, "rate": 0},
            "additional_medicare": {"threshold_cents": 0, "rate": 0},
            "capital_loss_limit_cents": 0,
            "ltcg_brackets": [
                {"lower_bound_cents": 0, "upper_bound_cents": None, "rate": 0}
            ],
            "safe_harbor": dict(FULL_AUX["safe_harbor"]),
            "quarterly_due_dates": list(FULL_AUX["quarterly_due_dates"]),
        }
    )


# ---- READ gate: a stored partial row refuses to compute, never yields 0 ----


def _stored_set(aux: dict[str, Any]) -> TaxBracketSet:
    return TaxBracketSet(
        id=uuid4(),
        workspace_id=uuid4(),
        tax_year=2026,
        jurisdiction="federal",
        filing_status="single",
        standard_deduction_cents=1610000,
        auxiliary_schedules=aux,
        rows=[],
    )


def test_stored_partial_override_refuses_to_compute() -> None:
    legacy = _stored_set({"ltcg_brackets": FULL_AUX["ltcg_brackets"]})
    with pytest.raises(TaxBracketConfigError) as exc:
        to_engine_config(legacy)
    message = str(exc.value)
    assert "niit" in message and "capital_loss_limit_cents" in message


def test_auxiliary_from_json_never_defaults_missing_rate_to_zero() -> None:
    partial = {
        "niit": {"threshold_cents": 20000000},
        "additional_medicare": {"threshold_cents": 20000000, "rate": "0.0090"},
        "capital_loss_limit_cents": 300000,
    }
    with pytest.raises(TaxBracketConfigError) as exc:
        _auxiliary_from_json(partial)
    assert "niit.rate" in str(exc.value)


def test_auxiliary_from_json_accepts_complete_row() -> None:
    aux = _auxiliary_from_json(dict(FULL_AUX))
    assert aux.niit_rate == Decimal("0.0380")
    assert aux.capital_loss_limit_cents == 300000


# ---- the read-only check script's finder is reusable and pure ----


def test_find_auxiliary_problems_lists_missing_keys() -> None:
    assert find_auxiliary_problems(dict(FULL_AUX)) == []
    problems = find_auxiliary_problems({"capital_loss_limit_cents": 300000})
    assert any(p.startswith("niit") for p in problems)
    assert any(p.startswith("additional_medicare") for p in problems)


# ---- HTTP gate (TPO-MSD2-R1-1): compute routes answer 409, never 500 ----
#
# The app-level exception handler in main.py maps TaxBracketConfigError to a
# 409 whose JSON detail names the missing keys. These two tests drive REAL
# routes (clients analysis, agents scan-book) over a stored partial override:
# the tenant DB is a fake that answers the few reads each service performs
# before it loads the bracket config, and resolve_bracket_set hands back the
# partial row. No Postgres, no network.

PARTIAL_AUX: dict[str, Any] = {"ltcg_brackets": FULL_AUX["ltcg_brackets"]}


def _http_client(monkeypatch: pytest.MonkeyPatch, session: Any) -> TestClient:
    env(monkeypatch)

    async def _partial_resolve(*_args: Any, **_kwargs: Any) -> TaxBracketSet:
        return _stored_set(dict(PARTIAL_AUX))

    monkeypatch.setattr("app.services.analysis.resolve_bracket_set", _partial_resolve)
    monkeypatch.setattr("app.services.book_scan.resolve_bracket_set", _partial_resolve)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield session

    app.dependency_overrides[get_tenant_db] = _override_tenant_db
    return TestClient(app)


class _AnalysisDb:
    """Answers exactly the reads get_client_analysis performs before it loads
    the bracket config; the config load is what must refuse with 409."""

    async def get(self, model: Any, _pk: Any) -> Any:
        if model is ClientTaxYear:
            return SimpleNamespace(
                client_id=uuid4(), tax_year=2026, filing_status="single"
            )
        return None

    async def scalar(self, _stmt: Any) -> Any:
        return SimpleNamespace(inputs={}, total_tax_cents=0, effective_rate="0.2")


class _ScanDb:
    """One (client, tax_year, snapshot) row for scan_book's opening query."""

    async def execute(self, _stmt: Any) -> Any:
        row = (
            SimpleNamespace(id=uuid4(), display_name="Dana Example"),
            SimpleNamespace(id=uuid4(), tax_year=2026, filing_status="single"),
            SimpleNamespace(inputs={}, total_tax_cents=500000, effective_rate="0.2"),
        )
        return SimpleNamespace(all=lambda: [row])


def test_analysis_route_returns_409_naming_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _http_client(monkeypatch, _AnalysisDb())
    resp = client.get(f"/api/v1/clients/tax-years/{uuid4()}/analysis", headers=AUTH)
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "niit" in detail
    assert "additional_medicare" in detail
    assert "capital_loss_limit_cents" in detail


def test_scan_book_route_returns_409_naming_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _http_client(monkeypatch, _ScanDb())
    resp = client.get("/api/v1/agents/scan-book", headers=AUTH)
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "niit" in detail
    assert "additional_medicare" in detail
    assert "capital_loss_limit_cents" in detail
