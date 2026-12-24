"""Definitive infeasibility prover (Layer 3, zero LLM): sealed InfeasibilityCertificate under tag 0x17.

It runs on any prefix of the design: at Cycle 0 (the locked TaskSpec alone), under partial closure (some objectives or
constraints still unwired) and on a fully closed model. Every assertion it uses is *sound to omit*, so a missing
component, an implicit/ODE law, an unwired constraint or a non-polynomial right-hand side can only weaken the encoding,
never make a proof false.

Path (a), Z3 QF_NRA: the locked design box, every admitted algebraic law `comp.port == expr(inputs)` (with its certified
input box), every wire `dst.in == scale*src + offset` and every encodable locked hard constraint (scalar `threshold` or
symbolic `rhs_expr`) are asserted, each tracked by a label. Consistency before UNSAT: the physical laws plus the
domain/design box are first proven satisfiable on their own (a vacuous or self-contradictory law base proves nothing);
only then are the constraints added, UNSAT yields an unsat core, and a deletion-based QuickXplain-style pass shrinks it to
a Minimal Unsatisfiable Subset that must contain at least one locked TaskSpec hard constraint.

Path (b), interval branch-and-bound: `slack = lhs - rhs` (or `rhs - lhs`) of each hard constraint is bounded with Falsum's
native outward-rounded IntervalF64 evaluator; the locked design box is bisected until every sub-box strictly violates at
least one hard constraint (proof) or the box budget is exhausted (no claim).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from hypo_verify.ir.expr_ast import render_expr

from ..composition.rhs_expr import RhsError, parse_rhs, resolve_rhs_sources, rhs_ast
from ..composition.system_ir import _metric_sources, expr_of
from ..schemas.system_ir import CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE, ProgramKind, SystemModelIR
from ..schemas.task_spec import SystemConstraintSpec, TaskSpec
from ..storage.sealing import TAG_INFEASIBILITY_CERT, seal
from ..sim.differential import SplitMix64
from .gate_l2_domain import _NotBoundable, output_expression, reachable_interval
from .pinned_params import components_with_unlicensed_pins, without_unlicensed_components

__all__ = ["InfeasibilityCertificate", "prove_infeasibility", "verify_certificate", "EMPTY_MODEL_DIGEST",
           "constraint_slack_expression", "bounds_that_cannot_help"]

EMPTY_MODEL_DIGEST = "0" * 64  # certificate over the locked TaskSpec alone (no SystemModelIR snapshot yet)


@dataclass
class InfeasibilityCertificate:
    method: str  # Z3_QF_NRA_MUS | INTERVAL_BRANCH_AND_BOUND
    model_digest: str
    task_lock_digest: str
    mus: tuple[str, ...] = ()
    mus_expressions: tuple[str, ...] = ()
    boxes_covered: int = 0
    law_vault_runs: dict[str, str] = field(default_factory=dict)
    # v1.1 provenance of the proof (omitted from the sealed payload at their legacy defaults, so v1 certificates verify)
    scope: str = "CERTIFIED_LAWS"  # CERTIFIED_LAWS: the MUS uses a Falsum-certified law | TASKSPEC_ONLY: locked specification alone
    partial_closure: bool = False  # proven before every objective/constraint was wired to a certified component
    # premises the user did not state: non-empty makes the verdict conditional (consistency.premises)
    assumed_premises: tuple[str, ...] = ()
    certificate_blake3: str = ""

    def payload(self) -> dict[str, Any]:
        out = {"schema_version": "artifax.infeasibility_certificate.v1", "method": self.method,
               "model_digest": self.model_digest, "task_lock_digest": self.task_lock_digest, "mus": list(self.mus),
               "mus_expressions": list(self.mus_expressions), "boxes_covered": self.boxes_covered,
               "law_vault_runs": dict(sorted(self.law_vault_runs.items()))}
        if self.scope != "CERTIFIED_LAWS":
            out["scope"] = self.scope
        if self.partial_closure:
            out["partial_closure"] = True
        if self.assumed_premises:
            out["assumed_premises"] = list(self.assumed_premises)
        return out

    def disclose(self, assumed: tuple[str, ...]) -> None:
        """Seal the premises the user did not state into the certificate itself."""
        self.assumed_premises = tuple(assumed)
        self.certificate_blake3 = seal(TAG_INFEASIBILITY_CERT, self.payload())


def verify_certificate(cert: InfeasibilityCertificate) -> bool:
    return seal(TAG_INFEASIBILITY_CERT, cert.payload()) == cert.certificate_blake3


def _constraint_sources(ir: SystemModelIR | None) -> dict[str, tuple[str, str]]:
    return {w.dst_port: (w.src_component, w.src_port) for w in (ir.wires if ir else ()) if w.dst_component == CONSTRAINT}


def _violates(cmp: str, lo: float, hi: float, thr: float) -> bool:
    """True when every value in [lo, hi] strictly violates `value <cmp> thr`."""
    if cmp in ("<=",):
        return lo > thr
    if cmp == "<":
        return lo >= thr
    if cmp == ">=":
        return hi < thr
    return hi <= thr


def _closed(ir: SystemModelIR | None, task: TaskSpec) -> bool:
    wired = set(_constraint_sources(ir)) | {w.dst_port for w in (ir.wires if ir else ()) if w.dst_component == OBJECTIVE}
    return all(o.objective_id in wired for o in task.objectives) and all(k.constraint_id in wired for k in task.constraints)


def _describe(k: SystemConstraintSpec) -> str:
    return f"{k.metric_port} {k.comparator} {k.rhs_label()}"


# ------------------------------------------------------------------------------------------------- path (a)
#: how far a design bound is pushed, away from the box and keeping its sign, to ask whether it could be a cause
_WIDENING = 1e9


def _widened(lo: float, hi: float) -> tuple[float, float]:
    return (lo / _WIDENING if lo > 0 else lo * _WIDENING), (hi * _WIDENING if hi > 0 else hi / _WIDENING)


def bounds_that_cannot_help(ir: SystemModelIR | None, task: TaskSpec, *, timeout_ms: int = 5000) -> tuple[str, ...]:
    """Design variables whose bounds are not a cause of a proven infeasibility: with that box widened 1e9-fold (and no
    certified law domain holding it back) the locked requirements still have no solution. A variable is listed only on a
    solver proof; a solution, a timeout or an unsupported encoding lists nothing for it."""
    return tuple(d.name for d in task.design_variables
                 if _z3_proof(ir, task, timeout_ms, widen=d.name) is not None)


def _z3_proof(ir: SystemModelIR | None, task: TaskSpec, timeout_ms: int,
              widen: str | None = None) -> InfeasibilityCertificate | None:
    try:
        import z3
    except ImportError:  # pragma: no cover
        return None
    reals: dict[str, Any] = {}

    def var(name: str):
        if name not in reals:
            reals[name] = z3.Real(name)
        return reals[name]

    side_bounds: list[Any] = []  # interval facts of constant-argument calls, conjoined into the assertion that uses them

    def const_call(n: dict) -> Any | None:
        """`ln(2)`, `exp(1)`, `sqrt(2)`: a call whose arguments are all constants has one real value that QF_NRA cannot state
        exactly. It is over-approximated by a fresh real confined to a 1e-12 relative interval around the float64 value
        (sound: a proof of UNSAT for the larger set is a proof for the exact one)."""
        from ..composition.rhs_expr import RhsError, eval_rhs_ast

        def only_consts(m: dict) -> bool:
            kk = m.get("kind")
            return kk == "const" or (kk == "call" and all(only_consts(a) for a in m.get("args") or ())) or \
                (kk == "unary" and only_consts(m["arg"])) or \
                (kk == "binary" and only_consts(m["lhs"]) and only_consts(m["rhs"]))

        if not only_consts(n):
            return None
        try:
            v = float(eval_rhs_ast(n, {}))
        except (RhsError, ValueError, ZeroDivisionError, OverflowError, KeyError):
            return None
        if not math.isfinite(v):
            return None
        x = z3.Real(f"kconst_{len(side_bounds)}")
        slack = 1e-12 * max(abs(v), 1e-300)
        side_bounds.append(z3.And(x >= z3.RealVal(repr(v - slack)), x <= z3.RealVal(repr(v + slack))))
        return x

    def tr(n: dict, env: dict[str, Any]):
        k = n.get("kind")
        if k == "call":
            c = const_call(n)
            if c is not None:
                return c
            raise _NotBoundable("call")
        if k == "const":
            return z3.RealVal(f"{n['num']}/{n.get('den', '1')}")
        if k == "sym":
            if n["name"] not in env:
                raise _NotBoundable(n["name"])
            return env[n["name"]]
        if k == "unary":
            return -tr(n["arg"], env)
        if k == "binary":
            a, op = tr(n["lhs"], env), n["op"]
            if op == "pow":
                r = n["rhs"]
                if r.get("kind") == "const" and int(r.get("den", "1")) == 1 and 0 <= int(r["num"]) <= 8:
                    out = z3.RealVal(1)
                    for _ in range(int(r["num"])):
                        out = out * a
                    return out
                raise _NotBoundable("non-integer power")
            b = tr(n["rhs"], env)
            return {"add": a + b, "sub": a - b, "mul": a * b, "div": a / b}[op]
        raise _NotBoundable(str(k))

    comps = tuple(ir.components) if ir else ()
    wires = tuple(ir.wires) if ir else ()
    dv_names = {d.name for d in task.design_variables}
    tracked: list[tuple[str, Any, str]] = []  # (label, assertion, human-readable)
    for d in task.design_variables:
        x = var(f"design.{d.name}")
        lo, hi = _widened(d.lo, d.hi) if d.name == widen else (d.lo, d.hi)
        tracked.append((f"box:{d.name}", z3.And(x >= z3.RealVal(repr(lo)), x <= z3.RealVal(repr(hi))),
                        f"{d.lo} <= {d.name} <= {d.hi}"))

    def source_var(comp: str, port: str):
        if comp == DESIGN_VAR:
            return var(f"design.{port}")
        if comp == GLOBAL_CONST:
            return z3.RealVal(repr(float(task.global_constants[port][0])))
        return var(f"{comp}.{port}")

    src_of: dict[tuple[str, str], Any] = {}
    for w in wires:
        if w.dst_component in (OBJECTIVE, CONSTRAINT):
            continue
        src_of[(w.dst_component, w.dst_port)] = source_var(w.src_component, w.src_port) * z3.RealVal(repr(w.unit_scale)) \
            + z3.RealVal(repr(w.unit_offset))
    law_runs: dict[str, str] = {}
    for c in comps:
        if c.program_kind != ProgramKind.ALGEBRAIC_MAP:
            continue  # implicit / ODE laws are omitted: sound (fewer assertions can only lose a proof)
        env: dict[str, Any] = {}
        for p in c.ports:
            if (c.component_id, p.name) in src_of:
                env[p.name] = src_of[(c.component_id, p.name)]
            elif p.name in c.constants:
                env[p.name] = z3.RealVal(repr(float(c.constants[p.name][0])))
            elif p.default_value is not None and p.role.value == "READ_ONLY_PARAMETER":
                env[p.name] = z3.RealVal(repr(float(p.default_value)))
            elif p.role.value == "INPUT_PORT":
                env[p.name] = var(f"{c.component_id}.{p.name}")  # not wired yet (partial closure): a free input
        outs = [e for e in c.equations if e["kind"] == "assign"]
        for e in outs:
            env[e["target"]] = var(f"{c.component_id}.{e['target']}")
        for e in outs:
            side_bounds.clear()
            try:
                rhs = tr(e["expr"], env)
            except (_NotBoundable, KeyError, ZeroDivisionError):
                continue  # this law has no QF_NRA encoding: its output stays free (sound)
            label = f"law:{c.component_id}.{e['target']}"
            tracked.append((label, z3.And(var(f"{c.component_id}.{e['target']}") == rhs, *side_bounds),
                            f"{c.component_id}.{e['target']} = {render_expr(expr_of(e['expr']))}"))
            law_runs[label] = c.provenance.vault_run_id
        for p in c.ports:  # certified validity box of every bounded input is part of the law
            if widen is None and p.role.value == "INPUT_PORT" and p.domain_lo is not None and p.domain_hi is not None and p.name in env:
                tracked.append((f"law_domain:{c.component_id}.{p.name}",
                                z3.And(env[p.name] >= z3.RealVal(repr(p.domain_lo)),
                                       env[p.name] <= z3.RealVal(repr(p.domain_hi))),
                                f"{p.domain_lo} <= {c.component_id}.{p.name} <= {p.domain_hi}"))
                law_runs[f"law_domain:{c.component_id}.{p.name}"] = c.provenance.vault_run_id

    # --- locked hard constraints (every one that has an encoding; omitted ones only weaken the proof)
    srcs = _constraint_sources(ir)
    metric_units: dict[str, set[str]] = {}
    for k in task.constraints:
        if k.constraint_id not in srcs:
            metric_units.setdefault(k.metric_port, set()).add(k.unit_expr)

    def lhs_term(k: SystemConstraintSpec):
        if k.constraint_id in srcs:
            return source_var(*srcs[k.constraint_id])
        if k.metric_port in dv_names:
            return var(f"design.{k.metric_port}")
        if len(metric_units.get(k.metric_port, ())) != 1:
            return None  # one symbol stated in several units: no safe shared variable
        return var(f"metric.{k.metric_port}")

    def rhs_term(k: SystemConstraintSpec):
        if k.rhs_expr is None:
            return z3.RealVal(repr(float(k.threshold)))
        env: dict[str, Any] = {}
        for sym in _symbols(k):
            if sym in dv_names:
                env[sym] = var(f"design.{sym}")
            elif sym in task.global_constants:
                env[sym] = z3.RealVal(repr(float(task.global_constants[sym][0])))
            else:
                cands = _metric_sources(sym, comps, None)
                if len(cands) != 1:
                    return None
                env[sym] = var(f"{cands[0][0]}.{cands[0][1]}")
        side_bounds.clear()
        try:
            term = tr(rhs_ast(k.rhs_expr), env)
        except (_NotBoundable, ZeroDivisionError, RhsError):
            return None
        return None if side_bounds else term  # a constant-call interval fact is not carried by the comparison: omit (sound)

    # --- v1.6 L1: a locked `definition_expr` of a metric no component produces (`E_reset = P_vis / f_bit`) is a fact of the sealed
    # TaskSpec. It is asserted over the symbols that DO resolve (design variables, locked constants, the output of exactly one
    # admitted component); a symbol that is unresolved or sits behind a non-algebraic law omits the definition (sound: fewer
    # assertions can only lose a proof). A proof that rests on it still needs the admitted law that defines the dependency
    # (`law:` label), so the certificate stays CERTIFIED_LAWS with a non-empty `law_vault_runs`.
    from ..composition.rhs_expr import rhs_symbols as _rhs_symbols

    produced_ports = {p.name for c in comps for p in c.ports}
    metric_used = {f"metric.{k.metric_port}" for k in task.constraints if k.constraint_id not in srcs}
    defined: set[str] = set()

    def assert_metric_definition(port: str, expr: str | None) -> None:
        if not expr or port in defined or port in produced_ports or f"metric.{port}" not in metric_used:
            return
        env_d: dict[str, Any] = {}
        side_bounds.clear()
        try:
            for sym in _rhs_symbols(expr):
                if sym in dv_names:
                    env_d[sym] = var(f"design.{sym}")
                elif sym in task.global_constants:
                    env_d[sym] = z3.RealVal(repr(float(task.global_constants[sym][0])))
                else:
                    cands = _metric_sources(sym, comps, None)
                    if len(cands) != 1:
                        raise _NotBoundable(sym)
                    env_d[sym] = var(f"{cands[0][0]}.{cands[0][1]}")
            rhs_d = tr(rhs_ast(expr), env_d)
        except (_NotBoundable, ZeroDivisionError, RhsError, KeyError):
            return
        defined.add(port)
        tracked.append((f"definition:{port}", z3.And(var(f"metric.{port}") == rhs_d, *side_bounds), f"{port} = {expr}"))

    for spec in (*task.constraints, *task.objectives):
        assert_metric_definition(str(spec.metric_port), getattr(spec, "definition_expr", None))

    # A bare-symbol locked governing equality is the same kind of sealed metric definition even when the objective or
    # constraint does not repeat it in `definition_expr`. Omitting it here would force a needless extra reasoning cycle
    # (and often an uncertifiable cancelled-ratio sweep) before the classical 0x17/AUTO_FRONTIER escalation can fire.
    import re as _re
    for eq in getattr(task, "governing_equations", ()) or ():
        m = _re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*", eq.lhs_expr or "")
        if m:
            assert_metric_definition(m.group(1), eq.rhs_expr)

    cons: list[tuple[str, Any, str]] = []
    for k in task.constraints:
        a, b = lhs_term(k), rhs_term(k)
        if a is None or b is None:
            continue
        cmp = {"<=": a <= b, "<": a < b, ">=": a >= b, ">": a > b}[k.comparator]
        cons.append((f"constraint:{k.constraint_id}", cmp, _describe(k)))
    if not cons:
        return None

    def check(items) -> Any:
        s = z3.Solver()
        s.set("timeout", timeout_ms)
        for label, a, _ in items:
            s.assert_and_track(a, z3.Bool(label))
        return s.check(), s

    laws_only = tracked
    res, _ = check(laws_only)
    if res != z3.sat:
        return None  # physical laws and domain must be consistent on their own before blaming the constraints
    res, s = check(laws_only + cons)
    if res != z3.unsat:
        return None
    core = {str(b) for b in s.unsat_core()}
    items = [t for t in laws_only + cons if t[0] in core]
    i = 0
    while i < len(items):  # deletion-based minimization -> MUS
        trial = items[:i] + items[i + 1:]
        r, _ = check(trial)
        if r == z3.unsat:
            items = trial
        else:
            i += 1
    labels = [t[0] for t in items]
    if not any(lb.startswith("constraint:") for lb in labels):
        return None  # a conflict among laws alone is a law-base defect, never an infeasible TaskSpec
    scope = "CERTIFIED_LAWS" if any(lb.startswith("law:") for lb in labels) else "TASKSPEC_ONLY"
    return InfeasibilityCertificate("Z3_QF_NRA_MUS", ir.model_blake3 if ir else EMPTY_MODEL_DIGEST, task.task_lock_blake3,
                                    tuple(labels), tuple(t[2] for t in items),
                                    law_vault_runs={lb: law_runs[lb] for lb in labels if lb in law_runs},
                                    scope=scope, partial_closure=not _closed(ir, task))


def _symbols(k: SystemConstraintSpec) -> frozenset[str]:
    from ..composition.rhs_expr import rhs_symbols
    return rhs_symbols(k.rhs_expr) if k.rhs_expr is not None else frozenset()


# ------------------------------------------------------------------------------------------------- path (b)
def _slack_expression(model: Any, ir: SystemModelIR | None, k: SystemConstraintSpec,
                      srcs: dict[str, tuple[str, str]]) -> tuple[dict[str, Any], bool] | None:
    """(slack expression over design variables, strict) where slack >= 0 (> 0 if strict) is required."""
    if k.constraint_id in srcs:
        lhs = output_expression(ir, *srcs[k.constraint_id]) if ir is not None else None
    elif k.metric_port in {d.name for d in model.design_variables}:
        lhs = {"kind": "sym", "name": k.metric_port}
    else:
        lhs = None
    rhs = constraint_rhs_expression(ir if ir is not None else model, k)
    if lhs is None or rhs is None:
        return None
    a, b = (rhs, lhs) if k.comparator.startswith("<") else (lhs, rhs)
    return {"kind": "binary", "op": "sub", "lhs": a, "rhs": b}, k.comparator in ("<", ">")


def constraint_rhs_expression(model: Any, k: SystemConstraintSpec) -> dict[str, Any] | None:
    """The rhs as one `invar.expr.v1` dict over design variables only (constants and component ports substituted),
    or None when any symbol is unresolved or sits behind a non-algebraic / cyclic component."""
    from hypo_verify.ir.expr_ast import const_from_number, substitute_expr

    if k.rhs_expr is None:
        return const_from_number(float(k.threshold)).model_dump(mode="json") if k.threshold is not None else None
    sources, unresolved = resolve_rhs_sources(model, k)
    if unresolved:
        return None
    env: dict[str, Any] = {}
    for sym, (c, p) in sources.items():
        if c == DESIGN_VAR:
            continue
        if c == GLOBAL_CONST:
            env[sym] = const_from_number(float(model.global_constants[p][0]))
            continue
        e = output_expression(model, c, p)
        if e is None:
            return None
        env[sym] = expr_of(e)
    return substitute_expr(parse_rhs(k.rhs_expr), env).model_dump(mode="json")


def constraint_slack_expression(ir: SystemModelIR | None, task: TaskSpec,
                                k: SystemConstraintSpec) -> tuple[dict[str, Any], bool] | None:
    """(slack expression over the design variables, strict) of one hard constraint on the active model, where the
    constraint holds exactly when slack >= 0 (> 0 when strict); None when its metric or rhs has no algebraic closure.
    Uniform convention: slack = lhs - rhs for >=, > and rhs - lhs for <=, <."""
    try:
        return _slack_expression(task, ir, k, _constraint_sources(ir))
    except (RhsError, _NotBoundable):
        return None


def _bnb_proof(ir: SystemModelIR | None, task: TaskSpec, max_boxes: int) -> InfeasibilityCertificate | None:
    srcs = _constraint_sources(ir)
    exprs: list[tuple[SystemConstraintSpec, dict[str, Any], bool]] = []
    for k in task.constraints:
        try:
            got = _slack_expression(task, ir, k, srcs)
        except (RhsError, _NotBoundable):
            got = None
        if got is not None:
            exprs.append((k, got[0], got[1]))
    if not exprs:
        return None
    stack = [{d.name: (d.lo, d.hi) for d in task.design_variables}]
    covered = 0
    while stack:
        box = stack.pop()
        killed = False
        for k, e, strict in exprs:
            try:
                lo, hi = reachable_interval(e, box)
            except (_NotBoundable, ValueError, KeyError):
                return None
            if math.isfinite(hi) and (hi <= 0.0 if strict else hi < 0.0):
                killed = True
                break
        if killed:
            covered += 1
            continue
        if covered + len(stack) >= max_boxes:
            return None
        name = max(box, key=lambda n: (box[n][1] - box[n][0]) / max(1.0, abs(box[n][1]) + abs(box[n][0])))
        a, b = box[name]
        if b - a <= 1e-9 * max(1.0, abs(a), abs(b)):
            return None  # a feasible point may exist here: no claim
        mid = 0.5 * (a + b)
        stack += [{**box, name: (a, mid)}, {**box, name: (mid, b)}]
    labels = tuple(f"constraint:{k.constraint_id}" for k, _, _ in exprs)
    runs = {f"law:{c.component_id}": c.provenance.vault_run_id for c in (ir.components if ir else ())}
    return InfeasibilityCertificate("INTERVAL_BRANCH_AND_BOUND", ir.model_blake3 if ir else EMPTY_MODEL_DIGEST,
                                    task.task_lock_blake3, labels, tuple(_describe(k) for k, _, _ in exprs),
                                    boxes_covered=covered, law_vault_runs=runs,
                                    scope="CERTIFIED_LAWS" if runs else "TASKSPEC_ONLY",
                                    partial_closure=not _closed(ir, task))


WITNESS_SAMPLES = 2048
WITNESS_SEED = 0x17F3A5B


def find_feasibility_witness(ir: SystemModelIR | None, task: TaskSpec, constraint_ids: tuple[str, ...], *,
                             samples: int = WITNESS_SAMPLES) -> dict[str, float] | None:
    """Deterministic numerical feasibility witness: a stratified (Latin-hypercube plus box corners and centre) search of
    the locked design box for a point where EVERY named constraint holds on the active model.

    Returns None when no witness is found, and also when any named constraint has no algebraic closure over the design
    variables (a point test of a subset of the minimal subset would not contradict the proof)."""
    by_id = {k.constraint_id: k for k in task.constraints}
    exprs: list[tuple[dict[str, Any], bool]] = []
    for cid in constraint_ids:
        k = by_id.get(cid)
        got = constraint_slack_expression(ir, task, k) if k is not None else None
        if got is None:
            return None
        exprs.append(got)
    if not exprs or not task.design_variables:
        return None
    dvs = list(task.design_variables)
    n = len(dvs)
    rng = SplitMix64(WITNESS_SEED)
    perms = []
    for _ in range(n):  # Latin hypercube: one stratum per sample on every axis
        idx = list(range(samples))
        for i in range(samples - 1, 0, -1):
            j = rng.next_u64() % (i + 1)
            idx[i], idx[j] = idx[j], idx[i]
        perms.append(idx)
    points: list[list[float]] = [[0.5] * n]
    points += [[float((m >> a) & 1) for a in range(n)] for m in range(min(1 << n, 256))]
    points += [[(perms[a][i] + rng.next_f64()) / samples for a in range(n)] for i in range(samples)]
    for u in points:
        pt = {d.name: d.lo + ui * (d.hi - d.lo) for d, ui in zip(dvs, u)}
        ok = True
        for e, strict in exprs:
            try:
                lo, hi = reachable_interval(e, {k: (v, v) for k, v in pt.items()})
            except (_NotBoundable, ValueError, KeyError):
                return None
            mid = 0.5 * (lo + hi)
            if not math.isfinite(mid) or not (mid > 0.0 if strict else mid >= 0.0):
                ok = False
                break
        if ok:
            return pt
    return None


def prove_infeasibility(ir: SystemModelIR | None, task: TaskSpec, *, z3_timeout_ms: int = 5000,
                        max_boxes: int = 20000, notes: list[str] | None = None) -> InfeasibilityCertificate | None:
    """Try to certify that the locked hard constraints are jointly unsatisfiable. `ir=None` proves over the TaskSpec
    alone (Cycle 0); a partially closed `ir` uses every law admitted so far. Returns a sealed 0x17 certificate or None.

    Soundness guards (audit v1 P0-1): (1) a component that pins a dimensional parameter no locked constant, universal
    constant or design variable licenses is omitted from the proof (its value is an invented assumption, not a fact);
    (2) before sealing, a deterministic feasibility-witness search over the locked box must NOT find a point satisfying the
    whole MUS (INFEASIBILITY_WITNESS_CONFLICT, fail closed). `notes` collects the reasons a proof was withheld."""
    for cid, issues in (components_with_unlicensed_pins(ir).items() if ir is not None else ()):
        if notes is not None:
            notes.append(f"INFEASIBILITY_LAW_EXCLUDED {cid}: " + "; ".join(i.message() for i in issues)[:300])
    proof_ir = without_unlicensed_components(ir)
    cert = _z3_proof(proof_ir, task, z3_timeout_ms) or _bnb_proof(proof_ir, task, max_boxes)
    if cert is not None:
        ids = tuple(lb.split(":", 1)[1] for lb in cert.mus if lb.startswith("constraint:"))
        witness = find_feasibility_witness(proof_ir, task, ids) if ids else None
        if witness is not None:
            if notes is not None:
                notes.append("INFEASIBILITY_WITNESS_CONFLICT: a feasibility witness satisfies the claimed MUS at "
                             + ", ".join(f"{k}={v:.6g}" for k, v in sorted(witness.items())))
            return None
        cert.certificate_blake3 = seal(TAG_INFEASIBILITY_CERT, cert.payload())
    return cert
