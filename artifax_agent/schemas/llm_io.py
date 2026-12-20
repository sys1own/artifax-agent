"""Minimal outer-LLM output contracts (Layer 0). Every schema forbids unknown fields and carries no code."""
from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SLUG_PATTERN = r"^[a-z][a-z0-9_]{1,47}$"
_SLUG_RE = re.compile(SLUG_PATTERN)
_NON_SLUG_RUN = re.compile(r"[^a-z0-9_]+")
_UNDERSCORE_RUN = re.compile(r"_+")

# Cosmetic, non-physical identifier fields per outer-LLM schema: the ONLY fields `normalize_slug` is ever applied to.
# Never listed here: supersedes_component_id (must equal an active id verbatim), shbt_law_id (a pack id), symbol / port
# names, units, equations, constants and claims. Those are validated verbatim and rejected, never rewritten.
COSMETIC_SLUG_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    "HypothesisProposal": (("target_subsystem", "sub"), ("candidate_component_id", "comp")),
    "TaskSpecDraft": (("task_id", "task"),),
}


def normalize_slug(raw: str, *, max_len: int = 48, fallback_prefix: str = "sub") -> str:
    """Deterministic, zero-token repair of a cosmetic identifier into `^[a-z][a-z0-9_]{1,47}$`.

    strip + lowercase, every run of characters outside [a-z0-9_] becomes `_`, repeated `_` collapse, leading and trailing
    `_` are stripped; an empty result, a leading digit or a single character gets `<fallback_prefix>_` in front; the result
    is cut to `max_len` characters without a trailing `_`. A string that already matches the pattern is returned as is, so
    the function is idempotent and never rewrites a valid identifier."""
    text = str(raw)
    if _SLUG_RE.fullmatch(text) and len(text) <= max_len:
        return text
    slug = _UNDERSCORE_RUN.sub("_", _NON_SLUG_RUN.sub("_", text.strip().lower())).strip("_")
    if len(slug) < 2 or not slug[0].isalpha():
        slug = f"{fallback_prefix}_{slug}" if slug else fallback_prefix
    return slug[:max_len].rstrip("_")


def normalize_cosmetic_slugs(schema_name: str, parsed: Any) -> tuple[Any, list[str]]:
    """Return (`parsed` with its cosmetic identifier fields normalized, names of the fields that changed)."""
    fields = COSMETIC_SLUG_FIELDS.get(schema_name)
    if not fields or not isinstance(parsed, dict):
        return parsed, []
    out, changed = dict(parsed), []
    for name, prefix in fields:
        raw = out.get(name)
        if isinstance(raw, str):
            fixed = normalize_slug(raw, fallback_prefix=prefix)
            if fixed != raw:
                out[name], changed = fixed, [*changed, name]
    return out, changed


METRIC_PORT_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,47}(\.[A-Za-z_][A-Za-z0-9_]{0,47})?$"

TargetId = Literal[
    "PARAM_SWEEP_UNIVERSAL", "PARAM_SWEEP_EXISTENCE", "PARAM_SWEEP_GLOBAL_EXTREMUM", "FIXED_POINT_STABILITY",
    "FIXED_POINT_BOUNDARY", "ODE_TRAJECTORY_CLAIM", "ODE_PARAM_THRESHOLD",
]


class HypothesisProposal(BaseModel):
    """Schema 1: The ONLY interface for proposing physics laws, domain extensions, or infeasibility checks."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    target_subsystem: str = Field(..., pattern=SLUG_PATTERN)
    candidate_component_id: str = Field(..., pattern=SLUG_PATTERN)
    hypothesis_intent: Literal[
        "NEW_SUBSYSTEM_MODEL",
        "EXTEND_VALIDITY_DOMAIN",
        "UPGRADE_MODEL_FIDELITY",
        "CERTIFY_PHYSICAL_UPPER_BOUND",
        "TEST_GLOBAL_INFEASIBILITY",
    ]
    falsum_mode: Literal["MODE_A_NL", "MODE_B_STRUCTURED"] = Field(
        ..., description=("MODE_B_STRUCTURED (default) for every claim a sweep, fixed-point/implicit-balance or boundary "
                          "form can state: it is verified with zero verifier-LLM cost; MODE_A_NL only for claims no "
                          "structured form can express"))
    falsum_target_id: TargetId = Field(
        ..., description=("PARAM_SWEEP_UNIVERSAL: an explicit formula output obeys one inequality for every input in a box "
                          "(the default for closed-form laws and correlations). PARAM_SWEEP_EXISTENCE / "
                          "PARAM_SWEEP_GLOBAL_EXTREMUM: some point exists / a global max or min. FIXED_POINT_STABILITY: an "
                          "IMPLICIT balance whose unknown must be solved (radiative-convective surface temperature, "
                          "operating point) has a stable equilibrium obeying a bound. FIXED_POINT_BOUNDARY: locate the "
                          "critical value of ONE swept parameter where a requirement flips (rarely needed). ODE_*: "
                          "time-dependent claims."))
    fidelity_tier: Literal[1, 2, 3, 4] = 2
    #: optional probing metadata (defaults keep every existing client and persisted proposal valid)
    claim_role: Literal["ENVELOPE", "ATTAINMENT"] = Field(
        default="ENVELOPE", description="ENVELOPE: a law/bound claim; ATTAINMENT: a claim that the locked target is reachable")
    information_goal: Literal["COMMIT", "NARROW_REGION", "FIX_FORMULATION"] | None = Field(
        default=None, description="what this cycle should teach even if the claim is refuted")
    nl_hypothesis_brief: str | None = Field(
        default=None, max_length=1500,
        description="self-contained one-inequality claim: required for MODE_A_NL, optional fallback otherwise")
    structured_target_form: dict[str, Any] | None = Field(
        default=None, description=("Leave null. For MODE_B_STRUCTURED a dedicated projection step encodes the engineer's "
                                   "derivation into the verifier's invar.form.*.v1 schema for falsum_target_id."))
    supersedes_component_id: str | None = None
    shbt_law_id: str | None = Field(
        default=None, pattern=r"^[a-z][a-z0-9_]{1,80}$",
        description=("Always null unless the brief lists pre-verified extension laws by id: then the id of one of them. "
                     "The application instantiates its sealed form itself, so no derivation is needed."))
    shbt_domain_box: dict[str, tuple[float, float]] | None = Field(
        default=None, description=("Only with shbt_law_id: optional narrowing {name: [lo, hi]} of the law's own searched box"))
    addresses_bottleneck_id: str
    engineering_rationale: str = Field(..., max_length=1200)


class PortWireMapping(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    src_ref: str  # "<comp_id>.<port>" | "$DESIGN_VAR.<name>" | "$GLOBAL_CONST.<name>"
    dst_ref: str  # "<comp_id>.<port>" | "$OBJECTIVE.<id>" | "$CONSTRAINT.<id>"


class WiringIntent(BaseModel):
    """Schema 2: Declarative port connections only; SI conversion computed deterministically."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    candidate_component_id: str
    wires: tuple[PortWireMapping, ...] = Field(..., min_length=1, max_length=32)
    fidelity_tier: Literal[1, 2, 3, 4]


class AssumptionReconciliation(BaseModel):
    """Schema 3: Invoked strictly on Level 3 Cross-Model Contradiction."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    action: Literal["SUPERSEDE_OLD", "SPLIT_REGIME_DOMAIN", "REJECT_CANDIDATE"]
    conflicting_old_component_id: str
    regime_split_predicate: str | None = None
    physical_justification: str = Field(..., max_length=1200)


class FeasibilityAssessment(BaseModel):
    """Schema 4: Formulates a formal Z3/Interval global infeasibility query."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    suspected_infeasible: bool
    conflicting_constraint_ids: tuple[str, ...]
    proposed_infeasibility_target_form: dict[str, Any] | None = None
    rationale: str = Field(..., max_length=1200)


class ReasoningArtifact(BaseModel):
    """Call-1 output of the two-stage pipeline: free-form natural-language reasoning, persisted for audit."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    step: Literal["INIT_LOCK", "PROPOSE_HYPOTHESIS", "RECONCILE_CONTRADICTION", "FEASIBILITY_ASSESSMENT"]
    cycle_id: int
    model_id: str
    text: str
    input_tokens: int
    output_tokens: int
    reservation_id: str
    truncated: bool = False  # True when the reply still hit the output cap after the bounded continuation


class NlBriefOut(BaseModel):
    """Mode A fallback: the engineer's derivation restated as one self-contained, verifier-ready prose claim."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    nl_hypothesis_brief: str = Field(
        ..., min_length=40, max_length=1500,
        description=("ONE self-contained claim: the explicit formulas with every parameter value and SI unit, the input "
                     "box for every swept quantity, and a single inequality against a plain numeric bound that is true on "
                     "the whole box. No references to the conversation."))


import re as _re


def normalize_label_id(v: Any) -> Any:
    """Ids are labels, not physics: `R_n_min` / `Max-Temp` -> `r_n_min` / `max_temp` (pattern ^[a-z][a-z0-9_]{0,47}$).
    A live lock failed three Call-2 attempts on a capitalised constraint id the model never fixed."""
    if not isinstance(v, str):
        return v
    t = _re.sub(r"_+", "_", _re.sub(r"[^a-z0-9_]+", "_", v.strip().lower())).strip("_")
    if not t:
        return v
    if not t[0].isalpha():
        t = "c_" + t
    return t[:48].rstrip("_") or v


class DesignVariableDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
    unit_expr: str
    lo: float
    hi: float


class ObjectiveDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    objective_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,47}$")

    _norm_objective_id = field_validator("objective_id", mode="before")(normalize_label_id)
    metric_port: str = Field(
        ..., pattern=METRIC_PORT_PATTERN,
        description=("ONE port or design-variable name (identifier), never an expression such as d_1+d_2: name the "
                     "derived quantity (e.g. d_tot) and a certified component will later produce it"))
    direction: Literal["MAXIMIZE", "MINIMIZE"]
    unit_expr: str = "1"
    hypervolume_ref: float | None = None
    target_value: float | None = None
    definition_expr: str | None = Field(
        default=None, max_length=400,
        description=("Optional exact formula defining this objective metric when the goal states one explicitly "
                     "(e.g. 'M^2 * R_n' or '(T_base - T_in) / Q_heat'). Must have exactly this objective's unit_expr."))

    @field_validator("hypervolume_ref")
    @classmethod
    def _finite_hv_ref(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(float(v)):
            raise ValueError("hypervolume_ref must be finite when explicitly given")
        return v


class ConstraintDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    constraint_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,47}$")

    _norm_constraint_id = field_validator("constraint_id", mode="before")(normalize_label_id)
    description: str = Field(..., max_length=400)
    metric_port: str = Field(
        ..., pattern=METRIC_PORT_PATTERN,
        description=("ONE port or design-variable name (identifier), never an expression such as d_1+d_2: name the "
                     "derived quantity (e.g. d_tot) and a certified component will later produce it"))
    comparator: Literal["<=", ">=", "<", ">"]
    threshold: float | None = Field(
        default=None, description="Constant right-hand side. Give exactly one of threshold or rhs_expr.")
    unit_expr: str = "1"
    rhs_expr: str | None = Field(
        default=None, max_length=400,
        description=("Symbolic right-hand side instead of a constant: an infix expression over the design variable "
                     "names, locked constant names and component output names, e.g. '1 - 0.075*(M_0 - 1)^1.35'. It must "
                     "have exactly the constraint's own unit_expr."))
    definition_expr: str | None = Field(
        default=None, max_length=400,
        description=("Optional exact formula defining metric_port when the goal states one explicitly. Must have "
                     "exactly this constraint's unit_expr."))

    @model_validator(mode="after")
    def _exactly_one_rhs(self) -> "ConstraintDraft":
        if (self.threshold is None) == (self.rhs_expr is None):
            raise ValueError("give exactly one of threshold or rhs_expr")
        return self


class GoverningEquationDraft(BaseModel):
    """An explicit user-stated physical equality `lhs_expr = rhs_expr` to lock into TaskSpec."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    equation_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,47}$")

    _norm_equation_id = field_validator("equation_id", mode="before")(normalize_label_id)
    description: str = Field(default="", max_length=400)
    lhs_expr: str = Field(..., max_length=400)
    rhs_expr: str = Field(..., max_length=400)
    unit_expr: str = "1"
    rel_tolerance: float = Field(default=1e-4, gt=0.0, le=0.05)


class ConstantDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
    value: float
    unit_expr: str


class TaskSpecDraft(BaseModel):
    """INIT_LOCK translation target: everything the locked TaskSpec needs except digests and SI signatures, which
    are computed deterministically (Falsum's exact unit algebra) before sealing under tag 0x10."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    task_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,47}$")
    physical_regime: str = Field(..., max_length=1200)
    required_subsystems: tuple[str, ...]
    design_variables: tuple[DesignVariableDraft, ...] = Field(..., min_length=1)
    objectives: tuple[ObjectiveDraft, ...] = Field(..., min_length=1)
    constraints: tuple[ConstraintDraft, ...] = ()
    global_constants: tuple[ConstantDraft, ...] = ()
    governing_equations: tuple[GoverningEquationDraft, ...] = ()


class TaskSpecDelta(BaseModel):
    """Linked-Revision lock target (P0-3): ONLY the changes a refinement directive asks for, never a restated spec.

    Everything the delta does not name is carried over from the parent's sealed TaskSpec byte for byte by
    `service.revision.apply_delta`, so a revision cannot silently drift to a different engineering problem. An entry in a
    `set_*` list replaces the parent's entry with the same name / id, or adds it when the parent has none."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    physical_regime: str | None = Field(default=None, max_length=1200)
    add_required_subsystems: tuple[str, ...] = ()
    set_constants: tuple[ConstantDraft, ...] = ()
    remove_constants: tuple[str, ...] = ()
    set_design_variables: tuple[DesignVariableDraft, ...] = ()
    remove_design_variables: tuple[str, ...] = ()
    set_objectives: tuple[ObjectiveDraft, ...] = ()
    remove_objectives: tuple[str, ...] = ()
    set_constraints: tuple[ConstraintDraft, ...] = ()
    remove_constraints: tuple[str, ...] = ()
    set_governing_equations: tuple[GoverningEquationDraft, ...] = ()
    remove_governing_equations: tuple[str, ...] = ()
    rationale: str = Field(default="", max_length=600)
