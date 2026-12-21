"""TPO-MA-3: PATCH /api/v1/plans/{id}/assumptions allows only engine keys.

The assumptions dict was free-form: services/plans.py merged it into the
snapshot inputs and persisted it verbatim, so arbitrary keys ("bogus") landed
in the TaxSituationSnapshot JSONB and in the audit payload. The request schema
now allowlists the projection engine's integer fields (Form1040Inputs) plus
their *_delta_cents delta forms; anything else is a 422 before anything
persists. Filing status is owned by the plan year, so both it and its delta
form are refused too (they could only ever fail later with a 500).

No database, no network: the tenant DB dependency is a fake whose ``get``
answers None, so a request that passes body validation reaches the service
and answers 404 — that is the "accepted" signal here.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.plans as plans_api
from app.engines.form1040 import Form1040Inputs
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


def test_unknown_key_refused_with_422(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    resp = _patch(client, {"bogus_key": 123})
    assert resp.status_code == 422, resp.text
    assert "bogus_key" in str(resp.json()["detail"])


def test_delta_form_of_unknown_key_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # taxable_income is NOT an engine input field (the engine computes it),
    # so its delta form is not an engine key either.
    client = _client(monkeypatch)
    resp = _patch(client, {"taxable_income_delta_cents": 5})
    assert resp.status_code == 422, resp.text


def test_engine_key_and_delta_form_pass_body_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = _patch(
        client,
        {"wages_cents": 1000000, "wages_cents_delta_cents": 50000},
    )
    # Not a body error: it reaches the (fake) service and 404s on the row.
    assert resp.status_code == 404, resp.text


def test_filing_status_absolute_refused_with_422(monkeypatch: pytest.MonkeyPatch) -> None:
    # Filing status is owned by the plan year: the bracket set resolves from
    # plan_year.filing_status (services/plans.py) and the engine raises on a
    # mismatched input (engines/form1040.py:183), so an absolute status in the
    # body can only ever 500. It must be refused at the door.
    client = _client(monkeypatch)
    resp = _patch(client, {"filing_status": "mfj"})
    assert resp.status_code == 422, resp.text
    assert "filing_status" in str(resp.json()["detail"])


def test_filing_status_delta_refused_with_422(monkeypatch: pytest.MonkeyPatch) -> None:
    # int("single") in _merge_assumptions (services/plans.py:68) was a 500.
    client = _client(monkeypatch)
    resp = _patch(client, {"filing_status_delta_cents": 5})
    assert resp.status_code == 422, resp.text
    assert "filing_status_delta_cents" in str(resp.json()["detail"])


def test_allowlist_tracks_engine_fields() -> None:
    # Guard the allowlist against engine drift: every INTEGER engine field and
    # its *_delta_cents form must be admissible; non-integer fields (there is
    # only one today: filing_status, owned by the plan) must be refused in
    # both forms. (Imported here so the bug tests above still run — and fail —
    # on a pre-fix tree.)
    from typing import get_args

    from app.schemas.plans import ALLOWED_ASSUMPTION_KEYS

    def _is_int(annotation: Any) -> bool:
        return annotation is int or {a for a in get_args(annotation) if a is not type(None)} == {
            int
        }

    for name, field in Form1040Inputs.model_fields.items():
        if _is_int(field.annotation):
            assert name in ALLOWED_ASSUMPTION_KEYS
            assert f"{name}_delta_cents" in ALLOWED_ASSUMPTION_KEYS
        else:
            assert name not in ALLOWED_ASSUMPTION_KEYS
            assert f"{name}_delta_cents" not in ALLOWED_ASSUMPTION_KEYS
