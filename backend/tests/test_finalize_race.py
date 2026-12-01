"""TPO-TWICE-F2: two concurrent finalizes must produce ONE finalize event.

finalize_plan's replay guard (finalized_at + prior plan_finalized event) was
check-then-act with no lock: two concurrent finalizes both read the
unfinalized row and both finalized, appending two events. The fix locks the
row being finalized (SELECT ... FOR UPDATE) before the check, in the same
transaction; the loser waits on the row lock, then sees the winner's
committed state and takes the existing replay path.

Driven with a REAL Postgres (the TPO_TEST_DATABASE_URL fixture, same pattern
as tests/test_confirm_idempotency.py): two sessions finalize the same plan
year at the same time; exactly ONE plan_finalized audit event must exist and
both callers must get the same finalized_at.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.session import bind_session_context
from app.models.client import Client
from app.models.tax_config import TaxBracketSet
from app.models.tax_year import AuditJournal, ClientTaxYear
from app.services import lifecycle as lifecycle_service

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

WS = uuid4()
CLIENT_ID = uuid4()
PLAN_TAX_YEAR_ID = uuid4()
BRACKET_SET_ID = uuid4()


def _test_engine() -> Any:
    dsn = DSN or "postgresql://none/none"
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    return create_async_engine(dsn)


@pytest.fixture
async def session() -> AsyncSession:
    """Seed + one tenant session bound exactly like get_tenant_db binds it
    (same pattern as test_confirm_idempotency)."""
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
        for table in ("audit_journal", "client_tax_year", "client"):
            await owner_session.execute(
                text(f"DELETE FROM {table} WHERE workspace_id = :ws"),  # noqa: S608
                {"ws": WS},
            )
        await owner_session.commit()
    finally:
        await owner_session.close()
        await owner_engine.dispose()
    engine = _test_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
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
        await owner_session.commit()
    finally:
        await owner_session.close()
        await owner_engine.dispose()
    session = factory()
    try:
        await bind_session_context(session, str(WS), "advisor-1")
        session.add(
            Client(
                id=CLIENT_ID,
                workspace_id=WS,
                display_name="Jordan Alvarez",
                filing_status_default="single",
            )
        )
        session.add(
            ClientTaxYear(
                id=PLAN_TAX_YEAR_ID,
                workspace_id=WS,
                client_id=CLIENT_ID,
                tax_year=2026,
                role="plan",
                filing_status="single",
            )
        )
        await session.commit()
        await bind_session_context(session, str(WS), "advisor-1")
        yield session
    finally:
        await session.close()
        await engine.dispose()


def _stub_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the bracket lookup at the service boundary (no bracket table row
    needed; same pattern as test_confirm_idempotency)."""

    def _bracket_set(tax_year: int) -> Any:
        return TaxBracketSet(
            id=BRACKET_SET_ID,
            workspace_id=None,
            tax_year=tax_year,
            jurisdiction="federal",
            filing_status="single",
            standard_deduction_cents=14_600_00,
            auxiliary_schedules={},
            rows=[],
        )

    async def _fake_resolve(db: Any, **_kw: Any) -> Any:
        return _bracket_set(2026)

    monkeypatch.setattr(lifecycle_service, "resolve_bracket_set", _fake_resolve)


async def test_concurrent_finalizes_write_one_event(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two finalizes racing on the same plan year must leave ONE
    plan_finalized audit event and the same finalized_at for both callers.
    On the old code both read the unfinalized row and both finalized."""
    _stub_brackets(monkeypatch)

    async def _finalize_committed() -> Any:
        engine = _test_engine()
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as s:
            await bind_session_context(s, str(WS), "advisor-1")
            plan = await lifecycle_service.finalize_plan(
                s,
                workspace_id=WS,
                actor_uc_uid="advisor-1",
                plan_tax_year_id=PLAN_TAX_YEAR_ID,
            )
            await s.commit()
        await engine.dispose()
        return plan

    first, second = await asyncio.gather(_finalize_committed(), _finalize_committed())
    assert first.id == second.id == PLAN_TAX_YEAR_ID
    assert first.finalized_at == second.finalized_at
    await bind_session_context(session, str(WS), "advisor-1")
    events = await session.scalar(
        select(func.count())
        .select_from(AuditJournal)
        .where(
            AuditJournal.event_type == "plan_finalized",
            AuditJournal.aggregate_id == PLAN_TAX_YEAR_ID,
        )
    )
    assert events == 1
