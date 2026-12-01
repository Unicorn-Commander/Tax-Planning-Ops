"""TPO-F92-CONFIRM: confirm / finalize / strategist-run are idempotent.

A double-click (or a retried request on a fresh session) must produce ONE
effect, not two: confirm_return must not write a second snapshot or a second
"return_confirmed" audit event, finalize_plan must not re-stamp finalized_at
or append a second "plan_finalized" event, and persist_strategist_run must
not spawn a second StrategistRun row for the same computation.

confirm_return and finalize_plan are driven with a REAL Postgres (the
TPO_TEST_DATABASE_URL fixture, same pattern as tests/test_fk1_foreign_parent.py)
so the audit-chain and RLS behavior is the production one; the engine and the
bracket lookup are stubbed at the service boundary (no LLM, no network).
persist_strategist_run is driven DB-less with the same fake-session pattern as
tests/test_memo.py (generate_strategist_memo monkeypatched).
"""
from __future__ import annotations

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
from app.services import lifecycle as lifecycle_service
from app.services import memo as memo_service

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

WS = uuid4()
CLIENT_ID = uuid4()
TAX_YEAR_ID = uuid4()
EXTRACTED_ID = uuid4()
SNAPSHOT_ID = uuid4()
BRACKET_SET_ID = uuid4()
PLAN_TAX_YEAR_ID = uuid4()


def _test_engine() -> Any:
    dsn = DSN or "postgresql://none/none"
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    return create_async_engine(dsn)


@pytest.fixture
async def session() -> AsyncSession:
    """Seed + one tenant session bound exactly like get_tenant_db binds it
    (same pattern as test_fk1_foreign_parent)."""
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
    owner_dsn = os.environ.get("TPO_TEST_OWNER_DATABASE_URL") or "postgresql://none/none"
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
    """Stub the engine + bracket lookup at the service boundary: confirm
    needs a TaxConfig and a calculation result, neither of which needs a real
    bracket table row."""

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


def _count(session: AsyncSession, model: Any, **where: Any) -> Any:
    stmt = select(func.count()).select_from(model)
    for key, value in where.items():
        stmt = stmt.where(getattr(model, key) == value)
    return stmt


async def test_confirm_return_twice_writes_one_snapshot_one_event(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two confirms (the second on a fresh session, as a retry would be) must
    leave exactly ONE snapshot and ONE return_confirmed audit event."""
    _stub_engine(monkeypatch)
    first = await extraction_service.confirm_return(
        session,
        workspace_id=WS,
        actor_uc_uid="advisor-1",
        extracted_return_id=EXTRACTED_ID,
    )
    await session.commit()

    engine = _test_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as retry_session:
        await bind_session_context(retry_session, str(WS), "advisor-1")
        second = await extraction_service.confirm_return(
            retry_session,
            workspace_id=WS,
            actor_uc_uid="advisor-1",
            extracted_return_id=EXTRACTED_ID,
        )
        await retry_session.commit()
    await engine.dispose()

    assert second.id == first.id
    await bind_session_context(session, str(WS), "advisor-1")
    snapshots = await session.scalar(
        _count(session, TaxSituationSnapshot, client_tax_year_id=TAX_YEAR_ID)
    )
    assert snapshots == 1
    events = await session.scalar(
        _count(
            session,
            AuditJournal,
            event_type="return_confirmed",
            aggregate_id=EXTRACTED_ID,
        )
    )
    assert events == 1
    extracted = await session.get(ExtractedReturn, EXTRACTED_ID)
    assert extracted.extraction_status == "confirmed"


async def test_finalize_plan_twice_writes_one_event(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two finalizes (second on a fresh session) must leave ONE
    plan_finalized audit event and the same finalized_at."""
    _stub_engine(monkeypatch)
    await bind_session_context(session, str(WS), "advisor-1")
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

    first = await lifecycle_service.finalize_plan(
        session,
        workspace_id=WS,
        actor_uc_uid="advisor-1",
        plan_tax_year_id=PLAN_TAX_YEAR_ID,
    )
    first_finalized_at = first.finalized_at
    await session.commit()

    engine = _test_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as retry_session:
        await bind_session_context(retry_session, str(WS), "advisor-1")
        second = await lifecycle_service.finalize_plan(
            retry_session,
            workspace_id=WS,
            actor_uc_uid="advisor-1",
            plan_tax_year_id=PLAN_TAX_YEAR_ID,
        )
        await retry_session.commit()
    await engine.dispose()

    assert second.id == first.id
    assert second.finalized_at == first_finalized_at
    await bind_session_context(session, str(WS), "advisor-1")
    events = await session.scalar(
        _count(
            session,
            AuditJournal,
            event_type="plan_finalized",
            aggregate_id=PLAN_TAX_YEAR_ID,
        )
    )
    assert events == 1


# --------------------------------------------------------------------------- #
# persist_strategist_run: DB-less, same fake-session pattern as test_memo.py
# --------------------------------------------------------------------------- #
class _FakeSession:
    """Answers scalar/get/execute from a small in-memory table; records add."""

    def __init__(self) -> None:
        self._runs: list[Any] = []
        self._memos: list[Any] = []
        self._snapshots: list[Any] = []
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if obj.__class__.__name__ == "StrategistRun":
            self._runs.append(obj)
        elif obj.__class__.__name__ == "Memo":
            self._memos.append(obj)
        elif obj.__class__.__name__ == "TaxSituationSnapshot":
            self._snapshots.append(obj)

    async def flush(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    async def scalar(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        entity = stmt.column_descriptions[0]["entity"]
        if entity is memo_service.StrategistRun:
            return self._runs[-1] if self._runs else None
        if entity is memo_service.Memo:
            return self._memos[-1] if self._memos else None
        if entity is memo_service.TaxSituationSnapshot:
            return self._snapshots[-1].id if self._snapshots else None
        return None

    async def get(self, model: Any, pk: Any) -> Any:
        return None

    async def execute(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        result: Any = {}

        def scalars() -> Any:
            class _S:
                def all(self) -> list[Any]:
                    return []

            return _S()

        result.scalars = scalars
        return result


def _run_result(memo_text: str | None) -> dict[str, Any]:
    from decimal import Decimal

    return {
        "client_tax_year_id": "fictional",
        "client_name": "Jordan Alvarez",
        "tax_year": 2026,
        "current_total_tax_cents": 5_000_000,
        "marginal_rate": Decimal("0.32"),
        "findings": [
            {"title": "Roth fill", "impact_kind": "savings", "estimated_impact_cents": 120_000}
        ],
        "total_savings_identified_cents": 120_000,
        "memo": memo_text,
        "memo_available": memo_text is not None,
        "has_profile": True,
        "objectives_summary": "minimize current-year tax",
        "trajectory": {"available": False},
        "disclaimer": "Advisor working memo.",
    }


def _patch_strategist(monkeypatch: pytest.MonkeyPatch, memo_text: str | None) -> None:
    async def _fake(*_a: Any, **_k: Any) -> dict[str, Any]:
        return _run_result(memo_text)

    monkeypatch.setattr(memo_service, "generate_strategist_memo", _fake)


@pytest.mark.asyncio
async def test_strategist_run_replay_same_snapshot_same_hash_one_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two runs against the same snapshot with identical engine output must
    leave ONE StrategistRun row (the second call returns the first)."""
    _patch_strategist(monkeypatch, "engine narrative")
    db = _FakeSession()
    from app.models.tax_year import TaxSituationSnapshot as _Snap

    db.add(_Snap(id=uuid4(), workspace_id=uuid4(), client_tax_year_id=uuid4(),
                 inputs={}, bracket_set_id=uuid4(), total_income_cents=1,
                 agi_cents=1, taxable_income_cents=1, total_tax_cents=1,
                 marginal_rate=0.1, effective_rate=0.1))
    ws, ty = uuid4(), uuid4()
    first = await memo_service.persist_strategist_run(
        db, workspace_id=ws, actor_uc_uid="advisor-1", tax_year_id=ty, settings=object()
    )
    second = await memo_service.persist_strategist_run(
        db, workspace_id=ws, actor_uc_uid="advisor-1", tax_year_id=ty, settings=object()
    )
    runs = [o for o in db.added if o.__class__.__name__ == "StrategistRun"]
    assert len(runs) == 1
    assert first.id == second.id == runs[0].id


@pytest.mark.asyncio
async def test_strategist_run_changed_output_writes_new_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose engine output CHANGED (different payload hash) is not a
    replay: it persists a new StrategistRun row."""
    calls = {"n": 0}

    async def _changing(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls["n"] += 1
        return _run_result(f"engine narrative v{calls['n']}")

    monkeypatch.setattr(memo_service, "generate_strategist_memo", _changing)
    db = _FakeSession()
    from app.models.tax_year import TaxSituationSnapshot as _Snap

    db.add(_Snap(id=uuid4(), workspace_id=uuid4(), client_tax_year_id=uuid4(),
                 inputs={}, bracket_set_id=uuid4(), total_income_cents=1,
                 agi_cents=1, taxable_income_cents=1, total_tax_cents=1,
                 marginal_rate=0.1, effective_rate=0.1))
    ws, ty = uuid4(), uuid4()
    first = await memo_service.persist_strategist_run(
        db, workspace_id=ws, actor_uc_uid="advisor-1", tax_year_id=ty, settings=object()
    )
    second = await memo_service.persist_strategist_run(
        db, workspace_id=ws, actor_uc_uid="advisor-1", tax_year_id=ty, settings=object()
    )
    runs = [o for o in db.added if o.__class__.__name__ == "StrategistRun"]
    assert len(runs) == 2
    assert first.id != second.id
