"""Zero-LLM implicit-balance binding (Layer 4, pure, deterministic).

A locked `governing_equations` entry `lhs = rhs` over the design variables, the locked constants and exactly ONE unknown
(a state such as a steady-state temperature that a constraint or objective names as its `metric_port`) is an implicit
algebraic balance. The reasoning model repeatedly mis-encodes such a balance (a gain constant it was never given, a
contraction map, a coefficient declared in the wrong unit), and every one of those encodings is correctly refused by the
verifier. This module builds the one encoding that the verifier accepts directly from the LOCKED equation:

    expr = bal_scale / bal_norm * N(unknown)         N = lhs - rhs, oriented so that dN/d unknown < 0 at the root

* `bal_scale` is a parameter in the unknown's own unit (value 1) and `bal_norm` a parameter in the balance's unit (the
  typical magnitude of a balance term at the roots): a positive affine rescaling, so the root set, the stability sign and
  the exact SI unit of `expr` (the unknown's) are preserved and the float64 residual is O(1);
* the bracket and the claim bound come from a deterministic numeric scan of the locked equation over the locked design box
  (the lowest root at every probe design, exactly one root inside the bracket, one orientation everywhere, the bound strictly inside the bracket);
* nothing is assumed about the physics: when the scan cannot establish a unique, consistently oriented root above a
  same-unit reference constant, the function returns None and the ordinary reasoning route runs unchanged.

The result is only a PROPOSAL: the caller still runs the full zero-token dry compile (`preflight_form(deep=True)`) and the
real Falsum verification, which independently certify or refuse it. A claim that is false somewhere in the box is falsified
there, never certified.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Any

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_symbols

__all__ = ["build_implicit_balance_form", "implicit_component_id"]

_MAX_PROBES = 243
_SCAN = [10.0 ** (-3.0 + 6.0 * i / 120.0) for i in range(121)]  # relative excess over the reference constant, 1e-3 .. 1e3


def implicit_component_id(unknown: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", f"implicit_{unknown}".lower()).strip("_")[:48]


def _inline(text: str, defs: dict[str, str], keep: set[str]) -> str | None:
    """Substitute locked `definition_expr` metrics into an equation side (bounded depth; None on a cycle or overflow)."""
    for _ in range(5):
        try:
            syms = rhs_symbols(text)
        except RhsError:
            return None
        todo = [s for s in syms if s in defs and s not in keep]
        if not todo:
            return text
        for s in todo:
            text = re.sub(rf"(?<![A-Za-z0-9_.]){re.escape(s)}(?![A-Za-z0-9_])", f"({defs[s]})", text)
        if len(text) > 4000:
            return None
    return None


def _fresh(base: str, taken: set[str]) -> str:
    name, i = base, 1
    while name in taken:
        i += 1
        name = f"{base}{i}"
    return name


def _fmt(x: float) -> str:
    return f"{x:.12g}"


def build_implicit_balance_form(task: Any, unknown: str, unit: str) -> tuple[dict[str, Any], str] | None:
    """Return `(fixed_point form, equation_id)` for the locked balance that determines `unknown`, or None."""
    dvs = {d.name: d for d in task.design_variables}
    consts = {n: (float(v[0]), str(v[1])) for n, v in task.global_constants.items()}
    if unknown in dvs or unknown in consts:
        return None
    defs: dict[str, str] = {}
    for o in task.objectives:
        if o.definition_expr and o.metric_port != unknown:
            defs[o.metric_port] = o.definition_expr
    for k in task.constraints:
        if k.definition_expr and k.metric_port != unknown:
            defs[k.metric_port] = k.definition_expr
    for eq in getattr(task, "governing_equations", ()) or ():
        built = _from_equation(eq, unknown, unit, dvs, consts, defs)
        if built is not None:
            return built, eq.equation_id
    return None


def _from_equation(eq: Any, unknown: str, unit: str, dvs: dict[str, Any], consts: dict[str, tuple[float, str]],
                   defs: dict[str, str]) -> dict[str, Any] | None:
    keep = {unknown} | set(dvs) | set(consts)
    lhs_t = _inline(eq.lhs_expr, defs, keep)
    rhs_t = _inline(eq.rhs_expr, defs, keep)
    if lhs_t is None or rhs_t is None:
        return None
    try:
        syms = rhs_symbols(lhs_t) | rhs_symbols(rhs_t)
        lhs_ast, rhs_ast_ = rhs_ast(lhs_t), rhs_ast(rhs_t)
    except RhsError:
        return None
    if unknown not in syms or not (syms - {unknown}) <= (set(dvs) | set(consts)):
        return None
    used_dvs = sorted(s for s in syms if s in dvs)
    used_consts = sorted(s for s in syms if s in consts)
    if not used_dvs:
        return None
    anchors = [consts[n][0] for n in used_consts if consts[n][1].strip() == unit.strip() and consts[n][0] > 0.0]
    if not anchors:
        return None  # the scan needs a same-unit reference above which the unknown lives (e.g. an ambient temperature)
    ref = min(anchors)
    base_env = {n: consts[n][0] for n in used_consts}
    axes = [[dvs[n].lo, 0.5 * (dvs[n].lo + dvs[n].hi), dvs[n].hi] for n in used_dvs]
    designs = [dict(zip(used_dvs, c)) for c in itertools.islice(itertools.product(*axes), _MAX_PROBES)]

    def g(u: float, d: dict[str, float]) -> float:
        env = {**base_env, **d, unknown: u}
        a, b = eval_rhs_ast(lhs_ast, env), eval_rhs_ast(rhs_ast_, env)
        return a - b if math.isfinite(a) and math.isfinite(b) else math.nan

    grid = sorted({a * (1.0 + x) for a in anchors for x in _SCAN})  # dense just above every same-unit reference
    roots: list[float] = []
    cell_lo: list[float] = []
    first: list[float] = []
    sign = 0
    for d in designs:
        vals = [(u, g(u, d)) for u in grid]
        vals = [(u, v) for u, v in vals if math.isfinite(v)]
        if not vals:
            return None
        first.append(vals[0][0])
        cells = [(a, b, va, vb) for (a, va), (b, vb) in zip(vals, vals[1:]) if va * vb < 0.0]
        if not cells:
            return None
        a, b, va, _vb = cells[0]  # the LOWEST root: the equilibrium reached from the reference state (higher roots, e.g. runaway, are excluded by the bracket)
        s = 1 if va > 0.0 else -1
        if sign and s != sign:
            return None
        sign = s
        lo_u, hi_u = a, b
        for _ in range(80):
            mid = 0.5 * (lo_u + hi_u)
            gm = g(mid, d)
            if not math.isfinite(gm):
                return None
            if (gm > 0.0) == (s > 0):
                lo_u = mid
            else:
                hi_u = mid
        roots.append(0.5 * (lo_u + hi_u))
        cell_lo.append(a)
    root_max, root_min = max(roots), min(roots)
    first_valid = max(first)
    bound = root_max + 0.05 * (root_max - first_valid)
    lo_br = first_valid + 0.5 * (min(cell_lo) - first_valid)
    hi_br = bound + 0.25 * (bound - lo_br)

    def sides_ok(lo_u: float, hi_u: float) -> bool:
        return all(math.isfinite(g(lo_u, d)) and math.isfinite(g(hi_u, d)) and (g(lo_u, d) > 0.0) == (sign > 0)
                   and (g(hi_u, d) > 0.0) == (sign < 0) for d in designs)

    def unique_in_bracket(d: dict[str, float]) -> bool:
        pts = [u for u in grid if lo_br <= u <= hi_br] + [lo_br, hi_br]
        vs = [v for v in (g(u, d) for u in sorted(pts)) if math.isfinite(v)]
        return sum(1 for x, y in zip(vs, vs[1:]) if x * y < 0.0) == 1

    if not (lo_br < root_min and root_max < bound < hi_br and sides_ok(lo_br, hi_br)
            and all(unique_in_bracket(d) for d in designs)):
        return None
    bound_s = f"{bound:.6g}"
    if float(bound_s) < bound:
        bound_s = f"{bound * 1.0001:.6g}"
    if not float(bound_s) < hi_br:
        return None
    mags = [abs(eval_rhs_ast(lhs_ast, {**base_env, **d, unknown: r})) + abs(eval_rhs_ast(rhs_ast_, {**base_env, **d, unknown: r}))
            for d, r in zip(designs, roots)]
    mags = [m for m in mags if math.isfinite(m) and m > 0.0]
    if not mags:
        return None
    norm = math.exp(sum(math.log(m) for m in mags) / len(mags))

    taken = set(dvs) | set(consts) | {unknown}
    scale_n, norm_n = _fresh("bal_scale", taken), _fresh("bal_norm", taken)
    net = f"({lhs_t}) - ({rhs_t})" if sign > 0 else f"({rhs_t}) - ({lhs_t})"  # N decreases through the root
    inputs = " and ".join(f"{n} in [{_fmt(dvs[n].lo)}, {_fmt(dvs[n].hi)}] {dvs[n].unit_expr}" for n in used_dvs)
    return {
        "schema_version": "invar.form.fixed_point.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Locked balance {eq.equation_id} determines {unknown}",
        "parameters": ([{"name": n, "unit": consts[n][1], "value": _fmt(consts[n][0])} for n in used_consts]
                       + [{"name": scale_n, "unit": unit, "value": "1"},
                          {"name": norm_n, "unit": eq.unit_expr, "value": f"{norm:.6g}"}]),
        "searched": [{"name": n, "unit": dvs[n].unit_expr, "low": _fmt(dvs[n].lo), "high": _fmt(dvs[n].hi)} for n in used_dvs],
        "unknowns": [{"name": unknown, "unit": unit, "low": _fmt(lo_br), "high": _fmt(hi_br)}],
        "balances": [{"unknown": unknown, "kind": "zero_balance", "expr": f"{scale_n}/{norm_n}*({net})"}],
        "formulas": [],
        "conditions": [{"lhs": unknown, "op": "<=", "rhs": bound_s}],
        "claim_unit": unit,
        "source_quote": (f"For every {inputs} there is a stable equilibrium {unknown} in [{_fmt(lo_br)}, {_fmt(hi_br)}] {unit} "
                         f"with {unknown} <= {bound_s} {unit}"),
    }
