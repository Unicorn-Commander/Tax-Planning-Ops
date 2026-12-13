"""TPO-ERASE-1: operator person-erasure CLI (erase-person).

Erase an APP USER (a person who signed in) from Tax-Planning-Ops. A person
here is a Keycloak subject string (uc_uid/sub) written inline; there is no
users row. DRY-RUN BY DEFAULT: a READ ONLY transaction counts every affected
row and prints the planned action per column. Nothing is ever written without
--apply, and --apply refuses without --hold-check.

Run as the OWNER database role (the NOBYPASSRLS app role cannot see a person
across workspaces, and this command never disables RLS):

  export MIGRATION_DATABASE_URL=postgresql://tax_planning_ops_owner:REMOVED@host/db
  python scripts/erase_person.py --user <person-id> --workspace <uuid>
  python scripts/erase_person.py --user <person-id> --workspace <uuid> \
      --all-workspaces --hold-check legal-hold-ticket-42 --apply

Add every extra subject key of the person with --key (repeatable, e.g. the
Keycloak sub when the rows were stamped under the uc_uid claim). Object
storage, search indexes and upstream Keycloak are NOT touched: the printed
operator steps and docs/ops/person-erasure.md carry that part.

Exit codes: 0 dry-run / applied / no-op, 1 refused or fence fired, 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from anywhere

from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.services.erasure import (  # noqa: E402
    ErasureFenceError,
    ErasureRefusalError,
    ErasureReport,
    run_person_erasure,
)


def _owner_url(explicit: str | None) -> str:
    # Deliberately NO DATABASE_URL fallback: that is the NOBYPASSRLS app role,
    # whose RLS would silently count one workspace and under-erase.
    url = explicit or os.environ.get("MIGRATION_DATABASE_URL") or ""
    if not url:
        print("Set MIGRATION_DATABASE_URL (owner role) or pass --database-url.")
        sys.exit(2)
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgres://")
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    return url


def _print_report(report: ErasureReport, *, workspace: str) -> int:
    mode = "DRY RUN (nothing written)" if report.dry_run else "APPLIED"
    print(f"person-erasure - {mode}")
    print(f"person sha256: {report.person_sha256}")
    print(f"ledger workspace: {workspace}")
    if report.no_op:
        print("no-op: the ledger already records this person as erased.")
        return 0
    print(f"{'rule':<20} {'table.column':<52} action      rows")
    for plan in report.plans:
        print(
            f"{plan.rule.name:<20} {plan.rule.table + '.' + plan.rule.column:<52} "
            f"{plan.rule.action:<11} {plan.matches}"
        )
    print(f"total rows to touch: {report.total_matches}")
    if report.workspaces:
        print("person's workspaces: " + ", ".join(report.workspaces))
    if report.other_active_workspaces:
        print("other ACTIVE memberships: " + ", ".join(report.other_active_workspaces))
    for reason in report.refusals:
        print(f"REFUSED: {reason}")
    for note in report.notes:
        print(f"kept: {note}")
    print("operator steps (outside this transaction):")
    for step in report.operator_steps:
        print(f"  - {step}")
    if report.ledger_written:
        print("ledger: one audit_journal row, resource person-erasure-v1, written.")
    return 0


async def _run(args: argparse.Namespace) -> int:
    engine = create_async_engine(_owner_url(args.database_url))
    try:
        try:
            report = await run_person_erasure(
                engine,
                person_id=args.user,
                workspace_id=uuid.UUID(args.workspace),
                extra_keys=tuple(args.key or ()),
                all_workspaces=args.all_workspaces,
                apply=args.apply,
                hold_check=args.hold_check,
            )
        except ErasureRefusalError as exc:
            print(f"REFUSED: {exc}")
            print("nothing was written.")
            return 1
        except ErasureFenceError as exc:
            print(f"FENCE: {exc}")
            print("nothing was written (transaction rolled back).")
            return 1
    finally:
        await engine.dispose()
    return _print_report(report, workspace=args.workspace)


def main() -> int:
    p = argparse.ArgumentParser(
        prog="erase-person", description="Erase an app user (person deletion, T2)."
    )
    p.add_argument("--user", required=True, help="person id (uc_uid/sub) to erase")
    p.add_argument(
        "--key",
        action="append",
        help="extra subject key of the same person (repeatable)",
    )
    p.add_argument(
        "--workspace",
        required=True,
        help="a workspace the person has or had a membership in (ledger host)",
    )
    p.add_argument(
        "--all-workspaces",
        action="store_true",
        help="acknowledge erasing ACTIVE memberships in the person's other workspaces",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="actually write (default is dry-run in a READ ONLY transaction)",
    )
    p.add_argument(
        "--hold-check",
        default=None,
        metavar="REF",
        help="legal-hold reference, or none-found; required with --apply, "
        "recorded in the ledger",
    )
    p.add_argument("--database-url", default=None, help="owner DSN override")
    args = p.parse_args()
    try:
        uuid.UUID(args.workspace)
    except ValueError:
        print("--workspace must be a canonical UUID.")
        return 2
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
