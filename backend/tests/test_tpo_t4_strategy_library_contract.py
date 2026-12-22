"""TPO-MA-BATCH-1 T4: PUT /api/v1/admin/strategy-library is a typed contract.

Review 5720 (codex-sol, P2): StrategyLibraryIn loop-assigns its declared
fields onto the library row (services/strategies.py:28), and the stored row
later feeds the ROI engine (services/strategies.py:80). Its savings_method
was a free string and applicability_rules an unrestricted dict, while
engines/strategy_roi.py knows exactly three savings methods and exactly two
rule names with fixed value types: a stored typo silently never fires (the
ROI ignores unknown rule names) or fails when an advisor adds the strategy.
Top-level extras were dropped without a word - the MA-1 hole.

The body must now answer 422 at the door: unknown savings_method, unknown or
wrongly-typed applicability rules (min_agi_cents a strict int, bool excluded;
requires_schedule_c a bool), and any extra top-level field. A valid body
reaches the (stubbed) service with the auth-derived workspace, not the body's.

No database, no network: upsert_strategy_library is stubbed at the API import
site, so the 422s prove the boundary refuses before any row is touched.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.strategies as strategies_api
from app.main import create_app
from tests.helpers.upload_harness import AUTH, WS, env


def _valid_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Backdoor Roth (fictional)",
        "category": "retirement",
        "description": "fictional strategy for the fixture",
        "client_facing_copy": "fictional copy for the fixture",
    }
    body.update(overrides)
    return body


def _row(payload: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uuid4(),
        workspace_id=UUID(WS),
        **payload.model_dump(),
    )


def _client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, list[dict[str, Any]]]:
    env(monkeypatch)
    app = create_app()
    calls: list[dict[str, Any]] = []

    async def _stub_upsert(
        _db: Any,
        *,
        workspace_id: UUID,
        actor_uc_uid: str,
        payload: Any,
        strategy_id: UUID | None = None,
    ) -> Any:
        calls.append(
            {
                "workspace_id": workspace_id,
                "actor_uc_uid": actor_uc_uid,
                "payload": payload,
                "strategy_id": strategy_id,
            }
        )
        return _row(payload)

    monkeypatch.setattr(strategies_api, "upsert_strategy_library", _stub_upsert)

    async def _override_tenant_db() -> Any:
        yield None

    app.dependency_overrides[strategies_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False), calls


def _put(client: TestClient, body: dict[str, Any]) -> Any:
    return client.put("/api/v1/admin/strategy-library", headers=AUTH, json=body)


def test_free_string_savings_method_refused_with_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, calls = _client(monkeypatch)
    resp = _put(client, _valid_body(savings_method="amount_x_whim"))
    assert resp.status_code == 422, resp.text
    assert calls == []


@pytest.mark.parametrize(
    "rules",
    [
        {"min_income_cents": 100},  # unknown rule: silently never fires
        {"min_agi_cents": "abc"},
        {"min_agi_cents": 1999.99},
        {"min_agi_cents": True},  # bool is not an int amount
        {"requires_schedule_c": "yes"},  # not a bool
    ],
)
def test_bad_applicability_rule_refused_with_422(
    monkeypatch: pytest.MonkeyPatch, rules: dict[str, Any]
) -> None:
    client, calls = _client(monkeypatch)
    resp = _put(client, _valid_body(applicability_rules=rules))
    assert resp.status_code == 422, resp.text
    assert calls == []


def test_extra_top_level_field_refused_with_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same MA-1 hole: a body workspace_id or an id from a GET round-trip was
    # dropped without a word.
    client, calls = _client(monkeypatch)
    resp = _put(client, _valid_body(workspace_id=str(uuid4())))
    assert resp.status_code == 422, resp.text
    assert calls == []


def test_valid_body_reaches_service_with_auth_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, calls = _client(monkeypatch)
    resp = _put(
        client,
        _valid_body(
            savings_method="manual",
            applicability_rules={"min_agi_cents": 100000, "requires_schedule_c": True},
        ),
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert calls[0]["workspace_id"] == UUID(WS)
    payload = calls[0]["payload"]
    assert payload.savings_method == "manual"
    assert payload.applicability_rules == {
        "min_agi_cents": 100000,
        "requires_schedule_c": True,
    }
