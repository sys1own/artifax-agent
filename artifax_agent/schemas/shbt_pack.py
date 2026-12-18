"""Sealed opt-in SHBT Physics Extension Pack schemas (Layer 0, pure Pydantic v2).

These schemas describe the BLAKE3-sealed (`0x18`) `shbt_pack.v1` knowledge pack stored under
`artifax_agent/data/shbt_pack/`. They are pure data contracts and are NEVER loaded automatically
in `STANDARD` physics_profile mode.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .system_ir import PortSpec
from .task_spec import Q7

__all__ = [
    "PhysicsProfile",
    "EpistemicScope",
    "ShbtRegimeTier",
    "ShbtProvenance",
    "ShbtConstantEntry",
    "ShbtReferenceProbe",
    "ShbtLawEntry",
    "ShbtNoGoInvariant",
    "ShbtRegimeRule",
    "ShbtIndexRule",
    "ShbtPackManifest",
]

PhysicsProfile = Literal["STANDARD", "SHBT_EXTENDED", "AUTO_FRONTIER"]
EpistemicScope = Literal["STANDARD_PHYSICS", "CONDITIONAL_SHBT_MODEL"]
ShbtRegimeTier = Literal[
    "UNIVERSAL_FOUNDATION",
    "TIER_A_PURE_DARK",
    "TIER_B_LAB",
    "TIER_B_MOBILE",
    "TIER_C_CONTINGENCY",
]


class ShbtProvenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    repo: str = Field(..., min_length=1, max_length=64)
    commit_sha: str = Field(..., pattern=r"^[0-9a-f]{40}$")
    file_path: str = Field(..., min_length=1, max_length=240)
    symbol_or_thm: str = Field(..., min_length=1, max_length=240)


class ShbtConstantEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    symbol: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    exact_rational: tuple[int, int] | None = None
    value_f64: float
    unit_expr: str
    si_dim_q7: Q7
    regime_tier: ShbtRegimeTier
    domain: str
    description: str = Field(..., max_length=400)
    provenance: ShbtProvenance


class ShbtReferenceProbe(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    inputs: dict[str, float]
    expected_outputs: dict[str, float]
    rtol: float = Field(default=1e-9, gt=0.0)


class ShbtLawEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    law_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    domain: str
    regime_tier: ShbtRegimeTier
    fidelity_tier: int = Field(..., ge=1, le=4)
    description: str = Field(..., max_length=500)
    ports: tuple[PortSpec, ...] = Field(..., min_length=1)
    let_bindings: tuple[dict[str, Any], ...] = ()
    equations: tuple[dict[str, Any], ...] = Field(..., min_length=1)
    mode_b_target_form_template: dict[str, Any]
    assumptions: tuple[str, ...] = ()
    reference_probes: tuple[ShbtReferenceProbe, ...] = Field(..., min_length=3)
    provenance: ShbtProvenance


class ShbtNoGoInvariant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    invariant_id: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]{1,63}$")
    domain: str
    regime_tier: ShbtRegimeTier
    description: str = Field(..., max_length=400)
    predicate_expr: str = Field(..., min_length=1, max_length=500)
    variables: tuple[str, ...] = Field(..., min_length=1)
    variable_units: dict[str, str]
    variable_si_q7: dict[str, Q7]
    bound_symbol: str
    comparator: Literal["<=", ">=", "<", ">", "=="]
    threshold: float
    applies_to_ports: tuple[str, ...] = Field(..., min_length=1)
    provenance: ShbtProvenance


class ShbtRegimeRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    rule_id: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]{1,63}$")
    kind: Literal["MUTUAL_EXCLUSION", "CRT_RING_LOCK", "TIER_COMPATIBILITY"]
    description: str = Field(..., max_length=400)
    forbidden_pairs: tuple[tuple[str, str], ...] = ()
    incompatible_tiers: tuple[tuple[str, str], ...] = ()
    conflict_constants: tuple[tuple[str, str], ...] = ()
    supersession_override_allowed: bool = False
    provenance: ShbtProvenance


class ShbtIndexRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    domain: str
    keywords: tuple[str, ...] = Field(..., min_length=1)
    infeasibility_signatures: tuple[str, ...] = ()
    law_ids: tuple[str, ...] = ()
    constant_symbols: tuple[str, ...] = ()
    no_go_ids: tuple[str, ...] = ()


class ShbtPackManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["shbt_pack.v1"] = "shbt_pack.v1"
    file_digests: dict[str, str]
    repo_commits: dict[str, str]
    constants_count: int = Field(..., ge=1)
    laws_count: int = Field(..., ge=1)
    no_go_count: int = Field(..., ge=1)
    pack_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")
