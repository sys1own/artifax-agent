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
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Iterable, Mapping

from hypo_verify.ir.expr_ast import Binary, Expr, render_expr
from hypo_verify.ir.units import UnitError, parse_unit

from ..composition.rhs_expr import RhsError, canonical_expr_key, eval_rhs_ast, parse_rhs, rhs_ast, rhs_symbols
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


def _named_pi(text: str) -> str:
    """A literal that is exactly the double of pi (16+ digits, as a lock often writes it) read back as the constant `pi`.
    Same value; the written-out form would otherwise be refused as unrepresentable."""
    return _LONG_LITERAL.sub(lambda m: "pi" if float(m.group(0)) == math.pi else m.group(0), text)


def definition_component_id(symbol: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", f"def_{symbol}".lower()).strip("_")[:48]


def grounded_choice(candidates: Mapping[str, Any], given: set[str]) -> dict[str, int]:
    """`{symbol: index}` of the candidate expression that computes each symbol from `given` without a cycle.

    `candidates` maps a symbol to the symbol sets of its expressions (None for an unreadable one), in priority order. The
    first expression wins; a later one is used only for a symbol the first ones can never compute, e.g. a rate law listed
    after an energy balance that is circular with an outlet state. A symbol no expression can compute is absent."""
    chosen: dict[str, int] = {}

    def ready(deps: Any) -> bool:
        return deps is not None and all(d in given or d in chosen for d in deps)

    while True:
        progress = True
        while progress:
            progress = False
            for symbol, options in candidates.items():
                if symbol not in chosen and ready(options[0]):
                    chosen[symbol] = 0
                    progress = True
        for symbol, options in candidates.items():
            if symbol in chosen:
                continue
            index = next((i for i in range(1, len(options)) if ready(options[i])), None)
            if index is not None:
                chosen[symbol] = index
                break
        else:
            return chosen


def _definitions(task: Any) -> dict[str, tuple[str, str, str]]:
    """symbol -> (expression, unit, source id) for every locked definition (objective/constraint definition_expr first).

    A symbol with several locked expressions takes the first one that can be computed from the design variables and
    constants without a cycle, else the first."""
    options: dict[str, list[tuple[str, str, str]]] = {}

    def add(symbol: str, expr: str, unit: str, source: str) -> None:
        options.setdefault(symbol, []).append((_named_pi(expr), unit, source))

    for o in task.objectives:
        if o.definition_expr:
            add(str(o.metric_port), o.definition_expr, o.unit_expr, o.objective_id)
    for k in task.constraints:
        if k.definition_expr:
            add(str(k.metric_port), k.definition_expr, k.unit_expr, k.constraint_id)
    for eq in getattr(task, "governing_equations", ()) or ():
        left, right = _BARE.match(eq.lhs_expr or ""), _BARE.match(eq.rhs_expr or "")
        taken = left is not None and left.group(1) in options
        if left:
            add(left.group(1), eq.rhs_expr, eq.unit_expr, eq.equation_id)
        if right and (not left or taken):
            add(right.group(1), eq.lhs_expr, eq.unit_expr, eq.equation_id)

    def deps(expr: str) -> set[str] | None:
        try:
            return rhs_symbols(expr) - set(_BUILTINS) - {"e_euler"}
        except RhsError:
            return None

    constants = getattr(task, "global_constants", None) or {}
    given = {d.name for d in getattr(task, "design_variables", ()) or ()}
    given |= set(constants) if isinstance(constants, Mapping) else {c.name for c in constants}
    repeated = any(len(v) > 1 for v in options.values())
    chosen = grounded_choice({s: [deps(e) for e, _u, _i in v] for s, v in options.items()}, given) if repeated else {}
    return {s: v[chosen.get(s, 0)] for s, v in options.items()}


def _locked_symbols(task: Any) -> set[str]:
    """Every symbol the lock names as a quantity: metrics, design variables, constants and the symbols of its laws."""
    metrics = [*(getattr(task, "objectives", ()) or ()), *(getattr(task, "constraints", ()) or ())]
    used = {str(m.metric_port) for m in metrics}
    used |= {d.name for d in getattr(task, "design_variables", ()) or ()}
    constants = getattr(task, "global_constants", None) or {}
    used |= set(constants) if isinstance(constants, Mapping) else {c.name for c in constants}
    texts = [getattr(m, "definition_expr", None) for m in metrics]
    for eq in getattr(task, "governing_equations", ()) or ():
        texts += [eq.lhs_expr, eq.rhs_expr]
    for text in texts:
        used |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text or ""))
    return used


def _name_tokens(symbol: str) -> frozenset[str]:
    return frozenset(t for t in symbol.lower().split("_") if t)


def may_wire(task: Any, source: str, port: str) -> bool:
    """Whether a source quantity named `source` may feed a port named `port` when only their units agree.

    Two different names the lock itself uses are two different quantities. A quantity the lock computes or bounds (a law's
    left-hand side or a metric) is also never a differently named one: pumping power is not a heat rate, although both are
    in watts. A shorter or longer spelling of the same name (`Q` / `Q_dot`) stays an alias."""
    if source == port:
        return True
    used = _locked_symbols(task)
    if source in used and port in used:
        return False
    computed = set(_definitions(task))
    computed |= {str(m.metric_port) for m in (*(getattr(task, "objectives", ()) or ()),
                                              *(getattr(task, "constraints", ()) or ()))}
    given = {d.name for d in getattr(task, "design_variables", ()) or ()}
    constants = getattr(task, "global_constants", None) or {}
    given |= set(constants) if isinstance(constants, Mapping) else {c.name for c in constants}
    guarded = (source in computed and source not in given) or (port in computed and port not in given)
    if not guarded:
        return True
    a, b = _name_tokens(source), _name_tokens(port)
    return a <= b or b <= a


def may_read_as_metric(task: Any, output: str, port: str) -> bool:
    """Whether an output named `output` may stand for the metric `port` on the strength of its unit alone.

    Never when the lock says how `port` is computed (only that law computes it), and never when the lock already uses
    `output` as a symbol of its own: a coolant outlet temperature is not the base temperature, although both are in K."""
    metrics = [*(getattr(task, "objectives", ()) or ()), *(getattr(task, "constraints", ()) or ())]
    if any(str(m.metric_port) == port and getattr(m, "definition_expr", None) for m in metrics):
        return False
    used = {str(m.metric_port) for m in metrics}
    used |= {d.name for d in getattr(task, "design_variables", ()) or ()}
    constants = getattr(task, "global_constants", None) or {}
    used |= set(constants) if isinstance(constants, Mapping) else {c.name for c in constants}
    texts = [getattr(m, "definition_expr", None) for m in metrics]
    for eq in getattr(task, "governing_equations", ()) or ():
        if any((side := _BARE.match(text or "")) and side.group(1) == port for text in (eq.lhs_expr, eq.rhs_expr)):
            return False
        texts += [eq.lhs_expr, eq.rhs_expr]
    for text in texts:
        used |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text or ""))
    return output == port or output not in used


def matching_pack_law(task: Any, symbol: str, laws: Iterable[Any]) -> tuple[Any, dict[str, tuple[float, float]]] | None:
    """`(pack law, box)` when the lock's definition of `symbol` is canonically that sealed law over the same inputs.

    The request restating a pack law must not sidestep its admission. Both sides are compared with every constant written as
    its SI number, so only the same algebra with the same values matches; the locked box must lie inside the law's own."""
    definition = _definitions(task).get(symbol)
    if definition is None:
        return None
    constants = {n: _si_number(float(v[0]), str(v[1])) for n, v in task.global_constants.items()}
    boxes = {d.name: (d.lo, d.hi, d.unit_expr) for d in task.design_variables}

    def key(expr: str, values: Mapping[str, str]) -> str | None:
        text = re.sub(r"[A-Za-z_][A-Za-z0-9_]*", lambda m: values.get(m.group(0), m.group(0)), expr)
        try:
            return canonical_expr_key(rhs_ast(text))
        except RhsError:
            return None

    mine = key(definition[0], {n: v for n, v in constants.items() if v is not None})
    for law in laws:
        form = law.mode_b_target_form_template or {}
        formula = next((f for f in form.get("formulas") or () if f.get("name") == symbol), None)
        searched = {s.get("name"): s for s in form.get("searched") or ()}
        if formula is None or mine is None or form.get("quantifier") != "forall_domain":
            continue
        values = {p["name"]: _si_number(float(p["value"]), str(p["unit"])) for p in form.get("parameters") or ()}
        if any(v is None for v in values.values()) or key(str(formula.get("expr")), values) != mine:
            continue
        if not all(n in boxes and boxes[n][2] == s.get("unit") and float(s["low"]) <= boxes[n][0]
                   and boxes[n][1] <= float(s["high"]) for n, s in searched.items()):
            continue
        return law, {n: (float(boxes[n][0]), float(boxes[n][1])) for n in searched}
    return None


def _si_number(value: float, unit: str) -> str | None:
    try:
        return f"{value * float(parse_unit(unit).scale):.12g}"
    except (UnitError, ValueError, TypeError):
        return None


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


def _factor_correlated_power_differences(expr: str) -> str:
    def factor(node: Expr) -> Expr:
        if node.kind == "binary":
            a, b = node.lhs, node.rhs
            if (node.op == "sub" and getattr(a, "op", None) == getattr(b, "op", None) == "pow"
                    and a.rhs == b.rhs and getattr(a.rhs, "kind", None) == "const"
                    and int(a.rhs.den) == 1 and int(a.rhs.num) in (2, 4)):
                gap = None
                if getattr(b.lhs, "op", None) == "sub" and b.lhs.lhs == a.lhs:
                    gap = b.lhs.rhs
                elif getattr(a.lhs, "op", None) == "add":
                    if a.lhs.lhs == b.lhs:
                        gap = a.lhs.rhs
                    elif a.lhs.rhs == b.lhs:
                        gap = a.lhs.lhs
                if gap is not None:
                    x, y = factor(a.lhs), factor(b.lhs)
                    product = Binary(op="mul", lhs=factor(gap), rhs=Binary(op="add", lhs=x, rhs=y))
                    if int(a.rhs.num) == 4:
                        squares = Binary(op="add", lhs=a.model_copy(update={"lhs": x, "rhs": a.rhs.model_copy(update={"num": "2"})}),
                                         rhs=b.model_copy(update={"lhs": y, "rhs": b.rhs.model_copy(update={"num": "2"})}))
                        product = Binary(op="mul", lhs=product, rhs=squares)
                    return product
            return node.model_copy(update={"lhs": factor(a), "rhs": factor(b)})
        if node.kind == "unary":
            return node.model_copy(update={"arg": factor(node.arg)})
        if node.kind == "call":
            return node.model_copy(update={"args": tuple(factor(arg) for arg in node.args)})
        return node

    original = parse_rhs(expr)
    factored = factor(original)
    return expr if original == factored else render_expr(factored)


def build_definition_sweep_form(task: Any, symbol: str, *,
                                upstream: Mapping[str, tuple[float, float, str]] | None = None
                                ) -> tuple[dict[str, Any], str] | None:
    """`(sweep form, source id)` certifying `symbol <= bound` over the locked box from the symbol's locked definition."""
    defs = _definitions(task)
    if symbol not in defs:
        return None
    expr, unit, source = defs[symbol]
    if _has_unrepresentable_literal(expr):
        return None
    dvs = {d.name: (d.lo, d.hi, d.unit_expr) for d in task.design_variables}
    consts = {n: (float(v[0]), str(v[1])) for n, v in task.global_constants.items()}
    upstream = {n: box for n, box in (upstream or {}).items()
                if n not in dvs and n not in consts and n != symbol}
    sweep_box = {**dvs, **upstream}
    keep = set(sweep_box) | set(consts)
    other = {s: e for s, (e, _u, _id) in defs.items() if s != symbol}
    text = _inline(expr, other, keep)
    if text is None:
        return None
    text = factor_power_differences(text)
    try:
        text = _factor_correlated_power_differences(text)
        syms = rhs_symbols(text)
        ast = rhs_ast(text)
    except RhsError:
        return None
    if not (syms - set(_BUILTINS)) <= keep:
        return None
    syms = syms - set(_BUILTINS)
    searched = sorted(s for s in syms if s in sweep_box)
    if not searched or (upstream and not syms.intersection(upstream)):
        return None  # a point law (every input pinned) has no swept input: nothing for a universal sweep claim to quantify
    base_env = {**_BUILTINS, **{n: consts[n][0] for n in syms if n in consts}}
    axes = [[lo, 0.5 * (lo + hi), hi] for lo, hi, _ in (sweep_box[n] for n in searched)]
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
    def endpoint(value: float, *, upper: bool) -> str:
        decimal = Decimal.from_float(value)
        return str(decimal.quantize(Decimal(1).scaleb(decimal.adjusted() - 11),
                                    rounding=ROUND_CEILING if upper else ROUND_FLOOR))

    ranges = [{"name": n, "unit": unit, "low": endpoint(lo, upper=False) if n in upstream else f"{lo:.12g}",
               "high": endpoint(hi, upper=True) if n in upstream else f"{hi:.12g}"}
              for n in searched for lo, hi, unit in (sweep_box[n],)]
    rng = ", ".join(f"{r['name']} in [{r['low']}, {r['high']}] {r['unit']}" for r in ranges)
    form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Locked definition of {symbol} ({source})",
        "quantifier": "forall_domain",
        "parameters": [{"name": n, "unit": consts[n][1], "value": f"{consts[n][0]:.12g}"} for n in sorted(syms) if n in consts],
        "searched": ranges,
        "formulas": [{"name": symbol, "unit": unit, "expr": text}],
        "extrema": [],
        "conditions": [{"lhs": symbol, "op": "<=", "rhs": bound_s}],
        "claim_unit": unit,
        "source_quote": f"For every {rng}, {symbol} <= {bound_s} {unit}",
    }
    return form, source
