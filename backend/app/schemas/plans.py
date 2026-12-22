from __future__ import annotations

from types import UnionType
from typing import Any, Union, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, field_validator

from app.engines.form1040 import Form1040Inputs


def _is_int_field(annotation: Any) -> bool:
    """True for an integer (cents) engine field, optional or not."""
    if annotation is int:
        return True
    if get_origin(annotation) in (Union, UnionType):
        return {a for a in get_args(annotation) if a is not type(None)} == {int}
    return False


# TPO-MA-3: the only keys the projection engine understands. Assumptions are
# merged into the snapshot inputs and persisted verbatim (services/plans.py),
# so anything outside this set is refused at the door instead of round-tripping
# into the snapshot JSONB. T1 (review 5719/5720): filing_status is OWNED BY THE
# PLAN YEAR - the bracket set resolves from plan_year.filing_status
# (services/plans.py) and the engine rejects a conflicting input
# (engines/form1040.py) - so both it and its *_delta_cents form are excluded,
# and *_delta_cents is built only for integer cents fields (a delta of
# int("single") was a 500).
_INT_INPUT_KEYS = frozenset(
    name for name, f in Form1040Inputs.model_fields.items() if _is_int_field(f.annotation)
)
NULLABLE_INT_ASSUMPTION_KEYS: frozenset[str] = frozenset(
    name
    for name, f in Form1040Inputs.model_fields.items()
    if _is_int_field(f.annotation) and get_origin(f.annotation) in (Union, UnionType)
)
ALLOWED_ASSUMPTION_KEYS: frozenset[str] = _INT_INPUT_KEYS | frozenset(
    f"{key}_delta_cents" for key in _INT_INPUT_KEYS
)


class CreatePlanRequest(BaseModel):
    base_tax_year_id: UUID
    target_tax_year: int


def _is_strict_cents(value: Any) -> bool:
    # bool is a subclass of int: True would "add one cent" silently, and
    # int(1999.99) truncates while the snapshot and audit keep the original
    # value (review 5719 P2-2 / 5720 P2: a money audit disagreeing with the
    # calculation). Only a real int passes.
    return isinstance(value, int) and not isinstance(value, bool)


class UpdateAssumptionsRequest(BaseModel):
    assumptions: dict[str, Any]

    @field_validator("assumptions")
    @classmethod
    def _keys_and_values_must_be_engine_types(
        cls, value: dict[str, Any]
    ) -> dict[str, Any]:
        unknown = sorted(set(value) - ALLOWED_ASSUMPTION_KEYS)
        if unknown:
            raise ValueError("unknown assumption key(s): " + ", ".join(unknown))
        bad = sorted(
            key
            for key, val in value.items()
            if not (
                _is_strict_cents(val)
                or (val is None and key in NULLABLE_INT_ASSUMPTION_KEYS)
            )
        )
        if bad:
            raise ValueError(
                "assumption value(s) must be integer cents: " + ", ".join(bad)
            )
        return value


class ProjectionSnapshotRead(BaseModel):
    client_tax_year_id: UUID
    tax_year: int
    role: str
    inputs: dict[str, Any]
    assumptions: dict[str, Any]
    total_income_cents: int
    agi_cents: int
    taxable_income_cents: int
    total_tax_cents: int
    marginal_rate: str
    effective_rate: str
    delta_total_tax_cents: int | None = None


class PlanProjectionRead(BaseModel):
    current: ProjectionSnapshotRead
    next_year: ProjectionSnapshotRead
