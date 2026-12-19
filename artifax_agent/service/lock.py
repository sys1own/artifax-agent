"""Deterministic TaskSpec locking and dry-run validation (Layer 5, headless)."""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from ..schemas.errors import ConfigError

__all__ = ["q7", "draft_to_task_spec", "validate_symbolic_constraints", "case_collisions", "check_numeric_fidelity",
           "FRACTIONAL_DIMENSION_HINT"]

FRACTIONAL_DIMENSION_HINT = (
    "exact rational SI exponents (for example kg^(1/2)*m^(-1)) are supported; write fractional powers in unit labels "
    "with explicit rational exponents such as kg^(1/2)/m")


def q7(unit: str) -> Any:
    """Parse an SI unit string into a normalized Q^7 dimension tuple (int for integers, (num, den) for rationals)."""
    from hypo_verify.ir.units import UnitError, parse_unit
    from ..schemas.task_spec import normalize_q7

    try:
        dim = parse_unit(unit).dim
    except (UnitError, ValueError) as exc:
        raise ConfigError("TASK_UNIT_UNPARSEABLE", f"{unit!r}: {exc}") from exc
    return normalize_q7(dim)


def validate_symbolic_constraints(task: Any) -> None:
    """Fail-closed lock-time check of every symbolic `rhs_expr`, `definition_expr`, and `governing_equations` entry."""
    from ..composition.rhs_expr import RhsError, validate_definitions_for_task, validate_rhs_for_task

    try:
        validate_rhs_for_task(task)
        validate_definitions_for_task(task)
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
# a LaTeX-style scientific literal states ONE number: `2.5 \\times 10^{-7}`, `2.5\\cdot10^{-7}`, `2.5 x 10^-7`, `2.5 * 10^{-7}`
_SCI_RE = re.compile(r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?)\s*(?:\\times|\\cdot|\u00d7|\u22c5|\*|x)\s*10\s*\^\s*\{?\s*([+-]?\d+)\s*\}?")
# a unit typeset as a LaTeX text group right after a number: `0.25\\ \\text{mW}`, `0.39\\,\\mathrm{pm}`
_TEXT_UNIT_RE = re.compile(r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:\\[ ,;:!]|~|\s)*"
                           r"\\(?:text|mathrm|textrm|rm)\s*\{\s*([A-Za-z\u00b0%\u00b5\u03bc][A-Za-z0-9_/^*.\-]{0,14})\s*\}")
# an exponent such as `K^{5/4}`, `K^(-5/4)` or `s^-1/2` is a power of a unit, never a value stated by the goal
_EXPONENT_CONTEXT_RE = re.compile(r"\^\s*[({]?\s*[+-]?\s*$")


def _normalize_scientific_notation(text: str) -> str:
    """Collapse `a x 10^b` literals to the single number `aeb` so the scan sees one value instead of `2.5` and `10`."""
    return _SCI_RE.sub(lambda m: f"{m.group(1)}e{int(m.group(2))}", text)


def _normalize_text_units(text: str) -> str:
    """Flatten `number \\text{unit}` to `number unit` so the unit-scale rule applies to the figure."""
    return _TEXT_UNIT_RE.sub(lambda m: f"{m.group(1)} {m.group(2)}", text)


def _draft_numbers(draft: Any) -> list[float]:
    vals: list[float] = []
    for d in draft.design_variables:
        vals += [d.lo, d.hi]
    vals += [c.value for c in draft.global_constants]
    for o in draft.objectives:
        vals += [v for v in (o.target_value, o.hypervolume_ref) if v is not None]
        for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", getattr(o, "definition_expr", None) or ""):
            vals.append(float(m.group(0)))
    for k in draft.constraints:
        if k.threshold is not None:
            vals.append(k.threshold)
        for text in (k.rhs_expr or "", k.description or "", getattr(k, "definition_expr", None) or ""):
            for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text):
                vals.append(float(m.group(0)))
    for eq in getattr(draft, "governing_equations", ()) or ():
        for text in (eq.lhs_expr or "", eq.rhs_expr or "", eq.description or ""):
            for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text):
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
    text = _normalize_text_units(_normalize_scientific_notation(text))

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
        if _EXPONENT_CONTEXT_RE.search(text[max(0, m.start() - 6):m.start()]):
            consumed.append(m.span())
            continue
        a, b = float(m.group(1)), float(m.group(2))
        consumed.append(m.span())
        if b != 0 and not preserved(a / b, None):
            problems.append(f"{m.group(0).strip()} (= {a / b:.6g})")
    for m in _NUMBER_RE.finditer(text):
        if any(s <= m.start() < e for s, e in consumed) or _EXPONENT_CONTEXT_RE.search(text[max(0, m.start() - 6):m.start()]):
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
    from ..schemas.task_spec import DesignVariableSpec, GoverningEquationSpec, ObjectiveSpec, SystemConstraintSpec

    _check_case_uniqueness(draft)
    for dv in draft.design_variables:
        if not (math.isfinite(dv.lo) and math.isfinite(dv.hi) and dv.lo < dv.hi):
            raise ConfigError("TASK_DESIGN_BOX_INVALID", dv.name)
    gov_eqs = tuple(
        GoverningEquationSpec(
            equation_id=eq.equation_id,
            description=eq.description,
            lhs_expr=eq.lhs_expr.strip(),
            rhs_expr=eq.rhs_expr.strip(),
            unit_expr=eq.unit_expr,
            si_dim_q7=q7(eq.unit_expr),
            rel_tolerance=eq.rel_tolerance,
        )
        for eq in (getattr(draft, "governing_equations", ()) or ())
    )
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
                definition_expr=(o.definition_expr.strip() if getattr(o, "definition_expr", None) else None),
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
                definition_expr=(k.definition_expr.strip() if getattr(k, "definition_expr", None) else None),
                unit_expr=k.unit_expr,
                si_dim_q7=q7(k.unit_expr),
            )
            for k in draft.constraints
        ),
        governing_equations=gov_eqs,
        physics_profile=physics_profile,
        epistemic_scope=epistemic_scope,
        shbt_pack_blake3=shbt_pack_blake3,
    )
    validate_symbolic_constraints(task)
    return task
