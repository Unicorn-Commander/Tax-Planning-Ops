"""TPO-LR-B: the three uncapped compute knobs are now bounded parameters.

horizon_years (client analysis), EMR-sweep ``steps`` and the matrix ``limit``
used to accept any integer, so one request could ask for an unbounded
multi-year projection, an unbounded sweep (one full engine recompute per
step) or an unbounded matrix build. All three are now declared with explicit
ranges (Query/Field ge/le): in range passes, out of range is a 422 — never a
silent clamp.

No database, no network: production app, tenant DB overridden, the service
behind each route stubbed to a canned result (the assertions are about
request validation, not the engines).
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.clients as clients_api
import app.api.matrix as matrix_api
import app.api.scenarios as scenarios_api
from app.db.session import get_tenant_db
from app.main import create_app
from tests.helpers.upload_harness import AUTH, env

TY = str(uuid4())


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)

    async def _analysis(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    async def _matrix(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"categories": [], "rows": [], "column_totals": [], "grand_total_cents": 0}

    async def _sweep(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "field": "wages_cents",
            "base_income_cents": 0,
            "points": [],
            "true_next_dollar_rate": "0.10",
            "nominal_marginal_rate": "0.10",
        }

    monkeypatch.setattr(clients_api, "get_client_analysis", _analysis)
    monkeypatch.setattr(matrix_api, "build_matrix", _matrix)
    monkeypatch.setattr(scenarios_api, "emr_sweep", _sweep)

    app = create_app()

    async def _override_tenant_db() -> Any:
        yield object()

    app.dependency_overrides[get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def test_horizon_years_in_range_passes(client: TestClient) -> None:
    resp = client.get(f"/api/v1/clients/tax-years/{TY}/analysis?horizon_years=5", headers=AUTH)
    assert resp.status_code == 200, resp.text


def test_horizon_years_out_of_range_is_422(client: TestClient) -> None:
    for bad in ("0", "-1", "21", "100000"):
        resp = client.get(
            f"/api/v1/clients/tax-years/{TY}/analysis?horizon_years={bad}", headers=AUTH
        )
        assert resp.status_code == 422, f"horizon_years={bad}: {resp.text}"


def test_emr_sweep_steps_in_range_passes(client: TestClient) -> None:
    resp = client.post(
        f"/api/v1/agents/clients/tax-years/{TY}/emr-sweep",
        json={"steps": 40},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text


def test_emr_sweep_steps_out_of_range_is_422(client: TestClient) -> None:
    for bad in (0, -5, 201, 10**9):
        resp = client.post(
            f"/api/v1/agents/clients/tax-years/{TY}/emr-sweep",
            json={"steps": bad},
            headers=AUTH,
        )
        assert resp.status_code == 422, f"steps={bad}: {resp.text}"


def test_matrix_limit_in_range_passes(client: TestClient) -> None:
    resp = client.get("/api/v1/agents/matrix?limit=50", headers=AUTH)
    assert resp.status_code == 200, resp.text


def test_matrix_limit_out_of_range_is_422(client: TestClient) -> None:
    for bad in ("0", "-1", "201", "999999"):
        resp = client.get(f"/api/v1/agents/matrix?limit={bad}", headers=AUTH)
        assert resp.status_code == 422, f"limit={bad}: {resp.text}"
