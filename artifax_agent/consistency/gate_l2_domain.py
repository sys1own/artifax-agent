"""Level 2: certified domain overlap gate (Layer 3, zero LLM).

Every input port of the candidate is expressed, by capture-free substitution through upstream algebraic components,
as an invar.expr.v1 expression over the locked design variables. Falsum's native outward-rounded IntervalF64 evaluator
bounds its reachable interval over the design box, which is intersected with the candidate's certified box:

  FULL_COVERAGE        every reachable interval lies inside the certified box;
  PARTIAL_OVERLAP      non-empty intersection covering >= 5 % of the reachable volume, or a proven witness design point
                       (exact point evaluation, or Z3 QF_NRA for polynomial couplings) lands inside the certified box;
  DISJOINT_OR_VACUOUS  some coordinate intersection is empty (L2_DISJOINT_VALIDITY_DOMAIN) or no witness exists
                       (L2_EMPTY_FEASIBLE_OVERLAP).

Inputs fed by implicit, ODE or feedback (torn) sources are bounded by the producer's certified bracket when it has one
and are otherwise left unbounded (conservative: they can only lower the coverage class, never raise it).
"""
from __future__ import annotations

import heapq
import json
import math
from typing import Any, Mapping

from hypo_verify import _native
from hypo_verify.ir.expr_ast import const_from_number, expr_free_symbols, substitute_expr

from ..composition.system_ir import expr_of
from ..schemas.consistency import DomainGapEntry
from ..schemas.system_ir import DESIGN_VAR, GLOBAL_CONST, ProgramKind, SlotRole, SystemModelIR
from ..sim.differential import SplitMix64
from .gate_l1_static import LevelResult

__all__ = ["check_l2", "expr_to_csel", "reachable_interval", "refined_reachable_interval", "output_expression",
           "certified_output_ranges", "PARTIAL_MIN_FRACTION", "REFINE_BUDGET", "BUILTIN_BOXES"]

PARTIAL_MIN_FRACTION = 0.05
REFINE_BUDGET = 512   # sub-box evaluations per bound (one native evaluation is well under a millisecond)
_RANGE_CACHE: dict[tuple, dict[str, tuple[float, float, str, str]]] = {}
#: outward enclosures of the built-in constants (`math.pi` / `math.e` round the true values down)
BUILTIN_BOXES = {"pi": (math.pi, math.nextafter(math.pi, math.inf)), "e_euler": (math.e, math.nextafter(math.e, math.inf))}
ROUNDING_RTOL = 1e-12
_INF = math.inf
_CSEL_BIN = {"add": "+", "sub": "-", "mul": "*", "div": "/", "pow": "^"}
_CSEL_FN = {"exp": "exp", "ln": "log", "log": "log", "sqrt": "sqrt", "sin": "sin", "cos": "cos", "tan": "tan",
            "tanh": "tanh", "sinh": "sinh", "cosh": "cosh", "abs": "abs", "erf": "erf", "log10": "log10"}


class _NotBoundable(ValueError):
    pass


def expr_to_csel(node: Mapping[str, Any]) -> dict[str, Any]:
    k = node.get("kind")
    if k == "const":
        return {"kind": "literal", "value": int(node["num"]) / int(node.get("den", "1"))}
    if k == "sym":
        return {"kind": "symbol", "name": node["name"]}
    if k == "unary":
        return {"kind": "unary", "op": "-", "arg": expr_to_csel(node["arg"])}
    if k == "binary" and node.get("op") in _CSEL_BIN:
        return {"kind": "binary", "op": _CSEL_BIN[node["op"]], "left": expr_to_csel(node["lhs"]),
                "right": expr_to_csel(node["rhs"])}
    if k == "call":
        fn, args = node.get("fn"), [expr_to_csel(a) for a in node.get("args") or ()]
        if fn in ("min", "max") and len(args) >= 2:
            acc = args[0]
            for a in args[1:]:
                acc = {"kind": "call", "func": fn, "args": [acc, a]}
            return acc
        if fn == "pow" and len(args) == 2:
            return {"kind": "binary", "op": "^", "left": args[0], "right": args[1]}
        if fn == "clamp" and len(args) == 3:
            return {"kind": "call", "func": "min",
                    "args": [{"kind": "call", "func": "max", "args": [args[0], args[1]]}, args[2]]}
        if fn in _CSEL_FN and len(args) == 1:
            return {"kind": "call", "func": _CSEL_FN[fn], "args": args}
    raise _NotBoundable(f"no interval extension for {k}/{node.get('op') or node.get('fn')}")


def _input_expression(ir: SystemModelIR, comp_id: str, port: str, depth: int = 0) -> tuple[dict | None, tuple[float, float]]:
    """(expression over design variables or None, fallback bracket) for the value arriving at comp_id.port."""
    if depth > 64:
        return None, (-_INF, _INF)
    w = next((w for w in ir.wires if w.dst_component == comp_id and w.dst_port == port), None)
    if w is None:
        return None, (-_INF, _INF)
    def scale(e: dict) -> dict:
        if w.unit_scale == 1.0 and w.unit_offset == 0.0:
            return e
        return {"kind": "binary", "op": "add",
                "lhs": {"kind": "binary", "op": "mul", "lhs": const_from_number(w.unit_scale).model_dump(mode="json"),
                        "rhs": e}, "rhs": const_from_number(w.unit_offset).model_dump(mode="json")}
    if w.src_component == DESIGN_VAR:
        return scale({"kind": "sym", "name": w.src_port}), (-_INF, _INF)
    if w.src_component == GLOBAL_CONST:
        v = float(ir.global_constants[w.src_port][0])
        return scale(const_from_number(v).model_dump(mode="json")), (v, v)
    src = ir.get_component(w.src_component)
    block = ir.find_scc_containing(w.src_component)
    src_port = src.port(w.src_port) if src else None
    bracket = (src_port.domain_lo if src_port and src_port.domain_lo is not None else -_INF,
               src_port.domain_hi if src_port and src_port.domain_hi is not None else _INF)
    if src is None or w.is_feedback_tear_edge or (block and block.is_cyclic_scc) or src.program_kind != ProgramKind.ALGEBRAIC_MAP:
        lo, hi = bracket
        return None, (w.unit_scale * lo + w.unit_offset, w.unit_scale * hi + w.unit_offset) if w.unit_scale >= 0 else \
            (w.unit_scale * hi + w.unit_offset, w.unit_scale * lo + w.unit_offset)
    closed = output_expression(ir, src.component_id, w.src_port, depth)
    return (scale(closed) if closed is not None else None), (-_INF, _INF)


def output_expression(ir: SystemModelIR, comp_id: str, port: str, depth: int = 0) -> dict | None:
    """invar.expr.v1 of comp_id.port composed through upstream algebraic components down to design variables and
    locked constants; None when any upstream value is implicit, dynamic or inside a feedback loop."""
    if comp_id == DESIGN_VAR:
        return {"kind": "sym", "name": port}
    if depth > 64:
        return None
    src = ir.get_component(comp_id)
    block = ir.find_scc_containing(comp_id)
    if src is None or (block and block.is_cyclic_scc) or src.program_kind != ProgramKind.ALGEBRAIC_MAP:
        return None
    eq = next((e for e in src.equations if e["kind"] == "assign" and e["target"] == port), None)
    if eq is None:
        return None
    memo: dict[str, Any] = {}

    def resolve(name: str, stack: tuple[str, ...] = ()) -> Any:
        if name in memo:
            return memo[name]
        if name in stack:
            raise _NotBoundable("algebraic self-reference")
        p = src.port(name)
        if p is not None and p.role == SlotRole.READ_ONLY_PARAMETER:
            v = src.constants.get(name, (p.default_value,))[0]
            out = const_from_number(float(v))
        elif p is not None and p.role == SlotRole.OUTPUT_PORT:
            inner = next((e for e in src.equations if e["kind"] == "assign" and e["target"] == name), None)
            if inner is None:
                raise _NotBoundable(f"no assignment for {name}")
            out = close(expr_of(inner["expr"]), stack + (name,))
        else:
            sub, _ = _input_expression(ir, src.component_id, name, depth + 1)
            if sub is None:
                raise _NotBoundable(f"unbounded upstream for {name}")
            out = expr_of(sub)
        memo[name] = out
        return out

    def close(e: Any, stack: tuple[str, ...]) -> Any:
        return substitute_expr(e, {n: resolve(n, stack) for n in sorted(expr_free_symbols(e))})

    try:
        closed = close(expr_of(eq["expr"]), (port,))
    except _NotBoundable:
        return None
    return closed.model_dump(mode="json")


def _slack(bound: float) -> float:
    """Outward-rounding allowance: the native enclosure may widen an exact bound by a few ulps."""
    return ROUNDING_RTOL * max(1.0, abs(bound))


def reachable_interval(expr: dict, box: Mapping[str, tuple[float, float]]) -> tuple[float, float]:
    csel = expr_to_csel(expr)
    names = sorted(expr_free_symbols(expr_of(expr)))
    lo, hi = _native.evaluate_interval_f64(json.dumps(csel), {n: tuple(box[n]) for n in names})
    return float(lo), float(hi)


def refined_reachable_interval(expr: dict, box: Mapping[str, tuple[float, float]], *,
                               budget: int = REFINE_BUDGET) -> tuple[float, float]:
    """A sound enclosure of `expr` over `box`, tightened by adaptive bisection (branch and bound).

    Naive interval arithmetic bounds every occurrence of a repeated variable independently, so a composed law can be
    enclosed far too widely (or appear to divide by zero). The union of the outward-rounded enclosures of a partition of
    the box is itself an enclosure, and it converges to the true range as the partition is refined: the sub-box holding
    the current extreme is split until `budget` evaluations are spent. An unevaluable sub-box counts as unbounded."""
    names = sorted(expr_free_symbols(expr_of(expr)))
    full = {n: tuple(float(x) for x in (box[n] if n in box else BUILTIN_BOXES[n])) for n in names}
    text = json.dumps(expr_to_csel(expr))

    def ev(sub: Mapping[str, tuple[float, float]]) -> tuple[float, float]:
        try:
            lo, hi = _native.evaluate_interval_f64(text, dict(sub))
        except (ValueError, ArithmeticError, RuntimeError):
            return -_INF, _INF
        lo, hi = float(lo), float(hi)
        return (-_INF if math.isnan(lo) else lo), (_INF if math.isnan(hi) else hi)

    # only genuinely wide axes are bisected: a constant carries an ulp-wide box, which can not be split
    free = [n for n in names if full[n][1] - full[n][0] > 1e-9 * max(abs(full[n][0]), abs(full[n][1]), 1e-300)]
    naive = ev(full)

    def bound(side: int) -> float:
        sign = -1.0 if side == 1 else 1.0    # a max-heap on the upper end, a min-heap on the lower end
        heap = [(sign * naive[side], 0, full)]
        serial, spent = 1, 0
        while spent + 2 <= budget:
            _key, _n, sub = heap[0]
            widths = [((sub[n][1] - sub[n][0]) / (full[n][1] - full[n][0]), n) for n in free]
            if not widths:
                break
            width, name = max(widths)
            lo, hi = sub[name]
            mid = lo + 0.5 * (hi - lo)
            if width < 1e-9 or not lo < mid < hi:
                break
            heapq.heappop(heap)
            for part in ((lo, mid), (mid, hi)):
                child = {**sub, name: part}
                heapq.heappush(heap, (sign * ev(child)[side], serial, child))
                serial += 1
                spent += 1
        return sign * heap[0][0]

    return max(naive[0], bound(0)), min(naive[1], bound(1))


def certified_output_ranges(ir: SystemModelIR | None) -> dict[str, tuple[float, float, str, str]]:
    """output port name -> (lo, hi, unit, component id): the sound reachable range of every uniquely produced certified
    output over the locked design box (composed through upstream laws down to design variables and constants). An
    implicit / dynamic producer contributes its certified bracket when it has one; an unbounded port is omitted."""
    if ir is None or not getattr(ir, "design_variables", None):
        return {}
    key = (ir.model_blake3, tuple((d.name, d.lo, d.hi) for d in ir.design_variables))
    if key in _RANGE_CACHE:
        return dict(_RANGE_CACHE[key])
    box = {d.name: (d.lo, d.hi) for d in ir.design_variables}
    producers: dict[str, list[tuple[Any, Any]]] = {}
    for comp in ir.components:
        for port in comp.ports:
            if port.role == SlotRole.OUTPUT_PORT:
                producers.setdefault(port.name, []).append((comp, port))
    out: dict[str, tuple[float, float, str, str]] = {}
    for name, items in sorted(producers.items()):
        if len(items) != 1:
            continue
        comp, port = items[0]
        lo, hi = port.domain_lo, port.domain_hi
        if lo is None or hi is None:
            try:
                expr = output_expression(ir, comp.component_id, port.name)
                if expr is None:
                    continue
                lo, hi = refined_reachable_interval(expr, box)
            except (_NotBoundable, ValueError, KeyError):
                continue
        if math.isfinite(lo) and math.isfinite(hi) and lo <= hi:
            out[name] = (float(lo), float(hi), port.unit_expr, comp.component_id)
    if len(_RANGE_CACHE) >= 8:
        _RANGE_CACHE.clear()
    _RANGE_CACHE[key] = out
    return dict(out)


def _point_eval(expr: dict, point: Mapping[str, float]) -> float:
    names = sorted(expr_free_symbols(expr_of(expr)))
    lo, hi = _native.evaluate_interval_f64(json.dumps(expr_to_csel(expr)), {n: (point[n], point[n]) for n in names})
    return 0.5 * (float(lo) + float(hi))


def check_l2(ir: SystemModelIR, candidate_id: str, *, witness_samples: int = 256) -> tuple[LevelResult, str, tuple[DomainGapEntry, ...]]:
    comp = ir.get_component(candidate_id)
    box = {d.name: (d.lo, d.hi) for d in ir.design_variables}
    gaps: list[DomainGapEntry] = []
    exprs: dict[str, dict] = {}
    full, fraction = True, 1.0
    unbounded: list[str] = []
    for p in comp.ports_with_role(SlotRole.INPUT_PORT):
        if p.domain_lo is None or p.domain_hi is None:
            continue
        expr, fallback = _input_expression(ir, candidate_id, p.name)
        lo, hi = fallback
        if expr is None and not (math.isfinite(lo) and math.isfinite(hi)):
            # fed by a feedback / ODE / implicit source without a certified bracket: reachability is not statically
            # bounded here, so the port is reported in the gap report and left to the runtime validity monitor
            full = False
            gaps.append(DomainGapEntry(component_id=candidate_id, port_name=p.name, reachable_lo=-1e308,
                                       reachable_hi=1e308, certified_lo=p.domain_lo, certified_hi=p.domain_hi,
                                       covered_fraction=0.0))
            unbounded.append(p.name)
            continue
        if expr is not None:
            try:
                lo, hi = reachable_interval(expr, box)
                exprs[p.name] = expr
            except (_NotBoundable, ValueError, KeyError):
                lo, hi = fallback
        ilo, ihi = max(lo, p.domain_lo), min(hi, p.domain_hi)
        if ilo > ihi:
            return (LevelResult(False, "L2_DISJOINT_VALIDITY_DOMAIN",
                                f"{candidate_id}.{p.name}: reachable [{lo:.6g}, {hi:.6g}] misses certified "
                                f"[{p.domain_lo:.6g}, {p.domain_hi:.6g}]"), "DISJOINT_OR_VACUOUS",
                    (DomainGapEntry(component_id=candidate_id, port_name=p.name, reachable_lo=lo, reachable_hi=hi,
                                    certified_lo=p.domain_lo, certified_hi=p.domain_hi, covered_fraction=0.0),))
        width = hi - lo
        covered = 1.0 if width == 0 else ((ihi - ilo) / width if math.isfinite(width) else 0.0)
        inside = p.domain_lo - _slack(p.domain_lo) <= lo and hi <= p.domain_hi + _slack(p.domain_hi)
        if not inside and expr is not None:
            # the naive enclosure of a composed expression can overshoot the true range: decide coverage on the tightened
            # (still sound) enclosure before reporting a gap
            try:
                rlo, rhi = refined_reachable_interval(expr, box)
                if p.domain_lo - _slack(p.domain_lo) <= rlo and rhi <= p.domain_hi + _slack(p.domain_hi):
                    inside, covered = True, 1.0
            except (_NotBoundable, ValueError, KeyError):
                pass
        full = full and inside
        fraction *= covered
        if not inside:
            gaps.append(DomainGapEntry(component_id=candidate_id, port_name=p.name,
                                       reachable_lo=lo if math.isfinite(lo) else -1e308,
                                       reachable_hi=hi if math.isfinite(hi) else 1e308, certified_lo=p.domain_lo,
                                       certified_hi=p.domain_hi, covered_fraction=covered))
    if full:
        return LevelResult(True, None, "reachable inputs lie inside the certified box"), "FULL_COVERAGE", ()
    if unbounded and fraction >= PARTIAL_MIN_FRACTION:
        return (LevelResult(True, None, f"partial overlap; dynamically bounded inputs {unbounded} left to the runtime "
                            "validity monitor", {"covered_fraction": fraction, "unbounded_inputs": unbounded}),
                "PARTIAL_OVERLAP", tuple(gaps))
    if fraction >= PARTIAL_MIN_FRACTION:
        return (LevelResult(True, None, f"partial overlap, covered volume fraction {fraction:.3f}",
                            {"covered_fraction": fraction}), "PARTIAL_OVERLAP", tuple(gaps))
    witness = _find_witness(comp, exprs, box, witness_samples)
    if witness is not None:
        return (LevelResult(True, None, f"partial overlap proven by witness {witness}", {"witness": witness}),
                "PARTIAL_OVERLAP", tuple(gaps))
    return (LevelResult(False, "L2_EMPTY_FEASIBLE_OVERLAP", "no design point reaches the certified box",
                        {"covered_fraction": fraction}), "DISJOINT_OR_VACUOUS", tuple(gaps))


def _find_witness(comp, exprs: dict[str, dict], box: Mapping[str, tuple[float, float]], n: int) -> dict | None:
    if not exprs:
        return None
    z3w = _z3_witness(comp, exprs, box)
    if z3w is not None:
        return z3w
    rng = SplitMix64(0xA5A5)
    names = sorted(box)
    for _ in range(n):
        pt = {k: box[k][0] + rng.next_f64() * (box[k][1] - box[k][0]) for k in names}
        ok = True
        for port, e in exprs.items():
            p = comp.port(port)
            v = _point_eval(e, pt)
            if not (p.domain_lo <= v <= p.domain_hi):
                ok = False
                break
        if ok:
            return pt
    return None


def _z3_witness(comp, exprs: dict[str, dict], box: Mapping[str, tuple[float, float]]) -> dict | None:
    """Z3 QF_NRA (5 s) for polynomial couplings; returns None when unsupported, unknown or unsat."""
    try:
        import z3
    except ImportError:  # pragma: no cover
        return None
    syms = {k: z3.Real(k) for k in box}

    def tr(n):
        k = n.get("kind")
        if k == "const":
            return z3.RealVal(f"{n['num']}/{n.get('den', '1')}")
        if k == "sym":
            return syms[n["name"]]
        if k == "unary":
            return -tr(n["arg"])
        if k == "binary":
            a, op = tr(n["lhs"]), n["op"]
            if op == "pow":
                r = n["rhs"]
                if r.get("kind") == "const" and int(r.get("den", "1")) == 1 and 0 <= int(r["num"]) <= 8:
                    out = z3.RealVal(1)
                    for _ in range(int(r["num"])):
                        out = out * a
                    return out
                raise _NotBoundable("non-integer power")
            b = tr(n["rhs"])
            return {"add": a + b, "sub": a - b, "mul": a * b, "div": a / b}[op]
        raise _NotBoundable(str(k))

    s = z3.Solver()
    s.set("timeout", 5000)
    try:
        for k, (lo, hi) in box.items():
            s.add(syms[k] >= z3.RealVal(repr(lo)), syms[k] <= z3.RealVal(repr(hi)))
        for port, e in exprs.items():
            p = comp.port(port)
            v = tr(e)
            s.add(v >= z3.RealVal(repr(p.domain_lo)), v <= z3.RealVal(repr(p.domain_hi)))
    except (_NotBoundable, KeyError):
        return None
    if s.check() != z3.sat:
        return None
    m = s.model()
    out = {}
    for k, v in syms.items():
        val = m.eval(v, model_completion=True)
        out[k] = float(val.as_fraction()) if hasattr(val, "as_fraction") else float(val.approx(17).as_fraction())
    return out

