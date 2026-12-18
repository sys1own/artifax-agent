"""Deterministic TaskSpec locking and dry-run validation (Layer 5, headless)."""
from __future__ import annotations

import math
from typing import Any

from ..schemas.errors import ConfigError

__all__ = ["q7", "draft_to_task_spec", "validate_symbolic_constraints"]


def q7(unit: str) -> tuple[int, int, int, int, int, int, int]:
    """Parse an SI unit string into an integer Q^7 dimension exponent tuple."""
    from hypo_verify.ir.units import UnitError, parse_unit

    try:
        dim = parse_unit(unit).dim
    except (UnitError, ValueError) as exc:
        raise ConfigError("TASK_UNIT_UNPARSEABLE", f"{unit!r}: {exc}") from exc
    if any(getattr(d, "denominator", 1) != 1 for d in dim):
        raise ConfigError("TASK_UNIT_FRACTIONAL_DIMENSION", unit)
    return tuple(int(d) for d in dim)  # type: ignore[return-value]


def validate_symbolic_constraints(task: Any) -> None:
    """Fail-closed lock-time check of every symbolic `rhs_expr`."""
    from ..composition.rhs_expr import RhsError, validate_rhs_for_task

    try:
        validate_rhs_for_task(task)
    except RhsError as exc:
        raise ConfigError(exc.code, exc.message) from exc


def draft_to_task_spec(
    draft: Any,
    goal_text: str,
    *,
    physics_profile: str = "STANDARD",
    epistemic_scope: str = "STANDARD_PHYSICS",
    shbt_pack_blake3: str | None = None,
) -> Any:
    """Deterministically lock a TaskSpecDraft: exact SI signatures via unit algebra, sealed under 0x10."""
    from ..composition.system_ir import lock_task_spec
    from ..schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec

    for dv in draft.design_variables:
        if not (math.isfinite(dv.lo) and math.isfinite(dv.hi) and dv.lo < dv.hi):
            raise ConfigError("TASK_DESIGN_BOX_INVALID", dv.name)
    task = lock_task_spec(
        task_id=draft.task_id,
        raw_goal_text=goal_text[:4000],
        physical_regime=draft.physical_regime,
        required_subsystems=tuple(draft.required_subsystems),
        global_constants={c.name: (float(c.value), c.unit_expr, q7(c.unit_expr)) for c in draft.global_constants},
        design_variables=tuple(
            DesignVariableSpec(name=d.name, unit_expr=d.unit_expr, si_dim_q7=q7(d.unit_expr), lo=d.lo, hi=d.hi)
            for d in draft.design_variables
        ),
        objectives=tuple(
            ObjectiveSpec(
                objective_id=o.objective_id,
                metric_port=o.metric_port,
                direction=o.direction,
                unit_expr=o.unit_expr,
                target_value=o.target_value,
                hypervolume_ref=o.hypervolume_ref,
            )
            for o in draft.objectives
        ),
        constraints=tuple(
            SystemConstraintSpec(
                constraint_id=k.constraint_id,
                description=k.description,
                metric_port=k.metric_port,
                comparator=k.comparator,
                threshold=k.threshold,
                rhs_expr=(k.rhs_expr.strip() if k.rhs_expr else None),
                unit_expr=k.unit_expr,
                si_dim_q7=q7(k.unit_expr),
            )
            for k in draft.constraints
        ),
        physics_profile=physics_profile,
        epistemic_scope=epistemic_scope,
        shbt_pack_blake3=shbt_pack_blake3,
    )
    validate_symbolic_constraints(task)
    return task
