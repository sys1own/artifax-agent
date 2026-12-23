"""Zero-LLM synthesis of the next law in a DAG of locked closed-form equations (Layer 4, pure, deterministic).

A metric such as `Q_dot` can depend on a chain of locked equations (`v_tube -> Re -> Nu -> U -> NTU -> epsilon -> Q_dot`)
whose fully inlined form no verifier run can close. Each step is certified as its own atomic sweep law instead:

* the steps are visited in topological order of the locked definition graph; a step is ready once every quantity it uses is
  a design variable, a locked constant, a built-in constant or an already certified output;
* a quantity defined from constants only (`Pr = mu*cp/k`) has no swept input and is inlined;
* an input fed by a certified law sweeps that law's sound reachable range (outward rounded);
* the box-wide claim is an interval enclosure of the law over that box, with headroom.

The result is a PROPOSAL: the caller still runs the dry compile, the real verification and every consistency gate.
"""
from __future__ import annotations

from typing import Any, Iterator, Mapping, Sequence

from ..composition.rhs_expr import RhsError, rhs_symbols
from .direct_definition import (_BUILTINS, _definitions, _factor_correlated_power_differences,
                                _has_unrepresentable_literal, factor_power_differences)
from .implicit_binding import _inline
from .sound_bounds import canonical_source_quote, enclosing_bound, formula_enclosure, outward

__all__ = ["locked_law_order", "build_locked_law_form", "ready_locked_laws", "unbounded_locked_laws"]

_MAX_LAWS = 64


def _deps(expr: str) -> set[str] | None:
    try:
        return rhs_symbols(expr) - set(_BUILTINS) - {"e_euler"}
    except RhsError:
        return None


def locked_law_order(task: Any, targets: Sequence[str], produced: Mapping[str, Any]) -> list[str]:
    """The uncertified locked quantities needed for `targets`, dependencies first. Constant-only definitions are not listed
    (they are inlined). A quantity whose own chain is cyclic, unreadable or ends in an undefined quantity is not listed, but
    the closed-form laws that feed it are: they certify now and leave only the open closure to the reasoning route."""
    defs = _definitions(task)
    given = set(task.global_constants) | {d.name for d in task.design_variables}
    swept: dict[str, bool] = {}     # symbol -> does its definition reach a design variable or a certified output?
    open_chain: set[str] = set()    # symbols with no closed chain; on a cycle that holds whichever way they are reached

    def visit(symbol: str, stack: tuple[str, ...], order: list[str]) -> bool:
        if symbol in given or symbol in produced:
            swept.setdefault(symbol, symbol not in task.global_constants)
            return True
        if symbol in stack or symbol in open_chain or symbol not in defs or len(stack) >= _MAX_LAWS:
            return False
        if symbol in swept:
            if swept[symbol] and symbol not in order:
                order.append(symbol)
            return True
        deps = _deps(defs[symbol][0])
        if deps is None:
            open_chain.add(symbol)
            return False
        closed = [visit(dep, (*stack, symbol), order) for dep in sorted(deps)]   # every branch, not up to the first open one
        if not all(closed):
            open_chain.add(symbol)
            return False
        swept[symbol] = any(swept.get(d, False) for d in deps)
        if swept[symbol] and symbol not in order:
            order.append(symbol)
        return True

    out: list[str] = []
    for target in targets:
        visit(target, (), out)
    return out


def build_locked_law_form(task: Any, symbol: str, produced: Mapping[str, Sequence[Any]]
                          ) -> tuple[dict[str, Any], str] | None:
    """`(sweep form, source id)` for the locked law of `symbol`, or None when it is not ready or can not be bounded.

    `produced` maps a certified output name to `(lo, hi, unit, ...)`, its sound reachable range."""
    defs = _definitions(task)
    if symbol not in defs:
        return None
    expr, unit, source = defs[symbol]
    if _has_unrepresentable_literal(expr):
        return None
    dvs = {d.name: (d.lo, d.hi, d.unit_expr) for d in task.design_variables}
    consts = {n: (float(v[0]), str(v[1])) for n, v in task.global_constants.items()}
    inputs = {n: (float(v[0]), float(v[1]), str(v[2])) for n, v in produced.items()
              if n not in dvs and n not in consts and n != symbol}
    keep = set(dvs) | set(consts) | set(inputs)
    # only constant-only definitions may be substituted: any other quantity must be certified on its own first
    constant_only: dict[str, str] = {}
    for _ in range(_MAX_LAWS):
        more = {s: e for s, (e, _u, _i) in defs.items()
                if s not in constant_only and s not in keep and s != symbol and _deps(e) is not None
                and _deps(e) <= set(consts) | set(constant_only)}
        if not more:
            break
        constant_only.update(more)
    text = _inline(expr, constant_only, keep)
    if text is None:
        return None
    try:
        text = _factor_correlated_power_differences(factor_power_differences(text))
        syms = rhs_symbols(text) - set(_BUILTINS) - {"e_euler"}
    except RhsError:
        return None
    if not syms <= keep:
        return None
    searched: list[dict[str, str]] = []
    for name in sorted(syms):
        if name in dvs:
            lo, hi, u = dvs[name]
            searched.append({"name": name, "unit": u, "low": f"{lo:.12g}", "high": f"{hi:.12g}"})
        elif name in inputs:
            lo, hi, u = inputs[name]
            if not lo < hi:
                return None
            searched.append({"name": name, "unit": u, "low": outward(lo, upper=False), "high": outward(hi, upper=True)})
    if not searched:
        return None
    form: dict[str, Any] = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Locked law of {symbol} ({source})",
        "quantifier": "forall_domain",
        "parameters": [{"name": n, "unit": consts[n][1], "value": f"{consts[n][0]:.12g}"} for n in sorted(syms) if n in consts],
        "searched": searched,
        "formulas": [{"name": symbol, "unit": unit, "expr": text}],
        "extrema": [],
        "conditions": [{"lhs": symbol, "op": "<=", "rhs": "0"}],
        "claim_unit": unit,
        "source_quote": "",
    }
    enclosure = formula_enclosure(form, symbol)
    if enclosure is None:
        return None      # a pole or an unsupported operator: left to the reasoning route
    bound = enclosing_bound(*enclosure, "<=")
    if bound is None:
        return None
    form["conditions"][0]["rhs"] = bound
    form["source_quote"] = canonical_source_quote(form) or ""
    return form, source


def unbounded_locked_laws(task: Any, targets: Sequence[str], produced: Mapping[str, Sequence[Any]]) -> list[str]:
    """Laws whose inputs are all available but that `build_locked_law_form` can not bound (a pole, a negative range that
    feeds a divisor, an unsupported operator). Reported, so a hand-over to the reasoning route is never silent."""
    defs = _definitions(task)
    have = set(task.global_constants) | {d.name for d in task.design_variables} | set(produced)
    out = []
    for symbol in locked_law_order(task, targets, produced):
        deps = _deps(defs[symbol][0]) or set()
        inline = {s for s in deps - have if s in defs and (_deps(defs[s][0]) or set()) <= set(task.global_constants)}
        if deps <= have | inline and build_locked_law_form(task, symbol, produced) is None:
            out.append(symbol)
    return out


def ready_locked_laws(task: Any, targets: Sequence[str], produced: Mapping[str, Sequence[Any]]
                      ) -> Iterator[tuple[str, dict[str, Any], str]]:
    """`(symbol, form, source id)` of every law on the way to `targets` that can be certified now, dependencies first."""
    for symbol in locked_law_order(task, targets, produced):
        built = build_locked_law_form(task, symbol, produced)
        if built is not None:
            yield symbol, built[0], built[1]
