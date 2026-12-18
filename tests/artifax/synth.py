"""Hand-sealed synthetic components for simulator topology tests (SCC, implicit residual, ODE, coupled DAE).

Falsum never positively certifies ODE claims, so coupled differential-algebraic topologies are exercised with these
synthetic (but properly sealed, invar.expr.v1-typed) components; production components always come from the Vault.
"""
from __future__ import annotations

from hypo_verify.ir.expr_ast import const_from_number, parse_expr

from artifax_agent.composition.system_ir import build_system_ir, lock_task_spec, seal_component
from artifax_agent.schemas.system_ir import (
    CONSTRAINT, DESIGN_VAR, OBJECTIVE, ComponentProvenance, FidelityTier, PortSpec, PortWire, ProgramKind, SlotRole,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec

Z7 = (0, 0, 0, 0, 0, 0, 0)
PROV = ComponentProvenance(vault_run_id="synthetic", vault_manifest_blake3="a" * 64, sciir_digest="b" * 64,
                           verdict="VERIFIED_DISCOVERY", proof_mode="NONE", admitted_cycle=0)


def ex(text: str) -> dict:
    return parse_expr(text).model_dump(mode="json")


def comp(cid: str, *, inputs: dict[str, tuple[float, float] | None], outputs: dict[str, str],
         residuals: dict[str, tuple[str, float, float]] | None = None, odes: dict[str, tuple[str, float]] | None = None,
         consts: dict[str, float] | None = None, t_end: float = 1.0, steps: int = 100, tier=FidelityTier.CONSTANT_PROPERTY_0D,
         units: dict[str, tuple[str, tuple[int, ...]]] | None = None):
    ports, eqs = [], []
    units = units or {}
    u = lambda n: units.get(n, ("1", Z7))  # noqa: E731
    for n, box in inputs.items():
        ports.append(PortSpec(name=n, role=SlotRole.INPUT_PORT, unit_expr=u(n)[0], si_dim_q7=u(n)[1],
                              domain_lo=box[0] if box else None, domain_hi=box[1] if box else None))
    for n, v in (consts or {}).items():
        ports.append(PortSpec(name=n, role=SlotRole.READ_ONLY_PARAMETER, unit_expr=u(n)[0], si_dim_q7=u(n)[1], domain_lo=v,
                              domain_hi=v, default_value=v))
    for n, (expr, lo, hi) in (residuals or {}).items():
        ports.append(PortSpec(name=n, role=SlotRole.OUTPUT_PORT, unit_expr=u(n)[0], si_dim_q7=u(n)[1], domain_lo=lo, domain_hi=hi))
        eqs.append({"kind": "residual", "unknown": n, "expr": ex(expr), "lo": lo, "hi": hi})
    for n, (rate, y0) in (odes or {}).items():
        ports.append(PortSpec(name=n, role=SlotRole.EVOLVING_STATE, unit_expr=u(n)[0], si_dim_q7=u(n)[1]))
        eqs.append({"kind": "ode", "state": n, "rate": ex(rate), "initial": const_from_number(y0).model_dump(mode="json"),
                    "time_symbol": "t", "t_start": 0.0, "t_end": t_end, "steps": steps})
    for n, expr in outputs.items():
        ports.append(PortSpec(name=n, role=SlotRole.OUTPUT_PORT, unit_expr=u(n)[0], si_dim_q7=u(n)[1]))
        eqs.append({"kind": "assign", "target": n, "expr": ex(expr)})
    kind = ProgramKind.ODE_SYSTEM if odes else ProgramKind.IMPLICIT_RESIDUAL if residuals else ProgramKind.ALGEBRAIC_MAP
    return seal_component(component_id=cid, subsystem_tag=cid, program_kind=kind, fidelity_tier=tier, ports=tuple(ports),
                          equations=tuple(eqs), observables=(), constants={k: (v, u(k)[0]) for k, v in (consts or {}).items()},
                          provenance=PROV)


def q7(unit: str) -> tuple[int, ...]:
    from hypo_verify.ir.units import parse_unit
    return tuple(int(x) for x in parse_unit(unit).dim)


def system(t, comps, wires, seq: int = 0, parent=None):
    return build_system_ir(t, comps, wires, snapshot_seq=seq, parent_digest=parent)


def wire(s, sp, d, dp, scale=1.0, offset=0.0):
    return PortWire(wire_id=f"{s}.{sp}->{d}.{dp}", src_component=s, src_port=sp, dst_component=d, dst_port=dp,
                    unit_scale=scale, unit_offset=offset)


def task(dvs: dict[str, tuple[float, float]], objectives: dict[str, tuple[str, str, float]],
         constraints: dict[str, tuple[str, str, float]] | None = None, task_id: str = "synthetic_system",
         gconsts: dict | None = None, **extra):
    return lock_task_spec(
        task_id=task_id, raw_goal_text="synthetic", physical_regime="0D", required_subsystems=("synthetic",),
        global_constants=dict(gconsts or {}), **extra,
        design_variables=tuple(DesignVariableSpec(name=n, unit_expr="1", si_dim_q7=Z7, lo=lo, hi=hi)
                               for n, (lo, hi) in dvs.items()),
        objectives=tuple(ObjectiveSpec(objective_id=k, metric_port=m, direction=d, unit_expr="1", hypervolume_ref=r)
                         for k, (m, d, r) in objectives.items()),
        constraints=tuple(SystemConstraintSpec(constraint_id=k, description=k, metric_port=m, comparator=c, threshold=t,
                                               unit_expr="1", si_dim_q7=Z7) for k, (m, c, t) in (constraints or {}).items()))


def coupled_system():
    """x -> [loop_a <-> loop_b] (algebraic SCC) -> closure (implicit residual) -> plant (ODE) ;
    plus a coupled DAE block [dae_ode <-> dae_alg]."""
    comps = [
        comp("loop_a", inputs={"x": (0.0, 2.0), "yb": (0.0, 5.0)}, outputs={"ya": "0.5*cos(yb) + x"}),
        comp("loop_b", inputs={"ya": (0.0, 5.0)}, outputs={"yb": "sqrt(ya + 2)"}),
        comp("closure", inputs={"yb": (0.0, 5.0)}, residuals={"u": ("yb + 0.5*u - u^2", 0.0, 10.0)},
             outputs={"u2": "u*2"}),
        comp("plant", inputs={"u2": (0.0, 20.0)}, odes={"s": ("-2*s + u2", 0.0)}, outputs={"s_out": "s"}, steps=200),
        comp("dae_ode", inputs={"g": (-10.0, 10.0)}, odes={"q": ("-q + g", 1.0)}, outputs={"q_out": "q"}, steps=100),
        comp("dae_alg", inputs={"q_out": (-10.0, 10.0), "x": (0.0, 2.0)}, outputs={"g": "0.5*q_out + x"}),
    ]
    wires = [wire(DESIGN_VAR, "x", "loop_a", "x"), wire("loop_a", "ya", "loop_b", "ya"),
             wire("loop_b", "yb", "loop_a", "yb"), wire("loop_b", "yb", "closure", "yb"),
             wire("closure", "u2", "plant", "u2"), wire(DESIGN_VAR, "x", "dae_alg", "x"),
             wire("dae_ode", "q_out", "dae_alg", "q_out"), wire("dae_alg", "g", "dae_ode", "g"),
             wire("plant", "s_out", OBJECTIVE, "settle"), wire("dae_ode", "q_out", CONSTRAINT, "q_cap")]
    t = task({"x": (0.0, 2.0)}, {"settle": ("plant.s_out", "MAXIMIZE", 0.0)}, {"q_cap": ("dae_ode.q_out", "<=", 8.0)})
    return build_system_ir(t, comps, wires, snapshot_seq=0, parent_digest=None)
