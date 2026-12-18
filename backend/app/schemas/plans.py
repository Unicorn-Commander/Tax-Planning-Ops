from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, field_validator

from app.engines.form1040 import Form1040Inputs

# TPO-MA-3: the only keys the projection engine understands. Assumptions are
# merged into the snapshot inputs and persisted verbatim (services/plans.py),
# so anything outside the engine's fields — and their *_delta_cents delta
# forms — is refused at the door instead of round-tripping into the snapshot
# JSONB.
_ENGINE_INPUT_KEYS = frozenset(Form1040Inputs.model_fields)
ALLOWED_ASSUMPTION_KEYS: frozenset[str] = _ENGINE_INPUT_KEYS | frozenset(
    f"{key}_delta_cents" for key in _ENGINE_INPUT_KEYS
)


class CreatePlanRequest(BaseModel):
    base_tax_year_id: UUID
    target_tax_year: int


class UpdateAssumptionsRequest(BaseModel):
    assumptions: dict[str, Any]

    @field_validator("assumptions")
    @classmethod
    def _keys_must_be_engine_fields(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(value) - ALLOWED_ASSUMPTION_KEYS)
        if unknown:
            raise ValueError("unknown assumption key(s): " + ", ".join(unknown))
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
