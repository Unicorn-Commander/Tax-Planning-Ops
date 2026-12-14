"""TPO-LOSTREPLY-FIX-1 (Kit R3): migration 0027 strategist_memo_cache RLS.

Real-Postgres proof, mirroring tests/test_rls_integration.py (the app-role
workspace-isolation pattern 0012 strategist_run established): as the
NOBYPASSRLS runtime role, the workspace bound via ``app.current_workspace``
scopes every read and write on the memo cache — the app role bound to
workspace A cannot read workspace B's cached memo and cannot insert a row
into B (WITH CHECK). Skips unless TPO_TEST_DATABASE_URL points at a migrated
DB authenticating as the runtime role; CI runs it via ``pytest -m
integration``. People and workspaces are fictional.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

asyncpg = pytest.importorskip("asyncpg")

DSN = os.environ.get("TPO_TEST_DATABASE_URL")
WS_A = "11111111-1111-1111-1111-1111111111aa"
WS_B = "22222222-2222-2222-2222-2222222222bb"


async def _conn():  # type: ignore[no-untyped-def]
    if not DSN:
        pytest.skip("TPO_TEST_DATABASE_URL not set")
    try:
        return await asyncpg.connect(DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test DB unreachable: {exc}")


async def _seed_workspace(conn, ws: str, name: str):  # type: ignore[no-untyped-def]
    """Create the workspace, one client and one tax year for it, bound to
    that workspace's GUC. Returns (client_id, tax_year_id)."""
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_workspace', $1, true)", ws)
        await conn.execute(
            "INSERT INTO workspaces (id, name) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            ws, name,
        )
        client_id = str(uuid4())
        await conn.execute(
            "INSERT INTO client (id, workspace_id, display_name, filing_status_default, "
            "status) VALUES ($1,$2,'Carol Chen','single','active')",
            client_id, ws,
        )
        tax_year_id = str(uuid4())
        await conn.execute(
            "INSERT INTO client_tax_year (id, workspace_id, client_id, tax_year, role, "
            "filing_status) VALUES ($1,$2,$3,2026,'primary','single')",
            tax_year_id, ws, client_id,
        )
        return client_id, tax_year_id


async def _assert_insert_denied(
    conn, *, ws: str, ty: str, digest: str, memo: str  # type: ignore[no-untyped-def]
) -> None:
    """One INSERT into workspace `ws` (tax year `ty`) that RLS must refuse,
    on an explicit SAVEPOINT so the caught abort does not poison the outer
    transaction (asyncpg's own savepoint would try RELEASE on an aborted
    transaction once pytest.raises swallows the error)."""
    await conn.execute("SAVEPOINT deny_insert")
    try:
        with pytest.raises(asyncpg.exceptions.PostgresError):
            await conn.execute(
                "INSERT INTO strategist_memo_cache (id, workspace_id, "
                "client_tax_year_id, inputs_digest, memo_text) "
                "VALUES ($1,$2,$3,$4,$5)",
                str(uuid4()), ws, ty, digest, memo,
            )
    finally:
        await conn.execute("ROLLBACK TO SAVEPOINT deny_insert")


async def _cleanup(conn, ws: str, client_id: str, tax_year_id: str) -> None:
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_workspace', $1, true)", ws)
        await conn.execute(
            "DELETE FROM strategist_memo_cache WHERE client_tax_year_id = $1", tax_year_id
        )
        await conn.execute("DELETE FROM client_tax_year WHERE id = $1", tax_year_id)
        await conn.execute("DELETE FROM client WHERE id = $1", client_id)


@pytest.mark.asyncio
async def test_memo_cache_workspace_isolation() -> None:
    conn = await _conn()
    seeded: list[tuple[str, str, str]] = []
    try:
        client_a, ty_a = await _seed_workspace(conn, WS_A, "ws A")
        seeded.append((WS_A, client_a, ty_a))
        client_b, ty_b = await _seed_workspace(conn, WS_B, "ws B")
        seeded.append((WS_B, client_b, ty_b))

        # Bound to A: A's memo is visible, B's tax year is invisible, and a
        # row forged INTO B is refused by WITH CHECK.
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_workspace', $1, true)", WS_A)
            await conn.execute(
                "INSERT INTO strategist_memo_cache (id, workspace_id, client_tax_year_id, "
                "inputs_digest, memo_text) VALUES ($1,$2,$3,$4,$5)",
                str(uuid4()), WS_A, ty_a, "a" * 64, "memo for A",
            )
            assert await conn.fetchval("SELECT count(*) FROM strategist_memo_cache") == 1
            assert await conn.fetchval(
                "SELECT count(*) FROM strategist_memo_cache WHERE client_tax_year_id = $1",
                ty_b,
            ) == 0
            await _assert_insert_denied(
                conn, ws=WS_B, ty=ty_b, digest="b" * 64, memo="forged memo"
            )

        # Bound to B: A's memo cannot be read at all (not listed, not by
        # foreign ids), and A cannot be written into from B.
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_workspace', $1, true)", WS_B)
            assert await conn.fetchval("SELECT count(*) FROM strategist_memo_cache") == 0
            assert await conn.fetchval(
                "SELECT count(*) FROM strategist_memo_cache WHERE workspace_id = $1", WS_A
            ) == 0
            assert await conn.fetchval(
                "SELECT count(*) FROM strategist_memo_cache WHERE client_tax_year_id = $1",
                ty_a,
            ) == 0
            await _assert_insert_denied(
                conn, ws=WS_A, ty=ty_a, digest="c" * 64, memo="B writing into A"
            )
            await conn.execute(
                "INSERT INTO strategist_memo_cache (id, workspace_id, client_tax_year_id, "
                "inputs_digest, memo_text) VALUES ($1,$2,$3,$4,$5)",
                str(uuid4()), WS_B, ty_b, "d" * 64, "memo for B",
            )
            assert await conn.fetchval("SELECT count(*) FROM strategist_memo_cache") == 1

        # No GUC: fail closed, zero rows.
        assert await conn.fetchval("SELECT count(*) FROM strategist_memo_cache") == 0
    finally:
        for ws, client_id, tax_year_id in seeded:
            await _cleanup(conn, ws, client_id, tax_year_id)
        await conn.close()
