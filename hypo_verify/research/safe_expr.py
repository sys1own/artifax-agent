"""Whitelisted AST evaluator for invariant assertions and round-off predicates.

Invariant assertions are short boolean/arithmetic expressions over observables
(``state[3] <= 1.0``, ``all(isfinite(state[i]) for i in range(len(state)))``).
They are *not* kernels and never contain statements, but evaluating them with the
built-in ``eval`` would still hand an interpreter to whatever text reaches the
contract. This module walks the parsed tree itself and supports only the node
kinds those predicates need, so no code object is ever compiled or executed in
the server process.
"""

from __future__ import annotations

import ast
import math
import operator
from typing import Any, Callable, Dict, Mapping

__all__ = ["SafeEvalError", "register_attr_type", "safe_eval"]

_MAX_ITERATIONS = 1_000_000
_MAX_INT_EXPONENT = 4096
_MAX_SEQUENCE_REPEAT = 1_000_000

_BINOPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARYOPS: Dict[type, Callable[[Any], Any]] = {
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Not: operator.not_,
}
_CMPOPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_, ast.IsNot: operator.is_not,
}

_ATTR_TYPES: list[type] = []


class SafeEvalError(ValueError):
    """The expression uses a construct outside the whitelist (or exceeds a resource bound)."""


def register_attr_type(cls: type) -> type:
    """Allow public attribute reads on instances of ``cls`` (used for the ``buf``/``variants`` views)."""
    if cls not in _ATTR_TYPES:
        _ATTR_TYPES.append(cls)
    return cls


class _Evaluator:
    def __init__(self, env: Mapping[str, Any]):
        self.env = dict(env)
        self.iterations = 0
        callables = {id(v) for v in self.env.values() if callable(v)}
        callables |= {id(getattr(math, n)) for n in dir(math) if callable(getattr(math, n))}
        self.allowed_calls = callables

    # -- helpers -------------------------------------------------------------
    def _tick(self, n: int = 1) -> None:
        self.iterations += n
        if self.iterations > _MAX_ITERATIONS:
            raise SafeEvalError("expression exceeds the iteration budget")

    def _callable_ok(self, fn: Any) -> bool:
        if id(fn) in self.allowed_calls:
            return True
        owner = getattr(fn, "__self__", None)
        return owner is not None and any(isinstance(owner, t) for t in _ATTR_TYPES)

    # -- dispatch ------------------------------------------------------------
    def ev(self, node: ast.AST, scope: Mapping[str, Any]) -> Any:
        method = getattr(self, "_" + type(node).__name__, None)
        if method is None:
            raise SafeEvalError(f"unsupported expression node {type(node).__name__}")
        return method(node, scope)

    def _Expression(self, node, scope):
        return self.ev(node.body, scope)

    def _Constant(self, node, scope):
        return node.value

    def _Name(self, node, scope):
        if node.id in scope:
            return scope[node.id]
        raise NameError(f"name {node.id!r} is not defined")

    def _Attribute(self, node, scope):
        obj = self.ev(node.value, scope)
        if node.attr.startswith("_"):
            raise SafeEvalError(f"private attribute {node.attr!r} is not accessible")
        if obj is math or any(isinstance(obj, t) for t in _ATTR_TYPES):
            return getattr(obj, node.attr)
        raise SafeEvalError(f"attribute access on {type(obj).__name__} is not allowed")

    def _Subscript(self, node, scope):
        return self.ev(node.value, scope)[self.ev(node.slice, scope)]

    def _Slice(self, node, scope):
        return slice(*(self.ev(p, scope) if p is not None else None for p in (node.lower, node.upper, node.step)))

    def _Tuple(self, node, scope):
        return tuple(self.ev(e, scope) for e in node.elts)

    def _List(self, node, scope):
        return [self.ev(e, scope) for e in node.elts]

    def _Set(self, node, scope):
        return {self.ev(e, scope) for e in node.elts}

    def _BinOp(self, node, scope):
        fn = _BINOPS.get(type(node.op))
        if fn is None:
            raise SafeEvalError(f"unsupported operator {type(node.op).__name__}")
        left, right = self.ev(node.left, scope), self.ev(node.right, scope)
        if isinstance(node.op, ast.Pow) and isinstance(left, int) and isinstance(right, int) and abs(right) > _MAX_INT_EXPONENT:
            raise SafeEvalError("integer exponent too large")
        if isinstance(node.op, ast.Mult):
            for seq, count in ((left, right), (right, left)):
                if isinstance(seq, (str, bytes, list, tuple)) and isinstance(count, int) and count > _MAX_SEQUENCE_REPEAT:
                    raise SafeEvalError("sequence repeat too large")
        return fn(left, right)

    def _UnaryOp(self, node, scope):
        fn = _UNARYOPS.get(type(node.op))
        if fn is None:
            raise SafeEvalError(f"unsupported operator {type(node.op).__name__}")
        return fn(self.ev(node.operand, scope))

    def _BoolOp(self, node, scope):
        is_and = isinstance(node.op, ast.And)
        result: Any = is_and
        for value in node.values:
            result = self.ev(value, scope)
            if is_and and not result:
                return result
            if not is_and and result:
                return result
        return result

    def _Compare(self, node, scope):
        left = self.ev(node.left, scope)
        for op, comparator in zip(node.ops, node.comparators):
            fn = _CMPOPS.get(type(op))
            if fn is None:
                raise SafeEvalError(f"unsupported comparison {type(op).__name__}")
            right = self.ev(comparator, scope)
            if not fn(left, right):
                return False
            left = right
        return True

    def _IfExp(self, node, scope):
        return self.ev(node.body if self.ev(node.test, scope) else node.orelse, scope)

    def _Call(self, node, scope):
        fn = self.ev(node.func, scope)
        if not self._callable_ok(fn):
            raise SafeEvalError(f"call to {ast.unparse(node.func)!r} is not allowed")
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            raise SafeEvalError("star-arguments are not allowed")
        args = [self.ev(a, scope) for a in node.args]
        kwargs = {k.arg: self.ev(k.value, scope) for k in node.keywords}
        if fn is range:
            for a in args:
                if isinstance(a, int) and abs(a) > _MAX_ITERATIONS:
                    raise SafeEvalError("range bound exceeds the iteration budget")
        return fn(*args, **kwargs)

    def _comprehend(self, node, scope):
        out: list = []

        def walk(gens, local):
            if not gens:
                out.append(self.ev(node.elt, local))
                return
            gen, rest = gens[0], gens[1:]
            if gen.is_async:
                raise SafeEvalError("async comprehension is not allowed")
            for item in self.ev(gen.iter, local):
                self._tick()
                inner = dict(local)
                self._bind(gen.target, item, inner)
                if all(self.ev(cond, inner) for cond in gen.ifs):
                    walk(rest, inner)

        walk(list(node.generators), dict(scope))
        return out

    _ListComp = _GeneratorExp = _comprehend

    def _SetComp(self, node, scope):
        return set(self._comprehend(node, scope))

    def _bind(self, target, value, scope: Dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            scope[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = list(value)
            if len(values) != len(target.elts):
                raise ValueError("comprehension unpacking mismatch")
            for t, v in zip(target.elts, values):
                self._bind(t, v, scope)
        else:
            raise SafeEvalError("unsupported comprehension target")


def safe_eval(expression: "str | ast.AST", env: Mapping[str, Any]) -> Any:
    """Evaluate ``expression`` (text or an already-parsed expression node) against ``env``."""
    node = ast.parse(expression.strip(), mode="eval") if isinstance(expression, str) else expression
    return _Evaluator(env).ev(node, env)
