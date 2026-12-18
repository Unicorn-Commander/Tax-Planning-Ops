"""TPO-MA-2: PATCH /api/v1/tasks/{id} takes an enum status, not a free string.

TaskUpdateIn.status was ``str | None``: any string ("anything") sailed through
validation and was stored on the contract row. It is now the five-state enum
(open | in_progress | done | blocked | dismissed) and anything else is a 422.

No database, no network: the tenant DB dependency is a fake whose ``get``
answers None, so a request that passes body validation reaches the service
and answers 404 — that is the "accepted" signal here.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.tasks as tasks_api
from app.main import create_app
from tests.helpers.upload_harness import AUTH, env

VALID_STATUSES = ("open", "in_progress", "done", "blocked", "dismissed")


class _MissingTaskDb:
    """Answers every lookup as "no row": valid bodies 404, not 422."""

    async def get(self, _model: Any, _pk: Any) -> Any:
        return None


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield _MissingTaskDb()

    app.dependency_overrides[tasks_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def test_patch_refuses_free_string_status_with_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = client.patch(
        f"/api/v1/tasks/{uuid4()}", headers=AUTH, json={"status": "anything"}
    )
    assert resp.status_code == 422, resp.text
    assert "status" in str(resp.json()["detail"])


@pytest.mark.parametrize("status", VALID_STATUSES)
def test_each_enum_status_passes_body_validation(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    client = _client(monkeypatch)
    resp = client.patch(
        f"/api/v1/tasks/{uuid4()}", headers=AUTH, json={"status": status}
    )
    # Not a body error: it reaches the (fake) service and 404s on the row.
    assert resp.status_code == 404, resp.text


def test_explicit_null_status_still_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = client.patch(
        f"/api/v1/tasks/{uuid4()}", headers=AUTH, json={"status": None}
    )
    assert resp.status_code == 404, resp.text
