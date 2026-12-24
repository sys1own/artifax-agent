"""Zero-token checks on a planner draft, shown as warnings on the card: prose that contradicts the drafted numbers, and a
design variable with nothing to trade off. Advisory only; they never change or block a draft."""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_symbols

__all__ = ["prose_number_conflicts", "variables_without_trade_off"]

_NUM = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
# a figure followed by one of these is a factor or a share, not the value of the constant
_NOT_A_VALUE_RE = re.compile(r"(?i)\s*(?:%|percent\b|x\b|×|times\b|-?fold\b)")
# a prefixed or everyday unit: the figure is a conversion, comparable only when it is the constant's own unit
_UNIT_WORD_RE = re.compile(r"\s*((?:[kMGTmcdµμun](?:m|g|Pa|N|W|J|Hz|V|A|s|ol)|g|L|bar|atm|min|h)(?:\^?\d)?)(?![A-Za-z])")


def prose_number_conflicts(draft: Any, prose: Iterable[str]) -> list[str]:
    """`name = 7` or `name of 10-15` in the prose while the draft locks `name` at a different value."""
    constants = {c.name: float(c.value) for c in draft.global_constants}
    units = {c.name: str(getattr(c, "unit_expr", "") or "") for c in draft.global_constants}
    found: dict[str, str] = {}
    for text in prose:
        for name, value in constants.items():
            pattern = (rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])\s*(?:=|≈|of|is)\s*({_NUM})"
                       rf"(?:\s*(?:-|–|to)\s*({_NUM}))?(?![\d.]|\s*[*/^×])")
            for m in re.finditer(pattern, str(text)):
                after = str(text)[m.end():]
                unit = _UNIT_WORD_RE.match(after)
                if _NOT_A_VALUE_RE.match(after) or (unit and not units[name].startswith(unit.group(1))):
                    continue
                lo, hi = float(m.group(1)), float(m.group(2) or m.group(1))
                if not (min(lo, hi) - 1e-6 * abs(lo) <= value <= max(lo, hi) + 1e-6 * abs(hi)):
                    found[name] = f"The text says {m.group(0).strip()}, but the draft locks {name} = {value:g}."
    return list(found.values())


def _expressions(draft: Any) -> dict[str, str]:
    out = {e.lhs_expr.strip(): e.rhs_expr for e in draft.governing_equations}
    for item in (*draft.objectives, *draft.constraints):
        if item.definition_expr:
            out.setdefault(item.metric_port, item.definition_expr)
    return out


def _closure(symbol: str, laws: dict[str, str], seen: frozenset[str] = frozenset()) -> set[str] | None:
    """Every symbol `symbol` depends on; None when part of the chain has no closed form (then nothing can be said)."""
    if symbol not in laws:
        return {symbol}
    if symbol in seen:
        return None
    try:
        parts = rhs_symbols(laws[symbol])
    except RhsError:
        return None
    out: set[str] = set()
    for part in parts:
        sub = _closure(part, laws, seen | {symbol})
        if sub is None:
            return None
        out |= sub
    return out


def _value(symbol: str, laws: dict[str, str], env: dict[str, float]) -> float:
    if symbol in env:
        return env[symbol]
    for part in rhs_symbols(laws[symbol]):
        env[part] = _value(part, laws, env)
    return float(eval_rhs_ast(rhs_ast(laws[symbol]), env))


def variables_without_trade_off(draft: Any) -> list[str]:
    """With two or more objectives: a variable that moves exactly one of them, monotonically, and no limit at all can only
    end at one end of its range."""
    if len(draft.objectives) < 2:
        return []
    laws = _expressions(draft)
    constants = {c.name: float(c.value) for c in draft.global_constants}
    constants.setdefault("pi", math.pi)
    needed = [o.metric_port for o in draft.objectives] + [c.metric_port for c in draft.constraints]
    needed += [s for c in draft.constraints if c.rhs_expr for s in re.findall(r"[A-Za-z_]\w*", c.rhs_expr)]
    deps = {metric: _closure(metric, laws) for metric in needed}
    declared = {d.name for d in draft.design_variables} | set(constants)
    if any(d is None or not d <= declared for d in deps.values()):
        return []
    out = []
    for dv in draft.design_variables:
        moved = [o for o in draft.objectives if dv.name in deps[o.metric_port]]
        limited = any(dv.name in deps[m] for m in needed[len(draft.objectives):])
        if len(moved) != 1 or limited:
            continue
        signs = set()
        try:
            for fraction in (0.2, 0.5, 0.8):
                values = []
                for k in range(5):
                    env = dict(constants)
                    env.update({d.name: d.lo + fraction * (d.hi - d.lo) for d in draft.design_variables})
                    env[dv.name] = dv.lo + (0.05 + 0.225 * k) * (dv.hi - dv.lo)
                    values.append(_value(moved[0].metric_port, laws, env))
                signs |= {(b > a) - (b < a) for a, b in zip(values, values[1:])}
        except (RhsError, ArithmeticError, ValueError, KeyError, TypeError):
            continue
        if signs in ({1}, {-1}):
            out.append(f"{dv.name} only changes {moved[0].metric_port} and no limit involves it, so it will sit at one "
                       "end of its range: there is nothing to trade off.")
    return out
