"""Backend-neutral component layout and system spec derived from a sealed SystemModelIR (Layer 2).

Rust, Python-oracle and C++20 emitters all consume the same layout, so the three simulators index the same local
variable vector and execute the same equations in the same order.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ..composition.rhs_expr import resolve_rhs_sources, rhs_ast, rhs_variable_name
from ..schemas.errors import UnsupportedAstNodeError
from ..schemas.system_ir import CONSTRAINT, OBJECTIVE, CertifiedComponent, ProgramKind, SlotRole, SystemModelIR
from .lowering import const_value

__all__ = ["ComponentLayout", "component_layout", "system_spec", "rhs_layouts", "RHS_OUT"]

NAN = float("nan")
RHS_OUT = "__rhs"  # output variable of every synthetic right-hand-side component


@dataclass(frozen=True)
class ComponentLayout:
    component_id: str
    kind: str  # Algebraic | Implicit | Ode
    vars: tuple[str, ...]
    index: dict[str, int]
    inputs: tuple[tuple[str, int, float, float, float], ...]   # name, var, lo, hi, default
    unknowns: tuple[tuple[str, int, float, float], ...]        # name, var, lo, hi
    states: tuple[tuple[str, int, float], ...]                 # name, var, initial
    time_var: int | None
    t_start: float
    t_end: float
    steps: int
    assign: tuple[tuple[int, dict[str, Any]], ...]
    residual: tuple[dict[str, Any], ...]
    rates: tuple[dict[str, Any], ...]


def _f(v: float | None) -> float:
    return NAN if v is None else float(v)


def component_layout(c: CertifiedComponent) -> ComponentLayout:
    names = sorted(p.name for p in c.ports)
    odes = [e for e in c.equations if e["kind"] == "ode"]
    time_symbol = odes[0].get("time_symbol") if odes else None
    if time_symbol and time_symbol not in names:
        names.append(str(time_symbol))
    index = {n: i for i, n in enumerate(names)}
    inputs = []
    for p in c.ports:
        if p.role == SlotRole.INPUT_PORT:
            inputs.append((p.name, index[p.name], _f(p.domain_lo), _f(p.domain_hi), NAN))
        elif p.role == SlotRole.READ_ONLY_PARAMETER:
            default = c.constants.get(p.name, (p.default_value,))[0]
            if default is None or not math.isfinite(float(default)):
                raise UnsupportedAstNodeError("READ_ONLY_WITHOUT_VALUE", f"{c.component_id}.{p.name}")
            inputs.append((p.name, index[p.name], NAN, NAN, float(default)))
    unknowns, residual, states, rates, assign = [], [], [], [], []
    horizon = None
    for e in c.equations:
        k = e["kind"]
        if k == "assign":
            assign.append((index[e["target"]], e["expr"]))
        elif k == "residual":
            unknowns.append((e["unknown"], index[e["unknown"]], float(e["lo"]), float(e["hi"])))
            residual.append(e["expr"])
        elif k == "ode":
            init = e["initial"]
            if init.get("kind") != "const":
                raise UnsupportedAstNodeError("NON_CONSTANT_INITIAL", f"{c.component_id}.{e['state']}")
            states.append((e["state"], index[e["state"]], const_value(init)))
            rates.append(e["rate"])
            h = (float(e["t_start"]), float(e["t_end"]), int(e["steps"]))
            if horizon not in (None, h):
                raise UnsupportedAstNodeError("MIXED_ODE_HORIZON", c.component_id)
            horizon = h
        else:
            raise UnsupportedAstNodeError("UNSUPPORTED_EQUATION", str(k))
    kind = {ProgramKind.ALGEBRAIC_MAP: "Algebraic", ProgramKind.IMPLICIT_RESIDUAL: "Implicit",
            ProgramKind.ODE_SYSTEM: "Ode"}[c.program_kind]
    t0, t1, steps = horizon or (0.0, 0.0, 0)
    return ComponentLayout(component_id=c.component_id, kind=kind, vars=tuple(names), index=index,
                           inputs=tuple(sorted(inputs)), unknowns=tuple(unknowns), states=tuple(states),
                           time_var=index.get(str(time_symbol)) if time_symbol else None, t_start=t0, t_end=t1,
                           steps=steps, assign=tuple(assign), residual=tuple(residual), rates=tuple(rates))


def rhs_layouts(ir: SystemModelIR) -> list[ComponentLayout]:
    """One synthetic algebraic kernel per symbolic constraint whose rhs symbols are all resolvable on this model.

    The kernel reads the referenced design variables / constants / component outputs through ordinary wires and writes
    `__rhs`; the runtime then forms the slack against that value instead of a scalar threshold. Because it is a plain
    algebraic component, the Rust simulator, the Python oracle and the C++20 export lower it with the very same
    `lower_expr` code path and evaluate it with identical libm semantics. It is never part of the SystemModelIR (it is a
    deterministic function of the sealed constraint), so it adds no new trust surface and no new digest.
    """
    out: list[ComponentLayout] = []
    for k in sorted(ir.constraints, key=lambda c: c.constraint_id):
        if k.rhs_expr is None:
            continue
        sources, unresolved = resolve_rhs_sources(ir, k)
        if unresolved:
            continue
        syms = sorted(sources)
        names = sorted(set(syms) | {RHS_OUT})
        index = {n: i for i, n in enumerate(names)}
        out.append(ComponentLayout(
            component_id=rhs_variable_name(k.constraint_id), kind="Algebraic", vars=tuple(names), index=index,
            inputs=tuple(sorted((n, index[n], NAN, NAN, NAN) for n in syms)), unknowns=(), states=(), time_var=None,
            t_start=0.0, t_end=0.0, steps=0, assign=((index[RHS_OUT], rhs_ast(k.rhs_expr)),), residual=(), rates=()))
    return out


def system_spec(ir: SystemModelIR) -> dict[str, Any]:
    """The JSON contract every backend embeds: design box, constants, wires (with tear flags), BLT blocks, metrics."""
    obj_src = {w.dst_port: (w.src_component, w.src_port) for w in ir.wires if w.dst_component == OBJECTIVE}
    con_src = {w.dst_port: (w.src_component, w.src_port) for w in ir.wires if w.dst_component == CONSTRAINT}
    # A partial model (open Tier-1 closures) still simulates: unwired metrics are listed and omitted, and the
    # closed-loop controller never optimizes or terminates on it (see control/bottleneck.py).
    unwired = sorted([o.objective_id for o in ir.objectives if o.objective_id not in obj_src]
                     + [k.constraint_id for k in ir.constraints if k.constraint_id not in con_src])
    rhs_wires: list[dict[str, Any]] = []
    rhs_blocks: list[dict[str, Any]] = []
    rhs_ids: dict[str, str] = {}
    for lay in rhs_layouts(ir):
        cid = lay.component_id
        k = next(k for k in ir.constraints if rhs_variable_name(k.constraint_id) == cid)
        sources, _ = resolve_rhs_sources(ir, k)
        for sym, (src_c, src_p) in sorted(sources.items()):
            rhs_wires.append({"src_c": src_c, "src_p": src_p, "dst_c": cid, "dst_p": sym, "scale": 1.0, "offset": 0.0,
                              "torn": False})
        rhs_blocks.append({"ids": [cid], "strategy": "SEQUENTIAL_EVAL"})
        rhs_ids[k.constraint_id] = cid
    # A symbolic constraint whose rhs cannot be evaluated yet (unresolved symbol) behaves like an unwired metric.
    unwired = sorted(set(unwired) | {k.constraint_id for k in ir.constraints
                                     if k.rhs_expr is not None and k.constraint_id not in rhs_ids})
    return {
        "unwired_metrics": unwired,
        "model_digest": ir.model_blake3,
        "design_vars": [{"name": d.name, "lo": d.lo, "hi": d.hi} for d in ir.design_variables],
        "constants": {k: float(v[0]) for k, v in sorted(ir.global_constants.items())},
        "wires": [{"src_c": w.src_component, "src_p": w.src_port, "dst_c": w.dst_component, "dst_p": w.dst_port,
                   "scale": w.unit_scale, "offset": w.unit_offset, "torn": w.is_feedback_tear_edge}
                  for w in ir.wires if w.dst_component not in (OBJECTIVE, CONSTRAINT)] + rhs_wires,
        "blocks": [{"ids": list(b.component_ids), "strategy": b.solver_strategy} for b in ir.execution_plan] + rhs_blocks,
        "objectives": [{"id": o.objective_id, "src_c": obj_src[o.objective_id][0], "src_p": obj_src[o.objective_id][1],
                        "direction": o.direction, "hv_ref": o.hypervolume_ref} for o in ir.objectives if o.objective_id in obj_src],
        "constraints": [_constraint_json(k, con_src[k.constraint_id], rhs_ids) for k in ir.constraints
                        if k.constraint_id in con_src and (k.rhs_expr is None or k.constraint_id in rhs_ids)],
    }


def _constraint_json(k: Any, src: tuple[str, str], rhs_ids: dict[str, str]) -> dict[str, Any]:
    """Backend contract of one hard constraint: slack = lhs - rhs (>=, >) or rhs - lhs (<=, <), `rhs` being the scalar
    `threshold` or, for a symbolic constraint, the `__rhs` port of its synthetic kernel (`rhs_c`/`rhs_p`)."""
    out: dict[str, Any] = {"id": k.constraint_id, "src_c": src[0], "src_p": src[1], "comparator": k.comparator,
                           "threshold": 0.0 if k.threshold is None else k.threshold}
    if k.rhs_expr is not None:
        out["rhs_c"], out["rhs_p"] = rhs_ids[k.constraint_id], RHS_OUT
    return out
