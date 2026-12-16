"""TPO56-R-F1..F4: the remaining silent-zero holes in auxiliary_schedules.

The T1 gates (write gate on the admin PUT, read gate in _auxiliary_from_json,
read-only audit script) all run through find_auxiliary_problems, but that
checker only covered niit / additional_medicare / capital_loss_limit_cents.
Four holes stayed open:

  F-1 ltcg_brackets is outside both gates: a PUT or a legacy stored row
      without it (or with []) reaches form1040.py `if remaining > 0 and
      ltcg_brackets:` and taxes LTCG + qualified dividends at 0%.
  F-2 a malformed ltcg row makes RateBracket(**row) raise a pydantic
      ValidationError and a junk qbi.limit_rate makes Decimal() raise
      InvalidOperation; neither is a TaxBracketConfigError, so the routes
      500 and the audit script calls the row complete.
  F-3 services/quarterly.py indexes safe_harbor["current_year_rate"] and
      friends and reads quarterly_due_dates; a stored row without them
      KeyErrors into a 500 and no gate or audit names those keys.
  F-4 api/scenarios.py catches ValueError, and TaxBracketConfigError IS a
      ValueError, so a stored partial override answers 422 there instead of
      the 409 every other compute route gives.

No database, no network: fake sessions and monkeypatched resolvers only.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.scenarios as scenarios_api
import app.services.quarterly as quarterly_service
from app.db.session import get_tenant_db
from app.main import create_app
from app.schemas.quarterly import ComputeQuarterlyRequest
from app.services.tax_config import (
    TaxBracketConfigError,
    _auxiliary_from_json,
    find_auxiliary_problems,
    to_engine_config,
    validate_auxiliary_schedules,
)
from tests.helpers.upload_harness import AUTH, env
from tests.test_auxiliary_schedules_strict import _client, _put, _stored_set


# What a COMPLETE auxiliary_schedules block must look like: exactly the keys
# the 1040 engine and the quarterly service read (alembic 0002 seed shape).
def _aux(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "niit": {"threshold_cents": 20000000, "rate": "0.0380"},
        "additional_medicare": {"threshold_cents": 20000000, "rate": "0.0090"},
        "capital_loss_limit_cents": 300000,
        "ltcg_brackets": [
            {"lower_bound_cents": 0, "upper_bound_cents": 4835000, "rate": "0.0000"},
            {"lower_bound_cents": 4835000, "upper_bound_cents": None, "rate": "0.1500"},
        ],
        "qbi": {"enabled": True, "limit_rate": "0.2000"},
        "salt": {"cap_cents": 4000000},
        "safe_harbor": {
            "current_year_rate": "0.9000",
            "prior_year_rate": "1.0000",
            "high_agi_prior_year_rate": "1.1000",
            "high_agi_threshold_cents": 15000000,
        },
        "quarterly_due_dates": ["2026-04-15", "2026-06-15", "2026-09-15", "2027-01-15"],
    }
    payload.update(overrides)
    return payload


# ---- F-1: ltcg_brackets is required and non-empty (P1 silent 0% LTCG) ----


def test_find_auxiliary_problems_requires_ltcg_brackets() -> None:
    assert find_auxiliary_problems(_aux()) == []
    missing = _aux()
    missing.pop("ltcg_brackets")
    assert any(p.startswith("ltcg_brackets") for p in find_auxiliary_problems(missing))
    assert any(p.startswith("ltcg_brackets") for p in find_auxiliary_problems(_aux(ltcg_brackets=[])))


def test_put_refuses_missing_or_empty_ltcg_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    missing = _aux()
    missing.pop("ltcg_brackets")
    resp = _put(client, missing)
    assert resp.status_code == 422, resp.text
    assert "ltcg_brackets" in resp.json()["detail"]
    resp = _put(client, _aux(ltcg_brackets=[]))
    assert resp.status_code == 422, resp.text
    assert "ltcg_brackets" in resp.json()["detail"]


def test_stored_row_without_ltcg_brackets_refuses_to_compute() -> None:
    legacy = _stored_set({"ltcg_brackets": _aux()["ltcg_brackets"]})
    with pytest.raises(TaxBracketConfigError) as exc:
        to_engine_config(legacy)
    assert "ltcg_brackets" not in str(exc.value)  # niit etc. named first
    no_ltcg = _aux()
    no_ltcg.pop("ltcg_brackets")
    with pytest.raises(TaxBracketConfigError) as exc:
        to_engine_config(_stored_set(no_ltcg))
    assert "ltcg_brackets" in str(exc.value)


def test_auxiliary_from_json_does_not_default_missing_ltcg_to_empty() -> None:
    no_ltcg = _aux()
    no_ltcg.pop("ltcg_brackets")
    with pytest.raises(TaxBracketConfigError):
        _auxiliary_from_json(no_ltcg)
    with pytest.raises(TaxBracketConfigError):
        _auxiliary_from_json(_aux(ltcg_brackets=[]))


# ---- F-2: malformed ltcg rows and qbi.limit_rate name-and-refuse, no 500 ----


def test_find_auxiliary_problems_shape_checks_ltcg_rows() -> None:
    bad = [
        "not-an-object",
        {"lower_bound_cents": 0, "upper_bound_cents": None},  # no rate
        {"lower_bound_cents": 0, "rate": "0.15"},  # no upper_bound_cents key
        {"lower_bound_cents": 0, "upper_bound_cents": "4835000", "rate": "0.15"},
        {"lower_bound_cents": 0, "upper_bound_cents": None, "rate": "banana"},
    ]
    problems = find_auxiliary_problems(_aux(ltcg_brackets=bad))
    assert len(problems) >= 5
    assert all(p.startswith("ltcg_brackets") for p in problems)


def test_malformed_ltcg_row_is_config_error_not_pydantic_error() -> None:
    with pytest.raises(TaxBracketConfigError):
        _auxiliary_from_json(_aux(ltcg_brackets=[{"lower_bound_cents": 0}]))
    with pytest.raises(TaxBracketConfigError):
        _auxiliary_from_json(_aux(ltcg_brackets=["nope"]))


def test_put_malformed_ltcg_row_answers_422(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    resp = _put(client, _aux(ltcg_brackets=[{"lower_bound_cents": 0}]))
    assert resp.status_code == 422, resp.text
    assert "ltcg_brackets" in resp.json()["detail"]


def test_junk_qbi_limit_rate_is_config_error_not_invalid_operation() -> None:
    junk = _aux(qbi={"enabled": True, "limit_rate": "not-a-rate"})
    assert any(p.startswith("qbi.limit_rate") for p in find_auxiliary_problems(junk))
    with pytest.raises(TaxBracketConfigError):
        _auxiliary_from_json(junk)
    out_of_range = _aux(qbi={"limit_rate": "5"})
    assert any(p.startswith("qbi.limit_rate") for p in find_auxiliary_problems(out_of_range))


# ---- F-3: safe_harbor and quarterly_due_dates are every reader's keys ----


def test_find_auxiliary_problems_requires_safe_harbor_keys() -> None:
    missing = _aux()
    missing.pop("safe_harbor")
    assert any(p.startswith("safe_harbor") for p in find_auxiliary_problems(missing))
    partial = dict(_aux()["safe_harbor"])
    partial.pop("high_agi_prior_year_rate")
    problems = find_auxiliary_problems(_aux(safe_harbor=partial))
    assert any(p.startswith("safe_harbor.high_agi_prior_year_rate") for p in problems)
    bad_rate = dict(_aux()["safe_harbor"])
    bad_rate["current_year_rate"] = "soon"
    problems = find_auxiliary_problems(_aux(safe_harbor=bad_rate))
    assert any(p.startswith("safe_harbor.current_year_rate") for p in problems)


def test_find_auxiliary_problems_requires_quarterly_due_dates() -> None:
    missing = _aux()
    missing.pop("quarterly_due_dates")
    assert any(p.startswith("quarterly_due_dates") for p in find_auxiliary_problems(missing))
    problems = find_auxiliary_problems(_aux(quarterly_due_dates=["2026-04-15"]))
    assert any(p.startswith("quarterly_due_dates") for p in problems)
    problems = find_auxiliary_problems(
        _aux(quarterly_due_dates=["2026-04-15", "2026-06-15", "not-a-date", "2027-01-15"])
    )
    assert any(p.startswith("quarterly_due_dates") for p in problems)


class _PlanDb:
    """Answers the single read compute_quarterly_for_plan makes before it
    touches the bracket config's safe_harbor / quarterly_due_dates."""

    async def get(self, model: Any, _pk: Any) -> Any:
        return SimpleNamespacePlanYear()


class SimpleNamespacePlanYear:
    id = uuid4()
    role = "plan"
    tax_year = 2026
    filing_status = "single"


async def _run_quarterly(monkeypatch: pytest.MonkeyPatch, aux: dict[str, Any]) -> Any:
    async def _resolve(*_args: Any, **_kwargs: Any) -> Any:
        return _stored_set(aux)

    monkeypatch.setattr(quarterly_service, "resolve_bracket_set", _resolve)
    return await quarterly_service.compute_quarterly_for_plan(
        _PlanDb(),
        workspace_id=uuid4(),
        actor_uc_uid="uc_fictional",
        plan_tax_year_id=uuid4(),
        payload=ComputeQuarterlyRequest(
            projected_current_year_tax_cents=1000000,
            prior_year_tax_cents=950000,
            prior_year_agi_cents=20000000,
        ),
    )


async def test_quarterly_refuses_stored_row_without_safe_harbor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aux = _aux()
    aux.pop("safe_harbor")
    with pytest.raises(TaxBracketConfigError) as exc:
        await _run_quarterly(monkeypatch, aux)
    assert "safe_harbor" in str(exc.value)


async def test_quarterly_refuses_stored_row_without_quarterly_due_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aux = _aux()
    aux.pop("quarterly_due_dates")
    with pytest.raises(TaxBracketConfigError) as exc:
        await _run_quarterly(monkeypatch, aux)
    assert "quarterly_due_dates" in str(exc.value)


def test_complete_payload_still_validates() -> None:
    validate_auxiliary_schedules(_aux())
    _auxiliary_from_json(_aux())


# ---- F-4: scenarios routes give 409 for a config error, not 422 ----


def _scenarios_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield object()

    app.dependency_overrides[get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


async def _config_error(*_args: Any, **_kwargs: Any) -> Any:
    raise TaxBracketConfigError(
        "auxiliary_schedules is incomplete; missing or invalid keys: niit"
    )


def test_scenario_route_config_error_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _scenarios_client(monkeypatch)
    monkeypatch.setattr(scenarios_api, "recompute", _config_error)
    resp = client.post(
        f"/api/v1/agents/clients/tax-years/{uuid4()}/scenario",
        headers=AUTH,
        json={"set_fields": {}, "delta_fields": {}},
    )
    assert resp.status_code == 409, resp.text
    assert "niit" in resp.json()["detail"]


def test_emr_sweep_route_config_error_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _scenarios_client(monkeypatch)
    monkeypatch.setattr(scenarios_api, "emr_sweep", _config_error)
    resp = client.post(
        f"/api/v1/agents/clients/tax-years/{uuid4()}/emr-sweep", headers=AUTH, json={}
    )
    assert resp.status_code == 409, resp.text
    assert "niit" in resp.json()["detail"]
