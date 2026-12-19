"""Pinned-parameter licensing (Layer 3, zero LLM): which fixed (read-only) component parameters are *facts*.

A certified component carries its read-only parameters at one fixed value. That value is a statement about the *task*
only when it is (a) a locked TaskSpec constant (by name and dimension, or by value and dimension), (b) a universal
physical constant, or (c) a dimensionless empirical coefficient. Anything else (a wall temperature, a fluid property
the lock never stated, a heat load) is a *modelling assumption invented by the proposal*: asserting it as a universal fact
in an infeasibility proof can certify a feasible task infeasible (audit v1, P0-1), and admitting it into the active model
silently freezes a free physical quantity. This module is the single predicate both the Level 1 gate and the prover use.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from hypo_verify.ir.units import IrrationalScale, UnitError, parse_unit

from ..schemas.system_ir import CertifiedComponent, PortSpec, SlotRole, SystemModelIR

__all__ = ["UNIVERSAL_CONSTANTS", "PinnedIssue", "unlicensed_pinned_parameters", "is_universal_constant",
           "components_with_unlicensed_pins", "without_unlicensed_components", "unlicensed_form_parameters"]

MATCH_RTOL = 1e-4  # CODATA values are quoted to >= 4 significant digits in engineering text
LOCKED_RTOL = 1e-6

# (name, SI value, unit label): generic physics, not task specific. Matching is by value AND dimension, never by name.
UNIVERSAL_CONSTANTS: tuple[tuple[str, float, str], ...] = (
    ("stefan_boltzmann", 5.670374419e-8, "W/(m^2*K^4)"),
    ("speed_of_light", 299792458.0, "m/s"),
    ("planck", 6.62607015e-34, "J*s"),
    ("boltzmann", 1.380649e-23, "J/K"),
    ("standard_gravity", 9.80665, "m/s^2"),
    ("gas_constant", 8.314462618, "J/(mol*K)"),
    ("avogadro", 6.02214076e23, "1/mol"),
    ("gravitation", 6.6743e-11, "N*m^2/kg^2"),
    ("elementary_charge", 1.602176634e-19, "C"),
    ("vacuum_permittivity", 8.8541878128e-12, "F/m"),
    ("vacuum_permeability", 1.25663706212e-6, "H/m"),
    ("celsius_zero", 273.15, "K"),
)


@dataclass(frozen=True)
class PinnedIssue:
    component_id: str
    name: str
    value: float
    unit: str

    def message(self) -> str:
        return (f"{self.component_id}.{self.name} = {self.value:g} {self.unit} is pinned inside the component but is not a "
                f"locked TaskSpec constant, a universal physical constant or a dimensionless coefficient. Declare it as a "
                f"locked global constant, bind it to a design variable, or compute it from a certified law instead of "
                f"fixing a free physical quantity")


def _si(value: float, unit: str) -> tuple[tuple[int, ...], float] | None:
    try:
        u = parse_unit(unit)
        if isinstance(u.scale, IrrationalScale):
            return None
        off = float(u.offset) if u.kind == "affine" else 0.0
        return tuple(int(d) for d in u.dim), float(u.scale) * value + off
    except (UnitError, ValueError, TypeError):
        return None


def _universal_table() -> list[tuple[str, tuple[int, ...], float]]:
    out = []
    for name, value, unit in UNIVERSAL_CONSTANTS:
        s = _si(value, unit)
        if s is not None:
            out.append((name, s[0], s[1]))
    return out


_TABLE = _universal_table()


def is_universal_constant(value: float, q7: tuple[int, ...]) -> str | None:
    """Name of the universal constant with this dimension and value (rtol 1e-4), else None."""
    for name, dim, v in _TABLE:
        if dim == tuple(q7) and math.isclose(value, v, rel_tol=MATCH_RTOL, abs_tol=0.0):
            return name
    return None


_PACK_TABLE: list[tuple[tuple[int, ...], float]] | None = None


def _pack_table() -> list[tuple[tuple[int, ...], float]]:
    """(dim, SI value) of every sealed SHBT pack constant and law-template parameter (CONDITIONAL_SHBT_MODEL tasks only)."""
    global _PACK_TABLE
    if _PACK_TABLE is None:
        out: list[tuple[tuple[int, ...], float]] = []
        try:
            from ..extensions.shbt.loader import load_shbt_pack

            pack = load_shbt_pack()
            for c in pack.constants.values() if isinstance(pack.constants, dict) else pack.constants:
                s = _si(float(c.value_f64), c.unit_expr)
                if s is not None:
                    out.append(s)
            for law in pack.laws.values():
                for prm in (law.mode_b_target_form_template or {}).get("parameters", []):
                    s = _si(float(eval_number(prm["value"])), prm["unit"])
                    if s is not None:
                        out.append(s)
        except Exception:  # noqa: BLE001 - an unreadable pack licenses nothing (fail closed)
            out = []
        _PACK_TABLE = out
    return _PACK_TABLE


def eval_number(text: Any) -> float:
    """A pack parameter value: a decimal literal or an exact `a/b` rational."""
    t = str(text).strip()
    if "/" in t:
        a, b = t.split("/", 1)
        return float(a) / float(b)
    return float(t)


def is_pack_constant(value: float, q7: tuple[int, ...]) -> bool:
    return any(dim == tuple(q7) and math.isclose(value, v, rel_tol=MATCH_RTOL, abs_tol=0.0) for dim, v in _pack_table())


def _locked_match(p: PortSpec, value: float, global_constants: Mapping[str, tuple[float, str, Any]]) -> bool:
    q7 = tuple(p.si_dim_q7)
    mine = _si(value, p.unit_expr)
    for gname, (gval, gunit, gq7) in global_constants.items():
        if tuple(gq7) != q7:
            continue
        theirs = _si(float(gval), gunit)
        if gname == p.name:
            if mine is None or theirs is None:
                return True  # same name and dimension: the existing drift gate owns the numeric comparison
            if math.isclose(mine[1], theirs[1], rel_tol=LOCKED_RTOL, abs_tol=1e-300):
                return True
            continue  # a drifting same-name constant is reported by L1_CONSTANT_DRIFT_CONFLICT, never licensed here
        if mine is not None and theirs is not None and math.isclose(mine[1], theirs[1], rel_tol=LOCKED_RTOL, abs_tol=0.0):
            return True
    return False


def unlicensed_pinned_parameters(comp: CertifiedComponent,
                                 global_constants: Mapping[str, tuple[float, str, Any]],
                                 design_variable_names: frozenset[str] = frozenset(),
                                 scope: str = "STANDARD_PHYSICS") -> list[PinnedIssue]:
    """Dimensional read-only parameters of `comp` that no locked constant, universal constant or design variable licenses."""
    issues: list[PinnedIssue] = []
    for p in comp.ports_with_role(SlotRole.READ_ONLY_PARAMETER):
        if not any(tuple(p.si_dim_q7)):
            continue  # dimensionless empirical coefficient / exponent of a correlation
        value = comp.constants.get(p.name, (p.default_value, p.unit_expr))[0]
        if value is None:
            continue
        value = float(value)
        if p.name in design_variable_names:
            continue
        if _locked_match(p, value, global_constants):
            continue
        s = _si(value, p.unit_expr)
        if s is not None and is_universal_constant(s[1], tuple(p.si_dim_q7)):
            continue
        if scope == "CONDITIONAL_SHBT_MODEL" and s is not None and is_pack_constant(s[1], tuple(p.si_dim_q7)):
            continue  # a sealed shbt_pack.v1 constant, licensed only under a non-STANDARD profile (no STANDARD leakage)
        issues.append(PinnedIssue(comp.component_id, p.name, value, p.unit_expr))
    return issues


def components_with_unlicensed_pins(ir: SystemModelIR) -> dict[str, list[PinnedIssue]]:
    dvs = frozenset(d.name for d in ir.design_variables)
    out: dict[str, list[PinnedIssue]] = {}
    for c in ir.components:
        bad = unlicensed_pinned_parameters(c, ir.global_constants, dvs, ir.epistemic_scope)
        if bad:
            out[c.component_id] = bad
    return out


def without_unlicensed_components(ir: SystemModelIR | None) -> SystemModelIR | None:
    """A copy of `ir` minus every component that fixes a free physical quantity, and the wires touching it.

    Used only by the infeasibility prover: omitting a law can only weaken a proof, never falsify it (the digest of the
    original snapshot is kept for the certificate)."""
    if ir is None:
        return None
    bad = set(components_with_unlicensed_pins(ir))
    if not bad:
        return ir
    wires = tuple(w for w in ir.wires if w.src_component not in bad and w.dst_component not in bad)
    comps = tuple(c for c in ir.components if c.component_id not in bad)
    return ir.model_copy(update={"components": comps, "wires": wires,
                                 "execution_plan": tuple(b for b in ir.execution_plan
                                                         if not (set(b.component_ids) & bad))})


def unlicensed_form_parameters(parameters: Any, locked_values: Mapping[str, tuple[float, str]],
                               design_variable_names: frozenset[str] = frozenset(),
                               scope: str = "STANDARD_PHYSICS") -> list[PinnedIssue]:
    """The pre-Falsum twin of `unlicensed_pinned_parameters`, evaluated on a candidate target form's `parameters` list.

    A form `parameter` becomes a pinned READ_ONLY_PARAMETER of the certified component, so this applies the very same
    licence (locked constant by name+dimension or by value+dimension, universal constant, design variable, sealed pack
    constant under a SHBT scope; dimensionless always licensed) BEFORE a verifier run is paid for. It never weakens L1: it
    only rejects what L1 would reject. Entries it cannot interpret (unparseable unit / value) are left to the compiler."""
    from types import SimpleNamespace

    locked: dict[str, tuple[float, str, Any]] = {}
    for name, val in (locked_values or {}).items():
        try:
            gval, gunit = float(val[0]), str(val[1])
            locked[str(name)] = (gval, gunit, tuple(int(d) for d in parse_unit(gunit).dim))
        except (UnitError, ValueError, TypeError, IndexError):
            continue
    issues: list[PinnedIssue] = []
    for prm in parameters or ():
        if not isinstance(prm, Mapping):
            continue
        name, unit = str(prm.get("name") or ""), str(prm.get("unit") or "1")
        try:
            value = float(eval_number(prm.get("value")))
            q7 = tuple(int(d) for d in parse_unit(unit).dim)
        except (UnitError, ValueError, TypeError):
            continue
        if not name or not any(q7) or name in design_variable_names:
            continue
        port = SimpleNamespace(name=name, si_dim_q7=q7, unit_expr=unit)
        if _locked_match(port, value, locked):  # type: ignore[arg-type]
            continue
        s = _si(value, unit)
        if s is not None and is_universal_constant(s[1], q7):
            continue
        if scope == "CONDITIONAL_SHBT_MODEL" and s is not None and is_pack_constant(s[1], q7):
            continue
        issues.append(PinnedIssue("form", name, value, unit))
    return issues
