"""Budget contracts (Layer 0, pure Pydantic v2): pricing, limits and the reservation ledger record."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

BudgetScope = Literal["OUTER_AGENT", "FALSUM_MODE_A", "FALSUM_MODE_B"]
ReservationStatus = Literal["PENDING", "COMMITTED", "PROVIDER_ERROR", "CANCELLED", "CRASH_CHARGED"]
ReconcileStatus = Literal["COMMITTED", "PROVIDER_ERROR", "CANCELLED"]


class ModelPricingRate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    model_id: str
    input_usd_per_1m: float = Field(..., ge=0.0)
    output_usd_per_1m: float = Field(..., ge=0.0)
    cached_input_usd_per_1m: float | None = None


class BudgetLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    max_total_input_tokens: int = Field(default=500_000, gt=0)
    max_total_output_tokens: int = Field(default=150_000, gt=0)
    max_tokens_per_cycle: int = Field(default=35_000, gt=0)
    max_tokens_per_falsum_run: int = Field(default=25_000, gt=0)
    max_cost_usd: float = Field(default=2.00, gt=0.0)
    max_cycles: int = Field(default=40, gt=0)
    max_wall_clock_s: float = Field(default=3600.0, gt=0.0)
    max_consecutive_llm_errors: int = Field(default=4, gt=0)
    pricing_safety_multiplier: float = Field(default=1.10, ge=1.0)
    fail_closed_unknown_model_price: bool = True


class BudgetUsage(BaseModel):
    """Aggregated committed + crash-charged + pending usage (worst case for pending rows)."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    total_in: int = 0
    total_out: int = 0
    total_cost: float = 0.0
    cycle_tok: int = 0
    falsum_tok: int = 0
    pending_count: int = 0
    crash_charged_count: int = 0
    committed_count: int = 0


class BudgetRemaining(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cycles: int
    wall_clock_s: float
