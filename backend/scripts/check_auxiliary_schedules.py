"""TPO-MSD2-T1: read-only audit of stored tax-bracket-set auxiliary_schedules.

Lists every tax_bracket_set row whose auxiliary_schedules block is missing or
mis-typed on a key the engine needs (niit.{threshold_cents,rate},
additional_medicare.{threshold_cents,rate}, capital_loss_limit_cents). Such a
row makes to_engine_config refuse to compute (TPO-MSD2-T1) instead of silently
zeroing NIIT / Additional Medicare / the capital-loss limit, so a firm running
with one needs to find it. This script NEVER writes: the transaction is
READ ONLY and the rows are only printed.

Run as the OWNER database role so RLS cannot hide other workspaces' overrides:

  export MIGRATION_DATABASE_URL=postgresql://tax_planning_ops_owner:REMOVED@host/db
  python scripts/check_auxiliary_schedules.py

Exit codes: 0 all rows complete, 1 at least one row needs attention, 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from anywhere

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.services.tax_config import find_auxiliary_problems  # noqa: E402

_QUERY = (
    "SELECT id, workspace_id, tax_year, jurisdiction, filing_status, auxiliary_schedules "
    "FROM tax_bracket_set "
    "ORDER BY tax_year, jurisdiction, filing_status, workspace_id NULLS FIRST"
)


def _owner_url(explicit: str | None) -> str:
    # Deliberately NO DATABASE_URL fallback: that is the app role, whose RLS
    # would show only one workspace and hide other tenants' broken overrides.
    url = explicit or os.environ.get("MIGRATION_DATABASE_URL") or ""
    if not url:
        print("Set MIGRATION_DATABASE_URL (owner role) or pass --database-url.")
        sys.exit(2)
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgres://")
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    return url


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    return {}


async def audit(url: str) -> list[tuple[Any, Any, int, str, str, list[str]]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = (await conn.execute(text(_QUERY))).all()
    finally:
        await engine.dispose()
    findings: list[tuple[Any, Any, int, str, str, list[str]]] = []
    for row in rows:
        problems = find_auxiliary_problems(_as_dict(row.auxiliary_schedules))
        if problems:
            findings.append(
                (row.id, row.workspace_id, row.tax_year, row.jurisdiction, row.filing_status, problems)
            )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=None, help="owner-role DSN (else MIGRATION_DATABASE_URL)")
    args = parser.parse_args()
    findings = asyncio.run(audit(_owner_url(args.database_url)))
    if not findings:
        print("auxiliary-schedules audit: every stored row is complete.")
        return 0
    print(f"auxiliary-schedules audit: {len(findings)} row(s) missing or mis-typed keys:")
    for set_id, workspace_id, year, jurisdiction, filing_status, problems in findings:
        scope = str(workspace_id) if workspace_id else "suite-default seed"
        print(f"  {year} {jurisdiction}/{filing_status} workspace={scope} id={set_id}")
        for problem in problems:
            print(f"    - {problem}")
    print("These rows make the engine REFUSE to compute (no silent zeros). Fix via a")
    print("complete PUT /api/v1/admin/tax-bracket-sets; this script writes nothing.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
