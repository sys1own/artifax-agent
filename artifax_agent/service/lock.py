"""Deterministic TaskSpec locking and dry-run validation (Layer 5, headless)."""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from ..schemas.errors import ConfigError

__all__ = ["q7", "draft_to_task_spec", "validate_symbolic_constraints", "case_collisions", "check_numeric_fidelity",
           "FRACTIONAL_DIMENSION_HINT"]

FRACTIONAL_DIMENSION_HINT = (
    "the lock represents SI dimensions as INTEGER exponents; a constant with a fractional exponent (for example "
    "kg^0.5*m^-1) cannot be locked as written. Fold it into the expression where it is used: declare one locked constant "
    "that already contains the root (for example k_ref = k*sqrt(rho_ref/1 m), with an integer-dimension unit) and use "
    "that product instead of the bare constant")


def q7(unit: str) -> tuple[int, int, int, int, int, int, int]:
    """Parse an SI unit string into an integer Q^7 dimension exponent tuple."""
    from hypo_verify.ir.units import UnitError, parse_unit

    try:
        dim = parse_unit(unit).dim
    except (UnitError, ValueError) as exc:
        raise ConfigError("TASK_UNIT_UNPARSEABLE", f"{unit!r}: {exc}") from exc
    if any(getattr(d, "denominator", 1) != 1 for d in dim):
        raise ConfigError("TASK_UNIT_FRACTIONAL_DIMENSION", f"{unit}: {FRACTIONAL_DIMENSION_HINT}")
    return tuple(int(d) for d in dim)  # type: ignore[return-value]


def validate_symbolic_constraints(task: Any) -> None:
    """Fail-closed lock-time check of every symbolic `rhs_expr`."""
    from ..composition.rhs_expr import RhsError, validate_rhs_for_task

    try:
        validate_rhs_for_task(task)
    except RhsError as exc:
        raise ConfigError(exc.code, exc.message) from exc


def case_collisions(names: Iterable[str]) -> list[tuple[str, str]]:
    """Pairs of distinct identifiers that differ only by letter case (the verifier's alias-collision rule: `W`/`w`)."""
    seen: dict[str, str] = {}
    out: list[tuple[str, str]] = []
    for n in names:
        k = n.lower()
        if k in seen and seen[k] != n:
            out.append((seen[k], n))
        else:
            seen.setdefault(k, n)
    return out


def _check_case_uniqueness(draft: Any) -> None:
    ports = [o.metric_port for o in draft.objectives] + [k.metric_port for k in draft.constraints]
    names = ([d.name for d in draft.design_variables] + [c.name for c in draft.global_constants]
             + [p for p in ports if "." not in p])
    pairs = case_collisions(dict.fromkeys(names))
    if pairs:
        shown = ", ".join(f"{a} / {b}" for a, b in pairs[:4])
        raise ConfigError("TASK_SYMBOL_CASE_COLLISION",
                          f"identifiers that differ only by letter case collide in the verifier ({shown}); rename them "
                          "to differ by more than case (for example W_base and w_ch, T_wall and t_wall_thick)")


_NUM = r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
_FRACTION_RE = re.compile(_NUM + r"\s*/\s*(\d+(?:\.\d+)?)(?![A-Za-z_0-9(])")
_NUMBER_RE = re.compile(_NUM + r"(?:\s*([A-Za-z\u00b0%][A-Za-z0-9_/^*.\-]{0,14}))?")
_TIME_AND_ANGLE = (60.0, 3600.0, 86400.0, math.pi / 180.0, 180.0 / math.pi)


def _draft_numbers(draft: Any) -> list[float]:
    vals: list[float] = []
    for d in draft.design_variables:
        vals += [d.lo, d.hi]
    vals += [c.value for c in draft.global_constants]
    for o in draft.objectives:
        vals += [v for v in (o.target_value, o.hypervolume_ref) if v is not None]
    for k in draft.constraints:
        if k.threshold is not None:
            vals.append(k.threshold)
        for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", k.rhs_expr or ""):
            vals.append(float(m.group(0)))
        for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", k.description or ""):
            vals.append(float(m.group(0)))
    return [abs(float(v)) for v in vals if v is not None and math.isfinite(float(v))]


def _unit_factor(unit: str | None) -> float | None:
    if not unit:
        return None
    from hypo_verify.ir.units import UnitError, parse_unit
    try:
        u = parse_unit(unit)
        return float(u.scale)
    except (UnitError, ValueError, TypeError):
        return None


def check_numeric_fidelity(draft: Any, goal_text: str) -> list[str]:
    """Numeric literals the goal states that survive nowhere in the draft (P1-3): `S = 100/1089` locked as `6.38e-26`.

    A goal number is preserved when some draft value (bound, constant, threshold, rhs_expr literal) equals it up to a
    decade, a time or angle unit factor, or the scale of the unit written next to it. Bare integers without a unit (counts,
    list indices, years) are ignored, so the gate only fires on a value that was changed or dropped."""
    have = _draft_numbers(draft)
    if not have:
        return []
    # a figure the lock keeps in its own sealed regime text ("... at 20 km") is stated, not dropped
    have += [abs(float(x)) for x in re.findall(r"\d+(?:\.\d+)?", getattr(draft, "physical_regime", "") or "")]
    text = "\n".join(re.sub(r"^\s*\(?\d+[.)]\s", "", ln) for ln in goal_text.splitlines())

    def preserved(g: float, unit: str | None) -> bool:
        if g == 0.0:
            return True
        # a bare figure must survive EXACTLY (live L-A3d: the old any-decade rule let 0.005 be "kept" by a variable bound 5
        # and 20 by 0.002, so R_0, k_w, R_ref and M_ref all drifted unnoticed); a figure written with a unit may also appear
        # in that unit's SI scale (kPa, km, h, deg); never an arbitrary decade
        factors = [1.0]
        uf = _unit_factor(unit)
        if unit and uf not in (None, 0.0):
            factors += [uf, 1.0 / uf] + list(_TIME_AND_ANGLE) + [1.0 / f for f in _TIME_AND_ANGLE]
        return any(abs(v - abs(g) * f) <= 2e-3 * max(v, 1e-300) for v in have for f in factors)

    problems: list[str] = []
    consumed: list[tuple[int, int]] = []
    for m in _FRACTION_RE.finditer(text):
        a, b = float(m.group(1)), float(m.group(2))
        consumed.append(m.span())
        if b != 0 and not preserved(a / b, None):
            problems.append(f"{m.group(0).strip()} (= {a / b:.6g})")
    for m in _NUMBER_RE.finditer(text):
        if any(s <= m.start() < e for s, e in consumed):
            continue
        raw, unit = m.group(1), (m.group(2) or "").rstrip(".,;:-/^*") or None
        g = float(raw)
        bare_int = re.fullmatch(r"\d+", raw) is not None
        if bare_int and _unit_factor(unit) is None:
            continue
        if not preserved(g, unit):
            problems.append(raw + (f" {unit}" if unit and _unit_factor(unit) is not None else ""))
    uniq = list(dict.fromkeys(problems))
    return uniq[:6]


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

    _check_case_uniqueness(draft)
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
