"""TPO-TWICE-F4: two concurrent return-confirms must write ONE snapshot.

confirm_return's replay guard (extraction_status == "confirmed" + prior
return_confirmed event) was check-then-act with no lock: two concurrent
confirms both read the unconfirmed row and both wrote a
TaxSituationSnapshot + a return_confirmed audit event. The fix locks the
extracted return row (SELECT ... FOR UPDATE) before the check, in the same
transaction; the loser waits on the row lock, then sees the winner's
committed state and takes the existing replay path.

Driven with a REAL Postgres (the TPO_TEST_DATABASE_URL fixture, same pattern
as tests/test_confirm_idempotency.py): two sessions confirm the same return
at the same time; exactly ONE snapshot and ONE return_confirmed event must
exist. The engine and the bracket lookup are stubbed at the service boundary
(no LLM, no network).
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
from app.models.tax_year import (
    AuditJournal,
    ClientTaxYear,
    ExtractedField,
    ExtractedReturn,
    TaxSituationSnapshot,
)
from app.services import extraction as extraction_service

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

WS = uuid4()
CLIENT_ID = uuid4()
TAX_YEAR_ID = uuid4()
EXTRACTED_ID = uuid4()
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
        await owner_session.execute(
            text("DELETE FROM extracted_field WHERE extracted_return_id = :id"),
            {"id": EXTRACTED_ID},
        )
        for table in (
            "tax_situation_snapshot",
            "audit_journal",
            "extracted_return",
            "client_tax_year",
            "client",
        ):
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
                id=TAX_YEAR_ID,
                workspace_id=WS,
                client_id=CLIENT_ID,
                tax_year=2025,
                role="base",
                filing_status="single",
            )
        )
        session.add(
            ExtractedReturn(
                id=EXTRACTED_ID,
                workspace_id=WS,
                client_tax_year_id=TAX_YEAR_ID,
                source_blob_key="fictional/blob.pdf",
                form_type="1040",
                extraction_status="needs_review",
            )
        )
        session.add(
            ExtractedField(
                id=uuid4(),
                extracted_return_id=EXTRACTED_ID,
                field_key="wages_cents",
                value_cents=5_000_000,
                status="auto",
            )
        )
        await session.commit()
        await bind_session_context(session, str(WS), "advisor-1")
        yield session
    finally:
        await session.close()
        await engine.dispose()


def _stub_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the engine + bracket lookup at the service boundary (same pattern
    as test_confirm_idempotency)."""

    from decimal import Decimal as _Decimal

    from app.engines.form1040 import Form1040Result, ReconciliationItem

    def _result() -> Any:
        return Form1040Result(
            total_income_cents=5_000_000,
            agi_cents=4_000_000,
            deduction_cents=1_000_000,
            qbi_deduction_cents=0,
            taxable_income_cents=3_000_000,
            ordinary_tax_cents=700_000,
            preferential_tax_cents=0,
            niit_cents=0,
            additional_medicare_cents=0,
            nonrefundable_credits_cents=0,
            total_tax_cents=700_000,
            marginal_rate=_Decimal("0.24"),
            effective_rate=_Decimal("0.14"),
            balance_due_cents=700_000,
            reconciliation=[
                ReconciliationItem(
                    field="fictional",
                    computed_cents=0,
                    reported_cents=0,
                    delta_cents=0,
                    within_tolerance=True,
                )
            ],
            other_taxes={},
        )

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
        return _bracket_set(2025)

    monkeypatch.setattr(extraction_service, "resolve_bracket_set", _fake_resolve)
    monkeypatch.setattr(extraction_service, "to_engine_config", lambda _bs: object())
    monkeypatch.setattr(
        extraction_service, "calculate_form1040", lambda _inputs, _config: _result()
    )


async def test_concurrent_confirms_write_one_snapshot_one_event(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two confirms racing on the same return must leave exactly ONE snapshot
    and ONE return_confirmed audit event. On the old code both read the
    unconfirmed row and both wrote a snapshot + event."""
    _stub_engine(monkeypatch)

    async def _confirm_committed() -> Any:
        engine = _test_engine()
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as s:
            await bind_session_context(s, str(WS), "advisor-1")
            snapshot = await extraction_service.confirm_return(
                s,
                workspace_id=WS,
                actor_uc_uid="advisor-1",
                extracted_return_id=EXTRACTED_ID,
            )
            await s.commit()
        await engine.dispose()
        return snapshot

    first, second = await asyncio.gather(_confirm_committed(), _confirm_committed())
    assert first.id == second.id
    await bind_session_context(session, str(WS), "advisor-1")
    snapshots = await session.scalar(
        select(func.count())
        .select_from(TaxSituationSnapshot)
        .where(TaxSituationSnapshot.client_tax_year_id == TAX_YEAR_ID)
    )
    assert snapshots == 1
    events = await session.scalar(
        select(func.count())
        .select_from(AuditJournal)
        .where(
            AuditJournal.event_type == "return_confirmed",
            AuditJournal.aggregate_id == EXTRACTED_ID,
        )
    )
    assert events == 1
    extracted = await session.get(ExtractedReturn, EXTRACTED_ID)
    assert extracted.extraction_status == "confirmed"
