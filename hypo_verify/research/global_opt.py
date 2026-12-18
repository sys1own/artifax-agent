"""Certified `global_max` / `global_min` of an explicit expression over a box (pure-Rust interval branch-and-bound).

The native kernel returns a rigorous bracket `lower <= extremum <= upper` (outward-rounded interval arithmetic with a
mean-value form). The result is `certified` only when the bracket closed within `abs_tol` inside the box/time budget;
otherwise it is reported as unresolved and callers must not treat it as a decided value (fail closed).
"""
from __future__ import annotations

import ast
import json
import math
from dataclasses import dataclass
from typing import Mapping, Sequence

from hypo_verify import _native

_FUNCS = frozenset({"exp", "log", "sqrt", "sin", "cos", "tanh", "erf"})  # the native certificate Jacobian differentiates exactly these
_MAX_INT_POW = 16


@dataclass(frozen=True)
class GlobalExtremum:
    mode: str                 # "max" | "min"
    lower: float              # certified bracket of the extremum (for min: lower <= min f <= upper)
    upper: float
    certified: bool
    budget_exhausted: bool
    boxes_evaluated: int
    argext: dict[str, float]


def _csel(node: ast.AST, index: Mapping[str, int]) -> dict:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return {"kind": "literal", "value": float(node.value)}
    if isinstance(node, ast.Name):
        if node.id not in index:
            raise ValueError(f"symbol {node.id!r} has no box bounds")
        return {"kind": "symbol", "name": f"x{index[node.id]}"}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return {"kind": "unary", "op": "-" if isinstance(node.op, ast.USub) else "+", "arg": _csel(node.operand, index)}
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            e = node.right
            if isinstance(e, ast.Constant) and type(e.value) is int and 0 <= e.value <= _MAX_INT_POW:
                out: dict = {"kind": "literal", "value": 1.0}
                for _ in range(e.value):
                    out = {"kind": "binary", "op": "*", "left": out, "right": _csel(node.left, index)}
                return out
            raise ValueError("only small non-negative integer powers have a certified interval extension")
        ops = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
        if type(node.op) in ops:
            return {"kind": "binary", "op": ops[type(node.op)], "left": _csel(node.left, index), "right": _csel(node.right, index)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and len(node.args) == 1:
        return {"kind": "call", "func": node.func.id, "args": [_csel(node.args[0], index)]}
    raise ValueError("unsupported construct for certified global optimisation")


def certified_global_extremum(
    expr: str,
    box: Mapping[str, Sequence[float]],
    *,
    mode: str = "max",
    abs_tol: float = 1e-6,
    max_boxes: int = 65536,
    budget_ms: int = 5000,
) -> GlobalExtremum:
    """Bracket `max` or `min` of `expr` over `box` (symbol -> [lo, hi]). Raises ValueError for unsupported input."""
    if mode not in ("max", "min"):
        raise ValueError("mode must be 'max' or 'min'")
    names = sorted(box)
    index = {n: i for i, n in enumerate(names)}
    tree = ast.parse(expr.replace("^", "**"), mode="eval").body
    body = _csel(tree, index)
    if mode == "min":
        body = {"kind": "unary", "op": "-", "arg": body}
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    extra = [n for n in names if n not in used]
    if extra:  # a box coordinate the expression never reads would break the native symbol/box matching
        raise ValueError(f"box symbols not used by the expression: {extra}")
    raw = _native.py_certified_global_max(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False),
        [float(box[n][0]) for n in names], [float(box[n][1]) for n in names], float(abs_tol), int(max_boxes), int(budget_ms))
    r = json.loads(raw)
    arg = {names[i]: v for i, v in enumerate(r["argmax"])}
    if mode == "max":
        lo, hi = r["lower"], r["upper"]
    else:  # min f = -max(-f)
        lo, hi = -r["upper"], -r["lower"]
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return GlobalExtremum(mode, lo, hi, False, bool(r["budget_exhausted"]), int(r["boxes_evaluated"]), arg)
    return GlobalExtremum(mode, lo, hi, bool(r["converged"]), bool(r["budget_exhausted"]), int(r["boxes_evaluated"]), arg)


# The NL layer may not import this module (layer DAG), so it receives the certified optimiser by registration.
from hypo_verify.nl.extrema import register_extremum_oracle  # noqa: E402

register_extremum_oracle(certified_global_extremum)
