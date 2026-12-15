"""TPO-ERASE-1: operator person-erasure of an app user (a Keycloak subject).

Tax-Planning-Ops has no ``users`` table: a person IS their subject strings
(``uc_uid`` / Keycloak ``sub``, see ``app.services.workspaces.subject_keys``),
written inline into attribution columns with no FKs. Erasing a person here
means, per column, one of three actions:

* TOMBSTONE ``workspace_membership.user_uc_uid``: the row KEEPS existing with
  ``deleted_at`` set and the subject replaced by a deterministic
  ``erased:<sha256(subject)>`` pseudonym (the anti-resurrection fence: the
  row and its workspace binding survive, the raw subject does not).
* DELETE the person's credentials and pending invitations
  (``personal_access_token``, ``workspace_invitation``): they exist only to
  act as the person.
* ANONYMIZE single attribution columns on records that are NOT the person's
  (``strategist_run.actor_uc_uid``, ``memo.signed_by``,
  ``extracted_return.confirmed_by``, ``realized_outcome.reconciled_by``,
  ``client.accounting_ops_linked_by``,
  ``business_entity.accounting_ops_linked_by``). Tax plans, scenarios,
  estimates and signed memos are the CLIENT's records: the rows are KEPT
  (tax law, sealed advice), only the erased operator's name in them goes.
  (TPO has no client-contact relation a person could BE: no client row ever
  references a subject except through these attribution columns.)

``audit_journal`` is never a destructive rule: its SHA-256 chain covers
``actor_uc_uid`` and the payload (``app.services.audit.compute_audit_hash``),
so editing or deleting the person's audit rows would break
``verify_audit_chain`` for the whole workspace. Audit rows are KEPT
untouched; the erasure itself is recorded as exactly ONE new append-only
ledger row (resource ``person-erasure-v1``, sha256 of the person id,
per-table counts, the hold-check reference, no content).

Dry-run is the default and runs in a READ ONLY transaction whose fence is
actively probed: if the session is somehow NOT read-only the run refuses
instead of pretending it was safe. Apply (``run_person_erasure``) runs in ONE
serializable transaction with a lock timeout, re-reads the person's keys out
of every destructive rule's table after writing, and rolls the whole thing
back if any row still matches.

This module never disables RLS and never edits it: the caller's role must
already bypass it (the owner/migration role, or the documented system
client), checked fail-closed on ``pg_roles.rolbypassrls``.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from app.services.audit import append_audit_event

# The pseudonym prefix. "erased:<sha256-hex>" is 71 chars: every person
# column here is String(255).
ERASED_PREFIX = "erased:"

# The ledger: one append_audit_event per applied erasure, on the EXISTING
# audit mechanism (audit_journal). "person-erasure-v1" is a free-form
# aggregate_type (there is no enum to migrate). The actor is a fixed operator
# string: the CLI has no signed-in person and must not stamp the erased one.
LEDGER_RESOURCE = "person-erasure-v1"
LEDGER_EVENT = "person.erased"
LEDGER_ACTOR = "operator:erase-person"

# Refuse (not hang) on lock contention inside the apply transaction.
LOCK_TIMEOUT = "5s"

# PostgreSQL's read_only_sql_transaction: the ONLY error the dry-run fence
# probe may see as proof that the fence is in place.
READ_ONLY_SQLSTATE = "25006"

# The probe statement of assert_read_only_fence (a module constant so a test
# can point it at a missing table and prove which SQLSTATEs get swallowed).
FENCE_PROBE_SQL = "UPDATE workspaces SET name = name WHERE id = CAST(:zero AS uuid)"

Action = Literal["tombstone", "delete", "anonymize"]


class ErasureRefusalError(ValueError):
    """A policy refusal: the command will not write, by design (missing
    hold-check, workspace the person never belonged to, active membership in
    another workspace without --all-workspaces, last-owner orphaning, or a
    role that cannot see every workspace)."""


class ErasureFenceError(RuntimeError):
    """An integrity fence fired: the dry-run session is not really READ ONLY,
    or the post-apply read-back still found a row matching one of the person's
    keys. Either way the transaction is rolled back and nothing is committed."""


@dataclass(frozen=True)
class Rule:
    """One destructive rule: rows of ``table`` whose ``column`` equals one of
    the person's keys get ``action``. The post-apply read-back checks every
    rule here, so the read-back and the writes can never drift apart."""

    name: str
    table: str
    column: str
    action: Action


DEFAULT_RULES: tuple[Rule, ...] = (
    Rule("membership", "workspace_membership", "user_uc_uid", "tombstone"),
    Rule("invitation_author", "workspace_invitation", "created_by_uc_uid", "delete"),
    Rule("invitation_invitee", "workspace_invitation", "invitee_uc_uid", "delete"),
    Rule("pat_owner", "personal_access_token", "owner_uc_uid", "delete"),
    Rule("strategist_actor", "strategist_run", "actor_uc_uid", "anonymize"),
    Rule("memo_signer", "memo", "signed_by", "anonymize"),
    Rule("return_confirmer", "extracted_return", "confirmed_by", "anonymize"),
    Rule("outcome_reconciler", "realized_outcome", "reconciled_by", "anonymize"),
    Rule("client_linker", "client", "accounting_ops_linked_by", "anonymize"),
    Rule("entity_linker", "business_entity", "accounting_ops_linked_by", "anonymize"),
)

# KEPT by design, listed in every report so the operator sees what is NOT
# erased and why (no rule above references them as destructive).
KEPT_NOTES: tuple[str, ...] = (
    "audit_journal: SHA-256 chain covers actor + payload; rows KEPT untouched",
    "memo/quarterly/realized/extracted rows: client tax records KEPT by law; "
    "only the erased operator's attribution column is anonymized",
    "workspaces + org_id binding: the workspace belongs to the client firm, "
    "not to the erased person",
    "implementation_task.owner: a role word ('advisor'), not a person reference",
    "object storage (Garage bucket), search indexes and upstream Keycloak are "
    "NOT touched: see the operator steps in docs/ops/person-erasure.md",
)

# Steps this command CANNOT do from inside the database transaction. Printed
# in dry-run and after apply; the runbook carries the detail.
OPERATOR_STEPS: tuple[str, ...] = (
    "Keycloak: delete (or disable) the user with this sub in the upstream realm",
    "Garage: workspace-scoped objects (document.source_blob_key, "
    "extracted_return.source_blob_key, implementation_task.evidence_blob_key, "
    "plan_document.garage_key) belong to the client workspace and are NOT listed "
    "for deletion here; they carry no person id",
    "Search indexes / caches: none are held by this app; re-check any external "
    "index that ingested audit payloads",
)


@dataclass
class RulePlanRow:
    rule: Rule
    matches: int


@dataclass
class ErasureReport:
    """What a run found and (in apply mode) did. In dry-run ``refusals`` lists
    why a would-be apply would refuse; in apply mode a refusal is raised as
    ``ErasureRefusalError`` instead of returned."""

    person_sha256: str
    dry_run: bool
    no_op: bool
    plans: list[RulePlanRow]
    workspaces: list[str]
    other_active_workspaces: list[str]
    refusals: list[str] = field(default_factory=list)
    ledger_written: bool = False
    notes: list[str] = field(default_factory=lambda: list(KEPT_NOTES))
    operator_steps: list[str] = field(default_factory=lambda: list(OPERATOR_STEPS))

    @property
    def total_matches(self) -> int:
        return sum(p.matches for p in self.plans)


def person_sha256(person_id: str) -> str:
    """The ledger's identifier for the person: sha256 of the ``--user`` id.
    Never the raw id, never a prefix of it."""
    return hashlib.sha256(person_id.encode("utf-8")).hexdigest()


def ledger_anchor(sha: str) -> UUID:
    """Deterministic aggregate id for the ledger row of one person: uuid5 over
    the sha256. Repeat applies find it and stay a no-op."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{LEDGER_RESOURCE}:{sha}")


def erased_token(subject: str) -> str:
    """The pseudonym a person key is replaced with: deterministic so the two
    rows of one person agree, and irreversible in practice (a Keycloak sub is
    a random UUID, nothing to brute-force)."""
    return ERASED_PREFIX + hashlib.sha256(subject.encode("utf-8")).hexdigest()


async def require_rls_bypass(conn: AsyncConnection | AsyncSession) -> None:
    """Fail closed unless the connected role truly bypasses RLS (owner role /
    documented system client). A NOBYPASSRLS session would silently count only
    one workspace's rows and "erase" a person into a partial half-state, so we
    refuse the role, we do not weaken RLS to get around it."""
    bypass = await conn.scalar(
        text("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user")
    )
    if not bypass:
        raise ErasureRefusalError(
            "the connected database role does not BYPASSRLS: person erasure must "
            "run as the owner/migration role (MIGRATION_DATABASE_URL), never as "
            "the app role and never by disabling RLS"
        )


async def assert_read_only_fence(conn: AsyncConnection) -> None:
    """Actively verify the current transaction is READ ONLY.

    A zero-row UPDATE is executed against a sentinel id inside its own
    SAVEPOINT. Under READ ONLY PostgreSQL raises SQLSTATE 25006
    (read_only_sql_transaction) before touching a row and the savepoint rolls
    the abort back; if the UPDATE SUCCEEDS the fence is gone and this raises
    ``ErasureFenceError`` so a "dry run" that could write never reports
    success. ONLY SQLSTATE 25006 is treated as the fence firing: any OTHER
    SQL error (a missing table, a dropped permission, a syntax problem) is a
    broken probe, not a read-only refusal, so it is re-raised rather than
    mistaken for a working fence (which would let a dry run silently proceed
    in a read-write transaction). The 25006 abort is unwound with the
    savepoint so the (read-only, always rolled back) dry-run transaction stays
    usable for the counting reads."""
    await conn.execute(text("SAVEPOINT erase_fence_probe"))
    try:
        await conn.execute(text(FENCE_PROBE_SQL), {"zero": str(uuid.UUID(int=0))})
        wrote = True
    except DBAPIError as exc:
        pgerr = getattr(exc, "orig", None)
        sqlstate = getattr(pgerr, "sqlstate", None)
        if callable(sqlstate):
            sqlstate = sqlstate()
        if sqlstate != READ_ONLY_SQLSTATE:
            raise
        wrote = False
    finally:
        await conn.execute(text("ROLLBACK TO SAVEPOINT erase_fence_probe"))
    if wrote:
        raise ErasureFenceError(
            "read-only fence missing: the dry-run transaction accepted a write "
            "statement; refusing to present an unwritten-data guarantee"
        )


async def _membership_rows(
    conn: AsyncConnection | AsyncSession, keys: Sequence[str]
) -> list[tuple[str, Any, str]]:
    """(workspace_id, deleted_at, role) for every membership row stored under
    any of the person's keys, active or tombstoned, across ALL workspaces
    (the session already bypasses RLS)."""
    rows = await conn.execute(
        text(
            "SELECT workspace_id::text, deleted_at, role FROM workspace_membership "
            "WHERE user_uc_uid = ANY(:keys) ORDER BY workspace_id"
        ),
        {"keys": list(keys)},
    )
    return [tuple(r) for r in rows.all()]


async def _already_erased(conn: AsyncConnection | AsyncSession, anchor: UUID) -> bool:
    """Was this person already erased? The ledger is the record of record:
    one append-only row per erased person, findable by its deterministic
    aggregate id. A skip on this read is fail-closed by the caller treating
    any error as an abort (no try/except around this)."""
    found = await conn.scalar(
        text(
            "SELECT 1 FROM audit_journal WHERE aggregate_type = :res "
            "AND aggregate_id = :anchor LIMIT 1"
        ),
        {"res": LEDGER_RESOURCE, "anchor": anchor},
    )
    return found is not None


async def _count_rule(conn: AsyncConnection | AsyncSession, rule: Rule, keys: Sequence[str]) -> int:
    """Rows this rule would touch. The table/column come from the frozen Rule
    objects above, never from user input."""
    value = await conn.scalar(
        text(
            # identifiers come from the frozen DEFAULT_RULES, never from input
            f"SELECT count(*) FROM {rule.table} WHERE {rule.column} = ANY(:keys)"  # noqa: S608
        ),
        {"keys": list(keys)},
    )
    return int(value or 0)


async def _evaluate_guards(
    conn: AsyncConnection | AsyncSession,
    report: ErasureReport,
    rows: list[tuple[str, Any, str]],
    *,
    workspace_id: UUID,
    all_workspaces: bool,
) -> None:
    """Fill the report's workspace facts and refusal reasons (shared by the
    dry-run, which only reports them, and apply, which raises)."""
    mine = {ws for ws, _deleted, _role in rows}
    report.workspaces = sorted(mine)
    active = {ws for ws, deleted, _role in rows if deleted is None}
    report.other_active_workspaces = sorted(active - {str(workspace_id)})

    if not mine:
        report.refusals.append(
            "this person has no membership (active or removed) in any workspace: "
            "wrong key? refusing rather than writing a ledger row for a stranger"
        )
        return
    if str(workspace_id) not in mine:
        report.refusals.append(
            f"workspace {workspace_id} is not one this person has or had a "
            f"membership in (their workspaces: {', '.join(report.workspaces)})"
        )
    elif not await conn.scalar(
        text("SELECT 1 FROM workspaces WHERE id = :ws"), {"ws": str(workspace_id)}
    ):
        # membership.workspace_id carries no FK; the ledger row's does.
        report.refusals.append(
            f"workspace {workspace_id} has no workspaces row: the ledger row "
            "cannot chain to it; resolve the orphan first"
        )

    if report.other_active_workspaces and not all_workspaces:
        report.refusals.append(
            "active membership in other workspace(s): "
            f"{', '.join(report.other_active_workspaces)}; erasure removes those "
            "rows too, so it must be acknowledged with --all-workspaces"
        )

    # Last-owner guard (the definer path's guard, re-implemented for the
    # owner-role session): erasing would leave a workspace with no ACTIVE
    # owner, unmanageable forever. Decide the workspace's disposition (hand
    # ownership to someone) before erasing. No override flag on purpose.
    owned_active = sorted(
        ws for ws, deleted, role in rows if deleted is None and role == "owner"
    )
    for ws in owned_active:
        owners = await conn.scalar(
            text(
                "SELECT count(*) FROM workspace_membership "
                "WHERE workspace_id = :ws AND role = 'owner' AND deleted_at IS NULL"
            ),
            {"ws": ws},
        )
        if int(owners or 0) <= 1:
            report.refusals.append(
                f"workspace {ws} would lose its last active owner: transfer "
                "ownership first, then erase"
            )


async def plan_person_erasure(
    engine: AsyncEngine,
    *,
    person_id: str,
    workspace_id: UUID,
    extra_keys: Sequence[str] = (),
    all_workspaces: bool = False,
    rules: Sequence[Rule] = DEFAULT_RULES,
) -> ErasureReport:
    """The DRY RUN: per-table counts and the planned action per column, in a
    READ ONLY transaction with a probed fence. Writes nothing, ever."""
    keys = tuple(dict.fromkeys((person_id, *extra_keys)))
    sha = person_sha256(person_id)
    async with engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION READ ONLY"))
        await assert_read_only_fence(conn)
        await require_rls_bypass(conn)

        report = ErasureReport(
            person_sha256=sha,
            dry_run=True,
            no_op=False,
            plans=[],
            workspaces=[],
            other_active_workspaces=[],
        )
        rows = await _membership_rows(conn, keys)
        await _evaluate_guards(
            conn, report, rows, workspace_id=workspace_id, all_workspaces=all_workspaces
        )
        if await _already_erased(conn, ledger_anchor(sha)):
            report.no_op = True
        for rule in rules:
            report.plans.append(RulePlanRow(rule=rule, matches=await _count_rule(conn, rule, keys)))
    return report


def _apply_sql(rule: Rule) -> str:
    """The write statement for one rule (identifiers come from the frozen
    Rule objects, never from input)."""
    if rule.action == "tombstone":
        return (  # noqa: S608
            f"UPDATE {rule.table} SET {rule.column} = :anon, "  # noqa: S608
            f"deleted_at = COALESCE(deleted_at, now()) WHERE {rule.column} = :key"
        )
    if rule.action == "delete":
        return f"DELETE FROM {rule.table} WHERE {rule.column} = :key"  # noqa: S608
    return f"UPDATE {rule.table} SET {rule.column} = :anon WHERE {rule.column} = :key"  # noqa: S608


async def run_person_erasure(
    engine: AsyncEngine,
    *,
    person_id: str,
    workspace_id: UUID,
    extra_keys: Sequence[str] = (),
    all_workspaces: bool = False,
    apply: bool = False,
    hold_check: str | None = None,
    rules: Sequence[Rule] = DEFAULT_RULES,
) -> ErasureReport:
    """The erase-person command. Default: DRY RUN (see
    ``plan_person_erasure``), writes nothing. With ``apply``: ONE serializable
    transaction with a lock timeout that:

    * refuses without ``hold_check`` (the operator's legal-hold reference, or
      the literal ``none-found``; it is recorded in the ledger),
    * refuses when ``workspace_id`` is not a workspace the person has or had a
      membership in, refuses active memberships in other workspaces unless
      ``all_workspaces``, refuses to orphan a workspace from its last active
      owner, and refuses a role that does not BYPASSRLS,
    * applies every rule for every key of the person, then READS BACK that no
      row in any destructive rule's table still matches any key, and records
      exactly ONE ledger row on the existing audit mechanism.

    Any SQL error propagates and the transaction rolls back whole: a failed
    statement inside this transaction must never be swallowed (PostgreSQL
    would reject every later statement anyway)."""
    if not apply:
        return await plan_person_erasure(
            engine,
            person_id=person_id,
            workspace_id=workspace_id,
            extra_keys=extra_keys,
            all_workspaces=all_workspaces,
            rules=rules,
        )
    if not hold_check or not hold_check.strip():
        raise ErasureRefusalError(
            "apply requires --hold-check <ref|none-found>: name the legal-hold "
            "check you ran (or none-found); the reference is recorded in the ledger"
        )

    keys = tuple(dict.fromkeys((person_id, *extra_keys)))
    sha = person_sha256(person_id)
    anchor = ledger_anchor(sha)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        async with session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            await session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            await require_rls_bypass(session)

            report = ErasureReport(
                person_sha256=sha,
                dry_run=False,
                no_op=False,
                plans=[],
                workspaces=[],
                other_active_workspaces=[],
            )
            if await _already_erased(session, anchor):
                # Repeat apply: the ledger says this person is already erased.
                # No second ledger row, no writes at all.
                report.no_op = True
                return report

            rows = await _membership_rows(session, keys)
            await _evaluate_guards(
                session,
                report,
                rows,
                workspace_id=workspace_id,
                all_workspaces=all_workspaces,
            )
            if report.refusals:
                raise ErasureRefusalError("; ".join(report.refusals))

            for rule in rules:
                matches = await _count_rule(session, rule, keys)
                report.plans.append(RulePlanRow(rule=rule, matches=matches))
                for key in keys:
                    await session.execute(
                        text(_apply_sql(rule)),  # noqa: S608
                        {"key": key, "anon": erased_token(key)},
                    )

            # Post-apply read-back INSIDE the transaction: zero rows in every
            # destructive rule's table may still match any of the person's
            # keys. A miss rolls the whole erasure back rather than commit a
            # half-erasure with a "success" ledger row.
            leftover = [
                rule.name for rule in rules if await _count_rule(session, rule, keys) > 0
            ]
            if leftover:
                raise ErasureFenceError(
                    "post-apply read-back still found rows matching the person's "
                    f"keys in: {', '.join(leftover)}; rolling the transaction back"
                )

            # Exactly ONE ledger row on the existing audit mechanism (append-
            # only, hash-chained). sha256 of the person id, per-table counts,
            # the hold-check reference; no raw id, no content, no emails.
            counts: dict[str, int] = {}
            for plan in report.plans:
                counts[plan.rule.table] = counts.get(plan.rule.table, 0) + plan.matches
            await append_audit_event(
                session,
                workspace_id=workspace_id,
                actor_uc_uid=LEDGER_ACTOR,
                event_type=LEDGER_EVENT,
                aggregate_type=LEDGER_RESOURCE,
                aggregate_id=anchor,
                payload={
                    "person_sha256": sha,
                    "counts": counts,
                    "hold_check": hold_check.strip(),
                },
            )
            report.ledger_written = True
    return report
