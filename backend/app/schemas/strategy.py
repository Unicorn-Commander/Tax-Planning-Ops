from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.engines.strategy_roi import SavingsMethod

# engines/strategy_roi.py::_applicability knows exactly two rules; anything
# else persists but silently never fires (review 5720 P2).
_RULE_VALUE_TYPES: dict[str, type] = {"min_agi_cents": int, "requires_schedule_c": bool}


class StrategyLibraryIn(BaseModel):
    # TPO-MA-BATCH-1 T4: this body is loop-assigned onto the library row
    # (services/strategies.py:28) and later feeds the ROI engine, so the
    # engine's vocabulary is now the schema's: savings_method is the engine's
    # enum, applicability_rules accepts only the two rules the engine reads
    # (min_agi_cents a strict int, bool excluded; requires_schedule_c a
    # bool), and extra top-level fields are refused, not dropped.
    model_config = ConfigDict(extra="forbid")

    name: str
    category: str
    description: str
    client_facing_copy: str
    default_amount_cents: int | None = None
    savings_method: SavingsMethod = "amount_x_effective_rate"
    custom_rate: Decimal | None = None
    applicability_rules: dict[str, Any] = Field(default_factory=dict)
    statutory_cap_cents: int | None = None
    citation: str | None = None
    is_active: bool = True
    sort_order: int = 0
    tax_year_applicability: list[int] = Field(default_factory=list)

    @field_validator("applicability_rules")
    @classmethod
    def _rules_must_match_engine(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(value) - set(_RULE_VALUE_TYPES))
        if unknown:
            raise ValueError("unknown applicability rule(s): " + ", ".join(unknown))
        bad = sorted(
            key
            for key, rule_value in value.items()
            if not isinstance(rule_value, _RULE_VALUE_TYPES[key])
            or (key == "min_agi_cents" and isinstance(rule_value, bool))
        )
        if bad:
            raise ValueError("applicability rule value(s) have wrong type: " + ", ".join(bad))
        return value


class StrategyLibraryOut(StrategyLibraryIn):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID


class AddClientStrategyRequest(BaseModel):
    strategy_id: UUID
    disposition: str = "recommended"
    amount_cents: int
    status_flag: str = "explore"
    advisor_note: str | None = None
    manual_savings_cents: int | None = None


class ClientStrategyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    client_tax_year_id: UUID
    strategy_id: UUID
    disposition: str
    amount_cents: int
    effective_rate_used: Decimal
    estimated_savings_cents: int
    status_flag: str
    advisor_note: str | None
