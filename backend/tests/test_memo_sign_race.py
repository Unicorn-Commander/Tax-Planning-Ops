"""TPO-TWICE-F3: two concurrent memo signs must produce ONE signature.

sign_memo's guard (status != draft) was check-then-act with no lock: two
concurrent signs both read the draft and both sealed it, appending two
memo.signed audit events. The fix locks the memo row (SELECT ... FOR UPDATE)
before the check, in the same transaction; the loser waits on the row lock,
then sees the winner's committed 'signed' status and takes the existing
"only a draft memo can be signed" path.

Driven with a REAL Postgres (the TPO_TEST_DATABASE_URL fixture, same pattern
as tests/test_confirm_idempotency.py): two sessions sign the same draft memo
at the same time; exactly ONE memo.signed audit event must exist and exactly
one sign call must succeed.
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
from app.models.memo import Memo
from app.models.tax_year import AuditJournal, ClientTaxYear
from app.services import memo as memo_service

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

WS = uuid4()
CLIENT_ID = uuid4()
TAX_YEAR_ID = uuid4()
MEMO_ID = uuid4()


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
        # RLS hides the workspace's own rows from the app role (the GUC is
        # unset), so the owner role (BYPASSRLS) does the wipe; memo has no
        # workspace_id column of its own, so wipe it by its tax year.
        await owner_session.execute(
            text(
                "DELETE FROM memo WHERE client_tax_year_id IN "
                "(SELECT id FROM client_tax_year WHERE workspace_id = :ws)"
            ),
            {"ws": WS},
        )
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
    # Seed client + tax year first (their own commit), then the memo in a
    # separate commit: the memo's FK to client_tax_year is checked against
    # committed state, and a single commit can fail on the FK before the
    # parent rows are visible to the constraint check.
    seed = factory()
    try:
        await bind_session_context(seed, str(WS), "advisor-1")
        seed.add(
            Client(
                id=CLIENT_ID,
                workspace_id=WS,
                display_name="Jordan Alvarez",
                filing_status_default="single",
            )
        )
        seed.add(
            ClientTaxYear(
                id=TAX_YEAR_ID,
                workspace_id=WS,
                client_id=CLIENT_ID,
                tax_year=2026,
                role="plan",
                filing_status="single",
            )
        )
        await seed.commit()
        await bind_session_context(seed, str(WS), "advisor-1")
        seed.add(
            Memo(
                id=MEMO_ID,
                workspace_id=WS,
                client_tax_year_id=TAX_YEAR_ID,
                strategist_run_id=None,
                version=1,
                body_md="## Memo\nConvert to Roth.",
                status="draft",
            )
        )
        await seed.commit()
    finally:
        await seed.close()
    session = factory()
    try:
        await bind_session_context(session, str(WS), "advisor-1")
        yield session
    finally:
        await session.close()
        await engine.dispose()


async def test_concurrent_signs_write_one_signature(
    session: AsyncSession,
) -> None:
    """Two signs racing on the same draft memo must leave exactly ONE
    memo.signed audit event and exactly one successful sign call. On the old
    code both read the draft and both sealed it (two events)."""

    async def _sign_committed() -> Any:
        engine = _test_engine()
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as s:
                await bind_session_context(s, str(WS), "advisor-1")
                memo = await memo_service.sign_memo(
                    s, workspace_id=WS, actor_uc_uid="advisor-1", memo_id=MEMO_ID
                )
                await s.commit()
            return memo
        except ValueError as exc:
            return exc

    results = await asyncio.gather(_sign_committed(), _sign_committed())
    signed = [r for r in results if not isinstance(r, ValueError)]
    refused = [r for r in results if isinstance(r, ValueError)]
    assert len(signed) == 1
    assert len(refused) == 1
    await bind_session_context(session, str(WS), "advisor-1")
    events = await session.scalar(
        select(func.count())
        .select_from(AuditJournal)
        .where(
            AuditJournal.event_type == "memo.signed",
            AuditJournal.aggregate_id == MEMO_ID,
        )
    )
    assert events == 1
    memo = await session.get(Memo, MEMO_ID)
    assert memo.status == "signed"
    assert memo.audit_event_id is not None
