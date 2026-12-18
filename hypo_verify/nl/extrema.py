"""Certified `global_max` / `global_min` functionals: bind the extremum as a sealed constant with a provenance record.

The certified kernel lives in `research/global_opt.py`; the layer DAG forbids `nl -> research`, so that module registers
itself here as the oracle (`register_extremum_oracle`) and this module only ever sees its result. A functional is bound
only when the oracle reports `certified` (the bracket closed inside its budget). Otherwise assembly fails closed
(`E_UNCERTIFIED_GLOBAL_EXTREMUM`) and nothing is guessed.

Which end of the bracket becomes the constant is decided by the claim, never by convenience: the bound that makes each
claim comparison *most true* is used (for `P_L >= 0.8 * P_max` that is the lower bound of the maximum). A falsification
or a refuted existence then holds for every value in the certified bracket, so the slack can never create a verdict.
Anything this cannot decide (equations that read the extremum, `or`/`not`/equality claims, non-monotone dependence)
is refused.
"""
from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Callable, Mapping, Sequence

import sympy as sp

from hypo_verify.nl.core_schema import CoreFunctional, CoreQuantity, IntentCore

GLOBAL_OPS = {"global_max": "max", "global_min": "min"}
_ORACLE: Callable[..., Any] | None = None


class ExtremumError(ValueError):
    """The extremum cannot be bound soundly; the caller turns this into a fail-closed assembly error."""


def register_extremum_oracle(oracle: Callable[..., Any]) -> None:
    """Install the certified optimiser (`research.global_opt.certified_global_extremum`)."""
    global _ORACLE
    _ORACLE = oracle


@dataclass(frozen=True)
class BoundExtremum:
    name: str
    unit: str
    mode: str
    value: float
    side: str          # "lower" | "upper"
    lower: float
    upper: float
    boxes_evaluated: int
    expression: str
    box: tuple[tuple[str, float, float], ...]


_SAFE_CALLS = {"sqrt": sp.sqrt, "exp": sp.exp, "ln": sp.log, "log": sp.log, "log10": lambda x: sp.log(x, 10), "sin": sp.sin,
               "cos": sp.cos, "tan": sp.tan, "tanh": sp.tanh, "erf": sp.erf, "abs": sp.Abs}
#: Mathematical constants an expression may name without declaring them (a declared quantity of the same name wins).
_CONSTANTS = {"pi": sp.pi, "e_euler": sp.E}
_PI_LITERAL = "3.141592653589793"


def _to_sympy(text: str, names: Mapping[str, sp.Symbol]) -> sp.Expr:
    """Whitelisted AST walk (no eval and no symbolic string parser): arithmetic, numerals, declared names and a fixed set of functions."""
    def walk(node: ast.AST) -> sp.Expr:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return sp.Rational(str(node.value))
        if isinstance(node, ast.Name) and node.id in names:
            return names[node.id]
        if isinstance(node, ast.Name) and node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return -walk(node.operand) if isinstance(node.op, ast.USub) else walk(node.operand)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
            a, b = walk(node.left), walk(node.right)
            return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b,
                    ast.Pow: lambda: a ** b}[type(node.op)]()
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_CALLS
                and len(node.args) == 1 and not node.keywords):
            return _SAFE_CALLS[node.func.id](walk(node.args[0]))
        raise ValueError(f"unsupported expression element: {ast.dump(node)[:60]}")

    return walk(ast.parse(text.replace("^", "**").strip(), mode="eval").body)


def _number(text: str, what: str) -> Fraction:
    try:
        value = Fraction(text.strip())
    except (ValueError, ZeroDivisionError) as exc:
        raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: {what} must be an exact numeral, got {text!r}") from exc
    return value


def _inline(core: IntentCore, f: CoreFunctional, box: dict[str, tuple[float, float]]) -> sp.Expr:
    quantities = {q.name: q for q in core.quantities}
    definitions = {e.lhs.strip(): e.rhs for e in core.equations if e.form == "algebraic_explicit" and not e.guard.strip()}
    local = {name: sp.Symbol(name) for name in {*quantities, *definitions, *box}}
    try:
        expr = _to_sympy(f.target, local)
    except (ValueError, SyntaxError, TypeError) as exc:
        raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: cannot parse target {f.target!r}") from exc
    for _ in range(32):
        free = [s for s in expr.free_symbols if s.name not in box]
        if not free:
            return expr
        sub: dict[sp.Symbol, sp.Expr] = {}
        for sym in free:
            if sym.name in definitions:
                sub[sym] = _to_sympy(definitions[sym.name], local)
            else:
                q = quantities.get(sym.name)
                if q is None or q.role not in ("parameter", "derived") or not q.value_expr.strip():
                    raise ExtremumError(
                        f"E_UNCERTIFIED_GLOBAL_EXTREMUM: {sym.name!r} is neither in the box, a fixed constant, nor an explicit equation")
                sub[sym] = sp.Rational(_number(q.value_expr, f"value of {sym.name}"))
        expr = expr.xreplace(sub)
    raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: definitions are cyclic or too deep to inline")


def _box(core: IntentCore, f: CoreFunctional) -> dict[str, tuple[float, float]]:
    declared = {q.name: q for q in core.quantities}
    box: dict[str, tuple[float, float]] = {}
    for b in f.box:
        if b.symbol not in declared:
            raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: box symbol {b.symbol!r} is not a declared quantity")
        lo, hi = _number(b.low, f"low of {b.symbol}"), _number(b.high, f"high of {b.symbol}")
        if not lo < hi:
            raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: box for {b.symbol!r} must satisfy low < high")
        box[b.symbol] = (float(lo), float(hi))
    if not box:
        raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: a global extremum needs a finite parameter box")
    return box


def _preference(name: str, predicates: Sequence[str]) -> str | None:
    """`"upper"`/`"lower"`: the end of the bracket that makes every claim comparison mentioning `name` most true."""
    wanted: set[str] = set()
    for text in predicates:
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text):
            continue
        try:
            tree = ast.parse(text.replace("^", "**"), mode="eval").body
        except SyntaxError as exc:
            raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: claim {text!r} is not a plain comparison") from exc

        def visit(node: ast.AST) -> None:
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
                for value in node.values:
                    visit(value)
                return
            mentions = re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", ast.unparse(node)) is not None
            if not mentions:
                return
            if isinstance(node, ast.Compare):
                if len(node.ops) != 1 or not isinstance(node.ops[0], (ast.Gt, ast.GtE, ast.Lt, ast.LtE)):
                    raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the claim compares the extremum with ==, != or a chain")
                local = {n.id: sp.Symbol(n.id) for side in (node.left, node.comparators[0]) for n in ast.walk(side) if isinstance(n, ast.Name)}
                try:
                    left, right = (_to_sympy(ast.unparse(side), local) for side in (node.left, node.comparators[0]))
                except (ValueError, SyntaxError, TypeError) as exc:
                    raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the claim comparison is not plain arithmetic") from exc
                margin = left - right if isinstance(node.ops[0], (ast.Gt, ast.GtE)) else right - left
                slope = sp.diff(margin, sp.Symbol(name))
                if not slope.is_number or slope == 0:
                    raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the claim is not monotone in the extremum")
                wanted.add("upper" if slope > 0 else "lower")
                return
            raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the extremum occurs under or/not/implies, so no bound is favourable")

        visit(tree)
    if len(wanted) > 1:
        raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the claims need opposite ends of the certified bracket")
    return next(iter(wanted), None)


def bind_global_functional(core: IntentCore, f: CoreFunctional, predicates: Sequence[str]) -> BoundExtremum:
    """Certify `f` and return the constant to declare in its place (raises `ExtremumError`, never guesses)."""
    mode = GLOBAL_OPS[f.op]
    if _ORACLE is None:
        raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: no certified global-optimisation oracle is registered")
    declared = {q.name: q for q in core.quantities}
    target = f.target.strip()
    if target not in declared:
        raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the extremum target must be a declared quantity defined by equations")
    for e in core.equations:  # the constant is the extremum of a claim-level quantity, never an input of the model itself
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(f.name)}(?![A-Za-z0-9_])", f"{e.rhs} {e.guard}"):
            raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: an equation reads the extremum; only claims may")
    box = _box(core, f)
    expr = _inline(core, f, box)
    used = {s.name for s in expr.free_symbols}
    if used != set(box):
        raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: the target does not depend on exactly the box symbols (uses {sorted(used)})")
    centre = expr.subs({sp.Symbol(n): (lo + hi) / 2 for n, (lo, hi) in box.items()})
    scale = abs(float(sp.N(centre))) if centre.is_number and sp.N(centre).is_finite else 1.0
    # The oracle reads numeric literals only; pi is a correctly rounded double (error far below the bracket tolerance).
    text = re.sub(r"(?<![A-Za-z0-9_])pi(?![A-Za-z0-9_])", _PI_LITERAL, sp.sstr(expr))
    try:
        result = _ORACLE(text, box, mode=mode, abs_tol=1e-7 * max(1.0, scale))
    except ValueError as exc:
        raise ExtremumError(f"E_UNCERTIFIED_GLOBAL_EXTREMUM: {exc}") from exc
    if not (result.certified and math.isfinite(result.lower) and math.isfinite(result.upper) and result.lower <= result.upper):
        raise ExtremumError("E_UNCERTIFIED_GLOBAL_EXTREMUM: the certified bracket did not close within its budget")
    side = _preference(f.name, predicates) or ("upper" if mode == "max" else "lower")
    value = result.upper if side == "upper" else result.lower
    return BoundExtremum(
        name=f.name, unit=(declared[target].unit.strip() or "1"), mode=mode, value=float(value), side=side, lower=float(result.lower),
        upper=float(result.upper), boxes_evaluated=int(result.boxes_evaluated), expression=text,
        box=tuple((n, lo, hi) for n, (lo, hi) in sorted(box.items())))
