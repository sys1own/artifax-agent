"""Simulator-guided bottleneck priority queue (Layer 4, zero LLM).

Five ordered tiers computed from the locked TaskSpec, the active SystemModelIR and the compiled simulator's output:

  Tier 1 (100)        missing TaskSpec closure: an objective / constraint / conservation law with no active producer
  Tier 2 (80 + gain)  an UnverifiedExtrapolation probe dominating the certified front by > 1 %: exact breached
                      (component, port, needed_lo, needed_hi) box-expansion target
         (85 + 14 f)  v1.5: certified-coverage gap. Independent of any nearby alert, a global probe of the declared design box
                      finds a fraction f of the constraint-feasible designs outside the certified region (a component certified
                      on a sliver of the declared box): exact (component, port, certified box, needed box) extension targets
  Tier 3 (60 + 20 s)  every subsystem wired but the certified feasible set is empty (s = normalized violation);
                      after two consecutive empty cycles the directive becomes TEST_GLOBAL_INFEASIBILITY
  Tier 4 (40 + 20 e)  a CONSTANT_PROPERTY_0D component whose objective elasticity |e| > 0.25 at the Pareto knee
  Tier 5 (20)         every component at fidelity >= 2 with zero extrapolation alerts: certify the optimality bound of
                      each objective not yet resolved (a ceiling U_cert for MAXIMIZE, a floor L_cert for MINIMIZE)
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..composition.system_ir import open_metrics, rhs_gaps
from ..schemas.system_ir import DESIGN_VAR, FidelityTier, SystemModelIR
from ..schemas.task_spec import TaskSpec

__all__ = ["Bottleneck", "rank_bottlenecks", "certified_front", "phase_for", "coverage_bottlenecks",
           "ELASTICITY_THRESHOLD", "DOMINANCE_GAIN"]

ELASTICITY_THRESHOLD = 0.25
DOMINANCE_GAIN = 0.01


@dataclass(frozen=True)
class Bottleneck:
    bottleneck_id: str
    tier: int
    score: float
    intent: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def certified_front(opt: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Pareto points that satisfy every hard constraint inside every certified validity box."""
    out = []
    for p in (opt or {}).get("pareto") or ():
        slacks = [_finite(v) for v in (p.get("slacks") or {}).values()]
        margin = p.get("min_margin")
        if all(s is not None and s >= 0.0 for s in slacks) and (margin is None or float(margin) >= 0.0):
            out.append(p)
    return out


def _objective_gain(task: TaskSpec, alert: Mapping[str, Any], front: Sequence[Mapping[str, Any]]) -> float:
    best = 0.0
    for o in task.objectives:
        a = _finite((alert.get("objectives") or {}).get(o.objective_id))
        vals = [_finite((p.get("objectives") or {}).get(o.objective_id)) for p in front]
        vals = [v for v in vals if v is not None]
        if a is None or not vals:
            continue
        ref = max(vals) if o.direction == "MAXIMIZE" else min(vals)
        gain = (a - ref) if o.direction == "MAXIMIZE" else (ref - a)
        best = max(best, gain / max(abs(ref), 1e-12))
    return best


def _consumed_design_vars(ir: SystemModelIR, comp_id: str) -> set[str]:
    """Design variables reaching comp_id through any chain of wires."""
    seen, stack, out = set(), [comp_id], set()
    while stack:
        c = stack.pop()
        if c in seen:
            continue
        seen.add(c)
        for w in ir.wires:
            if w.dst_component == c:
                if w.src_component == DESIGN_VAR:
                    out.add(w.src_port)
                elif not w.src_component.startswith("$"):
                    stack.append(w.src_component)
    return out


def coverage_bottlenecks(coverage: Mapping[str, Any] | None, *, skip: Iterable[str] = ()) -> list[Bottleneck]:
    """Tier-2 EXTEND_VALIDITY_DOMAIN targets from a `sim.coverage.CoverageReport.to_dict()` (zero LLM, deterministic).

    One bottleneck per (component, port) whose certified box excludes a constraint-feasible design of the declared box, with the
    exact current box, the box that would cover the uncovered feasible designs, and the declared-vs-certified span of every
    design variable that is not fully covered."""
    cov = coverage or {}
    if cov.get("error") or not cov:
        return []
    gain = float(cov.get("dominating_gain") or 0.0)
    gap = not cov.get("ok", True)
    if not gap and gain <= DOMINANCE_GAIN:
        return []
    frac = 1.0 - float(cov.get("feasible_fraction", 1.0))
    axes = [a for a in cov.get("axes") or () if a.get("uncovered")]
    axis_txt = "; ".join(
        f"{a['name']} certified "
        + (f"[{a['cert_lo']:.6g}, {a['cert_hi']:.6g}]" if a.get("cert_lo") is not None else "nowhere")
        + f" of declared [{a['task_lo']:.6g}, {a['task_hi']:.6g}]" for a in axes)
    skipped = set(skip)
    out: list[Bottleneck] = []
    for br in cov.get("breaches") or ():
        key = f"{br['component_id']}.{br['port_name']}"
        if key in skipped:
            continue
        out.append(Bottleneck(
            f"B2:{key}", 2, 85.0 + 14.0 * min(1.0, max(frac, min(1.0, gain))), "EXTEND_VALIDITY_DOMAIN",
            f"certified coverage gap: {frac:.1%} of the constraint-feasible designs of the declared box lie outside the "
            f"certified region; {key} is certified on [{br['certified_lo']:.6g}, {br['certified_hi']:.6g}] but the declared box "
            f"needs [{br['needed_lo']:.6g}, {br['needed_hi']:.6g}] (re-certify over that whole range or supersede the "
            f"component; do not add a narrower component)" + (f". {axis_txt}" if axis_txt else ""),
            {"component_id": br["component_id"], "port_name": br["port_name"], "needed_lo": br["needed_lo"],
             "needed_hi": br["needed_hi"], "certified_lo": br["certified_lo"], "certified_hi": br["certified_hi"],
             "gain": gain, "reason": "CERTIFIED_COVERAGE_GAP", "uncovered_feasible_fraction": frac,
             "design_needed": {n: [br["design_lo"][n], br["design_hi"][n]] for n in sorted(br.get("design_lo") or ())},
             "axes": axes}))
        if len(out) >= 3:
            break
    return out


def _symbols_with_a_definition(task: TaskSpec) -> set[str]:
    """Symbols the lock defines by a governing equation `symbol = expr` or by another objective/constraint metric."""
    import re

    bare = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")
    out = {str(o.metric_port) for o in task.objectives} | {str(k.metric_port) for k in task.constraints}
    for eq in getattr(task, "governing_equations", ()) or ():
        for side in (eq.lhs_expr, eq.rhs_expr):
            m = bare.match(side or "")
            if m:
                out.add(m.group(1))
    return out


def _definition_dependency(task: TaskSpec, ir: SystemModelIR | None, spec: Any, defined: set[str]) -> str | None:
    """The first symbol of `spec.definition_expr` that is neither a design variable, a locked constant, a built-in constant nor
    produced by an active component, but IS defined elsewhere in the lock (so it can be certified). None when there is none."""
    if spec is None:
        return None
    expr = getattr(spec, "definition_expr", None)
    if not expr:  # the metric may be defined by the OTHER spec that names the same metric_port (objective vs constraint)
        expr = next((getattr(o, "definition_expr", None) for o in (*task.objectives, *task.constraints)
                     if str(o.metric_port) == str(spec.metric_port) and getattr(o, "definition_expr", None)), None)
    if not expr:
        return None
    from ..composition.rhs_expr import RhsError, rhs_symbols

    try:
        syms = rhs_symbols(expr)
    except RhsError:
        return None
    known = {d.name for d in task.design_variables} | set(task.global_constants) | {"pi", "e_euler"}
    produced = {p.name for c in (ir.components if ir else ()) for p in c.ports}
    own = str(getattr(spec, "metric_port", ""))
    for sym in sorted(syms):
        if sym in known or sym in produced or sym == own:
            continue
        if sym in defined:
            return sym
    return None


def rank_bottlenecks(task: TaskSpec, ir: SystemModelIR | None, *, opt: Mapping[str, Any] | None = None,
                     sensitivities: Iterable[Mapping[str, Any]] = (), empty_feasible_streak: int = 0,
                     examined_upgrades: Iterable[str] = (), upper_bound_certified: bool = False,
                     resolved_bounds: Iterable[str] = (), coverage: Mapping[str, Any] | None = None,
                     problem_space: Any = None, attainability_attempted: Iterable[str] = ()) -> list[Bottleneck]:
    """`problem_space` (a `control.problem_space.ProblemSpace`) filters the raw ranking: certified limits and resolved ids drop
    out, BLOCKED_FORMULATION ids are demoted, PARTIALLY_BOUNDED ids carry their refuted regions. `None` keeps the raw ranking."""
    raw = _rank_raw(task, ir, opt=opt, sensitivities=sensitivities, empty_feasible_streak=empty_feasible_streak,
                    examined_upgrades=examined_upgrades, upper_bound_certified=upper_bound_certified,
                    resolved_bounds=resolved_bounds, coverage=coverage, problem_space=problem_space,
                    attainability_attempted=attainability_attempted)
    return raw if problem_space is None else problem_space.filter_ranked(raw)


def _rank_raw(task: TaskSpec, ir: SystemModelIR | None, *, opt: Mapping[str, Any] | None, sensitivities: Iterable[Mapping[str, Any]],
              empty_feasible_streak: int, examined_upgrades: Iterable[str], upper_bound_certified: bool,
              resolved_bounds: Iterable[str], coverage: Mapping[str, Any] | None, problem_space: Any,
              attainability_attempted: Iterable[str]) -> list[Bottleneck]:
    out: list[Bottleneck] = []
    open_ids = open_metrics(ir, task)
    metric_of = {o.objective_id: o.metric_port for o in task.objectives}
    metric_of.update({k.constraint_id: k.metric_port for k in task.constraints})
    dv_names = {d.name for d in task.design_variables}
    gaps = rhs_gaps(ir, task)
    wired_metrics = {w.dst_port for w in (ir.wires if ir else ()) if w.dst_component in ("$OBJECTIVE", "$CONSTRAINT")}
    specs = {o.objective_id: o for o in task.objectives}
    specs.update({k.constraint_id: k for k in task.constraints})
    defined_elsewhere = _symbols_with_a_definition(task)
    for mid in open_ids:
        dep = _definition_dependency(task, ir, specs.get(mid), defined_elsewhere)
        if dep is not None and mid not in wired_metrics:
            # v1.6 L1: the locked definition of this metric (`E_reset = P_vis / f_bit`) is built on another quantity no certified
            # component produces yet. The swept law (P_vis) is certified FIRST: once it is admitted, the prover composes the
            # definition with it (a sealed CERTIFIED_LAWS certificate needs the law), and the metric itself is never asked to
            # be certified as a constant ratio of pinned quantities.
            out.append(Bottleneck(f"B1:{mid}", 1, 100.0, "NEW_SUBSYSTEM_MODEL",
                                  f"no certified component produces {dep} (the locked definition of {metric_of[mid]} is built on it; "
                                  f"certify the physical law of {dep} before {metric_of[mid]})",
                                  {"metric_id": mid, "metric_port": dep, "definition_dependency": dep,
                                   "dependent_metric": metric_of[mid]}))
            continue
        if mid in gaps and mid in wired_metrics:  # metric produced; only the symbolic right-hand side lacks ports
            out.append(Bottleneck(f"B1:{mid}", 1, 100.0, "NEW_SUBSYSTEM_MODEL",
                                  f"no certified component produces {', '.join(gaps[mid])} "
                                  f"(right-hand side of constraint {mid})",
                                  {"metric_id": mid, "metric_port": gaps[mid][0], "rhs_symbols": gaps[mid]}))
            continue
        score = 99.0 if metric_of[mid] in dv_names else 100.0
        extra = f"; its right-hand side also needs {', '.join(gaps[mid])}" if mid in gaps else ""
        out.append(Bottleneck(f"B1:{mid}", 1, score, "NEW_SUBSYSTEM_MODEL",
                              f"no certified component produces {metric_of[mid]} (needed by {mid}){extra}"
                              + ("" if metric_of[mid] in dv_names else f"; name that law's output exactly {metric_of[mid]}"),
                              {"metric_id": mid, "metric_port": metric_of[mid], **({"rhs_symbols": gaps[mid]} if mid in gaps else {})}))
    produced = {f"{c.component_id}.{p.name}" for c in (ir.components if ir else ()) for p in c.ports} | \
               {p.name for c in (ir.components if ir else ()) for p in c.ports}
    for law in task.conservation_laws:
        missing = [p for p in (*law.inlet_ports, *law.outlet_ports) if p not in produced
                   and p not in {d.name for d in task.design_variables}]
        if missing:
            out.append(Bottleneck(f"B1:{law.law_id}", 1, 100.0, "NEW_SUBSYSTEM_MODEL",
                                  f"conservation law {law.law_id} lacks producers for {missing}", {"missing": missing}))
    if ir is None or open_ids:
        return sorted(out, key=lambda b: (-b.score, b.bottleneck_id))
    front = certified_front(opt)
    alerts = list((opt or {}).get("extrapolation_alerts") or ())
    seen_ports: set[str] = set()
    for a in alerts:
        gain = _objective_gain(task, a, front) if front else 1.0
        if gain <= DOMINANCE_GAIN:
            continue
        for v in a.get("violations") or ():
            key = f"{v['component_id']}.{v['port_name']}"
            if key in seen_ports:
                continue
            seen_ports.add(key)
            obs = float(v["observed"])
            lo, hi = float(v["certified_lo"]), float(v["certified_hi"])
            out.append(Bottleneck(f"B2:{key}", 2, 80.0 + min(19.0, 100.0 * gain), "EXTEND_VALIDITY_DOMAIN",
                                  f"optimizer wants {key} = {obs:.6g} outside certified [{lo:.6g}, {hi:.6g}] "
                                  f"(objective gain {gain:+.2%})",
                                  {"component_id": v["component_id"], "port_name": v["port_name"],
                                   "needed_lo": min(lo, obs), "needed_hi": max(hi, obs), "gain": gain}))
    for b in coverage_bottlenecks(coverage, skip=seen_ports):
        seen_ports.add(f"{b.detail['component_id']}.{b.detail['port_name']}")
        out.append(b)
    if not front:
        worst = None
        for p in (opt or {}).get("pareto") or ():
            for cid, s in (p.get("slacks") or {}).items():
                s = _finite(s)
                if s is not None and s < 0 and (worst is None or s < worst[1]):
                    worst = (cid, s)
        sev = 0.0 if worst is None else min(1.0, abs(worst[1]) / max(1.0, abs(next(
            (k.threshold for k in task.constraints if k.constraint_id == worst[0] and k.threshold is not None), 1.0))))
        intent = "TEST_GLOBAL_INFEASIBILITY" if empty_feasible_streak >= 2 else "NEW_SUBSYSTEM_MODEL"
        out.append(Bottleneck(f"B3:{worst[0] if worst else 'feasible_set'}", 3, 60.0 + 20.0 * sev, intent,
                              "certified feasible set is empty" + (f"; most violated {worst[0]} by {worst[1]:.6g}"
                                                                    if worst else ""),
                              {"most_violated": worst[0] if worst else None, "violation": worst[1] if worst else None,
                               "empty_streak": empty_feasible_streak}))
    examined = set(examined_upgrades)
    elasticity: dict[str, float] = {}
    for s in sensitivities:
        e = _finite(s.get("normalized_elasticity"))
        if e is not None and s.get("output_symbol") in {o.objective_id for o in task.objectives}:
            elasticity[s["param_symbol"]] = max(elasticity.get(s["param_symbol"], 0.0), abs(e))
    for c in ir.components:
        if c.fidelity_tier != FidelityTier.CONSTANT_PROPERTY_0D or c.component_id in examined:
            continue
        dvs = _consumed_design_vars(ir, c.component_id)
        e = max((elasticity.get(d, 0.0) for d in dvs), default=0.0)
        if e > ELASTICITY_THRESHOLD:
            out.append(Bottleneck(f"B4:{c.component_id}", 4, 40.0 + 20.0 * min(1.0, e), "UPGRADE_MODEL_FIDELITY",
                                  f"{c.component_id} is constant-property (tier 1) with objective elasticity {e:.3f}",
                                  {"component_id": c.component_id, "elasticity": e}))
    resolved = set(resolved_bounds)  # objectives whose ceiling/floor claim was certified OR already attempted
    # v1.6 B5 hygiene: a scalar ceiling/floor of ONE objective cannot close the hypervolume of a Pareto front, so a model with
    # two or more objectives converges on the plateau rule (zero-token NO_BOTTLENECK observations) instead of paying for one
    # doomed UPPER_BOUND_NOT_COMPOSABLE cycle per objective. A single-objective model gets exactly one attempt per objective
    # (`resolved_bounds` carries every attempt), so a refused ceiling is never repeated.
    scalar_bound_applies = len(task.objectives) < 2
    if (scalar_bound_applies and front and not seen_ports
            and all(int(c.fidelity_tier) >= 2 for c in ir.components) and not upper_bound_certified):
        for o in task.objectives:
            if o.objective_id in resolved:
                continue
            vals = [_finite((p.get("objectives") or {}).get(o.objective_id)) for p in front]
            vals = [v for v in vals if v is not None]
            best = (max(vals) if o.direction == "MAXIMIZE" else min(vals)) if vals else None
            out.append(Bottleneck(f"B5:{o.objective_id}", 5, 20.0, "CERTIFY_PHYSICAL_UPPER_BOUND",
                                  f"certify the physical ceiling of {o.objective_id} (best certified {best})",
                                  {"objective_id": o.objective_id, "best": best, "direction": o.direction}))
    # B6 (PL-2): a locked target the closed model cannot meet. Due once (per model digest, `attainability_attempted`) when the
    # certified front exists but misses the target, or earlier on escalation evidence (>= 2 mechanism limits / >= 3 refuted regions).
    attempted = set(attainability_attempted)
    if front and not seen_ports and all(int(c.fidelity_tier) >= 2 for c in ir.components):
        for o in task.objectives:
            if o.target_value is None or o.objective_id in attempted:
                continue
            vals = [_finite((p.get("objectives") or {}).get(o.objective_id)) for p in front]
            vals = [v for v in vals if v is not None]
            if not vals:
                continue
            best = max(vals) if o.direction == "MAXIMIZE" else min(vals)
            unmet = best < o.target_value if o.direction == "MAXIMIZE" else best > o.target_value
            escalated = problem_space is not None and problem_space.escalation_evidence(o.objective_id)
            if not unmet:
                continue
            out.append(Bottleneck(f"B6:{o.objective_id}", 5, 22.0, "CERTIFY_TARGET_ATTAINABILITY",
                                  f"certify whether the locked target {o.target_value:g} of {o.objective_id} is attainable "
                                  f"(best certified {best:g})",
                                  {"objective_id": o.objective_id, "best": best, "target": o.target_value,
                                   "direction": o.direction, "escalated": bool(escalated)}))
    return sorted(out, key=lambda b: (-b.score, b.bottleneck_id))


def phase_for(top: Bottleneck | None) -> str:
    if top is None:
        return "CERTIFY_OPTIMALITY"
    return {1: "EXPLORE_SUBSYSTEM", 2: "EXTEND_CERTIFIED_DOMAIN", 4: "UPGRADE_FIDELITY", 5: "CERTIFY_OPTIMALITY"}.get(
        top.tier, "TEST_INFEASIBILITY" if top.intent == "TEST_GLOBAL_INFEASIBILITY" else "EXPLORE_SUBSYSTEM")
