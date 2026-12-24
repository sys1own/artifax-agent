"""Total, fail-closed lowering of sealed invar.expr.v1 ASTs into Rust, Python-oracle and C++20 source (Layer 2).

The lowering is a pure tree walk over the JSON AST: no text is ever evaluated, and any node, function or literal the
three backends cannot represent identically raises UnsupportedAstNodeError instead of being approximated.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Any, Mapping

from ..schemas.errors import UnsupportedAstNodeError

__all__ = ["INTRINSICS", "lower_expr", "f64_literal", "const_value", "DIALECTS"]

DIALECTS = ("rust", "py", "cpp")

# name -> (min arity, max arity or None for n-ary folding). Every name is implemented with identical IEEE semantics in
# crates/artifax_sim_runtime/src/math_ops.rs, sim/oracle_runtime.py and sim/cpp20_runtime.hpp.
INTRINSICS: dict[str, tuple[int, int | None]] = {
    "abs": (1, 1), "clamp": (3, 3), "cos": (1, 1), "cosh": (1, 1), "erf": (1, 1), "erfc": (1, 1), "exp": (1, 1),
    "hill_eq": (3, 3), "implies": (2, 2), "kl_term": (2, 2), "ln": (1, 1), "log": (1, 1), "log10": (1, 1),
    "logistic_sigmoid": (1, 1), "max": (2, None), "michaelis_menten": (3, 3), "min": (2, None), "norm_cdf": (1, 1),
    "normal_cdf": (1, 1), "pow": (2, 2), "sin": (1, 1), "sinh": (1, 1), "sqrt": (1, 1), "step": (1, 1), "tan": (1, 1),
    "tanh": (1, 1),
}
_PREFIX = {"rust": "m::", "py": "_m.", "cpp": "am::"}
_CMP = {"lt", "le", "gt", "ge", "eq", "ne"}


def f64_literal(value: float, dialect: str) -> str:
    if not math.isfinite(value):
        raise UnsupportedAstNodeError("NON_FINITE_LITERAL", f"literal {value!r} is not finite")
    text = repr(float(value))
    if dialect == "rust":
        text += "_f64"
    return f"({text})" if value < 0 or text.startswith("-") else text


def const_value(node: Mapping[str, Any]) -> float:
    try:
        frac = Fraction(int(str(node["num"])), int(str(node.get("den", "1"))))
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise UnsupportedAstNodeError("BAD_CONST", str(exc)) from exc
    try:
        return float(frac)
    except OverflowError as exc:
        raise UnsupportedAstNodeError("NON_FINITE_LITERAL", "constant overflows f64") from exc


def _bare(text: str) -> str:
    """Drop the pair of parentheses enclosing the whole expression, where it stands alone (an assigned value or an
    argument): rustc warns on them there, and grouping never depends on them."""
    if not (text.startswith("(") and text.endswith(")")):
        return text
    depth = 0
    for i, ch in enumerate(text):
        depth += (ch == "(") - (ch == ")")
        if depth == 0:
            return text[1:-1] if i == len(text) - 1 else text
    return text


def lower_expr(node: Mapping[str, Any], dialect: str, var_index: Mapping[str, int]) -> str:
    if dialect not in DIALECTS:
        raise ValueError(dialect)
    p = _PREFIX[dialect]
    bare = _bare if dialect == "rust" else str

    def go(n: Mapping[str, Any]) -> str:
        kind = n.get("kind") if isinstance(n, Mapping) else None
        if kind == "const":
            return f64_literal(const_value(n), dialect)
        if kind == "sym":
            name = str(n.get("name"))
            if name not in var_index:
                raise UnsupportedAstNodeError("UNBOUND_SYMBOL", f"symbol {name!r} is not a component variable")
            return f"v[{var_index[name]}]"
        if kind == "unary":
            if n.get("op") != "neg":
                raise UnsupportedAstNodeError("UNSUPPORTED_UNARY", str(n.get("op")))
            return f"(-{go(n['arg'])})"
        if kind == "binary":
            op, a, b = n.get("op"), go(n["lhs"]), go(n["rhs"])
            if op == "add":
                return f"({a} + {b})"
            if op == "sub":
                return f"({a} - {b})"
            if op == "mul":
                return f"({a} * {b})"
            if op == "div":
                return f"{p}div({a}, {b})" if dialect == "py" else f"({a} / {b})"
            if op == "pow":
                return f"{p}pow({bare(a)}, {bare(b)})"
            raise UnsupportedAstNodeError("UNSUPPORTED_BINARY", str(op))
        if kind == "call":
            fn = str(n.get("fn"))
            args = [bare(go(a)) for a in n.get("args") or ()]
            if fn not in INTRINSICS:
                raise UnsupportedAstNodeError("UNSUPPORTED_FUNCTION", fn)
            lo, hi = INTRINSICS[fn]
            if len(args) < lo or (hi is not None and len(args) > hi):
                raise UnsupportedAstNodeError("BAD_ARITY", f"{fn} with {len(args)} arguments")
            if hi is None:  # n-ary min/max fold left
                acc = args[0]
                for a in args[1:]:
                    acc = f"{p}{fn}({acc}, {a})"
                return acc
            return f"{p}{fn}({', '.join(args)})"
        if kind == "cond":
            return f"{p}select({pred(n['pred'])}, {bare(go(n['then_expr']))}, {bare(go(n['else_expr']))})"
        raise UnsupportedAstNodeError("UNSUPPORTED_NODE", f"AST node kind {kind!r} (stochastic or unknown) cannot be lowered")

    def pred(n: Mapping[str, Any]) -> str:
        kind = n.get("kind") if isinstance(n, Mapping) else None
        if kind == "cmp" and n.get("op") in _CMP:
            return f"{p}cmp_{n['op']}({bare(go(n['lhs']))}, {bare(go(n['rhs']))})"
        if kind == "bool":
            op, args = n.get("op"), [pred(a) for a in n.get("args") or ()]
            if op == "not" and len(args) == 1:
                return f"{p}p_not({args[0]})"
            if op in ("and", "or") and args:
                acc = args[0]
                for a in args[1:]:
                    acc = f"{p}p_{op}({acc}, {a})"
                return acc
        raise UnsupportedAstNodeError("UNSUPPORTED_PREDICATE", f"predicate {kind!r}/{n.get('op') if isinstance(n, Mapping) else n!r}")

    return bare(go(node))
