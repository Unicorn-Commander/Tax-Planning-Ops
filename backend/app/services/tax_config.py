from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, TypeGuard
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.engines.form1040 import AuxiliaryConfig, RateBracket, TaxConfig, validate_brackets
from app.models.tax_config import TaxBracketRow, TaxBracketSet
from app.schemas.tax_config import TaxBracketSetIn
from app.services.audit import append_audit_event


class TaxBracketConfigError(ValueError):
    """An auxiliary_schedules payload is incomplete or malformed.

    On the write path the PUT route maps it to 422; on the read path it is a
    refusal to compute. A missing key must NEVER default to a silent zero:
    a zero NIIT rate, zero Additional Medicare rate or zero capital-loss
    limit changes the tax quietly instead of failing loudly (TPO-MSD2-T1).
    """


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_rate(value: Any, path: str, problems: list[str]) -> None:
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError):
        problems.append(f"{path} (not a number)")
        return
    if not rate.is_finite() or rate < 0 or rate > 1:
        problems.append(f"{path} (must be a finite rate between 0 and 1)")


def _check_multiplier(value: Any, path: str, problems: list[str]) -> None:
    """Safe-harbor factors are multipliers, not rates: 110% (1.1) is legal."""
    try:
        factor = Decimal(str(value))
    except (InvalidOperation, ValueError):
        problems.append(f"{path} (not a number)")
        return
    if not factor.is_finite() or factor < 0:
        problems.append(f"{path} (must be a finite non-negative multiplier)")


def _check_ltcg_row(row: Any, path: str, problems: list[str]) -> None:
    """Shape-check one ltcg_brackets entry so RateBracket(**row) cannot raise."""
    if not isinstance(row, dict):
        problems.append(f"{path} (must be a JSON object)")
        return
    lower_path = f"{path}.lower_bound_cents"
    if "lower_bound_cents" not in row:
        problems.append(lower_path)
    elif not _is_int(row["lower_bound_cents"]) or row["lower_bound_cents"] < 0:
        problems.append(f"{lower_path} (must be a non-negative integer cents)")
    upper_path = f"{path}.upper_bound_cents"
    if "upper_bound_cents" not in row:
        problems.append(upper_path)
    elif row["upper_bound_cents"] is not None and (
        not _is_int(row["upper_bound_cents"]) or row["upper_bound_cents"] < 0
    ):
        problems.append(f"{upper_path} (must be null or a non-negative integer cents)")
    rate_path = f"{path}.rate"
    if "rate" not in row:
        problems.append(rate_path)
    else:
        _check_rate(row["rate"], rate_path, problems)


def find_auxiliary_problems(payload: dict[str, Any]) -> list[str]:
    """List every problem with one filing status's auxiliary_schedules block.

    Required keys (right types): niit.{threshold_cents,rate},
    additional_medicare.{threshold_cents,rate}, capital_loss_limit_cents,
    ltcg_brackets (a NON-EMPTY list of well-formed {lower_bound_cents,
    upper_bound_cents, rate} rows; an empty list would tax LTCG and qualified
    dividends at 0% in form1040.py instead of refusing), qbi.limit_rate when
    present, safe_harbor.{current_year_rate, prior_year_rate,
    high_agi_prior_year_rate, high_agi_threshold_cents} and
    quarterly_due_dates (exactly four ISO date strings): services/quarterly.py
    indexes all of them, so a stored row without one must refuse to compute
    instead of KeyErroring into a 500.
    Used by the write gate, the read gate and the read-only audit script.
    """
    if not isinstance(payload, dict):
        return ["auxiliary_schedules (must be a JSON object)"]
    problems: list[str] = []
    for name in ("niit", "additional_medicare"):
        block = payload.get(name)
        if block is None:
            problems.append(name)
            continue
        if not isinstance(block, dict):
            problems.append(f"{name} (must be a JSON object)")
            continue
        threshold_path = f"{name}.threshold_cents"
        if "threshold_cents" not in block:
            problems.append(threshold_path)
        elif not _is_int(block["threshold_cents"]) or block["threshold_cents"] < 0:
            problems.append(f"{threshold_path} (must be a non-negative integer cents)")
        rate_path = f"{name}.rate"
        if "rate" not in block:
            problems.append(rate_path)
        else:
            _check_rate(block["rate"], rate_path, problems)
    limit = payload.get("capital_loss_limit_cents")
    if "capital_loss_limit_cents" not in payload:
        problems.append("capital_loss_limit_cents")
    elif not _is_int(limit) or limit < 0:
        problems.append("capital_loss_limit_cents (must be a non-negative integer cents)")
    ltcg = payload.get("ltcg_brackets")
    if "ltcg_brackets" not in payload:
        problems.append("ltcg_brackets")
    elif not isinstance(ltcg, list) or not ltcg:
        problems.append("ltcg_brackets (must be a non-empty list of rate rows)")
    else:
        for index, row in enumerate(ltcg):
            _check_ltcg_row(row, f"ltcg_brackets[{index}]", problems)
    qbi = payload.get("qbi")
    if qbi is not None:
        if not isinstance(qbi, dict):
            problems.append("qbi (must be a JSON object)")
        elif qbi.get("limit_rate") is not None:
            _check_rate(qbi["limit_rate"], "qbi.limit_rate", problems)
    safe_harbor = payload.get("safe_harbor")
    if safe_harbor is None:
        problems.append("safe_harbor")
    elif not isinstance(safe_harbor, dict):
        problems.append("safe_harbor (must be a JSON object)")
    else:
        for name in ("current_year_rate", "prior_year_rate", "high_agi_prior_year_rate"):
            path = f"safe_harbor.{name}"
            if name not in safe_harbor:
                problems.append(path)
            else:
                _check_multiplier(safe_harbor[name], path, problems)
        threshold_path = "safe_harbor.high_agi_threshold_cents"
        if "high_agi_threshold_cents" not in safe_harbor:
            problems.append(threshold_path)
        elif not _is_int(safe_harbor["high_agi_threshold_cents"]) or (
            safe_harbor["high_agi_threshold_cents"] < 0
        ):
            problems.append(f"{threshold_path} (must be a non-negative integer cents)")
    due_dates = payload.get("quarterly_due_dates")
    if due_dates is None:
        problems.append("quarterly_due_dates")
    elif not isinstance(due_dates, list) or len(due_dates) != 4:
        problems.append("quarterly_due_dates (must be a list of exactly 4 ISO dates)")
    else:
        for index, item in enumerate(due_dates):
            path = f"quarterly_due_dates[{index}]"
            if not isinstance(item, str):
                problems.append(f"{path} (must be an ISO date string)")
                continue
            try:
                date.fromisoformat(item)
            except ValueError:
                problems.append(f"{path} (not a valid ISO date)")
    return problems


def validate_auxiliary_schedules(payload: dict[str, Any]) -> None:
    """Gate one filing status's auxiliary_schedules; raise with the key names."""
    problems = find_auxiliary_problems(payload)
    if problems:
        raise TaxBracketConfigError(
            "auxiliary_schedules is incomplete; missing or invalid keys: "
            + ", ".join(problems)
        )


def _auxiliary_from_json(payload: dict[str, Any]) -> AuxiliaryConfig:
    validate_auxiliary_schedules(payload)
    niit = payload["niit"]
    medicare = payload["additional_medicare"]
    qbi = payload.get("qbi") or {}
    aux = AuxiliaryConfig(
        ltcg_brackets=[RateBracket(**row) for row in payload["ltcg_brackets"]],
        niit_threshold_cents=int(niit["threshold_cents"]),
        niit_rate=Decimal(str(niit["rate"])),
        additional_medicare_threshold_cents=int(medicare["threshold_cents"]),
        additional_medicare_rate=Decimal(str(medicare["rate"])),
        capital_loss_limit_cents=int(payload["capital_loss_limit_cents"]),
    )
    if qbi.get("limit_rate") is not None:
        aux.qbi_limit_rate = Decimal(str(qbi["limit_rate"]))
    return aux


def to_engine_config(bracket_set: TaxBracketSet) -> TaxConfig:
    return TaxConfig(
        tax_year=bracket_set.tax_year,
        filing_status=bracket_set.filing_status,
        standard_deduction_cents=bracket_set.standard_deduction_cents,
        ordinary_brackets=[
            RateBracket(
                lower_bound_cents=row.lower_bound_cents,
                upper_bound_cents=row.upper_bound_cents,
                rate=row.rate,
            )
            for row in bracket_set.rows
        ],
        auxiliary=_auxiliary_from_json(bracket_set.auxiliary_schedules),
    )


async def resolve_bracket_set(
    db: AsyncSession,
    *,
    tax_year: int,
    filing_status: str,
    jurisdiction: str = "federal",
) -> TaxBracketSet | None:
    """Prefer a firm override (workspace_id set, visible via RLS) over the
    suite-default seed (workspace_id IS NULL). RLS already scopes overrides to
    the caller's workspace, so we order workspace_id NULLS LAST and take the
    first match — the firm row wins when present, else the seed."""
    result = await db.execute(
        select(TaxBracketSet)
        .options(selectinload(TaxBracketSet.rows))
        .where(
            TaxBracketSet.tax_year == tax_year,
            TaxBracketSet.jurisdiction == jurisdiction,
            TaxBracketSet.filing_status == filing_status,
        )
        .order_by(TaxBracketSet.workspace_id.is_(None))
    )
    return result.scalars().first()


async def list_bracket_sets(
    db: AsyncSession, workspace_id: UUID | None = None
) -> list[TaxBracketSet]:
    stmt = select(TaxBracketSet).options(selectinload(TaxBracketSet.rows)).order_by(
        TaxBracketSet.tax_year, TaxBracketSet.filing_status
    )
    if workspace_id is not None:
        stmt = stmt.where(TaxBracketSet.workspace_id == workspace_id)
    result = await db.execute(stmt)
    return list(result.scalars().unique().all())


async def upsert_bracket_set(
    db: AsyncSession,
    payload: TaxBracketSetIn,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
) -> TaxBracketSet:
    validation = validate_brackets(
        [
            RateBracket(
                lower_bound_cents=row.lower_bound_cents,
                upper_bound_cents=row.upper_bound_cents,
                rate=row.rate,
            )
            for row in payload.rows
        ]
    )
    if not validation.valid:
        raise ValueError("; ".join(validation.errors))
    validate_auxiliary_schedules(payload.auxiliary_schedules)

    # A firm only ever writes its OWN override (never the suite-default NULL
    # seed, never another tenant's row). Ignore any workspace_id in the body.
    existing = await db.scalar(
        select(TaxBracketSet)
        .options(selectinload(TaxBracketSet.rows))
        .where(
            TaxBracketSet.workspace_id == workspace_id,
            TaxBracketSet.tax_year == payload.tax_year,
            TaxBracketSet.jurisdiction == payload.jurisdiction,
            TaxBracketSet.filing_status == payload.filing_status,
        )
    )
    is_update = existing is not None
    bracket_set = existing or TaxBracketSet()
    bracket_set.workspace_id = workspace_id
    bracket_set.tax_year = payload.tax_year
    bracket_set.jurisdiction = payload.jurisdiction
    bracket_set.filing_status = payload.filing_status
    bracket_set.standard_deduction_cents = payload.standard_deduction_cents
    bracket_set.auxiliary_schedules = payload.auxiliary_schedules
    bracket_set.notes = payload.notes
    db.add(bracket_set)
    await db.flush()
    await db.execute(delete(TaxBracketRow).where(TaxBracketRow.bracket_set_id == bracket_set.id))
    for row in sorted(payload.rows, key=lambda item: item.ordinal):
        db.add(
            TaxBracketRow(
                bracket_set_id=bracket_set.id,
                lower_bound_cents=row.lower_bound_cents,
                upper_bound_cents=row.upper_bound_cents,
                rate=row.rate,
                ordinal=row.ordinal,
            )
        )
    await db.flush()
    await db.refresh(bracket_set, attribute_names=["rows"])
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="tax_bracket_set_updated" if is_update else "tax_bracket_set_created",
        aggregate_type="tax_bracket_set",
        aggregate_id=bracket_set.id,
        payload={
            "tax_year": payload.tax_year,
            "jurisdiction": payload.jurisdiction,
            "filing_status": payload.filing_status,
            "standard_deduction_cents": payload.standard_deduction_cents,
            "row_count": len(payload.rows),
        },
    )
    return bracket_set
