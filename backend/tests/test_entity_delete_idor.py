"""TPO-F87-IDOR: entity delete must verify the entity belongs to the
tax year in the URL path. An entity from a different tax year is
refused (404) even if the caller can see it via RLS.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest

from app.models.entity import BusinessEntity
from app.services import entities as entity_service


class _FakeSession:
    def __init__(self, entities: dict[UUID, BusinessEntity]) -> None:
        self._entities = entities
        self.deleted: list[BusinessEntity] = []
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def get(self, model: Any, pk: Any) -> Any:
        if model is BusinessEntity:
            return self._entities.get(pk)
        return None

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    async def flush(self) -> None:
        return None

    async def scalar(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        return None

    async def execute(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        # pg_advisory_xact_lock (TPO-TWICE-F1) and other raw-SQL calls are
        # no-ops here; the head-read select is answered with an empty scalars.
        class _Result:
            def scalars(self) -> Any:
                class _S:
                    def all(self) -> list[Any]:
                        return []

                return _S()

        return _Result()


def _entity(client_tax_year_id: UUID) -> BusinessEntity:
    return BusinessEntity(
        id=uuid4(),
        workspace_id=uuid4(),
        client_tax_year_id=client_tax_year_id,
        kind="schedule_c",
        name="Test LLC",
        amount_cents=100_000,
    )


@pytest.mark.asyncio
async def test_delete_entity_matching_tax_year_succeeds() -> None:
    """An entity whose client_tax_year_id matches the URL path is deleted."""
    ty_id = uuid4()
    entity = _entity(ty_id)
    db = _FakeSession({entity.id: entity})

    await entity_service.delete_entity(
        db,
        workspace_id=entity.workspace_id,
        actor_uc_uid="advisor-1",
        entity_id=entity.id,
        client_tax_year_id=ty_id,
    )
    assert len(db.deleted) == 1
    assert db.deleted[0].id == entity.id


@pytest.mark.asyncio
async def test_delete_entity_wrong_tax_year_refused() -> None:
    """An entity whose client_tax_year_id does NOT match the URL path is
    refused (LookupError → 404)."""
    entity_ty = uuid4()
    url_ty = uuid4()
    entity = _entity(entity_ty)
    db = _FakeSession({entity.id: entity})

    with pytest.raises(LookupError, match="not found"):
        await entity_service.delete_entity(
            db,
            workspace_id=entity.workspace_id,
            actor_uc_uid="advisor-1",
            entity_id=entity.id,
            client_tax_year_id=url_ty,
        )
    assert len(db.deleted) == 0


@pytest.mark.asyncio
async def test_delete_entity_missing_refused() -> None:
    """A nonexistent entity is refused (LookupError → 404)."""
    db = _FakeSession({})
    with pytest.raises(LookupError, match="not found"):
        await entity_service.delete_entity(
            db,
            workspace_id=uuid4(),
            actor_uc_uid="advisor-1",
            entity_id=uuid4(),
            client_tax_year_id=uuid4(),
        )
    assert len(db.deleted) == 0
