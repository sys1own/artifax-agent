"""Problem-space map: per-bottleneck evidence that survives across cycles (Layer 0, pure Pydantic v2).

No new trust: a limit is promoted only from evidence already sealed or verified elsewhere (a Falsum positive certificate
admitted through Vault Manifest v2, an existing certified bound, or the 0x17 prover) and is stored as *pointers* to digests
`artifax audit` already recomputes. The map lives in `runs.fsm_context_json`; there is no new seal tag and no DDL.
"""
from __future__ import annotations

from enum import Enum, IntEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["BottleneckStatus", "FailureKind", "Stage", "GainKind", "LimitProvenance", "RefutedRegion", "MechanismLimit",
           "StructuredFailureHint", "BottleneckState", "ProblemSpaceMap"]


class BottleneckStatus(str, Enum):
    OPEN = "OPEN"
    BLOCKED_FORMULATION = "BLOCKED_FORMULATION"
    PARTIALLY_BOUNDED = "PARTIALLY_BOUNDED"
    RESOLVED = "RESOLVED"
    PHYSICAL_LIMIT_CERTIFIED = "PHYSICAL_LIMIT_CERTIFIED"


class FailureKind(str, Enum):
    PHYSICAL_LIMIT = "PHYSICAL_LIMIT"
    SUBREGION_REFUTED = "SUBREGION_REFUTED"
    INTERVAL_DEPENDENCY = "INTERVAL_DEPENDENCY"
    DOMAIN_POLE = "DOMAIN_POLE"
    SYMBOL_OR_UNIT_ERROR = "SYMBOL_OR_UNIT_ERROR"
    SCHEMA_OR_AST_ERROR = "SCHEMA_OR_AST_ERROR"
    SOLVER_OR_BUDGET_LIMIT = "SOLVER_OR_BUDGET_LIMIT"
    MODEL_CONFLICT = "MODEL_CONFLICT"
    SCOPE_ERROR = "SCOPE_ERROR"
    REPEAT_NO_GAIN = "REPEAT_NO_GAIN"


class Stage(IntEnum):
    """How deep a cycle got; deeper means more information was obtained."""
    SCHEMA = 0
    PROJECTION = 1
    PREFLIGHT = 2
    FALSUM_INPUT = 3
    FALSUM_VERDICT = 4
    GATE_L1 = 5
    GATE_L2 = 6
    GATE_L3 = 7
    GATE_L4 = 8
    COMMIT = 9


class GainKind(str, Enum):
    CAPABILITY_EXPANDED = "CAPABILITY_EXPANDED"
    REGION_NARROWED = "REGION_NARROWED"
    FORMULATION_FAULT_REMOVED = "FORMULATION_FAULT_REMOVED"
    LIMIT_CERTIFIED = "LIMIT_CERTIFIED"
    FRONTIER_CONTRACTED = "FRONTIER_CONTRACTED"
    NONE = "NONE"


class LimitProvenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["CERTIFIED_BOUND_BELOW_TARGET", "TARGET_ATTAINABILITY_CERTIFIED", "INFEASIBILITY_0X17"]
    scope: Literal["CERTIFIED_LAWS", "TASKSPEC_ONLY"] = "CERTIFIED_LAWS"
    cycle_id: int
    vault_run_id: str | None = None
    vault_manifest_blake3: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    proof_mode: str | None = None
    certificate_blake3: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    bound: float | None = None
    target: float | None = None
    model_blake3: str | None = None
    #: every active component the proof was composed from; a later supersession of any of them re-opens a CERTIFIED_LAWS limit
    component_ids: tuple[str, ...] = Field(default=(), max_length=32)
    mus_labels: tuple[str, ...] = Field(default=(), max_length=8)


class RefutedRegion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    entry_blake3: str
    cycle_id: int
    claim_family: str
    witness: dict[str, float] | None = None
    margin_lo: float | None = None
    margin_hi: float | None = None
    proof_mode: str | None = None
    whole_box: bool = False
    box: dict[str, tuple[float, float]] = Field(default_factory=dict)
    law_range: tuple[float, float] | None = None
    tight_bound: float | None = None


class MechanismLimit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    component_hint: str
    claim_family: str
    entry_blake3: str
    cycle_id: int
    proof_mode: str
    ceiling: float | None = None


class StructuredFailureHint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    hint_id: str
    cycle_id: int
    bottleneck_id: str
    kind: FailureKind
    family: Literal["PHYSICS", "MECHANICAL"]
    code: str
    stage: Stage
    offenders: tuple[str, ...] = Field(default=(), max_length=6)
    evidence: dict[str, Any] = Field(default_factory=dict)
    directive: str = Field(..., max_length=260)
    forbids: tuple[str, ...] = ()
    permits_retry: bool = True
    transition: Literal["NONE", "TO_BLOCKED_FORMULATION", "TO_PARTIALLY_BOUNDED", "CLEAR_BLOCK",
                        "TO_PHYSICAL_LIMIT_CERTIFIED"] = "NONE"
    provenance: dict[str, str] = Field(default_factory=dict)


class BottleneckState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    bottleneck_id: str
    intent: str = ""
    objective_id: str = ""
    status: BottleneckStatus = BottleneckStatus.OPEN
    first_cycle: int = 0
    last_cycle: int = 0
    attempts: int = 0
    best_stage: int = 0
    friction: dict[str, int] = Field(default_factory=dict)
    refuted_regions: tuple[RefutedRegion, ...] = Field(default=(), max_length=6)
    mechanism_limits: tuple[MechanismLimit, ...] = Field(default=(), max_length=6)
    bounded_interval: tuple[float | None, float | None] | None = None
    limit: LimitProvenance | None = None
    #: a limit that a later supersession invalidated, kept as historical context only (never re-used as evidence)
    superseded_limits: tuple[LimitProvenance, ...] = Field(default=(), max_length=4)
    resolved_by: str | None = None
    probe_attempts: dict[str, str] = Field(default_factory=dict)
    hints: tuple[StructuredFailureHint, ...] = Field(default=(), max_length=8)
    evidence_quality: Literal["FULL", "LEGACY_NO_PROOF_MODE"] = "FULL"


class ProblemSpaceMap(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.problem_space.v1"] = "artifax.problem_space.v1"
    task_lock_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    epoch: int = 0
    bottlenecks: dict[str, BottleneckState] = Field(default_factory=dict, max_length=64)
    gain_log: tuple[dict[str, Any], ...] = Field(default=(), max_length=24)
