"""TPO-MA-2: PATCH /api/v1/tasks/{id} takes an enum status, not a free string.

TaskUpdateIn.status was ``str | None``: any string ("anything") sailed through
validation and was stored on the contract row. It is now the five-state enum
(open | in_progress | done | blocked | dismissed) and anything else is a 422.

No database, no network: the tenant DB dependency is a fake whose ``get``
answers None, so a request that passes body validation reaches the service
and answers 404 - that is the "accepted" signal here. The null-status tests
use a fake whose ``get`` answers with an EXISTING task row: an explicit
``null`` must be refused at the door (422), not written to the non-null
column (models/implementation.py:51), which was an IntegrityError and a 500.
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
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


def _existing_task() -> SimpleNamespace:
    """A stored contract row (all TaskOut fields) for the service to edit."""
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid4(),
        client_tax_year_id=uuid4(),
        client_strategy_id=None,
        title="Open the SEP",
        owner="advisor",
        amount_cents=5000,
        due_date=None,
        statutory_key=None,
        status="open",
        evidence_blob_key=None,
        evidence_uploaded_at=None,
        sort_order=0,
        note=None,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )


class _ExistingTaskDb:
    """Every lookup answers with the same existing row; flush/refresh no-ops."""

    def __init__(self) -> None:
        self.row = _existing_task()

    async def get(self, _model: Any, _pk: Any) -> Any:
        return self.row

    async def flush(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None


def _client_with_task(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, _ExistingTaskDb]:
    env(monkeypatch)
    app = create_app()
    db = _ExistingTaskDb()

    async def _override_tenant_db() -> Any:
        yield db

    app.dependency_overrides[tasks_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False), db


def test_explicit_null_status_refused_with_422_on_existing_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The status column is non-null (models/implementation.py:51): writing
    # null was an IntegrityError and a 500. Omit the field to leave the
    # status alone; an explicit null is a 422 at the door.
    client, db = _client_with_task(monkeypatch)
    resp = client.patch(
        f"/api/v1/tasks/{db.row.id}", headers=AUTH, json={"status": None}
    )
    assert resp.status_code == 422, resp.text
    assert "status" in str(resp.json()["detail"])
    assert db.row.status == "open"


def test_partial_patch_without_status_still_updates_existing_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = _client_with_task(monkeypatch)
    resp = client.patch(
        f"/api/v1/tasks/{db.row.id}", headers=AUTH, json={"title": "Renamed"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "Renamed"
    assert resp.json()["status"] == "open"
