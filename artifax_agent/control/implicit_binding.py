"""Zero-LLM implicit-balance binding (Layer 4, pure, deterministic).

A locked `governing_equations` entry `lhs = rhs` over the design variables, the locked constants and exactly ONE unknown
(a state such as a steady-state temperature that a constraint or objective names as its `metric_port`) is an implicit
algebraic balance. The reasoning model repeatedly mis-encodes such a balance (a gain constant it was never given, a
contraction map, a coefficient declared in the wrong unit), and every one of those encodings is correctly refused by the
verifier. This module builds the one encoding that the verifier accepts directly from the LOCKED equation:

    expr = 0.001 * U * N(unknown) / D          N = lhs - rhs, oriented so that dN/d unknown < 0 at the root; D = a side of
                                               the balance evaluated at unknown := c * U (no unknown, strictly positive)

* `U` is a LOCKED constant that has the unknown's own unit (an ambient temperature for a temperature unknown) and `D` the
  side of the equation that is strictly positive over the whole bracket, so `expr` carries exactly the unknown's SI unit, has
  the same root set and the same stability sign as the balance, and a float64 residual of O(0.001 U). No parameter is
  invented: the Level 1 pinned-parameter licence (only locked constants may be pinned) is respected by construction;
* the bracket and the claim bound come from a deterministic numeric scan of the locked equation over the locked design box
  (the lowest root at every probe design, exactly one root inside the bracket, one orientation everywhere, the bound strictly
  inside the bracket);
* nothing is assumed about the physics: when the scan cannot establish a unique, consistently oriented root above a
  same-unit reference constant, or no side of the equation stays positive, the function returns None and the ordinary
  reasoning route runs unchanged.

The result is only a PROPOSAL: the caller still runs the full zero-token dry compile (`preflight_form(deep=True)`) and the
real Falsum verification, which independently certify or refuse it. A claim that is false somewhere in the box is falsified
there, never certified.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Any

from hypo_verify.nl.assemble import RESERVED_NAMES

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_symbols

__all__ = ["build_implicit_balance_form", "implicit_component_id"]

_MAX_PROBES = 243
_SCAN = [10.0 ** (-3.0 + 6.0 * i / 120.0) for i in range(121)]  # relative excess over the reference constant, 1e-3 .. 1e3


#: names the verifier gives a meaning of its own (time, state, call-only operators, ...): a locked constant carrying one is
#: renamed inside the form (the Level 1 licence matches a pinned constant by value and dimension as well as by name)
_VERIFIER_RESERVED = frozenset(RESERVED_NAMES) | {"t", "time", "dt", "step", "steps", "clock", "elapsed", "state", "initial"}


def implicit_component_id(unknown: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", f"implicit_{unknown}".lower()).strip("_")[:48]


_MAX_INLINE_DEPTH = 32
_MAX_TEXT = 4000


def _inline(text: str, defs: dict[str, str], keep: set[str]) -> str | None:
    """Substitute locked definitions into an equation side until only `keep` symbols and free symbols remain.

    The chain may be arbitrarily deep (bounded by `_MAX_INLINE_DEPTH` levels and `_MAX_TEXT` characters). A cyclic chain
    (`a = f(b)`, `b = g(a)`) or an overflow returns None, so the caller falls through to the reasoning route (fail closed)."""
    def deps(t: str) -> set[str]:
        return {s for s in rhs_symbols(t) if s in defs and s not in keep}

    try:
        # cycle check over the definition graph reachable from `text` (iterative DFS, colours: 1 = on stack, 2 = done)
        colour: dict[str, int] = {}
        for root in sorted(deps(text)):
            stack: list[tuple[str, list[str]]] = [(root, sorted(deps(defs[root])))]
            colour[root] = 1
            while stack:
                node, todo = stack[-1]
                if not todo:
                    colour[node] = 2
                    stack.pop()
                    continue
                nxt = todo.pop()
                c = colour.get(nxt, 0)
                if c == 1:
                    return None  # a definition cycle: no finite closed form
                if c == 0:
                    colour[nxt] = 1
                    stack.append((nxt, sorted(deps(defs[nxt]))))
        for _ in range(_MAX_INLINE_DEPTH):
            todo_syms = deps(text)
            if not todo_syms:
                return text
            for sym in todo_syms:
                text = re.sub(rf"(?<![A-Za-z0-9_.]){re.escape(sym)}(?![A-Za-z0-9_])", f"({defs[sym]})", text)
            if len(text) > _MAX_TEXT:
                return None
    except RhsError:
        return None
    return None


def _scale_ast(node: dict[str, Any], unknown: str, scale: str, c: int) -> dict[str, Any] | None:
    """unknown := c * scale and `X - Y` := `X` over an invar.expr.v1 AST (None for a node kind that is not handled)."""
    k = node.get("kind")
    if k == "const":
        return dict(node)
    if k == "sym":
        if node["name"] == unknown:
            return {"kind": "binary", "op": "mul", "lhs": {"kind": "const", "num": str(c), "den": "1"},
                    "rhs": {"kind": "sym", "name": scale}}
        return dict(node)
    if k == "unary":
        arg = _scale_ast(node["arg"], unknown, scale, c)
        return None if arg is None else {**node, "arg": arg}
    if k == "binary":
        lhs = _scale_ast(node["lhs"], unknown, scale, c)
        rhs = _scale_ast(node["rhs"], unknown, scale, c)
        if lhs is None or rhs is None:
            return None
        if node["op"] == "sub":
            return lhs
        return {**node, "lhs": lhs, "rhs": rhs}
    if k == "call":
        args = [_scale_ast(a, unknown, scale, c) for a in node.get("args") or ()]
        return None if any(a is None for a in args) else {**node, "args": args}
    return None


_OPS = {"add": "+", "sub": "-", "mul": "*", "div": "/", "pow": "^"}


def _infix(node: dict[str, Any]) -> str:
    k = node["kind"]
    if k == "const":
        num, den = int(str(node["num"])), int(str(node.get("den", "1")))
        return str(num) if den == 1 else f"{num / den:.12g}"
    if k == "sym":
        return str(node["name"])
    if k == "unary":
        return f"(-{_infix(node['arg'])})"
    if k == "binary":
        return f"({_infix(node['lhs'])} {_OPS[node['op']]} {_infix(node['rhs'])})"
    return f"{node['fn']}({', '.join(_infix(a) for a in node.get('args') or ())})"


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
    eqs = list(getattr(task, "governing_equations", ()) or ())
    for eq in eqs:
        # a locked equation `symbol = expr` defines an intermediate quantity; the balance is read with every OTHER equation's
        # definitions (and every locked definition_expr) inlined, so a chain heat = I^2 R, R = rho L / A, ... closes into one law
        eq_defs = dict(defs)
        for other in eqs:
            if other is eq:
                continue
            sym = _bare_symbol(other.lhs_expr)
            if sym and sym not in eq_defs and sym not in dvs and sym not in consts and sym != unknown:
                eq_defs[sym] = other.rhs_expr
            elif (sym := _bare_symbol(other.rhs_expr)) and sym not in eq_defs and sym not in dvs and sym not in consts \
                    and sym != unknown:
                eq_defs[sym] = other.lhs_expr
        built = _from_equation(eq, unknown, unit, dvs, consts, eq_defs)
        if built is not None:
            return built, eq.equation_id
    return None


_IDENT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


def _bare_symbol(text: str) -> str | None:
    m = _IDENT.match(text or "")
    return m.group(1) if m else None


def _literal_exponents(text: str, consts: dict[str, tuple[float, str]]) -> str:
    """A dimensionless locked constant used as an exponent (`x^n_conv`) is written as its literal value: the verifier needs an
    exact decimal exponent to give a dimensional base its exact rational unit."""
    for name, (value, unit) in consts.items():
        if unit.strip() == "1":
            text = re.sub(rf"(\^\s*\(?\s*){re.escape(name)}(?![A-Za-z0-9_])", lambda m, v=value: f"{m.group(1)}{v:.12g}", text)
    return text


def _from_equation(eq: Any, unknown: str, unit: str, dvs: dict[str, Any], consts: dict[str, tuple[float, str]],
                   defs: dict[str, str]) -> dict[str, Any] | None:
    keep = {unknown} | set(dvs) | set(consts)
    lhs_t = _inline(eq.lhs_expr, defs, keep)
    rhs_t = _inline(eq.rhs_expr, defs, keep)
    if lhs_t is None or rhs_t is None:
        return None
    lhs_t, rhs_t = _literal_exponents(lhs_t, consts), _literal_exponents(rhs_t, consts)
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
    anchor_names = [n for n in used_consts if consts[n][1].strip() == unit.strip() and consts[n][0] > 0.0]
    if not anchor_names:
        # v1.6: no same-unit constant inside the balance; any LOCKED constant of the unknown's own unit still licenses the scale
        # (Level 1 licence: a locked constant, by name and dimension) and is pinned as an extra parameter of the form
        anchor_names = sorted(n for n in consts if consts[n][1].strip() == unit.strip() and consts[n][0] > 0.0)
        extra_param = anchor_names[:1]
    else:
        extra_param = []
    anchors = [consts[n][0] for n in anchor_names]
    if not anchors:
        return None  # the scan needs a same-unit reference above which the unknown lives (e.g. an ambient temperature)
    ref = min(anchors)
    scale_name = next(n for n in anchor_names if consts[n][0] == ref)
    base_env = {n: consts[n][0] for n in [*used_consts, *extra_param]}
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
    def reference_side(side_ast: dict[str, Any]) -> str | None:
        """A positive scale with the side's own unit: the side at the fixed state unknown := c * U with every subtrahend dropped
        (`X - Y` -> `X`, same unit), so the verifier can prove the denominator nonzero. Only the conditioning depends on it;
        the roots and the stability sign are those of the balance."""
        for c in (2, 3, 5, 10):
            node = _scale_ast(side_ast, unknown, scale_name, c)
            if node is None:
                return None
            if all((lambda v: math.isfinite(v) and v > 0.0)(eval_rhs_ast(node, {**base_env, **d})) for d in designs):
                return _infix(node)
        return None

    den_t = reference_side(rhs_ast_) or reference_side(lhs_ast)
    if den_t is None:
        return None
    net = f"({lhs_t}) - ({rhs_t})" if sign > 0 else f"({rhs_t}) - ({lhs_t})"  # N decreases through the root
    inputs = " and ".join(f"{n} in [{_fmt(dvs[n].lo)}, {_fmt(dvs[n].hi)}] {dvs[n].unit_expr}" for n in used_dvs)
    clash = [n for n in (*used_dvs, unknown) if n in _VERIFIER_RESERVED]
    if clash:
        return None  # a design variable or the unknown cannot be renamed without breaking the component wiring
    taken = set(dvs) | set(consts) | {unknown}
    renames: dict[str, str] = {}
    for n in used_consts:
        if n in _VERIFIER_RESERVED:
            new, i = f"{n}_c", 1
            while new in taken or new in _VERIFIER_RESERVED:
                i += 1
                new = f"{n}_c{i}"
            taken.add(new)
            renames[n] = new
    form = {
        "schema_version": "invar.form.fixed_point.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Locked balance {eq.equation_id} determines {unknown}",
        "parameters": [{"name": n, "unit": consts[n][1], "value": _fmt(consts[n][0])}
                       for n in [*used_consts, *(x for x in extra_param if x not in used_consts)]],
        "searched": [{"name": n, "unit": dvs[n].unit_expr, "low": _fmt(dvs[n].lo), "high": _fmt(dvs[n].hi)} for n in used_dvs],
        "unknowns": [{"name": unknown, "unit": unit, "low": _fmt(lo_br), "high": _fmt(hi_br)}],
        "balances": [{"unknown": unknown, "kind": "zero_balance", "expr": f"0.001 * {scale_name} * (({net}) / ({den_t}))"}],
        "formulas": [],
        "conditions": [{"lhs": unknown, "op": "<=", "rhs": bound_s}],
        "claim_unit": unit,
        "source_quote": (f"For every {inputs} there is a stable equilibrium {unknown} in [{_fmt(lo_br)}, {_fmt(hi_br)}] {unit} "
                         f"with {unknown} <= {bound_s} {unit}"),
    }
    if renames:
        from .form_projection import _rename_in

        form = _rename_in(form, renames)
    return form
