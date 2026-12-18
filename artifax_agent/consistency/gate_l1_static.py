"""Level 1: static contract, constant and SI-unit gate (Layer 3, zero LLM, no numerical build).

* L1_UNBOUND_INPUT_PORT      every INPUT_PORT is driven by a component output, a locked design variable or constant;
* L1_UNIT_DIMENSION_MISMATCH Q^7 signatures of both wire ends are identical (exact rational exponents);
* L1_UNIT_SCALE_MISMATCH     a wire's (unit_scale, unit_offset) equals the exact conversion Falsum's frozen unit algebra
                             computes between the two unit labels (kPa -> Pa, degC -> K, ...);
* L1_CONSTANT_DRIFT_CONFLICT a component constant sharing a locked global constant's name and dimension drifts > 1e-9
                             relative (superseding components included: the TaskSpec lock is global);
* L1_DUPLICATE_PORT_DRIVER   no input port has two active drivers;
* L1_UNBOUND_PINNED_PARAMETER a dimensional read-only parameter pinned inside the candidate must be a locked constant, a
                             universal physical constant or a design variable (never an invented free quantity);
* L1_UNIT_DIMENSION_MISMATCH / L1_UNIT_SCALE_MISMATCH  (symbolic constraints) the exact Q^7 dimension and unit scale of an
                             `rhs_expr` equal the constraint's own unit once every symbol it names is resolvable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from hypo_verify.ir.units import IrrationalScale, UnitError, parse_unit

from ..composition.rhs_expr import RhsError, check_rhs_against_constraint, rhs_symbols, symbol_units_from_task
from ..schemas.system_ir import CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE, PortWire, SlotRole, SystemModelIR

__all__ = ["LevelResult", "exact_unit_conversion", "normalize_wire_units", "check_l1", "CONSTANT_DRIFT_RTOL"]

CONSTANT_DRIFT_RTOL = 1e-9


@dataclass
class LevelResult:
    passed: bool
    code: str | None = None
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def exact_unit_conversion(src_unit: str, dst_unit: str) -> tuple[Fraction, Fraction]:
    """(scale, offset) with dst = scale * src + offset, exact; raises UnitError for irrational or mismatched units."""
    s, d = parse_unit(src_unit), parse_unit(dst_unit)
    if tuple(s.dim) != tuple(d.dim):
        raise UnitError("UNIT_DIMENSION_MISMATCH", f"{src_unit} vs {dst_unit}")
    if isinstance(s.scale, IrrationalScale) or isinstance(d.scale, IrrationalScale):
        raise UnitError("UNIT_SCALE_IRRATIONAL", f"{src_unit} -> {dst_unit}")
    s_off = s.offset if s.kind == "affine" else Fraction(0)
    d_off = d.offset if d.kind == "affine" else Fraction(0)
    return Fraction(s.scale) / Fraction(d.scale), (s_off - d_off) / Fraction(d.scale)


def _endpoint_unit(ir: SystemModelIR, comp: str, port: str) -> tuple[str, tuple[Any, ...]] | None:
    if comp == DESIGN_VAR:
        dv = next((d for d in ir.design_variables if d.name == port), None)
        return (dv.unit_expr, tuple(dv.si_dim_q7)) if dv else None
    if comp == GLOBAL_CONST:
        gc = ir.global_constants.get(port)
        return (gc[1], tuple(gc[2])) if gc else None
    c = ir.get_component(comp)
    p = c.port(port) if c else None
    return (p.unit_expr, tuple(p.si_dim_q7)) if p else None


def normalize_wire_units(ir: SystemModelIR, wires: tuple[PortWire, ...]) -> tuple[PortWire, ...]:
    """Insert the exact rational linear conversion on every component/design/constant wire whose unit labels differ."""
    out = []
    for w in wires:
        if w.dst_component in (OBJECTIVE, CONSTRAINT):
            out.append(w)
            continue
        a, b = _endpoint_unit(ir, w.src_component, w.src_port), _endpoint_unit(ir, w.dst_component, w.dst_port)
        if a and b and a[1] == b[1] and a[0] != b[0]:
            scale, offset = exact_unit_conversion(a[0], b[0])
            w = w.model_copy(update={"unit_scale": float(scale), "unit_offset": float(offset)})
        out.append(w)
    return tuple(out)


def check_l1(ir: SystemModelIR, candidate_id: str, *, supersedes: str | None = None) -> LevelResult:
    comp = ir.get_component(candidate_id)
    if comp is None:
        return LevelResult(False, "L1_CANDIDATE_MISSING", f"{candidate_id} is not in the candidate model")
    drivers: dict[tuple[str, str], list[str]] = {}
    for w in ir.wires:
        if w.dst_component in (OBJECTIVE, CONSTRAINT):
            continue
        drivers.setdefault((w.dst_component, w.dst_port), []).append(w.wire_id)
        a, b = _endpoint_unit(ir, w.src_component, w.src_port), _endpoint_unit(ir, w.dst_component, w.dst_port)
        if a is None or b is None:
            return LevelResult(False, "L1_UNBOUND_INPUT_PORT", f"wire {w.wire_id} has a dangling endpoint")
        if a[1] != b[1]:
            return LevelResult(False, "L1_UNIT_DIMENSION_MISMATCH",
                               f"{w.src_component}.{w.src_port} {a[1]} -> {w.dst_component}.{w.dst_port} {b[1]}",
                               {"wire": w.wire_id})
        try:
            scale, offset = exact_unit_conversion(a[0], b[0])
        except UnitError as exc:
            return LevelResult(False, "L1_UNIT_DIMENSION_MISMATCH", f"{w.wire_id}: {exc}", {"wire": w.wire_id})
        if abs(w.unit_scale - float(scale)) > 1e-15 * max(1.0, abs(float(scale))) or \
                abs(w.unit_offset - float(offset)) > 1e-12 * max(1.0, abs(float(offset))):
            return LevelResult(False, "L1_UNIT_SCALE_MISMATCH",
                               f"{w.wire_id}: {a[0]} -> {b[0]} needs scale {scale} offset {offset}",
                               {"wire": w.wire_id, "expected_scale": float(scale), "expected_offset": float(offset)})
    for (dst_c, dst_p), ids in drivers.items():
        if len(ids) > 1:
            return LevelResult(False, "L1_DUPLICATE_PORT_DRIVER", f"{dst_c}.{dst_p} driven by {sorted(ids)}")
    for c in ir.components:
        for p in c.ports_with_role(SlotRole.INPUT_PORT):
            if (c.component_id, p.name) not in drivers:
                return LevelResult(False, "L1_UNBOUND_INPUT_PORT", f"{c.component_id}.{p.name} has no driver",
                                   {"port": f"{c.component_id}.{p.name}"})
    # global constants are part of the locked TaskSpec: no component, superseding or not, may drift from them
    for p in comp.ports_with_role(SlotRole.READ_ONLY_PARAMETER):
        locked = ir.global_constants.get(p.name)
        if locked is None or tuple(locked[2]) != tuple(p.si_dim_q7):
            continue
        mine = comp.constants.get(p.name, (p.default_value, p.unit_expr))[0]
        try:
            scale, offset = exact_unit_conversion(p.unit_expr, locked[1])
        except UnitError:
            return LevelResult(False, "L1_UNIT_DIMENSION_MISMATCH", f"constant {p.name}: {p.unit_expr} vs {locked[1]}")
        mine_in_locked = float(scale) * float(mine) + float(offset)
        drift = abs(mine_in_locked - float(locked[0])) / max(abs(float(locked[0])), 1e-300)
        if drift > CONSTANT_DRIFT_RTOL:
            return LevelResult(False, "L1_CONSTANT_DRIFT_CONFLICT",
                               f"{candidate_id}.{p.name} = {mine} {p.unit_expr} drifts {drift:.3e} from locked "
                               f"{locked[0]} {locked[1]}", {"constant": p.name, "relative_drift": drift})
    from .pinned_params import unlicensed_pinned_parameters
    pinned = unlicensed_pinned_parameters(comp, ir.global_constants, frozenset(d.name for d in ir.design_variables),
                                         ir.epistemic_scope)
    if pinned:
        return LevelResult(False, "L1_UNBOUND_PINNED_PARAMETER", pinned[0].message(),
                           {"parameters": [f"{i.component_id}.{i.name}" for i in pinned]})
    symbolic = [k for k in ir.constraints if k.rhs_expr is not None]
    has_defs = any(o.definition_expr for o in ir.objectives) or any(k.definition_expr for k in ir.constraints)
    if symbolic or has_defs:
        from ..composition.rhs_expr import check_definition_expr
        units = symbol_units_from_task(ir, ir.components)
        for k in symbolic:
            try:
                if all(sym in units for sym in rhs_symbols(k.rhs_expr)):  # otherwise still open (a B1 bottleneck)
                    check_rhs_against_constraint(k, units)
            except RhsError as exc:
                return LevelResult(False, exc.code if exc.code.startswith("L1_") else "L1_UNIT_DIMENSION_MISMATCH",
                                   exc.message, {"constraint": k.constraint_id})
        for o in ir.objectives:
            if o.definition_expr:
                try:
                    if all(sym in units for sym in rhs_symbols(o.definition_expr)):
                        check_definition_expr(f"objective {o.objective_id}", o.definition_expr, o.unit_expr, units)
                except RhsError as exc:
                    return LevelResult(False, exc.code if exc.code.startswith("L1_") else "L1_UNIT_DIMENSION_MISMATCH",
                                       exc.message, {"objective": o.objective_id})
        for k in ir.constraints:
            if k.definition_expr:
                try:
                    if all(sym in units for sym in rhs_symbols(k.definition_expr)):
                        check_definition_expr(f"constraint {k.constraint_id}", k.definition_expr, k.unit_expr, units)
                except RhsError as exc:
                    return LevelResult(False, exc.code if exc.code.startswith("L1_") else "L1_UNIT_DIMENSION_MISMATCH",
                                       exc.message, {"constraint": k.constraint_id})
    if ir.physics_profile != "STANDARD" and (
        ir.physics_profile == "SHBT_EXTENDED" or ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL"
    ):
        from ..extensions.shbt.loader import load_shbt_pack
        from ..extensions.shbt.no_go_gate import check_shbt_regime_l1

        ok, code, summary, details = check_shbt_regime_l1(ir, candidate_id, load_shbt_pack(), supersedes=supersedes)
        if not ok:
            return LevelResult(False, code, summary, details)
    return LevelResult(True, None, "ports bound, exact SI conversions, constants locked, single drivers")
