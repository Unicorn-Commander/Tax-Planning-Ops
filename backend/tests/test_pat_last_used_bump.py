"""TPO-TX-P3-1: a PAT last_used_at bump failure is contained and logged.

When the bump's UPDATE fails, the old code (app/security/pat.py:385-399 and
app/core/auth.py:203-208) swallowed it with a bare `pass`: the transaction
was left aborted (25P02) and nothing was logged. The fix wraps the UPDATE in
a savepoint (the failure is contained to that statement; the session stays
usable for the caller's next statement) and turns each bare `pass` into ONE
warning naming the pat id prefix (first 8 chars) and the exception class --
never the token, never the exception text. Auth is unaffected by design: a
failing bump still lets the request through.

Unit half (no DB, same harness style as tests/test_pat.py): the bump raises
a DB error; the request must still authenticate, and the bump wrapper must
log exactly one warning with the class name. Integration half (a real
Postgres, the TPO_TEST_* pattern of tests/test_audit_chain_concurrency.py):
a GENUINE UPDATE failure (the row is locked by a concurrent transaction)
must leave the same session usable (no 25P02).

Red on main without the fix: the unit log test finds zero records (bare
pass) and the integration test's post-bump SELECT dies with 25P02 (the
aborted transaction).
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from app.core import auth as authmod
from app.core.config import Settings
from app.security.pat import PATRow, generate_secret, touch_last_used

BUMP_LOG_MARKER = "pat last_used_at bump failed"
FICTIVE_DB_ERROR_TEXT = "fictional db error text must never reach the log"
OWNER = "fictional-bump-owner"

DSN = os.environ.get("TPO_TEST_DATABASE_URL")
OWNER_DSN = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")


def _asyncpg_dsn(dsn: str | None) -> str | None:
    if not dsn:
        return None
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    return dsn


class _Session:
    """The bump's session: nothing to do, because the failing bump is
    patched to raise before any statement runs."""

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _StubVerifier:
    async def verify(self, token: str) -> dict[str, Any]:
        raise AssertionError("Keycloak verify must NOT run for a tpo_pat_ token")


async def _raise_db_error(session: Any, pat_id: UUID) -> None:
    """A DB-shaped failure of the bump's UPDATE (statement-level, no secret
    material). Its text is a marker the log assertions must NOT see."""
    raise OperationalError(
        "UPDATE personal_access_token SET last_used_at = now() WHERE id = :pat_id",
        {"pat_id": str(pat_id)},
        RuntimeError(FICTIVE_DB_ERROR_TEXT),
    )


def _pat() -> PATRow:
    return PATRow(
        id=uuid4(),
        owner_uc_uid=OWNER,
        name="fictional-laptop",
        secret_prefix="tpo_pat_f1c0",  # noqa: S106
        scopes=("taxplan:advisor",),
        workspace_scope=(uuid4(),),
        expires_at=None,
        created_at=datetime.now(UTC),
        last_used_at=None,
        revoked_at=None,
    )


def _make_middleware(monkeypatch: pytest.MonkeyPatch, pat_row: PATRow) -> Any:
    """The real middleware, real `_touch_pat_last_used`; the bump raises."""

    async def _find(session: Any, token: str) -> PATRow | None:
        return pat_row

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        return True

    async def _removed(keys: Any, workspace_id: UUID) -> bool:
        raise AssertionError("a PAT is fenced by is_workspace_member, not a second read")

    monkeypatch.setattr(authmod, "find_active_pat_by_token", _find)
    monkeypatch.setattr(authmod, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(authmod, "touch_last_used", _raise_db_error)
    monkeypatch.setattr(authmod, "is_workspace_member", _member)
    monkeypatch.setattr(authmod, "membership_is_removed", _removed)
    settings = Settings(ENTITLEMENT_CHECK_ENABLED=False, STANDALONE_MODE=False)
    return authmod.JWTAuthMiddleware(
        app=lambda *a: None, settings=settings, verifier=_StubVerifier()
    )


def _request(token: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/me",
            "raw_path": b"/api/v1/me",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "server": ("localhost", 8000),
            "scheme": "http",
            "state": {},
            "client": ("127.0.0.1", 1234),
        }
    )


def test_request_still_authenticates_when_bump_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) A failing bump never blocks auth: the PAT request goes through."""
    pat = _pat()
    mw = _make_middleware(monkeypatch, pat)
    captured: dict[str, Any] = {}

    async def call_next(req: Any) -> Response:
        captured["ctx"] = req.state.auth_context
        captured["via_pat"] = getattr(req.state, "auth_via_pat", False)
        return Response(status_code=200)

    resp = asyncio.run(mw.dispatch(_request(generate_secret()), call_next))
    assert resp.status_code == 200
    assert captured["ctx"].uc_uid == OWNER
    assert captured["ctx"].workspace_id == pat.workspace_scope[0]
    assert captured["via_pat"] is True


async def test_failed_bump_logs_exactly_one_warning_with_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """(b) One warning, naming the pat id prefix and the exception class
    only: never the token, never the exception text."""
    monkeypatch.setattr(authmod, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(authmod, "touch_last_used", _raise_db_error)
    pat_id = uuid4()

    with caplog.at_level(logging.WARNING, logger="tax_planning_ops.entitlement"):
        await authmod._touch_pat_last_used(pat_id)

    records = [r for r in caplog.records if BUMP_LOG_MARKER in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "OperationalError" in message
    assert str(pat_id)[:8] in message
    assert FICTIVE_DB_ERROR_TEXT not in message
    assert "tpo_pat_" not in message


@pytest.mark.integration
async def test_failed_bump_is_contained_and_session_stays_usable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(c) A genuine UPDATE failure (the row is locked by a concurrent
    transaction; a 100 ms lock_timeout -> 55P03, since in Postgres a
    lock_timeout of 0 means NO timeout) must not abort the session's
    transaction: a later statement on the SAME session still works (no
    25P02), and the failure is logged once with the exception class."""
    dsn = _asyncpg_dsn(DSN)
    owner_dsn = _asyncpg_dsn(OWNER_DSN)
    if not dsn or not owner_dsn:
        pytest.skip("TPO_TEST_DATABASE_URL / TPO_TEST_OWNER_DATABASE_URL not set")

    pat_id = uuid4()
    engine = create_async_engine(dsn)
    locker_engine = create_async_engine(owner_dsn)
    locker_factory = async_sessionmaker(locker_engine, expire_on_commit=False)
    locker = locker_factory()
    try:
        async with locker_factory() as writer:
            await writer.execute(
                text(
                    """
                    INSERT INTO personal_access_token (
                        id, owner_uc_uid, name, secret_hash, secret_prefix, scopes
                    ) VALUES (
                        :id, :uid, :name, :hash, :prefix, :scopes
                    )
                    """
                ),
                {
                    "id": str(pat_id),
                    "uid": OWNER,
                    "name": "fictional-bump-token",
                    "hash": b"\x00" * 32,
                    "prefix": "tpo_pat_fict",
                    "scopes": ["taxplan:advisor"],
                },
            )
            await writer.commit()
        # Hold a row lock on the bump's row in a separate, still-open
        # transaction, so the bump's UPDATE really fails instead of waiting.
        await locker.execute(
            text("SELECT id FROM personal_access_token WHERE id = :id FOR UPDATE"),
            {"id": str(pat_id)},
        )

        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        with caplog.at_level(logging.WARNING, logger="tax_planning_ops.pat"):
            async with factory() as session:
                # The lock is held longer than this: the UPDATE must give up
                # with 55P03 (lock_not_available) instead of succeeding.
                await session.execute(text("SET lock_timeout = 100"))
                await touch_last_used(session, pat_id)  # the UPDATE fails here
                # The session must still be usable: no aborted transaction.
                row = (await session.execute(text("SELECT 1 AS n"))).one()
                assert row.n == 1
                await session.rollback()

        records = [r for r in caplog.records if BUMP_LOG_MARKER in r.getMessage()]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "OperationalError" in message
        assert str(pat_id)[:8] in message
    finally:
        await locker.rollback()
        await locker.close()
        async with locker_factory() as writer:
            await writer.execute(
                text("DELETE FROM personal_access_token WHERE id = :id"),
                {"id": str(pat_id)},
            )
            await writer.commit()
        await engine.dispose()
        await locker_engine.dispose()
