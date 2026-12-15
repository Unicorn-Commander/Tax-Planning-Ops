"""TPO-ERASE-1 integration: the erase-person command against a real Postgres.

Skips unless TPO_TEST_OWNER_DATABASE_URL points at a migrated DB whose DSN
authenticates as the BYPASSRLS owner/migration role (CI sets it, and CI FAILS
if this file skips). Every test seeds its own random-keyed people and
workspaces, asserts exact outcomes, and fails if the fence it guards (READ
ONLY dry-run with its 25006-only probe, hold-check, workspace scope,
--all-workspaces, last owner, BYPASSRLS, post-apply read-back, ledger
content, audit immutability, the post-erasure removal fence and its 0027
tombstone policy) were removed. Nothing here drops, truncates or alters
anything.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.services import erasure
from app.services.audit import append_audit_event, verify_audit_chain
from app.services.erasure import (
    ErasureFenceError,
    ErasureRefusalError,
    erased_token,
    plan_person_erasure,
    run_person_erasure,
)

pytestmark = pytest.mark.integration

pytest.importorskip("asyncpg")

OWNER_DSN = os.environ.get("TPO_TEST_OWNER_DATABASE_URL")

SNAPSHOT_TABLES = (
    "workspaces",
    "workspace_membership",
    "workspace_invitation",
    "personal_access_token",
    "strategist_run",
    "memo",
    "extracted_return",
    "realized_outcome",
    "client",
    "business_entity",
    "audit_journal",
)

# (table, person column, victim rows expected anonymized across ws1 + ws2)
ATTRIBUTION = (
    ("strategist_run", "actor_uc_uid", 1),
    ("memo", "signed_by", 1),
    ("extracted_return", "confirmed_by", 1),
    ("realized_outcome", "reconciled_by", 1),
    ("business_entity", "accounting_ops_linked_by", 1),
    ("client", "accounting_ops_linked_by", 3),
)


def _url() -> str:
    if not OWNER_DSN:
        pytest.skip("TPO_TEST_OWNER_DATABASE_URL not set")
    url = OWNER_DSN
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    elif url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgres://")
    return url


async def _engine() -> AsyncEngine:
    engine = create_async_engine(_url(), poolclass=None)
    try:
        async with engine.connect():
            pass
    except Exception as exc:  # noqa: BLE001
        await engine.dispose()
        pytest.skip(f"owner test DB unreachable: {exc}")
    return engine


async def _snapshot(conn: Any) -> dict[str, str]:
    """One md5 per table: any change to ANY row of ANY listed table shows."""
    out: dict[str, str] = {}
    for table in SNAPSHOT_TABLES:
        value = await conn.scalar(
            text(
                "SELECT coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), "  # noqa: S608,E501
                f"'empty') FROM {table} t"  # SNAPSHOT_TABLES only
            )
        )
        out[table] = str(value)
    return out


async def _person_rows(conn: Any, who: str) -> dict[str, list[str]]:
    """Every row EXACTLY keyed by ``who`` in each destructive-rule table, as
    t::text. Exact equality on purpose: a row captured here only exists if a
    rule keyed with LIKE '%...%' would also wrongly claim it."""
    out: dict[str, list[str]] = {}
    single = {
        "workspace_membership": "user_uc_uid",
        "personal_access_token": "owner_uc_uid",
        "strategist_run": "actor_uc_uid",
        "memo": "signed_by",
        "extracted_return": "confirmed_by",
        "realized_outcome": "reconciled_by",
        "business_entity": "accounting_ops_linked_by",
        "client": "accounting_ops_linked_by",
    }
    for table, col in single.items():
        rows = (
            await conn.execute(
                text(f"SELECT t::text FROM {table} t WHERE {col} = :u ORDER BY t::text"),  # noqa: S608,E501
                {"u": who},
            )
        ).all()
        out[table] = [r[0] for r in rows]
    rows = (
        await conn.execute(
            text(
                "SELECT i::text FROM workspace_invitation i "
                "WHERE i.created_by_uc_uid = :u OR i.invitee_uc_uid = :u "
                "ORDER BY i::text"
            ),
            {"u": who},
        )
    ).all()
    out["workspace_invitation"] = [r[0] for r in rows]
    return out


async def _own_rows(c: Any, ws: Any, who: str, ty: Any) -> None:
    """One row for person ``who`` in EVERY destructive-rule table under
    workspace ``ws`` (PAT, invitation, and one row per ATTRIBUTION table;
    membership is seeded separately). Used for the ws1 colleague twin and for
    the ws2 bystanders (R-1, R-2)."""
    await c.execute(
        text(
            "INSERT INTO personal_access_token (owner_uc_uid, name, secret_hash, "
            "secret_prefix) VALUES (:u, 'tok', decode(md5(:s), 'hex'), 'tpo_pat_x')"
        ),
        {"u": who, "s": uuid4().hex},
    )
    await c.execute(
        text(
            "INSERT INTO workspace_invitation (workspace_id, token_hash, "
            "expires_at, created_by_uc_uid, invitee_uc_uid) "
            "VALUES (:w, :h, now() + interval '7 days', :by, :inv)"
        ),
        {
            "w": str(ws),
            "h": hashlib.sha256(f"inv-{who}-{uuid4()}".encode()).hexdigest(),
            "by": who,
            "inv": who,
        },
    )
    await c.execute(
        text(
            "INSERT INTO strategist_run (id, workspace_id, client_tax_year_id, "
            "current_total_tax_cents, total_savings_identified_cents, "
            "marginal_rate, payload_hash, actor_uc_uid) VALUES "
            "(gen_random_uuid(), :w, :ty, 100, 5, 0.22, :ph, :u)"
        ),
        {
            "w": str(ws),
            "ty": str(ty),
            "ph": hashlib.sha256(f"run-{who}-{ty}".encode()).hexdigest(),
            "u": who,
        },
    )
    await c.execute(
        text(
            "INSERT INTO memo (id, workspace_id, client_tax_year_id, version, "
            "status, signed_by) VALUES (gen_random_uuid(), :w, :ty, 1, "
            "'signed', :u)"
        ),
        {"w": str(ws), "ty": str(ty), "u": who},
    )
    await c.execute(
        text(
            "INSERT INTO extracted_return (id, workspace_id, client_tax_year_id, "
            "source_blob_key, form_type, extraction_status, confirmed_by) "
            "VALUES (gen_random_uuid(), :w, :ty, :blob, '1040', 'confirmed', :u)"
        ),
        {
            "w": str(ws),
            "ty": str(ty),
            "blob": f"blob/{uuid4().hex}",
            "u": who,
        },
    )
    await c.execute(
        text(
            "INSERT INTO realized_outcome (id, workspace_id, client_tax_year_id, "
            "realized_tax_year, planned_savings_cents, reconciled_by) VALUES "
            "(gen_random_uuid(), :w, :ty, 2025, 50, :u)"
        ),
        {"w": str(ws), "ty": str(ty), "u": who},
    )
    await c.execute(
        text(
            "INSERT INTO business_entity (id, workspace_id, client_tax_year_id, "
            "kind, name, accounting_ops_linked_by) VALUES (gen_random_uuid(), "
            ":w, :ty, 's-corp', 'Co', :u)"
        ),
        {"w": str(ws), "ty": str(ty), "u": who},
    )


async def _seed(engine: AsyncEngine, victim_id: str | None = None) -> dict[str, Any]:
    """ws1: boss active owner + victim active member + colleague active
    member.     ws2: victim active member (the --all-workspaces case), plus bystanders
    who must NEVER be touched by the victim's erasure: "other" (R-1) and two
    persons whose keys CONTAIN the victim's key as a strict substring,
    "x<victim>" and "<victim>-2" (R-2: a rule degraded to LIKE '%key%' would
    eat them). Each bystander holds a FULL row set in ws2:
    a membership, a PAT, an invitation and one row in every ATTRIBUTION
    table. ws3: the boss's, the victim has nothing there. Victim AND colleague
    own rows in every destructive-rule table, side by side, plus victim audit
    rows written through the real chained mechanism."""
    victim = victim_id or f"victim-{uuid4()}"
    env: dict[str, Any] = {
        "ws1": uuid4(),
        "ws2": uuid4(),
        "ws3": uuid4(),
        "victim": victim,
        "colleague": f"colleague-{uuid4()}",
        "boss": f"boss-{uuid4()}",
        "other": f"other-{uuid4()}",
        "super_a": f"x{victim}",
        "super_b": f"{victim}-2",
    }
    ty1, ty2 = uuid4(), uuid4()
    async with engine.begin() as c:
        for ws in (env["ws1"], env["ws2"], env["ws3"]):
            await c.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:i, :n)"),
                {"i": str(ws), "n": f"ws-{str(ws)[:8]}"},
            )
        for ws, who, role in (
            (env["ws1"], env["boss"], "owner"),
            (env["ws1"], env["victim"], "member"),
            (env["ws1"], env["colleague"], "member"),
            (env["ws2"], env["victim"], "member"),
            (env["ws3"], env["boss"], "owner"),
            (env["ws2"], env["other"], "member"),
            (env["ws2"], env["super_a"], "member"),
            (env["ws2"], env["super_b"], "member"),
        ):
            await c.execute(
                text(
                    "INSERT INTO workspace_membership (id, user_uc_uid, workspace_id, "
                    "workspace_name, role) VALUES (gen_random_uuid(), :u, :w, 'seed', :r)"
                ),
                {"u": who, "w": str(ws), "r": role},
            )
        for ws in (env["ws1"], env["ws2"]):
            await c.execute(
                text(
                    "INSERT INTO client (id, workspace_id, display_name, "
                    "filing_status_default, status, accounting_ops_linked_by) "
                    "VALUES (gen_random_uuid(), :w, 'Client', 'single', 'active', :by)"
                ),
                {"w": str(ws), "by": env["victim"]},
            )
        # one client per tax year (unique client_id + tax_year)
        await c.execute(
            text(
                "INSERT INTO client (id, workspace_id, display_name, "
                "filing_status_default, status, accounting_ops_linked_by) "
                "VALUES (:i, :w, 'Client B', 'single', 'active', :by)"
            ),
            {"i": str(uuid4()), "w": str(env["ws1"]), "by": env["victim"]},
        )
        for ty, pick in ((ty1, 1), (ty2, 2)):
            await c.execute(
                text(
                    "INSERT INTO client_tax_year (id, workspace_id, client_id, "
                    "tax_year, role, filing_status) SELECT :i, :w, c.id, "
                    "2026, 'primary', 'single' FROM client c WHERE c.workspace_id = :w "
                    "ORDER BY c.id OFFSET :skip LIMIT 1"
                ),
                {"i": str(ty), "w": str(env["ws1"]), "skip": pick - 1},
            )
        # victim rows + colleague twins, side by side in ws1.
        await _own_rows(c, env["ws1"], env["victim"], ty1)
        await _own_rows(c, env["ws1"], env["colleague"], ty2)
        # ws2 bystanders, FULL row sets (R-1 "other"; R-2 superstring keys):
        # each gets its own client + tax year under ws2, then that row set.
        for who in (env["other"], env["super_a"], env["super_b"]):
            bystander_client = (
                await c.execute(
                    text(
                        "INSERT INTO client (id, workspace_id, display_name, "
                        "filing_status_default, status, accounting_ops_linked_by) "
                        "VALUES (gen_random_uuid(), :w, 'Bystander Client', "
                        "'single', 'active', :by) RETURNING id"
                    ),
                    {"w": str(env["ws2"]), "by": who},
                )
            ).scalar_one()
            bystander_ty = uuid4()
            await c.execute(
                text(
                    "INSERT INTO client_tax_year (id, workspace_id, client_id, "
                    "tax_year, role, filing_status) VALUES "
                    "(:i, :w, :cl, 2026, 'primary', 'single')"
                ),
                {
                    "i": str(bystander_ty),
                    "w": str(env["ws2"]),
                    "cl": str(bystander_client),
                },
            )
            await _own_rows(c, env["ws2"], who, bystander_ty)
    async with AsyncSession(engine) as s:
        for i in range(2):
            await append_audit_event(
                s,
                workspace_id=env["ws1"],
                actor_uc_uid=str(env["victim"]),
                event_type=f"seed.event.{i}",
                aggregate_type="workspace_membership",
                aggregate_id=env["ws1"],
                payload={"n": i},
            )
        await s.commit()
    async with AsyncSession(engine) as s:
        assert await verify_audit_chain(s, env["ws1"])
    return env


@pytest.fixture()
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = await _engine()
    yield eng
    await eng.dispose()


async def _apply(env: dict[str, Any], eng: AsyncEngine, **kw: Any) -> Any:
    opts: dict[str, Any] = {
        "person_id": env["victim"],
        "workspace_id": env["ws1"],
        "apply": True,
        "hold_check": "legal-hold-7",
        "all_workspaces": True,
    }
    opts.update(kw)
    return await run_person_erasure(eng, **opts)


async def test_dry_run_reports_plan_and_writes_nothing(engine: AsyncEngine) -> None:
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _snapshot(c)
    report = await plan_person_erasure(
        engine, person_id=env["victim"], workspace_id=env["ws1"]
    )
    async with engine.connect() as c:
        after = await _snapshot(c)
    assert before == after, "dry run wrote something"
    counts = {p.rule.name: p.matches for p in report.plans}
    assert counts["membership"] == 2
    assert counts["pat_owner"] == 1
    assert counts["invitation_author"] == 1 and counts["invitation_invitee"] == 1
    assert counts["strategist_actor"] == 1
    assert counts["memo_signer"] == 1
    assert counts["return_confirmer"] == 1
    assert counts["outcome_reconciler"] == 1
    assert counts["client_linker"] == 3
    assert counts["entity_linker"] == 1
    assert report.other_active_workspaces == [str(env["ws2"])]
    assert report.no_op is False and report.ledger_written is False
    assert any("--all-workspaces" in r for r in report.refusals)


async def test_dry_run_fence_is_load_bearing(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) the probe passes inside a READ ONLY txn and RAISES in a read-write
    # one: gutting assert_read_only_fence fails this test...
    async with engine.begin() as c:
        await c.execute(text("SET TRANSACTION READ ONLY"))
        await erasure.assert_read_only_fence(c)
    async with engine.begin() as c:
        with pytest.raises(ErasureFenceError):
            await erasure.assert_read_only_fence(c)
    # (b) ...and the dry-run really calls it: deleting the call from
    # plan_person_erasure fails this test.
    env = await _seed(engine)
    calls: list[int] = []
    real = erasure.assert_read_only_fence

    async def spy(conn: Any) -> None:
        calls.append(1)
        await real(conn)

    monkeypatch.setattr(erasure, "assert_read_only_fence", spy)
    await plan_person_erasure(engine, person_id=env["victim"], workspace_id=env["ws1"])
    assert calls, "dry-run no longer verifies its READ ONLY fence"


async def test_apply_changes_exactly_planned_rows_and_no_other_users_rows(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    async with engine.connect() as c:
        colleague_before: dict[str, list[str]] = {}
        for table, col, _ in ATTRIBUTION:
            rows = (
                await c.execute(
                    text(f"SELECT t::text FROM {table} t WHERE {col} = :u ORDER BY id"),  # noqa: S608,E501
                    {"u": env["colleague"]},
                )
            ).all()
            colleague_before[table] = [r[0] for r in rows]
        victim_audit_before = [
            r[0]
            for r in (
                await c.execute(
                    text(
                        "SELECT a::text FROM audit_journal a WHERE actor_uc_uid = :u "
                        "ORDER BY created_at, id"
                    ),
                    {"u": env["victim"]},
                )
            ).all()
        ]
    report = await _apply(env, engine)
    assert report.ledger_written and not report.no_op
    anon = erased_token(env["victim"])
    async with engine.connect() as c:
        # every colleague row (identified by its subject text) is byte-identical
        for probe, expect in colleague_before.items():
            got = (
                await c.execute(
                    text(
                        f"SELECT t::text FROM {probe} t "  # noqa: S608
                        "WHERE t::text LIKE :pat ORDER BY id"
                    ),
                    {"pat": f"%{env['colleague']}%"},
                )
            ).all()
            assert [r[0] for r in got] == expect, f"{probe}: other user's rows changed"
        # memberships KEPT as revoked tombstones; the raw subject is gone
        ms = (
            await c.execute(
                text(
                    "SELECT user_uc_uid, deleted_at IS NOT NULL FROM workspace_membership "
                    "WHERE workspace_id = ANY(:ws) AND user_uc_uid LIKE 'erased:%'"
                ),
                {"ws": [str(env["ws1"]), str(env["ws2"])]},
            )
        ).all()
        assert len(ms) == 2 and all(deleted for _, deleted in ms)
        assert all(u == anon for u, _ in ms)
        # boss + colleague active memberships still intact (boss ws1+ws3,
        # colleague ws1)
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM workspace_membership WHERE user_uc_uid = "
                    "ANY(:k) AND deleted_at IS NULL"
                ),
                {"k": [env["colleague"], env["boss"]]},
            )
            == 3
        )
        # credentials and invitations deleted
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM personal_access_token WHERE owner_uc_uid = :u"
                ),
                {"u": env["victim"]},
            )
            == 0
        )
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM personal_access_token WHERE owner_uc_uid = :u"
                ),
                {"u": env["colleague"]},
            )
            == 1
        )
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM workspace_invitation WHERE "
                    "created_by_uc_uid = :u OR invitee_uc_uid = :u"
                ),
                {"u": env["victim"]},
            )
            == 0
        )
        # client records KEPT, only the attribution anonymized
        for table, col, expected in ATTRIBUTION:
            n = await c.scalar(
                text(f"SELECT count(*) FROM {table} WHERE {col} = :a"),  # noqa: S608
                {"a": anon},
            )
            assert int(n) == expected, f"{table}.{col}"
            raw = await c.scalar(
                text(f"SELECT count(*) FROM {table} WHERE {col} = :u"),  # noqa: S608
                {"u": env["victim"]},
            )
            assert int(raw) == 0
        # victim's pre-existing audit rows byte-identical; chain intact
        victim_audit_after = [
            r[0]
            for r in (
                await c.execute(
                    text(
                        "SELECT a::text FROM audit_journal a WHERE actor_uc_uid = :u "
                        "ORDER BY created_at, id"
                    ),
                    {"u": env["victim"]},
                )
            ).all()
        ]
        assert victim_audit_after == victim_audit_before
    async with AsyncSession(engine) as s:
        assert await verify_audit_chain(s, env["ws1"])


async def test_other_person_full_row_set_survives_apply_byte_identical(
    engine: AsyncEngine,
) -> None:
    """R-1: the ws2 bystander "other" owns a membership, a PAT, an invitation
    and one row in EVERY attribution table. Snapshot those rows before apply
    and demand them back byte-identical afterwards: a rule that overshoots the
    victim's keys (a degraded LIKE, a wrong column, a global UPDATE) shows up
    as a changed or vanished row here."""
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _person_rows(c, env["other"])
    assert {t: len(v) for t, v in before.items()} == {
        "workspace_membership": 1,
        "personal_access_token": 1,
        "workspace_invitation": 1,
        "strategist_run": 1,
        "memo": 1,
        "extracted_return": 1,
        "realized_outcome": 1,
        "business_entity": 1,
        "client": 1,
    }, "seed did not give the bystander a full row set"
    report = await _apply(env, engine)
    assert report.ledger_written and not report.no_op
    async with engine.connect() as c:
        after = await _person_rows(c, env["other"])
    assert after == before, "apply touched the bystander's rows"


async def test_superstring_keys_are_never_matched_by_a_rule(
    engine: AsyncEngine,
) -> None:
    """R-2: ws2 holds persons keyed x<victim> and <victim>-2: the victim's key
    is a strict substring of theirs. Full row sets for both. If ANY rule or
    the post-apply read-back degraded from exact equality (= ANY / = :key) to
    LIKE '%key%', the plan-count assertion would grow, the read-back would
    abort the apply (no ledger row) and the byte-identity check would show
    eaten bystander rows."""
    env = await _seed(engine)
    assert env["victim"] in env["super_a"] and env["victim"] != env["super_a"]
    assert env["victim"] in env["super_b"] and env["victim"] != env["super_b"]
    async with engine.connect() as c:
        before = {}
        for who in (env["super_a"], env["super_b"]):
            rows = await _person_rows(c, who)
            assert all(len(v) == 1 for v in rows.values()), "superseed incomplete"
            before[who] = rows
    plan = await plan_person_erasure(
        engine, person_id=env["victim"], workspace_id=env["ws1"]
    )
    counts = {p.rule.name: p.matches for p in plan.plans}
    assert counts == {
        "membership": 2,
        "invitation_author": 1,
        "invitation_invitee": 1,
        "pat_owner": 1,
        "strategist_actor": 1,
        "memo_signer": 1,
        "return_confirmer": 1,
        "outcome_reconciler": 1,
        "client_linker": 3,
        "entity_linker": 1,
    }, "plan count no longer ignores superstring-keyed rows"
    report = await _apply(env, engine)
    assert report.ledger_written and not report.no_op, "read-back matched superstrings"
    async with engine.connect() as c:
        for who in (env["super_a"], env["super_b"]):
            assert await _person_rows(c, who) == before[who], (
                f"{who}: rows changed by the victim's erasure"
            )


async def test_apply_refuses_without_hold_check_and_writes_nothing(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _snapshot(c)
    with pytest.raises(ErasureRefusalError):
        await _apply(env, engine, hold_check=None)
    with pytest.raises(ErasureRefusalError):
        await _apply(env, engine, hold_check="   ")
    async with engine.connect() as c:
        assert await _snapshot(c) == before, "refused apply wrote rows"
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM audit_journal WHERE aggregate_type = "
                    "'person-erasure-v1' AND aggregate_id = :a"
                ),
                {"a": erasure.ledger_anchor(erasure.person_sha256(env["victim"]))},
            )
            == 0
        )


async def test_apply_refuses_workspace_the_person_never_had(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _snapshot(c)
    with pytest.raises(ErasureRefusalError) as exc:
        await _apply(env, engine, workspace_id=env["ws3"])
    assert "not one this person has or had a membership in" in str(exc.value)
    async with engine.connect() as c:
        assert await _snapshot(c) == before


async def test_apply_refuses_other_active_workspace_without_flag(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _snapshot(c)
    with pytest.raises(ErasureRefusalError) as exc:
        await _apply(env, engine, all_workspaces=False)
    assert "--all-workspaces" in str(exc.value)
    async with engine.connect() as c:
        assert await _snapshot(c) == before


async def test_apply_refuses_to_orphan_last_active_owner(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    solo = uuid4()
    async with engine.begin() as c:
        await c.execute(
            text("INSERT INTO workspaces (id, name) VALUES (:i, 'solo')"),
            {"i": str(solo)},
        )
        await c.execute(
            text(
                "INSERT INTO workspace_membership (id, user_uc_uid, workspace_id, "
                "workspace_name, role) VALUES (gen_random_uuid(), :u, :w, 'solo', 'owner')"
            ),
            {"u": env["victim"], "w": str(solo)},
        )
        before = await _snapshot(c)
    with pytest.raises(ErasureRefusalError) as exc:
        await _apply(env, engine)
    assert "last active owner" in str(exc.value)
    async with engine.connect() as c:
        assert await _snapshot(c) == before


async def test_repeat_apply_is_a_no_op_with_one_ledger_row(
    engine: AsyncEngine,
) -> None:
    env = await _seed(engine)
    first = await _apply(env, engine)
    assert first.ledger_written
    async with engine.connect() as c:
        after_first = await _snapshot(c)
    second = await _apply(env, engine)
    assert second.no_op and not second.ledger_written and second.total_matches == 0
    async with engine.connect() as c:
        assert await _snapshot(c) == after_first, "repeat apply wrote something"
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM audit_journal WHERE aggregate_type = "
                    "'person-erasure-v1' AND aggregate_id = :a"
                ),
                {"a": erasure.ledger_anchor(erasure.person_sha256(env["victim"]))},
            )
            == 1
        )


async def test_ledger_holds_sha_counts_hold_check_but_no_raw_id(
    engine: AsyncEngine,
) -> None:
    victim = f"erin-{uuid4().hex[:8]}@example.com"  # email-shaped person id
    env = await _seed(engine, victim_id=victim)
    report = await _apply(env, engine, hold_check="none-found")
    assert report.ledger_written
    async with engine.connect() as c:
        rows = (
            await c.execute(
                text(
                    "SELECT a::text FROM audit_journal a WHERE aggregate_type = "
                    "'person-erasure-v1' AND aggregate_id = :a"
                ),
                {"a": erasure.ledger_anchor(erasure.person_sha256(victim))},
            )
        ).all()
        assert len(rows) == 1
        ledger_text = rows[0][0]
        assert victim not in ledger_text, "ledger holds the raw id/email"
        payload = await c.scalar(
            text(
                "SELECT payload FROM audit_journal WHERE aggregate_type = "
                "'person-erasure-v1' AND aggregate_id = :a"
            ),
            {"a": erasure.ledger_anchor(erasure.person_sha256(victim))},
        )
        assert payload["person_sha256"] == hashlib.sha256(victim.encode()).hexdigest()
        assert payload["hold_check"] == "none-found"
        assert payload["counts"]["workspace_membership"] == 2
        assert payload["counts"]["personal_access_token"] == 1
        assert payload["counts"]["client"] == 3


async def test_readback_rolls_back_a_half_applied_erasure(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a write step that silently does nothing (the fence-removal
    case): the post-apply read-back must fire and roll the WHOLE transaction
    back - no half-erasure, no ledger row. Delete the read-back block and
    this test fails: apply would commit and report success."""
    env = await _seed(engine)
    async with engine.connect() as c:
        before = await _snapshot(c)
    real = erasure._apply_sql

    def broken(rule: Any) -> str:
        if rule.name == "pat_owner":
            return "SELECT 1"  # the delete does nothing
        return real(rule)

    monkeypatch.setattr(erasure, "_apply_sql", broken)
    with pytest.raises(ErasureFenceError) as exc:
        await _apply(env, engine)
    assert "pat_owner" in str(exc.value)
    async with engine.connect() as c:
        assert await _snapshot(c) == before, "read-back fired but rows were written"


async def test_dry_run_refuses_role_without_bypassrls() -> None:
    """The app role (NOBYPASSRLS) must be refused fail-closed, not used to
    'erase' one visible workspace's worth of a person."""
    app_dsn = _app_dsn()
    if not app_dsn:
        pytest.skip("TPO_TEST_DATABASE_URL not set")
    engine = create_async_engine(app_dsn, poolclass=None)
    try:
        async with engine.connect():
            pass
    except Exception as exc:  # noqa: BLE001
        await engine.dispose()
        pytest.skip(f"app-role test DB unreachable: {exc}")
    try:
        with pytest.raises(ErasureRefusalError) as exc:
            await plan_person_erasure(
                engine, person_id=f"nobody-{uuid4()}", workspace_id=uuid4()
            )
        assert "BYPASSRLS" in str(exc.value)
    finally:
        await engine.dispose()


def _app_dsn() -> str | None:
    dsn = os.environ.get("TPO_TEST_DATABASE_URL")
    if dsn and dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn.removeprefix("postgresql://")
    return dsn


async def test_erased_tombstone_still_counts_as_removed_for_the_fence(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E1 (owner view): an erased membership keeps its row as the
    anti-resurrection fence, so the removal fence must still read the RAW key
    as removed. Gut the erased_token matching in workspaces.membership_states
    and the tombstone becomes an invisible "no row at all": this returns the
    empty set and fails."""
    from app.services import workspaces

    env = await _seed(engine)
    await _apply(env, engine)
    monkeypatch.setattr(
        workspaces,
        "async_session_maker",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    removed = await workspaces.removed_workspace_ids(
        [env["victim"]], (env["ws1"], env["ws2"], env["ws3"])
    )
    assert removed == {env["ws1"], env["ws2"]}
    assert await workspaces.membership_is_removed([env["victim"]], env["ws2"])
    # nobody else is affected: the boss keeps ws1+ws3, the colleague keeps ws1
    boss_gone = await workspaces.removed_workspace_ids([env["boss"]], (env["ws1"], env["ws3"]))
    assert boss_gone == set()
    colleague_gone = await workspaces.removed_workspace_ids([env["colleague"]], (env["ws1"],))
    assert colleague_gone == set()


async def test_app_role_fence_sees_its_own_erased_tombstone(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E1 (app-role view, migration 0027): the fence reads on the NOBYPASSRLS
    app role, so the SELECT policy must expose a caller's OWN tombstone
    (pseudonym computed from current_uc_uid()) and nothing else. Drop 0027 and
    the fence reads an erased person as no-row; widen it past the caller's own
    pseudonym and the colleague/boss row counts change."""
    from app.services import workspaces

    app_dsn = _app_dsn()
    if not app_dsn:
        pytest.skip("TPO_TEST_DATABASE_URL not set")
    env = await _seed(engine)
    await _apply(env, engine)
    app_engine = create_async_engine(app_dsn, poolclass=None)
    try:
        monkeypatch.setattr(
            workspaces,
            "async_session_maker",
            async_sessionmaker(app_engine, expire_on_commit=False),
        )
        removed = await workspaces.removed_workspace_ids(
            [env["victim"]], (env["ws1"], env["ws2"], env["ws3"])
        )
        assert removed == {env["ws1"], env["ws2"]}
        async with AsyncSession(app_engine) as s:
            await s.execute(
                text("SELECT set_config('app.uc_uid', :v, true)"), {"v": env["colleague"]}
            )
            assert int(await s.scalar(text("SELECT count(*) FROM workspace_membership"))) == 1
            await s.execute(
                text("SELECT set_config('app.uc_uid', :v, true)"), {"v": env["boss"]}
            )
            assert int(await s.scalar(text("SELECT count(*) FROM workspace_membership"))) == 2
            await s.execute(
                text("SELECT set_config('app.uc_uid', :v, true)"), {"v": env["victim"]}
            )
            assert int(await s.scalar(text("SELECT count(*) FROM workspace_membership"))) == 2
    finally:
        await app_engine.dispose()


async def test_pre_erasure_invitation_cannot_resurrect_an_erased_person(
    engine: AsyncEngine,
) -> None:
    """E1 (members.py fence): an invitation whose journal instant predates the
    erasure must be refused by _refuse_if_invited_before_removal even though
    the person's raw row is gone, and the definer's fresh row must roll back.
    Without the erased_token matching the committed check sees no removal,
    the accept SUCCEEDS and this fails."""
    from app.services.members import InvalidInvitationError, accept_invitation

    env = await _seed(engine)
    await _apply(env, engine)
    raw = "invitation-" + uuid4().hex
    async with engine.begin() as c:
        erased_at = await c.scalar(
            text(
                "SELECT max(deleted_at) FROM workspace_membership WHERE user_uc_uid = :a"
            ),
            {"a": erased_token(env["victim"])},
        )
        assert erased_at is not None
        # the definer's fixed TTL puts creation at erased_at - 3 days: pre-erasure
        expires_at = erased_at + timedelta(days=4)
        inv_id = (
            await c.execute(
                text(
                    "INSERT INTO workspace_invitation (workspace_id, token_hash, "
                    "expires_at, created_by_uc_uid, invitee_uc_uid) "
                    "VALUES (:w, :h, :exp, :by, :inv) RETURNING id"
                ),
                {
                    "w": str(env["ws1"]),
                    "h": hashlib.sha256(raw.encode()).hexdigest(),
                    "exp": expires_at,
                    "by": env["boss"],
                    "inv": env["victim"],
                },
            )
        ).scalar_one()
    async with AsyncSession(engine) as s:
        await append_audit_event(
            s,
            workspace_id=env["ws1"],
            actor_uc_uid=env["boss"],
            event_type="workspace.invitation.created",
            aggregate_type="workspace_invitation",
            aggregate_id=inv_id,
            payload={"expires_at": expires_at.isoformat(), "role": "member"},
        )
        await s.commit()
    async with AsyncSession(engine) as s:
        with pytest.raises(InvalidInvitationError) as exc:
            await accept_invitation(
                s,
                workspace_id=env["ws1"],
                actor_uc_uid=env["victim"],
                raw_token=raw,
                subject_keys=(env["victim"],),
            )
    assert "before your removal" in str(exc.value)
    async with engine.connect() as c:
        assert (
            await c.scalar(
                text(
                    "SELECT count(*) FROM workspace_membership WHERE workspace_id = :w "
                    "AND user_uc_uid = :u AND deleted_at IS NULL"
                ),
                {"w": str(env["ws1"]), "u": env["victim"]},
            )
            == 0
        )


async def test_read_only_fence_probe_accepts_only_the_read_only_sqlstate(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2: a probe failure that is NOT read_only_sql_transaction (here a
    missing table inside a READ WRITE transaction) is a broken probe and must
    propagate, not be swallowed as "the fence held". With the catch-all
    restored this gets read as wrote=False and NOTHING raises -> fails."""
    # the real probe in a READ ONLY txn: 25006 fires, is accepted, all quiet
    async with engine.begin() as c:
        await c.execute(text("SET TRANSACTION READ ONLY"))
        await erasure.assert_read_only_fence(c)
    monkeypatch.setattr(
        erasure, "FENCE_PROBE_SQL", "UPDATE erase_probe_missing_table SET x = 1"
    )
    async with engine.begin() as c:
        with pytest.raises(DBAPIError) as exc:
            await erasure.assert_read_only_fence(c)
    state = getattr(exc.value.orig, "sqlstate", None)
    if callable(state):
        state = state()
    assert state == "42P01"
