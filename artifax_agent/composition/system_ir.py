"""SciIR v2 -> CertifiedComponent lifting and SystemModelIR snapshot assembly (Layer 2, deterministic, zero LLM).

A component's equations are the sealed invar.expr.v1 ASTs Falsum certified, never re-derived text: observables become
`assign` equations, RESIDUAL/MAP dynamics become `residual` equations, DERIVATIVE dynamics become `ode` equations. Let
bindings are substituted capture-free so every equation is closed over the component's own ports.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

from hypo_verify.ir.expr_ast import (
    Binary, Expr, Sym, const_from_number, expr_free_symbols, sciir_to_expr, substitute_expr,
)

from ..schemas.errors import GraphSolveError, VaultAdmissionError
from ..schemas.system_ir import (
    CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE, CertifiedComponent, ComponentProvenance, FidelityTier, PortSpec,
    PortWire, ProgramKind, SlotRole, SystemModelIR,
)
from ..schemas.task_spec import TaskSpec
from ..storage.sealing import TAG_COMPONENT_BODY, TAG_COMPONENT_INTERFACE, TAG_SYSTEM_MODEL_IR, seal, seal_model
from .graph_solver import resolve_execution_plan
from .slot_roles import classify_symbol, is_producing_port, is_wireable_input

__all__ = [
    "lift_component", "seal_component", "build_system_ir", "auto_wire", "WiringAmbiguity", "expr_of", "q7_of",
    "DEFAULT_ODE_STEPS", "lock_task_spec", "verify_task_lock", "verify_system_ir_seal",
]

DEFAULT_ODE_STEPS = 200
_SUPPORTED_REDUCTIONS = (None, "TRAJECTORY_FINAL")


def q7_of(dimension: Mapping[str, Any] | None) -> tuple[int, int, int, int, int, int, int]:
    exps = (dimension or {}).get("exponents") or [[0, 1]] * 7
    out = []
    for num, den in exps:
        if int(num) % int(den):
            raise VaultAdmissionError("VAULT_SCIIR_FRACTIONAL_DIMENSION",
                                      "fractional SI exponent is not representable in an integer port signature")
        out.append(int(num) // int(den))
    return tuple(out)  # type: ignore[return-value]


def expr_of(node: Mapping[str, Any]) -> Expr:
    from pydantic import TypeAdapter
    return TypeAdapter(Expr).validate_python(dict(node))


def _dump(expr: Expr) -> dict[str, Any]:
    return expr.model_dump(mode="json")


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def lift_component(sciir: Mapping[str, Any], *, component_id: str, subsystem_tag: str, fidelity_tier: FidelityTier,
                   provenance: ComponentProvenance, certified_domain: Mapping[str, Sequence[float]] | None = None,
                   ode_steps: int = DEFAULT_ODE_STEPS) -> CertifiedComponent:
    """Lift one sealed SciIR v2 payload into a sealed CertifiedComponent (fail-closed on anything it cannot represent)."""
    try:
        symbols = {str(s["name"]): s for s in sciir.get("symbols") or ()}
        lets: dict[str, Expr] = {}
        for binding in sciir.get("let_bindings") or ():
            lets[str(binding["name"])] = substitute_expr(sciir_to_expr(binding["expr"]), dict(lets))
        observables = list(sciir.get("observables") or ())
        dynamics = list(sciir.get("dynamics_or_residuals") or ())
    except (KeyError, TypeError, ValueError) as exc:
        raise VaultAdmissionError("VAULT_SCIIR_INVALID", f"sealed SciIR payload cannot be lifted: {exc}") from exc

    def close(node: Mapping[str, Any]) -> Expr:
        try:
            return substitute_expr(sciir_to_expr(node), lets)
        except (KeyError, TypeError, ValueError) as exc:
            raise VaultAdmissionError("VAULT_SCIIR_INVALID", f"unsupported SciIR expression: {exc}") from exc

    semantics = {str(d.get("semantics") or "").upper() for d in dynamics}
    if semantics - {"DERIVATIVE", "RESIDUAL", "MAP"}:
        raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", f"dynamics semantics {sorted(semantics)} not composable")
    ode_states = frozenset(str(d["target"]) for d in dynamics if str(d.get("semantics")).upper() == "DERIVATIVE")
    residual_unknowns = frozenset(str(d["target"]) for d in dynamics
                                  if str(d.get("semantics")).upper() in ("RESIDUAL", "MAP"))
    if ode_states and residual_unknowns:
        raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", "mixed ODE and implicit residual inside one artifact")
    observable_targets = frozenset(str(o["target"]) for o in observables)
    kind = (ProgramKind.ODE_SYSTEM if ode_states else
            ProgramKind.IMPLICIT_RESIDUAL if residual_unknowns else ProgramKind.ALGEBRAIC_MAP)

    equations: list[dict[str, Any]] = []
    indep = next((s for s in symbols.values() if s.get("role") == "INDEPENDENT_VAR"), None)
    for d in dynamics:
        target, sem = str(d["target"]), str(d.get("semantics")).upper()
        sym = symbols.get(target) or {}
        dom = sym.get("domain") or {}
        if sem == "DERIVATIVE":
            if indep is None:
                raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", f"ODE state {target!r} without an independent variable")
            idom = indep.get("domain") or {}
            t0, t1 = _finite(idom.get("lo")), _finite(idom.get("hi"))
            if t0 is None or t1 is None or not t0 < t1:
                raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", "ODE horizon is not a finite interval")
            init = _finite(sym.get("initial_or_default"))
            if init is None:
                raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", f"ODE state {target!r} has no initial value")
            equations.append({"kind": "ode", "state": target, "rate": _dump(close(d["expr"])),
                              "initial": _const(init),
                              "time_symbol": str(indep["name"]), "t_start": t0, "t_end": t1, "steps": int(ode_steps)})
        else:
            lo, hi = _finite(dom.get("lo")), _finite(dom.get("hi"))
            if lo is None or hi is None or not lo < hi:
                raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", f"residual unknown {target!r} has no finite bracket")
            body = close(d["expr"])
            if sem == "MAP":  # fixed-point map u = f(u)  ->  residual f(u) - u = 0
                body = Binary(op="sub", lhs=body, rhs=Sym(name=target))
            equations.append({"kind": "residual", "unknown": target, "expr": _dump(body), "lo": lo, "hi": hi})
    for o in observables:
        if o.get("reduction") not in _SUPPORTED_REDUCTIONS:
            raise VaultAdmissionError("VAULT_SCIIR_UNSUPPORTED", f"observable reduction {o.get('reduction')!r}")
        equations.append({"kind": "assign", "target": str(o["target"]), "expr": _dump(close(o["expr"]))})

    ports: list[PortSpec] = []
    constants: dict[str, tuple[float, str]] = {}
    box = {k: (float(v[0]), float(v[1])) for k, v in (certified_domain or {}).items()}
    for name in sorted(symbols):
        s = symbols[name]
        role = classify_symbol(s, observable_targets=observable_targets, residual_unknowns=residual_unknowns,
                               ode_states=ode_states)
        if role == SlotRole.DIAGNOSTIC:
            continue
        dim = s.get("dimension") or {}
        dom = s.get("domain") or {}
        lo, hi = _finite(dom.get("lo")), _finite(dom.get("hi"))
        if role == SlotRole.INPUT_PORT and name in box:  # certified sub-box never widens the declared range
            lo = max(lo, box[name][0]) if lo is not None else box[name][0]
            hi = min(hi, box[name][1]) if hi is not None else box[name][1]
        if role == SlotRole.OUTPUT_PORT and name not in residual_unknowns:
            lo = hi = None  # an output's range is an analysis result, not a certified input box
        default = _finite(s.get("initial_or_default"))
        if role == SlotRole.READ_ONLY_PARAMETER:
            if default is None:
                default = lo if lo is not None and lo == hi else None
            if default is None:
                raise VaultAdmissionError("VAULT_SCIIR_INVALID", f"read-only parameter {name!r} has no value")
            constants[name] = (default, str(dim.get("unit_label") or "1"))
        ports.append(PortSpec(name=name, role=role, unit_expr=str(dim.get("unit_label") or "1"), si_dim_q7=q7_of(dim),
                              domain_lo=lo, domain_hi=hi, default_value=default))
    port_names = {p.name for p in ports}
    for eq in equations:
        for key in ("expr", "rate"):
            if key in eq:
                free = expr_free_symbols(expr_of(eq[key])) - port_names - {eq.get("time_symbol")}
                if free:
                    raise VaultAdmissionError("VAULT_SCIIR_INVALID", f"equation references unbound symbols {sorted(free)}")
    return seal_component(component_id=component_id, subsystem_tag=subsystem_tag, program_kind=kind,
                          fidelity_tier=fidelity_tier, ports=tuple(ports), equations=tuple(equations),
                          observables=tuple(observables), constants=constants, provenance=provenance)


def _const(value: float) -> dict[str, Any]:
    return _dump(const_from_number(value))


def seal_component(**fields: Any) -> CertifiedComponent:
    """Compute tag-0x12 interface and tag-0x13 body digests and return the sealed, frozen component."""
    ports = [p.model_dump(mode="json") for p in fields["ports"]]
    iface = seal(TAG_COMPONENT_INTERFACE, {"component_id": fields["component_id"],
                                           "program_kind": ProgramKind(fields["program_kind"]).value, "ports": ports})
    body = seal(TAG_COMPONENT_BODY, {"equations": list(fields["equations"]), "let_bindings": list(fields.get("let_bindings", ())),
                                     "constants": {k: list(v) for k, v in dict(fields.get("constants", {})).items()},
                                     "fidelity_tier": int(FidelityTier(fields["fidelity_tier"]).value)})
    return CertifiedComponent(iface_blake3=iface, body_blake3=body, **fields)


# ----------------------------------------------------------------------------------------------------- wiring
class WiringAmbiguity(ValueError):
    """Exact name + Q7 matching left a destination port with zero or several candidate sources."""

    def __init__(self, unresolved: dict[str, list[str]]) -> None:
        super().__init__(f"ambiguous or unresolved wiring for {sorted(unresolved)}")
        self.unresolved = unresolved


def _canon_name(name: str) -> str:
    return name.replace("_", "").lower()


def _metric_sources(metric: str, components: Sequence[CertifiedComponent],
                    dvs: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    if "." in metric:
        cid, port = metric.split(".", 1)
        if cid == DESIGN_VAR and dvs and port in dvs:
            return [(DESIGN_VAR, port)]
        comp = next((c for c in components if c.component_id == cid), None)
        p = comp.port(port) if comp else None
        return [(cid, port)] if p is not None and is_producing_port(p.role) else []
    comp_srcs = [(c.component_id, p.name) for c in components for p in c.ports
                 if p.name == metric and is_producing_port(p.role)]
    if comp_srcs:
        return comp_srcs
    if dvs and metric in dvs:
        return [(DESIGN_VAR, metric)]
    # Secondary canonical match (e.g. d_tot <-> dtot) when exact match finds nothing
    cm = _canon_name(metric)
    canon_srcs = [(c.component_id, p.name) for c in components for p in c.ports
                  if _canon_name(p.name) == cm and is_producing_port(p.role)]
    if len(canon_srcs) == 1:
        return canon_srcs
    if dvs:
        dv_canon = [(DESIGN_VAR, k) for k in dvs if _canon_name(k) == cm]
        if len(dv_canon) == 1:
            return dv_canon
    return []


def _match_input_candidates(p: PortSpec, comp_id: str, producers: Sequence[tuple[str, PortSpec]],
                            dvs: Mapping[str, Any], consts: Mapping[str, tuple[float, str, Any]]) -> list[tuple[str, str]]:
    cands: list[tuple[str, str]] = []
    q7 = tuple(p.si_dim_q7)
    if p.role == SlotRole.INPUT_PORT:
        cands += [(src, q.name) for src, q in producers if src != comp_id and q.name == p.name and tuple(q.si_dim_q7) == q7]
        if p.name in dvs and tuple(dvs[p.name].si_dim_q7) == q7:
            cands.append((DESIGN_VAR, p.name))
    if p.name in consts and tuple(consts[p.name][2]) == q7:
        cands.append((GLOBAL_CONST, p.name))
    if cands:
        return cands
    # Secondary deterministic canonical-name match (e.g. d_2 <-> d2, P_01 <-> P01) with exact Q7
    cp = _canon_name(p.name)
    canon: list[tuple[str, str]] = []
    if p.role == SlotRole.INPUT_PORT:
        canon += [(src, q.name) for src, q in producers if src != comp_id and _canon_name(q.name) == cp and tuple(q.si_dim_q7) == q7]
        for dn, dv in dvs.items():
            if _canon_name(dn) == cp and tuple(dv.si_dim_q7) == q7:
                canon.append((DESIGN_VAR, dn))
    for cn, cv in consts.items():
        if _canon_name(cn) == cp and tuple(cv[2]) == q7:
            canon.append((GLOBAL_CONST, cn))
    return canon if len(canon) == 1 else []


def auto_wire(task: TaskSpec, components: Sequence[CertifiedComponent],
              global_constants: Mapping[str, tuple[float, str, Any]] | None = None) -> tuple[PortWire, ...]:
    """Deterministic zero-LLM wiring: every consumer port binds to the unique producer with the same name and exact
    Q7 signature. Raises WiringAmbiguity listing every port left with zero or several candidates."""
    consts = dict(task.global_constants if global_constants is None else global_constants)
    dvs = {d.name: d for d in task.design_variables}
    all_producers = [(c.component_id, p) for c in components for p in c.ports if is_producing_port(p.role)]
    wires: list[PortWire] = []
    unresolved: dict[str, list[str]] = {}
    for c in sorted(components, key=lambda c: c.component_id):
        for p in c.ports:
            if not is_wireable_input(p.role):
                continue
            key = f"{c.component_id}.{p.name}"
            cands = _match_input_candidates(p, c.component_id, all_producers, dvs, consts)
            if p.role == SlotRole.READ_ONLY_PARAMETER and not cands:
                continue  # keeps its own certified constant value
            if len(cands) != 1:
                unresolved[key] = [f"{a}.{b}" for a, b in cands]
                continue
            src, sport = cands[0]
            wires.append(PortWire(wire_id=f"w_{src.strip('$').lower()}_{sport}__{c.component_id}_{p.name}",
                                  src_component=src, src_port=sport, dst_component=c.component_id, dst_port=p.name))
    for metric_id, metric, dst in ([(o.objective_id, o.metric_port, OBJECTIVE) for o in task.objectives]
                                   + [(k.constraint_id, k.metric_port, CONSTRAINT) for k in task.constraints]):
        srcs = _metric_sources(metric, components, dvs)
        if len(srcs) != 1:
            unresolved[f"{dst}.{metric_id}"] = [f"{a}.{b}" for a, b in srcs]
            continue
        wires.append(PortWire(wire_id=f"w_{srcs[0][0].strip('$').lower()}_{srcs[0][1]}__{dst.strip('$').lower()}_{metric_id}",
                              src_component=srcs[0][0], src_port=srcs[0][1], dst_component=dst, dst_port=metric_id))
    if unresolved:
        raise WiringAmbiguity(unresolved)
    return tuple(sorted(wires, key=lambda w: w.wire_id))


# ------------------------------------------------------------------------------------------------- assembly
def build_system_ir(task: TaskSpec, components: Iterable[CertifiedComponent], wires: Iterable[PortWire], *,
                    snapshot_seq: int, parent_digest: str | None,
                    superseded_lineage: Sequence[tuple[str, str, int]] = (),
                    epistemic_scope: str | None = None,
                    shbt_pack_blake3: str | None = None) -> SystemModelIR:
    """Assemble, resolve (Tarjan/Kahn/tearing) and seal (tag 0x11) one immutable SystemModelIR snapshot."""
    comps = tuple(sorted(components, key=lambda c: c.component_id))
    ids = [c.component_id for c in comps]
    if len(ids) != len(set(ids)):
        raise GraphSolveError("DUPLICATE_COMPONENT", "component ids must be unique")
    wire_t = tuple(sorted(wires, key=lambda w: w.wire_id))
    plan, torn = resolve_execution_plan(comps, wire_t)
    wire_t = tuple(w.model_copy(update={"is_feedback_tear_edge": w.wire_id in torn}) for w in wire_t)
    eff_scope = epistemic_scope or task.epistemic_scope
    if any(c.epistemic_scope == "CONDITIONAL_SHBT_MODEL" for c in comps):
        eff_scope = "CONDITIONAL_SHBT_MODEL"
    eff_pack = shbt_pack_blake3 or task.shbt_pack_blake3 or next(
        (c.shbt_pack_blake3 for c in comps if c.shbt_pack_blake3), None
    )
    body = dict(snapshot_seq=snapshot_seq, parent_digest=parent_digest, task_lock_digest=task.task_lock_blake3,
                physics_profile=task.physics_profile, epistemic_scope=eff_scope, shbt_pack_blake3=eff_pack,
                global_constants=dict(task.global_constants), design_variables=task.design_variables, components=comps,
                superseded_lineage=tuple(tuple(x) for x in superseded_lineage), wires=wire_t, objectives=task.objectives,
                constraints=task.constraints, execution_plan=plan)
    provisional = SystemModelIR(model_blake3="0" * 64, **body)
    return provisional.model_copy(update={"model_blake3": seal_model(TAG_SYSTEM_MODEL_IR, provisional, "model_blake3")})


def verify_system_ir_seal(ir: SystemModelIR) -> bool:
    return seal_model(TAG_SYSTEM_MODEL_IR, ir, "model_blake3") == ir.model_blake3


def lock_task_spec(**fields: Any) -> TaskSpec:
    """Seal a TaskSpec under tag 0x10 (the design-level Claim Lock); the digest covers every field but itself."""
    from ..storage.sealing import TAG_TASK_SPEC_LOCK
    provisional = TaskSpec(task_lock_blake3="0" * 64, **fields)
    return provisional.model_copy(update={"task_lock_blake3": seal_model(TAG_TASK_SPEC_LOCK, provisional, "task_lock_blake3")})


def verify_task_lock(task: TaskSpec) -> bool:
    from ..storage.sealing import TAG_TASK_SPEC_LOCK
    return seal_model(TAG_TASK_SPEC_LOCK, task, "task_lock_blake3") == task.task_lock_blake3


def _wire(src: str, sport: str, dst: str, dport: str) -> PortWire:
    return PortWire(wire_id=f"w_{src.strip('$').lower()}_{sport}__{dst.strip('$').lower()}_{dport}",
                    src_component=src, src_port=sport, dst_component=dst, dst_port=dport)


def extend_wiring(task: TaskSpec, active: Sequence[CertifiedComponent], active_wires: Sequence[PortWire],
                  candidate: CertifiedComponent) -> tuple[tuple[PortWire, ...], dict[str, list[str]]]:
    """Incremental deterministic wiring for one new candidate next to the active model (zero LLM).

    Keeps every active wire, binds each candidate input to its unique exact name + Q7 producer (active output, design
    variable or locked constant), binds active inputs that were still open to a unique candidate output, and wires every
    still-unwired objective/constraint whose metric now has exactly one producer. Returns (wires, unresolved) where
    `unresolved` maps "<comp>.<port>" of candidate inputs with zero or several candidates (-> PROPOSE_WIRING via LLM).
    """
    consts = dict(task.global_constants)
    dvs = {d.name: d for d in task.design_variables}
    comps = [c for c in active if c.component_id != candidate.component_id] + [candidate]
    wires = list(active_wires)
    driven = {(w.dst_component, w.dst_port) for w in wires}
    unresolved: dict[str, list[str]] = {}
    active_producers = [(c.component_id, q) for c in active if c.component_id != candidate.component_id
                        for q in c.ports if is_producing_port(q.role)]
    for p in candidate.ports:
        if not is_wireable_input(p.role):
            continue
        cands = _match_input_candidates(p, candidate.component_id, active_producers, dvs, consts)
        if p.role == SlotRole.READ_ONLY_PARAMETER and not cands:
            continue
        if len(cands) != 1:
            unresolved[f"{candidate.component_id}.{p.name}"] = [f"{a}.{b}" for a, b in cands]
            continue
        wires.append(_wire(cands[0][0], cands[0][1], candidate.component_id, p.name))
        driven.add((candidate.component_id, p.name))
    for c in active:
        for p in c.ports_with_role(SlotRole.INPUT_PORT):
            if (c.component_id, p.name) in driven:
                continue
            q = candidate.port(p.name)
            if q is not None and is_producing_port(q.role) and tuple(q.si_dim_q7) == tuple(p.si_dim_q7):
                wires.append(_wire(candidate.component_id, p.name, c.component_id, p.name))
    wired_metrics = {(w.dst_component, w.dst_port) for w in wires if w.dst_component in (OBJECTIVE, CONSTRAINT)}
    for metric_id, metric, dst in ([(o.objective_id, o.metric_port, OBJECTIVE) for o in task.objectives]
                                   + [(k.constraint_id, k.metric_port, CONSTRAINT) for k in task.constraints]):
        if (dst, metric_id) in wired_metrics:
            continue
        srcs = _metric_sources(metric, comps, dvs)
        if len(srcs) == 1:
            wires.append(_wire(srcs[0][0], srcs[0][1], dst, metric_id))
    return tuple(sorted(wires, key=lambda w: w.wire_id)), unresolved


def open_metrics(ir: SystemModelIR | None, task: TaskSpec) -> list[str]:
    """Objective / constraint ids of the locked TaskSpec not yet bound to an active component output (Tier 1)."""
    wired = {w.dst_port for w in (ir.wires if ir else ()) if w.dst_component in (OBJECTIVE, CONSTRAINT)}
    return [o.objective_id for o in task.objectives if o.objective_id not in wired] + \
           [k.constraint_id for k in task.constraints if k.constraint_id not in wired]
