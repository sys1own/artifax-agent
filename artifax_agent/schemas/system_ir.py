"""Compositional multiphysics model (Layer 0, pure Pydantic v2): SystemModelIR sealed under tag 0x11."""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .task_spec import Q7, DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec, normalize_q7

__all__ = [
    "SlotRole", "ProgramKind", "FidelityTier", "PortSpec", "ComponentProvenance", "CertifiedComponent", "PortWire",
    "DesignVariableSpec", "SystemConstraintSpec", "ObjectiveSpec", "SccExecutionBlock", "SystemModelIR",
    "DESIGN_VAR", "GLOBAL_CONST", "OBJECTIVE", "CONSTRAINT",
]

DESIGN_VAR = "$DESIGN_VAR"
GLOBAL_CONST = "$GLOBAL_CONST"
OBJECTIVE = "$OBJECTIVE"
CONSTRAINT = "$CONSTRAINT"


class SlotRole(str, Enum):
    READ_ONLY_PARAMETER = "read_only_parameter"
    INPUT_PORT = "input_port"
    OUTPUT_PORT = "output_port"
    EVOLVING_STATE = "evolving_state"
    DIAGNOSTIC = "diagnostic"


class ProgramKind(str, Enum):
    ALGEBRAIC_MAP = "ALGEBRAIC_MAP"
    IMPLICIT_RESIDUAL = "IMPLICIT_RESIDUAL"
    ODE_SYSTEM = "ODE_SYSTEM"


class FidelityTier(int, Enum):
    CONSTANT_PROPERTY_0D = 1
    SEMI_EMPIRICAL_CORRELATION = 2
    VARIABLE_PROPERTY_THERMO = 3
    COUPLED_MULTIPHYSICS_ODE_DAE = 4


class PortSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(..., pattern=r"^([A-Za-z][A-Za-z0-9_]{0,47}|_dim_offset_[0-9]{1,36})$")
    role: SlotRole
    unit_expr: str
    si_dim_q7: Q7  # [M, L, T, I, Theta, N, J]
    domain_lo: float | None = None
    domain_hi: float | None = None
    default_value: float | None = None

    @model_validator(mode="after")
    def _offset_is_read_only(self) -> "PortSpec":
        if self.name.startswith("_dim_offset_") and self.role != SlotRole.READ_ONLY_PARAMETER:
            raise ValueError("generated dimensional offsets must be read-only parameters")
        return self

    @field_validator("si_dim_q7", mode="before")
    @classmethod
    def _norm_q7(cls, v: Any) -> Q7:
        return normalize_q7(v)


class ComponentProvenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    vault_run_id: str
    vault_manifest_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    sciir_digest: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"]
    proof_mode: str
    admitted_cycle: int
    supersedes_component_id: str | None = None


class CertifiedComponent(BaseModel):
    """A Falsum-certified physical law lifted from a sealed Vault bundle.

    Equation dicts (invar.expr.v1 JSON ASTs, never raw eval strings):
      {"kind": "assign",   "target": <port>, "expr": <ast>}                      ALGEBRAIC_MAP outputs
      {"kind": "residual", "unknown": <port>, "expr": <ast>, "lo": f, "hi": f}   IMPLICIT_RESIDUAL: expr(unknown) = 0
      {"kind": "ode",      "state": <port>, "rate": <ast>, "initial": <ast>,     ODE_SYSTEM: state(t_end) is the output
                           "t_end": f, "steps": n}
    """
    model_config = ConfigDict(frozen=True, extra="forbid")
    component_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,47}$")
    subsystem_tag: str
    program_kind: ProgramKind
    fidelity_tier: FidelityTier
    ports: tuple[PortSpec, ...]
    let_bindings: tuple[dict[str, Any], ...] = ()
    equations: tuple[dict[str, Any], ...]
    observables: tuple[dict[str, Any], ...] = ()
    constants: dict[str, tuple[float, str]] = Field(default_factory=dict)
    provenance: ComponentProvenance
    epistemic_scope: Literal["STANDARD_PHYSICS", "CONDITIONAL_SHBT_MODEL"] = "STANDARD_PHYSICS"
    shbt_pack_blake3: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    regime_tier: str | None = None
    iface_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")  # Tag 0x12
    body_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")   # Tag 0x13

    def port(self, name: str) -> PortSpec | None:
        return next((p for p in self.ports if p.name == name), None)

    def ports_with_role(self, *roles: SlotRole) -> tuple[PortSpec, ...]:
        return tuple(p for p in self.ports if p.role in roles)


class PortWire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    wire_id: str
    src_component: str  # component_id | "$DESIGN_VAR" | "$GLOBAL_CONST"
    src_port: str
    dst_component: str  # component_id | "$OBJECTIVE" | "$CONSTRAINT"
    dst_port: str
    # Exact deterministic linear conversion y_dst = unit_scale * y_src + unit_offset
    unit_scale: float = 1.0
    unit_offset: float = 0.0
    is_feedback_tear_edge: bool = False


class SccExecutionBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    block_id: int
    kahn_layer: int
    component_ids: tuple[str, ...]
    is_cyclic_scc: bool
    tear_variables: tuple[str, ...] = ()  # "<component_id>.<input_port>"
    solver_strategy: Literal["SEQUENTIAL_EVAL", "DEUFLHARD_NEWTON_ANDERSON", "COUPLED_ODE_DAE"]


class SystemModelIR(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.system_ir.v1"] = "artifax.system_ir.v1"
    snapshot_seq: int
    parent_digest: str | None = None
    task_lock_digest: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    physics_profile: Literal["STANDARD", "SHBT_EXTENDED", "AUTO_FRONTIER"] = "STANDARD"
    epistemic_scope: Literal["STANDARD_PHYSICS", "CONDITIONAL_SHBT_MODEL"] = "STANDARD_PHYSICS"
    shbt_pack_blake3: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    global_constants: dict[str, tuple[float, str, Q7]]
    design_variables: tuple[DesignVariableSpec, ...]
    components: tuple[CertifiedComponent, ...]
    superseded_lineage: tuple[tuple[str, str, int], ...] = ()
    wires: tuple[PortWire, ...]
    objectives: tuple[ObjectiveSpec, ...]
    constraints: tuple[SystemConstraintSpec, ...]
    execution_plan: tuple[SccExecutionBlock, ...] = ()
    model_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")  # Tag 0x11

    @field_validator("global_constants", mode="before")
    @classmethod
    def _norm_gc_q7(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: (float(val[0]), str(val[1]), normalize_q7(val[2])) for k, val in v.items()}
        return v

    def get_component(self, component_id: str) -> CertifiedComponent | None:
        return next((c for c in self.components if c.component_id == component_id), None)

    def find_scc_containing(self, component_id: str) -> SccExecutionBlock | None:
        return next((b for b in self.execution_plan if component_id in b.component_ids), None)
