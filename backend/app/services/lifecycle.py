from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tax_config import TaxBracketSet
from app.models.tax_year import AuditJournal, ClientTaxYear
from app.services.audit import append_audit_event, verify_audit_chain
from app.services.tax_config import resolve_bracket_set


def bracket_snapshot(bracket_set: TaxBracketSet) -> dict[str, Any]:
    return {
        "id": str(bracket_set.id),
        "tax_year": bracket_set.tax_year,
        "jurisdiction": bracket_set.jurisdiction,
        "filing_status": bracket_set.filing_status,
        "standard_deduction_cents": bracket_set.standard_deduction_cents,
        "auxiliary_schedules": bracket_set.auxiliary_schedules,
        "rows": [
            {
                "lower_bound_cents": row.lower_bound_cents,
                "upper_bound_cents": row.upper_bound_cents,
                "rate": str(row.rate),
                "ordinal": row.ordinal,
            }
            for row in bracket_set.rows
        ],
    }


async def finalize_plan(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    plan_tax_year_id: UUID,
) -> ClientTaxYear:
    # TPO-TWICE-F2: lock the row being finalized BEFORE the replay check.
    # The check-then-act below (finalized_at + prior event) races two
    # concurrent finalizes: both read the unfinalized row and both finalize.
    # FOR UPDATE serializes them in the same transaction; the loser sees the
    # winner's committed state and takes the replay path.
    plan = (
        await db.execute(
            select(ClientTaxYear).where(ClientTaxYear.id == plan_tax_year_id).with_for_update()
        )
    ).scalar_one_or_none()
    if plan is None or plan.role != "plan":
        raise LookupError("plan year not found")
    # TPO-F92-CONFIRM: a replayed finalize (double-click, retried request)
    # must not re-stamp finalized_at, re-pin the bracket config or append a
    # second "plan_finalized" audit event. The first finalize set
    # finalized_at and appended that event for this aggregate — if both are
    # present this call is a replay: return the plan as-is.
    if plan.finalized_at is not None:
        previous_event = await db.scalar(
            select(AuditJournal)
            .where(
                AuditJournal.workspace_id == workspace_id,
                AuditJournal.event_type == "plan_finalized",
                AuditJournal.aggregate_type == "client_tax_year",
                AuditJournal.aggregate_id == plan.id,
            )
            .order_by(AuditJournal.created_at.desc(), AuditJournal.id.desc())
        )
        if previous_event is not None:
            return plan
    bracket_set = await resolve_bracket_set(
        db, tax_year=plan.tax_year, filing_status=plan.filing_status
    )
    if bracket_set is None:
        raise LookupError("tax bracket set not found")
    plan.is_locked = True
    plan.finalized_at = datetime.now(UTC)
    plan.pinned_bracket_config = bracket_snapshot(bracket_set)
    await db.flush()
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="plan_finalized",
        aggregate_type="client_tax_year",
        aggregate_id=plan.id,
        payload={
            "pinned_bracket_set_id": str(bracket_set.id),
            "finalized_at": (
                plan.finalized_at.isoformat() if plan.finalized_at else None
            ),
        },
    )
    return plan


async def verify_workspace_audit_chain(db: AsyncSession, workspace_id: UUID) -> bool:
    return await verify_audit_chain(db, workspace_id)
