"""TPO-TWICE-F1: concurrent appends to one audit chain must not fork it.

append_audit_event read the chain head and inserted the next link with no lock,
so two concurrent appends both read the same head and produced two links with
the same prev_hash (a fork). The fix takes a transaction-scoped advisory lock
on a key derived from the workspace (the chain scope) BEFORE the head read,
serializing appends per chain inside the caller's transaction.

Driven with a REAL Postgres (the TPO_TEST_DATABASE_URL fixture, same pattern as
tests/test_confirm_idempotency.py): two sessions append to the same chain at
the same time; the chain must end up a single linear chain (each link's
prev_hash = the previous link's hash) and verify_audit_chain must hold.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.session import bind_session_context
from app.models.tax_year import AuditJournal
from app.services.audit import append_audit_event, verify_audit_chain

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

WS = uuid4()


def _test_engine() -> Any:
    dsn = DSN or "postgresql://none/none"
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    return create_async_engine(dsn)


@pytest.fixture
async def session() -> AsyncSession:
    """One tenant session bound exactly like get_tenant_db binds it (same
    pattern as test_confirm_idempotency); wipes this run's rows first."""
    if not DSN:
        pytest.skip("TPO_TEST_DATABASE_URL not set")
    owner_dsn = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")
    if not owner_dsn:
        pytest.skip("TPO_TEST_OWNER_DATABASE_URL not set")
    if owner_dsn.startswith("postgresql://"):
        owner_dsn = "postgresql+asyncpg://" + owner_dsn[len("postgresql://"):]
    owner_engine = create_async_engine(owner_dsn)
    owner_session = async_sessionmaker(owner_engine, expire_on_commit=False)()
    try:
        await owner_session.execute(
            text(
                "INSERT INTO workspaces (id, name) VALUES (:id, :name) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": WS, "name": "Fictional Birch Tax Partners"},
        )
        await owner_session.execute(
            text("DELETE FROM audit_journal WHERE workspace_id = :ws"),
            {"ws": WS},
        )
        await owner_session.commit()
    finally:
        await owner_session.close()
        await owner_engine.dispose()
    engine = _test_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    session = factory()
    try:
        await bind_session_context(session, str(WS), "advisor-1")
        yield session
    finally:
        await session.close()
        await engine.dispose()


async def _append_once(index: int) -> None:
    """One append in its own session/transaction, as a request would do."""
    engine = _test_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as s:
        await bind_session_context(s, str(WS), "advisor-1")
        await append_audit_event(
            s,
            workspace_id=WS,
            actor_uc_uid=f"advisor-{index}",
            event_type="concurrent_append",
            aggregate_type="client_tax_year",
            aggregate_id=uuid4(),
            payload={"index": index},
        )
        await s.commit()
    await engine.dispose()


async def test_concurrent_appends_to_one_chain_stay_linear(
    session: AsyncSession,
) -> None:
    """Two appends racing on the same chain must leave ONE linear chain:
    every link's prev_hash equals the previous link's hash, and the chain
    verifies. On the old code both read the same head and the chain forks."""
    await asyncio.gather(_append_once(1), _append_once(2))
    await bind_session_context(session, str(WS), "advisor-1")
    rows = list(
        (
            await session.execute(
                select(AuditJournal)
                .where(AuditJournal.workspace_id == WS)
                .order_by(AuditJournal.created_at.asc(), AuditJournal.id.asc())
            )
        ).scalars()
    )
    assert len(rows) == 2
    assert rows[0].prev_hash is None
    assert rows[1].prev_hash == rows[0].hash
    assert await verify_audit_chain(session, WS)
