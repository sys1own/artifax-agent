"""Zero-LLM direct binding of a locked DEFINED quantity (Layer 4, pure, deterministic).

A symbol the lock defines explicitly (`P_vis = f_bit * k_B * T_b * 0.693...` as a governing equation, or an objective /
constraint metric with a `definition_expr`) over the locked design variables and constants has a closed form: the form that
certifies it is the sweep claim `forall box: S <= bound` over exactly that expression. This module builds it from the LOCKED
text, nothing else (no parameter is invented, so the Level 1 pinned-parameter licence holds by construction).

v1.6 L1 uses it for the intermediate of a composed definition: `E_reset = P_vis / f_bit` cannot be certified as a sweep when
every other quantity is pinned (a point law has no swept input), but the law of `P_vis` sweeps over `f_bit`; once that law is
certified the infeasibility prover composes it with the locked definition of `E_reset` (see consistency.infeasibility).

The result is only a PROPOSAL: the caller still runs the zero-token dry compile and the real Falsum verification.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Any

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_symbols
from .implicit_binding import _inline

__all__ = ["build_definition_sweep_form", "definition_component_id", "definition_of"]

_BARE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


_BUILTINS = {"pi": math.pi}   # `pi` may appear in a definition; the verifier formula grammar accepts it, so it is not a parameter
_LONG_LITERAL = re.compile(r"(?<![A-Za-z0-9_.])\d*\.?\d+(?:[eE][+-]?\d+)?")


def _has_unrepresentable_literal(text: str) -> bool:
    """The verifier's RFC 8785 canonicalisation rejects a rational whose numerator or denominator exceeds 2^53 - 1, which is what
    a decimal literal with more than 15 significant digits lowers to. Such a definition is left to the reasoning route."""
    for m in _LONG_LITERAL.finditer(text):
        mantissa = re.split(r"[eE]", m.group(0))[0].replace(".", "").lstrip("0")
        if len(mantissa.rstrip("0")) > 15:
            return True
    return False


def definition_component_id(symbol: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", f"def_{symbol}".lower()).strip("_")[:48]


def _definitions(task: Any) -> dict[str, tuple[str, str, str]]:
    """symbol -> (expression, unit, source id) for every locked definition (objective/constraint definition_expr first)."""
    out: dict[str, tuple[str, str, str]] = {}
    for o in task.objectives:
        if o.definition_expr and str(o.metric_port) not in out:
            out[str(o.metric_port)] = (o.definition_expr, o.unit_expr, o.objective_id)
    for k in task.constraints:
        if k.definition_expr and str(k.metric_port) not in out:
            out[str(k.metric_port)] = (k.definition_expr, k.unit_expr, k.constraint_id)
    for eq in getattr(task, "governing_equations", ()) or ():
        left, right = _BARE.match(eq.lhs_expr or ""), _BARE.match(eq.rhs_expr or "")
        if left and left.group(1) not in out:
            out[left.group(1)] = (eq.rhs_expr, eq.unit_expr, eq.equation_id)
        elif right and right.group(1) not in out:
            out[right.group(1)] = (eq.lhs_expr, eq.unit_expr, eq.equation_id)
    return out


def definition_of(task: Any, symbol: str) -> tuple[str, str, str] | None:
    return _definitions(task).get(symbol)


_DIFF_ONE_POW4 = re.compile(r"\(\s*1\s*-\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*4\s*\)")
_DIFF_ONE_POW2 = re.compile(r"\(\s*1\s*-\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*2\s*\)")
_DIFF_SYM_POW4 = re.compile(r"\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*4\s*-\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*4\s*\)")
_DIFF_SYM_POW2 = re.compile(r"\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*2\s*-\s*([A-Za-z_][A-Za-z0-9_]*)\s*\^\s*2\s*\)")


def factor_power_differences(expr: str) -> str:
    """Exact algebraic factoring of common difference-of-powers terms so interval arithmetic avoids dependency cancellation."""
    out = _DIFF_ONE_POW4.sub(r"((1 - \1) * (1 + \1) * (1 + \1^2))", expr)
    out = _DIFF_ONE_POW2.sub(r"((1 - \1) * (1 + \1))", out)
    out = _DIFF_SYM_POW4.sub(r"((\1 - \2) * (\1 + \2) * (\1^2 + \2^2))", out)
    out = _DIFF_SYM_POW2.sub(r"((\1 - \2) * (\1 + \2))", out)
    return out


def build_definition_sweep_form(task: Any, symbol: str) -> tuple[dict[str, Any], str] | None:
    """`(sweep form, source id)` certifying `symbol <= bound` over the locked box from the symbol's locked definition."""
    defs = _definitions(task)
    if symbol not in defs:
        return None
    expr, unit, source = defs[symbol]
    if _has_unrepresentable_literal(expr):
        return None
    dvs = {d.name: d for d in task.design_variables}
    consts = {n: (float(v[0]), str(v[1])) for n, v in task.global_constants.items()}
    keep = set(dvs) | set(consts)
    other = {s: e for s, (e, _u, _id) in defs.items() if s != symbol}
    text = _inline(expr, other, keep)
    if text is None:
        return None
    text = factor_power_differences(text)
    try:
        syms = rhs_symbols(text)
        ast = rhs_ast(text)
    except RhsError:
        return None
    if not (syms - set(_BUILTINS)) <= keep:
        return None
    syms = syms - set(_BUILTINS)
    searched = sorted(s for s in syms if s in dvs)
    if not searched:
        return None  # a point law (every input pinned) has no swept input: nothing for a universal sweep claim to quantify
    base_env = {**_BUILTINS, **{n: consts[n][0] for n in syms if n in consts}}
    axes = [[dvs[n].lo, 0.5 * (dvs[n].lo + dvs[n].hi), dvs[n].hi] for n in searched]
    vals: list[float] = []
    for combo in itertools.islice(itertools.product(*axes), 729):
        v = eval_rhs_ast(ast, {**base_env, **dict(zip(searched, combo))})
        if v == v and abs(v) < 1e300:
            vals.append(v)
    if not vals:
        return None
    hi_val = max(vals)
    bound = hi_val * 1.25 + 1e-3 * abs(hi_val) if hi_val >= 0.0 else hi_val + 0.25 * abs(hi_val)
    bound_s = f"{bound:.6g}"
    if float(bound_s) < hi_val:
        bound_s = f"{bound * 1.05:.6g}"
    rng = ", ".join(f"{n} in [{dvs[n].lo:.12g}, {dvs[n].hi:.12g}] {dvs[n].unit_expr}" for n in searched)
    form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Locked definition of {symbol} ({source})",
        "quantifier": "forall_domain",
        "parameters": [{"name": n, "unit": consts[n][1], "value": f"{consts[n][0]:.12g}"} for n in sorted(syms) if n in consts],
        "searched": [{"name": n, "unit": dvs[n].unit_expr, "low": f"{dvs[n].lo:.12g}", "high": f"{dvs[n].hi:.12g}"}
                     for n in searched],
        "formulas": [{"name": symbol, "unit": unit, "expr": text}],
        "extrema": [],
        "conditions": [{"lhs": symbol, "op": "<=", "rhs": bound_s}],
        "claim_unit": unit,
        "source_quote": f"For every {rng}, {symbol} <= {bound_s} {unit}",
    }
    return form, source
