"""Locked design contract (Layer 0, pure Pydantic v2): TaskSpec sealed at Cycle 0 under tag 0x10.

`DesignVariableSpec`, `ObjectiveSpec` and `SystemConstraintSpec` live here (not in `system_ir.py`) so `TaskSpec` is
strongly typed end to end; `system_ir.py` imports them.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

# SI exponents [M, L, T, I, Theta, N, J]: int for integers (legacy byte-identical JSON), (num, den) reduced with den > 1 for rationals.
Q7Elem = int | tuple[int, int]
Q7 = tuple[Q7Elem, Q7Elem, Q7Elem, Q7Elem, Q7Elem, Q7Elem, Q7Elem]
_ID = r"^[A-Za-z][A-Za-z0-9_]{0,47}$"


def normalize_q7_elem(val: Any) -> Q7Elem:
    """Normalize a single SI exponent into `int` (when integral) or reduced `(num, den)` with `den > 1`."""
    if isinstance(val, bool):
        raise ValueError("SI exponent cannot be bool")
    if isinstance(val, int):
        return int(val)
    if isinstance(val, Fraction):
        f = val
    elif isinstance(val, (tuple, list)) and len(val) == 2:
        num, den = int(val[0]), int(val[1])
        if den == 0:
            raise ValueError("SI exponent denominator cannot be zero")
        f = Fraction(num, den)
    else:
        raise ValueError(f"invalid SI exponent {val!r}")
    return int(f.numerator) if f.denominator == 1 else (int(f.numerator), int(f.denominator))


def normalize_q7(dim: Sequence[Any]) -> Q7:
    """Normalize a 7-element SI dimension vector; integer entries stay plain ints so historical digests are byte-identical."""
    items = list(dim)
    if len(items) != 7:
        raise ValueError(f"expected 7 SI exponents, got {len(items)}")
    return tuple(normalize_q7_elem(x) for x in items)  # type: ignore[return-value]


def q7_to_fractions(dim: Sequence[Q7Elem]) -> tuple[Fraction, ...]:
    """Convert a Q7 tuple (ints or (num, den) pairs) to exact Fractions."""
    return tuple(Fraction(x[0], x[1]) if isinstance(x, (tuple, list)) else Fraction(int(x)) for x in dim)


class DesignVariableSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(..., pattern=_ID)
    unit_expr: str
    si_dim_q7: Q7
    lo: float
    hi: float

    @field_validator("si_dim_q7", mode="before")
    @classmethod
    def _norm_q7(cls, v: Any) -> Q7:
        return normalize_q7(v)

    @model_validator(mode="after")
    def _finite_box(self) -> "DesignVariableSpec":
        if not (self.lo == self.lo and self.hi == self.hi) or not (float("-inf") < self.lo < self.hi < float("inf")):
            raise ValueError(f"design variable {self.name}: requires a finite box lo < hi")
        return self


class SystemConstraintSpec(BaseModel):
    """A locked hard constraint `metric <comparator> rhs`.

    `rhs` is exactly one of the legacy scalar `threshold` or the symbolic `rhs_expr` (v2): an `invar.expr.v1` infix
    expression over locked design variables, locked constants and active component output ports whose Q^7 SI dimension
    and unit scale must equal this constraint's own `unit_expr` (checked at lock time where every symbol is known and by
    the Level 1 gate once component ports exist). `rhs_expr` and `definition_expr` are omitted from the canonical form
    when absent, so every historical TaskSpec keeps its exact 0x10 seal.
    """
    model_config = ConfigDict(frozen=True, extra="forbid")
    constraint_id: str = Field(..., pattern=_ID)
    description: str = Field(..., max_length=400)
    metric_port: str  # "<component_id>.<port>" or a bare observable tag resolved at wiring time
    comparator: Literal["<=", ">=", "<", ">"]
    threshold: float | None = None
    unit_expr: str
    si_dim_q7: Q7
    hard: Literal[True] = True  # Locked TaskSpec hard constraints cannot be softened
    rhs_expr: str | None = Field(default=None, max_length=400)
    definition_expr: str | None = Field(default=None, max_length=400)

    @field_validator("si_dim_q7", mode="before")
    @classmethod
    def _norm_q7(cls, v: Any) -> Q7:
        return normalize_q7(v)

    @model_validator(mode="after")
    def _exactly_one_rhs(self) -> "SystemConstraintSpec":
        has_thr, has_expr = self.threshold is not None, self.rhs_expr is not None
        if has_thr == has_expr:
            raise ValueError(f"constraint {self.constraint_id}: exactly one of threshold or rhs_expr must be set")
        if has_thr and not (self.threshold == self.threshold and abs(self.threshold) != float("inf")):
            raise ValueError(f"constraint {self.constraint_id}: threshold must be finite")
        if has_expr and not self.rhs_expr.strip():
            raise ValueError(f"constraint {self.constraint_id}: rhs_expr must not be blank")
        if self.definition_expr is not None and not self.definition_expr.strip():
            raise ValueError(f"constraint {self.constraint_id}: definition_expr must not be blank")
        return self

    @model_serializer(mode="wrap")
    def _canonical(self, handler: Any) -> dict[str, Any]:
        out = handler(self)
        if out.get("rhs_expr") is None:
            out.pop("rhs_expr", None)  # legacy canonical form: scalar-threshold specs keep their original digest
        if out.get("definition_expr") is None:
            out.pop("definition_expr", None)
        return out

    @property
    def is_symbolic(self) -> bool:
        return self.rhs_expr is not None

    def rhs_label(self) -> str:
        """Human-readable right-hand side (the scalar or the symbolic expression)."""
        return self.rhs_expr if self.rhs_expr is not None else f"{self.threshold:.6g}"


class ObjectiveSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    objective_id: str = Field(..., pattern=_ID)
    metric_port: str
    direction: Literal["MAXIMIZE", "MINIMIZE"]
    unit_expr: str
    target_value: float | None = None
    hypervolume_ref: float | None = None
    definition_expr: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def _non_blank_def(self) -> "ObjectiveSpec":
        if self.definition_expr is not None and not self.definition_expr.strip():
            raise ValueError(f"objective {self.objective_id}: definition_expr must not be blank")
        if self.hypervolume_ref is not None and not math.isfinite(float(self.hypervolume_ref)):
            raise ValueError(f"objective {self.objective_id}: hypervolume_ref must be finite when explicitly given")
        return self

    @model_serializer(mode="wrap")
    def _canonical(self, handler: Any) -> dict[str, Any]:
        out = handler(self)
        if out.get("definition_expr") is None:
            out.pop("definition_expr", None)
        if out.get("hypervolume_ref") is None:
            out.pop("hypervolume_ref", None)
        return out


class GoverningEquationSpec(BaseModel):
    """An explicit user-stated physical equality `lhs_expr = rhs_expr` locked into TaskSpec (0x10)."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    equation_id: str = Field(..., pattern=_ID)
    description: str = Field(default="", max_length=400)
    lhs_expr: str = Field(..., max_length=400)
    rhs_expr: str = Field(..., max_length=400)
    unit_expr: str
    si_dim_q7: Q7
    rel_tolerance: float = Field(default=1e-4, gt=0.0, le=0.05)

    @field_validator("si_dim_q7", mode="before")
    @classmethod
    def _norm_q7(cls, v: Any) -> Q7:
        return normalize_q7(v)

    @model_validator(mode="after")
    def _non_blank(self) -> "GoverningEquationSpec":
        if not self.lhs_expr.strip() or not self.rhs_expr.strip():
            raise ValueError(f"governing equation {self.equation_id}: lhs_expr and rhs_expr must not be blank")
        return self


class MonotonicityInvariant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    output_tag: str
    input_tag: str
    expected_sign: Literal["NON_NEGATIVE", "NON_POSITIVE"]


class ConservationLawCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    law_id: str
    kind: Literal["MASS_BALANCE", "FIRST_LAW_ENERGY", "SECOND_LAW_ENTROPY", "CARNOT_EFFICIENCY"]
    inlet_ports: tuple[str, ...]
    outlet_ports: tuple[str, ...]
    rel_tolerance: float = Field(default=1e-3, gt=0.0)


class StoppingPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    optimality_gap_tol: float = Field(default=0.02, gt=0.0)
    hv_plateau_window: int = Field(default=3, ge=2)
    hv_plateau_rel_eps: float = Field(default=0.005, gt=0.0)
    running_metric_eps: float = Field(default=0.005, gt=0.0)
    stall_cycle_limit: int = Field(default=5, ge=2)


class TaskSpec(BaseModel):
    """Immutable design-level Claim Lock sealed at Cycle 0 under tag 0x10."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.task_spec.v1"] = "artifax.task_spec.v1"
    task_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,47}$")
    raw_goal_text: str = Field(..., max_length=4000)
    physical_regime: str = Field(..., max_length=1200)
    required_subsystems: tuple[str, ...]
    global_constants: dict[str, tuple[float, str, Q7]]
    design_variables: tuple[DesignVariableSpec, ...] = Field(..., min_length=1)
    objectives: tuple[ObjectiveSpec, ...] = Field(..., min_length=1)
    constraints: tuple[SystemConstraintSpec, ...] = ()
    governing_equations: tuple[GoverningEquationSpec, ...] = ()
    monotonicity_invariants: tuple[MonotonicityInvariant, ...] = ()
    conservation_laws: tuple[ConservationLawCheck, ...] = ()
    stopping_policy: StoppingPolicy = Field(default_factory=StoppingPolicy)
    physics_profile: Literal["STANDARD", "SHBT_EXTENDED", "AUTO_FRONTIER"] = "STANDARD"
    epistemic_scope: Literal["STANDARD_PHYSICS", "CONDITIONAL_SHBT_MODEL"] = "STANDARD_PHYSICS"
    shbt_pack_blake3: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    task_lock_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")

    @field_validator("global_constants", mode="before")
    @classmethod
    def _norm_gc_q7(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: (float(val[0]), str(val[1]), normalize_q7(val[2])) for k, val in v.items()}
        return v

    @model_validator(mode="after")
    def _unique_ids(self) -> "TaskSpec":
        for label, ids in (("design variable", [d.name for d in self.design_variables]),
                           ("objective", [o.objective_id for o in self.objectives]),
                           ("constraint", [c.constraint_id for c in self.constraints]),
                           ("governing equation", [g.equation_id for g in self.governing_equations])):
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {label} id")
        return self

    @model_serializer(mode="wrap")
    def _canonical(self, handler: Any) -> dict[str, Any]:
        out = handler(self)
        if not out.get("governing_equations"):
            out.pop("governing_equations", None)  # legacy canonical form: preserve historical 0x10 digests
        return out
