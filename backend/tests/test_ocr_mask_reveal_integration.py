"""TPO-OCR-MASK-1 B-6 (review 4621): the reveal audit row on a REAL database.

The DB-less detail tests stub ``get_extracted_return``, ``append_audit_event``
and the uploader lookup, so the real uploader query (the earliest
``return_document_uploaded`` row) and the real hash-chained audit append never
run there. This integration test drives the PRODUCTION detail-route handler
(``app.api.returns.get_return``) against a real tenant session (same pattern as
tests/test_confirm_idempotency.py) and asserts:

  * the real uploader query admits the uploader (reveal works without admin);
  * ``reveal=full`` writes EXACTLY ONE ``extracted_return_pii_revealed`` row;
  * its ``prev_hash`` links to the head of the workspace chain (and its own
    ``hash`` recomputes with ``compute_audit_hash``);
  * its payload names the revealed fields and contains NO value (the fictional
    fixture SSN/EIN appear nowhere in it).

Skipped without TPO_TEST_DATABASE_URL / TPO_TEST_OWNER_DATABASE_URL, like every
``-m integration`` test. Fixture identifiers are fictional (900-00-1234 is an
ITIN-range test value).
"""
from __future__ import annotations

import json
import os
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.returns import get_return
from app.db.session import bind_session_context
from app.models.client import Client
from app.models.tax_year import AuditJournal, ClientTaxYear, ExtractedField, ExtractedReturn
from app.schemas.auth import AuthContext
from app.services.audit import append_audit_event, compute_audit_hash

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")
OWNER_DSN = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")

WS = uuid4()
CLIENT_ID = uuid4()
TAX_YEAR_ID = uuid4()
EXTRACTED_ID = uuid4()
FIELD_ID = uuid4()
UPLOADER = "mask-reveal-uploader"

FAKE_SSN = "900-00-1234"  # ITIN range, fictional
FAKE_SSN_BARE = "900001234"


def _async(dsn: str) -> str:
    return "postgresql+asyncpg://" + dsn[len("postgresql://"):] if dsn.startswith("postgresql://") else dsn


@pytest.fixture
async def session() -> Any:
    if not DSN or not OWNER_DSN:
        pytest.skip("TPO_TEST_DATABASE_URL / TPO_TEST_OWNER_DATABASE_URL not set")
    owner_engine = create_async_engine(_async(OWNER_DSN))
    owner = async_sessionmaker(owner_engine, expire_on_commit=False)()
    try:
        await owner.execute(
            text("DELETE FROM extracted_field WHERE extracted_return_id = :id"),
            {"id": EXTRACTED_ID},
        )
        for table in ("audit_journal", "extracted_return", "client_tax_year", "client"):
            await owner.execute(
                text(f"DELETE FROM {table} WHERE workspace_id = :ws"),  # noqa: S608
                {"ws": WS},
            )
        await owner.execute(
            text("INSERT INTO workspaces (id, name) VALUES (:id, :name) "
                 "ON CONFLICT (id) DO NOTHING"),
            {"id": WS, "name": "Fictional Mask Partners"},
        )
        await owner.commit()
    finally:
        await owner.close()
        await owner_engine.dispose()

    engine = create_async_engine(_async(DSN))
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    sess = factory()
    try:
        await bind_session_context(sess, str(WS), UPLOADER)
        sess.add(
            Client(
                id=CLIENT_ID,
                workspace_id=WS,
                display_name="Fictional Mask Client",
                filing_status_default="single",
            )
        )
        sess.add(
            ClientTaxYear(
                id=TAX_YEAR_ID,
                workspace_id=WS,
                client_id=CLIENT_ID,
                tax_year=2025,
                role="base",
                filing_status="single",
            )
        )
        sess.add(
            ExtractedReturn(
                id=EXTRACTED_ID,
                workspace_id=WS,
                client_tax_year_id=TAX_YEAR_ID,
                source_blob_key="fictional/blob.pdf",
                form_type="1040",
                extraction_status="needs_review",
                extraction_raw={
                    "ssn": FAKE_SSN,
                    "taxpayer": {"tin": FAKE_SSN_BARE},
                    "fields": [{"field_key": "f1040.line1z_wages", "value_cents": 5000000}],
                },
            )
        )
        sess.add(
            ExtractedField(
                id=FIELD_ID,
                extracted_return_id=EXTRACTED_ID,
                field_key="ssn",
                value_text=FAKE_SSN,
                confidence=0.8,
                status="auto",
            )
        )
        await sess.commit()
        # The upload writes its audit event through the REAL append: this is
        # the row the production uploader query must find.
        await bind_session_context(sess, str(WS), UPLOADER)
        await append_audit_event(
            sess,
            workspace_id=WS,
            actor_uc_uid=UPLOADER,
            event_type="return_document_uploaded",
            aggregate_type="extracted_return",
            aggregate_id=EXTRACTED_ID,
            payload={"blob_key": "fictional/blob.pdf", "content_hash": "0" * 64},
        )
        await sess.commit()
        await bind_session_context(sess, str(WS), UPLOADER)
        yield sess
    finally:
        await sess.close()
        await engine.dispose()


def _ctx(uc_uid: str, scopes: set[str]) -> AuthContext:
    return AuthContext(
        claims={},
        uc_uid=uc_uid,
        workspace_id=WS,
        authorized_workspace_ids={WS},
        scopes=scopes,
    )


async def _count(session: AsyncSession, event_type: str) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(AuditJournal)
        .where(
            AuditJournal.workspace_id == WS,
            AuditJournal.event_type == event_type,
        )
    )


async def test_reveal_full_writes_one_linked_value_free_audit_row(
    session: AsyncSession,
) -> None:
    # masked read first: the REAL uploader query admits the uploader, and a
    # masked read reveals nothing, so it writes no audit row.
    masked = await get_return(
        EXTRACTED_ID, reveal="masked", ctx=_ctx(UPLOADER, {"taxplan:advisor"}), db=session
    )
    await session.commit()
    assert masked["extraction_raw"]["ssn"] == "***-**-1234"  # masked even for the uploader
    assert await _count(session, "extracted_return_pii_revealed") == 0

    await bind_session_context(session, str(WS), UPLOADER)
    await get_return(
        EXTRACTED_ID, reveal="full", ctx=_ctx(UPLOADER, {"taxplan:advisor"}), db=session
    )
    await session.commit()

    await bind_session_context(session, str(WS), UPLOADER)
    assert await _count(session, "extracted_return_pii_revealed") == 1
    rows = list(
        (
            await session.scalars(
                select(AuditJournal)
                .where(AuditJournal.workspace_id == WS)
                .order_by(AuditJournal.created_at.asc(), AuditJournal.id.asc())
            )
        ).all()
    )
    upload_row = next(r for r in rows if r.event_type == "return_document_uploaded")
    reveal_rows = [r for r in rows if r.event_type == "extracted_return_pii_revealed"]
    assert len(reveal_rows) == 1
    reveal = reveal_rows[0]
    # the chain link: this workspace's chain is exactly upload -> reveal
    assert reveal.prev_hash == upload_row.hash
    assert compute_audit_hash(
        reveal.prev_hash,
        event_type=reveal.event_type,
        actor_uc_uid=reveal.actor_uc_uid,
        aggregate_type=reveal.aggregate_type,
        aggregate_id=reveal.aggregate_id,
        created_at=reveal.created_at,
        payload=reveal.payload,
    ) == reveal.hash
    # names only, NEVER values
    assert reveal.actor_uc_uid == UPLOADER
    assert reveal.aggregate_type == "extracted_return"
    assert UUID(str(reveal.aggregate_id)) == EXTRACTED_ID
    revealed = reveal.payload["revealed_fields"]
    assert "ssn" in revealed
    assert "taxpayer.tin" in revealed
    blob = json.dumps(reveal.payload)
    assert FAKE_SSN not in blob
    assert FAKE_SSN_BARE not in blob


async def test_second_advisor_reveal_full_is_refused_and_writes_nothing(
    session: AsyncSession,
) -> None:
    """The real uploader query keeps a second advisor out: 403, no audit row."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await get_return(
            EXTRACTED_ID,
            reveal="full",
            ctx=_ctx("mask-second-advisor", {"taxplan:advisor"}),
            db=session,
        )
    assert exc.value.status_code == 403
    await session.rollback()
    await bind_session_context(session, str(WS), "mask-second-advisor")
    assert await _count(session, "extracted_return_pii_revealed") == 0
