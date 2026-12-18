"""Machine-readable contracts between artifax-agent and the embedded Falsum core (Layer 0, pure Pydantic v2)."""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


class FalsumVerdict(str, Enum):
    VERIFIED_DISCOVERY = "VERIFIED_DISCOVERY"
    VERIFIED_BOUNDARY_DISCOVERY = "VERIFIED_BOUNDARY_DISCOVERY"
    VERIFIED_FALSIFICATION = "VERIFIED_FALSIFICATION"
    COMPUTED_NO_CLAIM = "COMPUTED_NO_CLAIM"
    INCONCLUSIVE_UNVERIFIED = "INCONCLUSIVE_UNVERIFIED"
    REFUSED_IMPOSSIBLE = "REFUSED_IMPOSSIBLE"
    REFUSED_UNSUITABLE = "REFUSED_UNSUITABLE"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"


class ProofMode(str, Enum):
    DUAL_MODE1_Z3_UNSAT = "DUAL_MODE1_Z3_UNSAT"
    DUAL_MODE2A_INTERVAL_WITNESS = "DUAL_MODE2A_INTERVAL_WITNESS"
    DUAL_MODE2B_INTERVAL_BB = "DUAL_MODE2B_INTERVAL_BB"
    FIXED_POINT_KRAWCZYK_HURWITZ = "FIXED_POINT_KRAWCZYK_HURWITZ"
    BOUNDARY_BRACKET_CERTIFIED = "BOUNDARY_BRACKET_CERTIFIED"
    MODE1_REFUTATION_Z3_UNSAT = "MODE1_REFUTATION_Z3_UNSAT"
    MODE2A_REFUTATION_WITNESS = "MODE2A_REFUTATION_WITNESS"
    MODE2B_REFUTATION_INTERVAL_BB = "MODE2B_REFUTATION_INTERVAL_BB"
    NONE = "NONE"


class LockedConstantAnnotation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    symbol: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    value: float
    unit: str
    provenance_note: str = Field(..., max_length=160)


class DomainBoundHint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    symbol: str
    lo: float
    hi: float
    unit: str


class GroundingContext(BaseModel):
    """Read-only reference context injected into Falsum; never alters Claim Lock."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    task_lock_digest: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    locked_constants: tuple[LockedConstantAnnotation, ...] = ()
    active_domain_hints: tuple[DomainBoundHint, ...] = ()
    material_regime_notes: tuple[str, ...] = Field(default=(), max_length=12)


class IntervalBoxEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    symbol: str
    lo: float
    hi: float
    unit: str
    role: Literal["read_only_parameter", "input_port", "evolving_state", "output_port", "diagnostic"]


class IftSensitivityEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    output_symbol: str
    param_symbol: str
    partial_derivative: float
    normalized_elasticity: float
    method: Literal["IFT_ANALYTIC", "CENTRAL_FD", "NATIVE_SVD"]


class CounterexampleWitness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    point: dict[str, float]
    evaluated_margin_lo: float
    evaluated_margin_hi: float
    claim_expression: str
    enclosure_sound: bool


class Z3MusCore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    unsat_core_ids: tuple[str, ...]
    unsat_core_expressions: tuple[str, ...]
    consistency_checked: bool
    solver_time_ms: float


class GateAuditSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    phi_lock: bool
    phi_nonvac: bool
    phi_pure: bool
    phi_fid: bool
    phi_active: bool
    phi_epistemic: bool
    phi_novel: bool
    phi_nontrivial: bool
    failed_reason_codes: tuple[str, ...] = ()


class LlmCallTelemetry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    models_used: tuple[str, ...] = ()


class FalsumOutcomeEnvelope(BaseModel):
    """Canonical machine-readable receipt returned from embedded Falsum."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.falsum_outcome.v1"] = "artifax.falsum_outcome.v1"
    invocation_mode: Literal["MODE_A_NL", "MODE_B_STRUCTURED"]
    verdict: FalsumVerdict
    certification_basis: Literal["FORMAL_DETERMINISTIC", "ADVISORY_ONLY", "UNVERIFIED"]
    proof_mode: ProofMode
    reason_code: str | None = None
    vault_run_id: str
    vault_dir: str
    vault_manifest_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    cds_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    sciir_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    sciir_v2_payload: dict[str, Any] | None = None
    validity_domain_omega: tuple[IntervalBoxEntry, ...] = ()
    ift_sensitivities: tuple[IftSensitivityEntry, ...] = ()
    counterexample_witness: CounterexampleWitness | None = None
    z3_mus_core: Z3MusCore | None = None
    gate_audit: GateAuditSummary | None = None
    clarifying_questions: tuple[str, ...] = ()
    llm_telemetry: LlmCallTelemetry = Field(default_factory=LlmCallTelemetry)
    wall_clock_s: float = 0.0


class BudgetExceededAbort(Exception):
    """Raised synchronously inside an LLM client before socket open on budget breach."""

    def __init__(self, axis: str, requested: float, remaining: float, message: str):
        super().__init__(message)
        self.axis = axis
        self.requested = requested
        self.remaining = remaining


@runtime_checkable
class BudgetHookProtocol(Protocol):
    """Shared protocol satisfied by BudgetGovernor and injected into hypo_verify/llm/."""

    def reserve(
        self,
        *,
        scope: Literal["OUTER_AGENT", "FALSUM_MODE_A", "FALSUM_MODE_B"],
        cycle_id: int,
        model_id: str,
        prompt_tokens_est: int,
        max_output_tokens: int,
    ) -> str: ...

    def reconcile(
        self,
        reservation_id: str,
        *,
        actual_input_tokens: int,
        actual_output_tokens: int,
        status: Literal["COMMITTED", "PROVIDER_ERROR", "CANCELLED"],
    ) -> None: ...
