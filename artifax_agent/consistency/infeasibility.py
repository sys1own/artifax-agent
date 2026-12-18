"""Definitive infeasibility prover (Layer 3, zero LLM): sealed InfeasibilityCertificate under tag 0x17.

Path (a), Z3 QF_NRA: every active algebraic law `comp.port == expr(inputs)`, every wire `dst.in == scale*src + offset`
and the locked design box are asserted (each tracked by a label). The laws are first proven consistent on their own
(SAT), then the locked hard constraints are added; UNSAT yields an unsat core which is minimized by deletion
(QuickXplain-style) to a Minimal Unsatisfiable Subset that must contain at least one locked constraint and at least
one certified physical law.

Path (b), interval branch-and-bound: the composed constraint expressions are bounded with Falsum's native outward-
rounded IntervalF64 evaluator; the locked design box is bisected until every sub-box strictly violates at least one
hard constraint (proof) or the box budget is exhausted (no claim).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from hypo_verify.ir.expr_ast import render_expr

from ..composition.system_ir import expr_of
from ..schemas.system_ir import CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE, ProgramKind, SystemModelIR
from ..schemas.task_spec import TaskSpec
from ..storage.sealing import TAG_INFEASIBILITY_CERT, seal
from .gate_l2_domain import _NotBoundable, output_expression, reachable_interval

__all__ = ["InfeasibilityCertificate", "prove_infeasibility", "verify_certificate"]


@dataclass
class InfeasibilityCertificate:
    method: str  # Z3_QF_NRA_MUS | INTERVAL_BRANCH_AND_BOUND
    model_digest: str
    task_lock_digest: str
    mus: tuple[str, ...] = ()
    mus_expressions: tuple[str, ...] = ()
    boxes_covered: int = 0
    law_vault_runs: dict[str, str] = field(default_factory=dict)
    certificate_blake3: str = ""

    def payload(self) -> dict[str, Any]:
        return {"schema_version": "artifax.infeasibility_certificate.v1", "method": self.method,
                "model_digest": self.model_digest, "task_lock_digest": self.task_lock_digest, "mus": list(self.mus),
                "mus_expressions": list(self.mus_expressions), "boxes_covered": self.boxes_covered,
                "law_vault_runs": dict(sorted(self.law_vault_runs.items()))}


def verify_certificate(cert: InfeasibilityCertificate) -> bool:
    return seal(TAG_INFEASIBILITY_CERT, cert.payload()) == cert.certificate_blake3


def _constraint_sources(ir: SystemModelIR) -> dict[str, tuple[str, str]]:
    return {w.dst_port: (w.src_component, w.src_port) for w in ir.wires if w.dst_component == CONSTRAINT}


def _violates(cmp: str, lo: float, hi: float, thr: float) -> bool:
    """True when every value in [lo, hi] strictly violates `value <cmp> thr`."""
    if cmp in ("<=",):
        return lo > thr
    if cmp == "<":
        return lo >= thr
    if cmp == ">=":
        return hi < thr
    return hi <= thr


# ------------------------------------------------------------------------------------------------- path (a)
def _z3_proof(ir: SystemModelIR, task: TaskSpec, timeout_ms: int) -> InfeasibilityCertificate | None:
    try:
        import z3
    except ImportError:  # pragma: no cover
        return None
    reals: dict[str, Any] = {}

    def var(name: str):
        if name not in reals:
            reals[name] = z3.Real(name)
        return reals[name]

    def tr(n: dict, env: dict[str, Any]):
        k = n.get("kind")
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

    tracked: list[tuple[str, Any, str]] = []  # (label, assertion, human-readable)
    for d in ir.design_variables:
        x = var(f"design.{d.name}")
        tracked.append((f"box:{d.name}", z3.And(x >= z3.RealVal(repr(d.lo)), x <= z3.RealVal(repr(d.hi))),
                        f"{d.lo} <= {d.name} <= {d.hi}"))
    src_of: dict[tuple[str, str], Any] = {}
    for w in ir.wires:
        if w.dst_component in (OBJECTIVE, CONSTRAINT):
            continue
        if w.src_component == DESIGN_VAR:
            s = var(f"design.{w.src_port}")
        elif w.src_component == GLOBAL_CONST:
            s = z3.RealVal(repr(float(ir.global_constants[w.src_port][0])))
        else:
            s = var(f"{w.src_component}.{w.src_port}")
        src_of[(w.dst_component, w.dst_port)] = s * z3.RealVal(repr(w.unit_scale)) + z3.RealVal(repr(w.unit_offset))
    law_runs: dict[str, str] = {}
    try:
        for c in ir.components:
            if c.program_kind != ProgramKind.ALGEBRAIC_MAP:
                return None
            env: dict[str, Any] = {}
            for p in c.ports:
                if (c.component_id, p.name) in src_of:
                    env[p.name] = src_of[(c.component_id, p.name)]
                elif p.name in c.constants:
                    env[p.name] = z3.RealVal(repr(float(c.constants[p.name][0])))
                elif p.default_value is not None and p.role.value == "READ_ONLY_PARAMETER":
                    env[p.name] = z3.RealVal(repr(float(p.default_value)))
            outs = [e for e in c.equations if e["kind"] == "assign"]
            for e in outs:
                env[e["target"]] = var(f"{c.component_id}.{e['target']}")
            for e in outs:
                label = f"law:{c.component_id}.{e['target']}"
                tracked.append((label, var(f"{c.component_id}.{e['target']}") == tr(e["expr"], env),
                                f"{c.component_id}.{e['target']} = {render_expr(expr_of(e['expr']))}"))
                law_runs[label] = c.provenance.vault_run_id
            for p in c.ports:  # certified validity box of every bounded input is part of the law
                if p.role.value == "INPUT_PORT" and p.domain_lo is not None and p.domain_hi is not None \
                        and p.name in env:
                    tracked.append((f"law_domain:{c.component_id}.{p.name}",
                                    z3.And(env[p.name] >= z3.RealVal(repr(p.domain_lo)),
                                           env[p.name] <= z3.RealVal(repr(p.domain_hi))),
                                    f"{p.domain_lo} <= {c.component_id}.{p.name} <= {p.domain_hi}"))
                    law_runs[f"law_domain:{c.component_id}.{p.name}"] = c.provenance.vault_run_id
        cons = []
        srcs = _constraint_sources(ir)
        for k in task.constraints:
            if k.constraint_id not in srcs:
                return None  # open closure: nothing definitive can be said
            a, b = srcs[k.constraint_id]
            v = var(f"{a}.{b}")
            thr = z3.RealVal(repr(k.threshold))
            cons.append((f"constraint:{k.constraint_id}",
                         {"<=": v <= thr, "<": v < thr, ">=": v >= thr, ">": v > thr}[k.comparator],
                         f"{k.metric_port} {k.comparator} {k.threshold}"))
    except (_NotBoundable, KeyError, ZeroDivisionError):
        return None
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
        return None  # physical laws must be consistent on their own before blaming the constraints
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
    if not any(lb.startswith("constraint:") for lb in labels) or not any(lb.startswith("law:") for lb in labels):
        return None
    return InfeasibilityCertificate("Z3_QF_NRA_MUS", ir.model_blake3, task.task_lock_blake3, tuple(labels),
                                    tuple(t[2] for t in items),
                                    law_vault_runs={lb: law_runs[lb] for lb in labels if lb in law_runs})


# ------------------------------------------------------------------------------------------------- path (b)
def _bnb_proof(ir: SystemModelIR, task: TaskSpec, max_boxes: int) -> InfeasibilityCertificate | None:
    srcs = _constraint_sources(ir)
    exprs = []
    for k in task.constraints:
        if k.constraint_id not in srcs:
            return None
        e = output_expression(ir, *srcs[k.constraint_id])
        if e is None:
            return None
        exprs.append((k, e))
    if not exprs:
        return None
    stack = [{d.name: (d.lo, d.hi) for d in ir.design_variables}]
    covered = 0
    while stack:
        box = stack.pop()
        killed = False
        for k, e in exprs:
            try:
                lo, hi = reachable_interval(e, box)
            except (_NotBoundable, ValueError, KeyError):
                return None
            if math.isfinite(lo) and math.isfinite(hi) and _violates(k.comparator, lo, hi, k.threshold):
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
    labels = tuple(f"constraint:{k.constraint_id}" for k, _ in exprs)
    runs = {f"law:{c.component_id}": c.provenance.vault_run_id for c in ir.components}
    return InfeasibilityCertificate("INTERVAL_BRANCH_AND_BOUND", ir.model_blake3, task.task_lock_blake3, labels,
                                    tuple(f"{k.metric_port} {k.comparator} {k.threshold}" for k, _ in exprs),
                                    boxes_covered=covered, law_vault_runs=runs)


def prove_infeasibility(ir: SystemModelIR, task: TaskSpec, *, z3_timeout_ms: int = 5000,
                        max_boxes: int = 20000) -> InfeasibilityCertificate | None:
    cert = _z3_proof(ir, task, z3_timeout_ms) or _bnb_proof(ir, task, max_boxes)
    if cert is not None:
        cert.certificate_blake3 = seal(TAG_INFEASIBILITY_CERT, cert.payload())
    return cert
