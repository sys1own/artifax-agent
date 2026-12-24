"""Symbolic right-hand-side constraint expressions (`SystemConstraintSpec.rhs_expr`, Layer 2, deterministic, zero LLM).

A hard constraint is `metric <comparator> rhs`, where `rhs` is either the legacy scalar `threshold` or an `invar.expr.v1`
expression over locked design variables, locked global constants and active component output ports. This module owns
every rule the three simulator backends, the consistency gates and the Z3 prover must agree on:

* parsing through Falsum's native Pratt parser (never `eval`/`exec`/`sympify`), restricted to nodes and functions the
  Rust, Python and C++ lowerings represent identically;
* exact Q^7 SI dimension and exact unit-scale inference (an expression must land on the constraint's own unit);
* deterministic symbol resolution (design variable, then locked constant, then unique producing component port);
* the uniform slack convention `lhs - rhs >= 0` for `>=`/`>` and `rhs - lhs >= 0` for `<=`/`<`.
"""
from __future__ import annotations

import json
import math
from fractions import Fraction
from typing import Any, Iterable, Mapping, Sequence

from pydantic import TypeAdapter

from hypo_verify.ir.expr_ast import Expr, expr_free_symbols, parse_expr, render_expr
from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS
from hypo_verify.ir.units import UnitError, UnitParse, parse_unit, scale_power

from ..schemas.errors import ConfigError
from ..schemas.system_ir import (
    DESIGN_VAR, GLOBAL_CONST, CertifiedComponent, SystemModelIR,
)
from ..schemas.task_spec import GoverningEquationSpec, SystemConstraintSpec, TaskSpec, q7_to_fractions
from ..sim.lowering import INTRINSICS
from .metric_sources import _metric_sources
from .slot_roles import is_producing_port

__all__ = [
    "RhsError", "parse_rhs", "rhs_ast", "rhs_symbols", "rhs_dimension", "eval_rhs_ast",
    "check_rhs_against_constraint", "check_definition_expr", "check_governing_equation",
    "validate_definitions_for_task",
    "resolve_rhs_sources", "rhs_variable_name", "constraint_slack_sign", "constraint_rhs_expression",
    "symbol_units_from_task", "validate_rhs_for_task", "canonical_expr_key", "expanded_expr_key", "MAX_RHS_LENGTH", "RHS_FUNCTIONS",
]

MAX_RHS_LENGTH = 400
Dim = tuple[Fraction, ...]
_DIMLESS: Dim = tuple(Fraction(0) for _ in range(7))
# Functions whose argument must be a pure number (dimensionless, scale 1) and whose result is a pure number.
_TRANSCENDENTAL = {"cos", "cosh", "exp", "ln", "log", "log10", "sin", "sinh", "tan", "tanh", "erf", "erfc",
                   "logistic_sigmoid", "norm_cdf", "normal_cdf", "step"}
RHS_FUNCTIONS = frozenset(_TRANSCENDENTAL | {"abs", "max", "min", "sqrt", "pow", "clamp"})
assert RHS_FUNCTIONS <= set(INTRINSICS)


class RhsError(ValueError):
    """Fail-closed symbolic-RHS defect with a stable machine code (e.g. L1_UNIT_DIMENSION_MISMATCH)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


# ------------------------------------------------------------------------------------------------ parsing
def parse_rhs(text: str) -> Any:
    """Parse and structurally validate an rhs expression; returns the typed `invar.expr.v1` node."""
    if not isinstance(text, str) or not text.strip():
        raise RhsError("RHS_EMPTY", "rhs_expr must be a non-empty expression string")
    if len(text) > MAX_RHS_LENGTH:
        raise RhsError("RHS_TOO_LONG", f"rhs_expr exceeds {MAX_RHS_LENGTH} characters")
    try:
        expr = parse_expr(text.strip())
    except (ValueError, KeyError, TypeError) as exc:
        raise RhsError("RHS_PARSE_ERROR", f"{text.strip()[:80]!r}: {exc}") from exc
    _check_nodes(expr.model_dump(mode="json"))
    return expr


def rhs_ast(text: str) -> dict[str, Any]:
    return parse_rhs(text).model_dump(mode="json")


def rhs_symbols(text: str) -> frozenset[str]:
    return frozenset(expr_free_symbols(parse_rhs(text)))


_MAX_TERMS = 256
_MAX_POWER = 8


def expanded_expr_key(node: Any) -> str | None:
    """Exact polynomial normal form of an invar expression AST: two keys are equal when one expression is the other with
    products and sums rearranged, multiplied out or factored (`pi*(2*R*H + R^2)` is `2*pi*R*H + pi*R^2`). Exact rational
    arithmetic only; anything that is not such a rearrangement stays an opaque atom. None when too large to expand."""
    def times(a: dict, b: dict) -> dict:
        out: dict = {}
        for ma, ca in a.items():
            for mb, cb in b.items():
                powers = dict(ma)
                for atom, exp in mb:
                    powers[atom] = powers.get(atom, Fraction(0)) + exp
                mono = tuple(sorted((k, v) for k, v in powers.items() if v))
                out[mono] = out.get(mono, Fraction(0)) + ca * cb
        if len(out) > _MAX_TERMS:
            raise OverflowError
        return {m: c for m, c in out.items() if c}

    def atom(name: str, exp: Fraction = Fraction(1)) -> dict:
        return {((name, exp),): Fraction(1)}

    def key(poly: dict) -> str:
        return "+".join(f"{c}*" + "*".join(f"{a}^{e}" for a, e in m) for m, c in sorted(poly.items())) or "0"

    def power(base: dict, exp: Fraction) -> dict:
        if exp.denominator == 1 and 0 <= exp <= _MAX_POWER:
            out = {(): Fraction(1)}
            for _ in range(int(exp)):
                out = times(out, base)
            return out
        if len(base) == 1:
            (mono, coeff), = base.items()
            if exp.denominator == 1 and coeff:
                return {tuple((a, e * exp) for a, e in mono): Fraction(1) / coeff ** int(-exp)}
            if coeff == 1 and len(mono) == 1 and mono[0][1] == 1:
                return atom(mono[0][0], exp)
        return atom(f"({key(base)})", exp)

    def walk(n: Any) -> dict:
        kind = n["kind"]
        if kind == "const":
            value = Fraction(int(n["num"]), int(n.get("den", 1)))
            return {(): value} if value else {}
        if kind == "sym":
            return atom(str(n["name"]))
        if kind == "unary" and n.get("op") == "neg":
            return {m: -c for m, c in walk(n["arg"]).items()}
        if kind == "binary":
            op, a, b = n["op"], walk(n["lhs"]), walk(n["rhs"])
            if op in ("add", "sub"):
                sign = 1 if op == "add" else -1
                for m, c in b.items():
                    a[m] = a.get(m, Fraction(0)) + sign * c
                return {m: c for m, c in a.items() if c}
            if op == "mul":
                return times(a, b)
            if op == "div":
                return times(a, power(b, Fraction(-1)))
            if op == "pow":
                if set(b) <= {()}:
                    return power(a, b.get((), Fraction(0)))
                return atom(f"pow({key(a)},{key(b)})")
        if kind == "call":
            args = [walk(x) for x in n.get("args") or ()]
            if n.get("fn") == "sqrt" and len(args) == 1:
                return power(args[0], Fraction(1, 2))
            return atom(f"{n.get('fn')}({','.join(key(x) for x in args)})")
        raise ValueError(f"unknown node {kind}")

    try:
        return key(walk(node))
    except (OverflowError, ZeroDivisionError, ValueError, KeyError, TypeError):
        return None


def canonical_expr_key(node: Any) -> str:
    """Stable exact-math key for an invar expression AST.

    The same classical law may be emitted as a decimal rational or as an integer numerator/denominator division, and
    multiplication/addition operands may be grouped differently by independent emitters. Canonicalize those exact
    representations (without floating-point rounding or algebraic expansion) before deciding whether a locked equality is
    the superseded law."""
    def const_fraction(value: Any) -> Fraction | None:
        if not isinstance(value, dict) or value.get("kind") != "const":
            return None
        try:
            return Fraction(int(value.get("num")), int(value.get("den", 1)))
        except (TypeError, ValueError, ZeroDivisionError):
            return None

    def const_node(value: Fraction) -> dict[str, Any]:
        return {"kind": "const", "num": str(value.numerator), "den": str(value.denominator)}

    def canon(value: Any) -> Any:
        if isinstance(value, dict):
            out = {k: canon(v) for k, v in value.items()}
            if out.get("kind") == "binary":
                op = out.get("op")
                lf, rf = const_fraction(out.get("lhs")), const_fraction(out.get("rhs"))
                if lf is not None and rf is not None:
                    folded: Fraction | None = None
                    if op == "add":
                        folded = lf + rf
                    elif op == "sub":
                        folded = lf - rf
                    elif op == "mul":
                        folded = lf * rf
                    elif op == "div" and rf != 0:
                        folded = lf / rf
                    if folded is not None:
                        return const_node(folded)
                if op in ("add", "mul"):
                    args: list[Any] = []
                    for side in (out.get("lhs"), out.get("rhs")):
                        if isinstance(side, dict) and side.get("kind") == "nary" and side.get("op") == op:
                            args.extend(side.get("args") or [])
                        else:
                            args.append(side)
                    args.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
                    return {"kind": "nary", "op": op, "args": args}
            if out.get("kind") == "call" and out.get("fn") == "log":
                out["fn"] = "ln"
            return out
        if isinstance(value, list):
            return [canon(x) for x in value]
        return value
    return json.dumps(canon(node), sort_keys=True, separators=(",", ":"))


def _check_nodes(n: Mapping[str, Any]) -> None:
    k = n.get("kind")
    if k in ("const", "sym"):
        return
    if k == "unary":
        if n.get("op") != "neg":
            raise RhsError("RHS_UNSUPPORTED_NODE", f"unary operator {n.get('op')!r}")
        _check_nodes(n["arg"])
        return
    if k == "binary":
        if n.get("op") not in ("add", "sub", "mul", "div", "pow"):
            raise RhsError("RHS_UNSUPPORTED_NODE", f"binary operator {n.get('op')!r}")
        _check_nodes(n["lhs"])
        _check_nodes(n["rhs"])
        return
    if k == "call":
        fn = str(n.get("fn"))
        if fn not in RHS_FUNCTIONS:
            hint = ("; rounding is not supported, so write a count as its continuous ratio without it"
                    if fn in ("floor", "ceil", "ceiling", "round", "trunc", "int") else "")
            raise RhsError("RHS_UNSUPPORTED_FUNCTION", f"function {fn!r} is not allowed in a constraint rhs{hint}")
        for a in n.get("args") or ():
            _check_nodes(a)
        return
    raise RhsError("RHS_UNSUPPORTED_NODE", f"AST node {k!r} (conditional, comparison or stochastic) is not allowed")


# --------------------------------------------------------------------------------------- unit algebra (exact)
def _unit(label: str) -> tuple[Dim, Any]:
    try:
        u = parse_unit(label)
    except UnitError as exc:
        raise RhsError("L1_UNIT_DIMENSION_MISMATCH", f"unit {label!r}: {exc}") from exc
    if u.kind == "affine" and u.offset != 0:
        raise RhsError("L1_UNIT_DIMENSION_MISMATCH", f"affine unit {label!r} cannot appear inside an rhs expression; "
                                                     "use the absolute unit (K) for symbols and the constraint")
    return tuple(Fraction(d) for d in u.dim), u.scale


class _Units(dict):
    """Symbol units, plus the exact value of every locked dimensionless constant (a named exponent such as `n_conv`)."""

    exact: Mapping[str, Fraction] = {}


def _const_fraction(n: Mapping[str, Any], named: Mapping[str, Fraction] | None = None) -> Fraction | None:
    """Exact rational value of a constant subtree, or None when the subtree is not a pure constant."""
    k = n.get("kind")
    if k == "const":
        try:
            return Fraction(int(str(n["num"])), int(str(n.get("den", "1"))))
        except (ValueError, ZeroDivisionError):
            return None
    if k == "sym":
        return (named or {}).get(str(n["name"]))
    if k == "unary":
        v = _const_fraction(n["arg"], named)
        return None if v is None else -v
    if k == "binary" and n.get("op") in ("add", "sub", "mul", "div"):
        a, b = _const_fraction(n["lhs"], named), _const_fraction(n["rhs"], named)
        if a is None or b is None:
            return None
        op = n["op"]
        if op == "add":
            return a + b
        if op == "sub":
            return a - b
        if op == "mul":
            return a * b
        return None if b == 0 else a / b
    return None


def _same_scale(a: Any, b: Any) -> bool:
    return a == b


def rhs_dimension(node: Mapping[str, Any], symbol_units: Mapping[str, tuple[Dim, Any]]) -> tuple[Dim, Any]:
    """Exact (Q^7 dimension, unit scale relative to SI) of an rhs AST. Raises RhsError fail-closed."""
    def go(n: Mapping[str, Any]) -> tuple[Dim, Any]:
        try:
            return infer(n)
        except RhsError as exc:
            if exc.code == "L1_UNIT_DIMENSION_MISMATCH" and not exc.message.startswith("subexpression "):
                subexpression = render_expr(TypeAdapter(Expr).validate_python(dict(n)))
                raise RhsError(exc.code, f"subexpression {subexpression!r}: {exc.message}") from exc
            raise

    def infer(n: Mapping[str, Any]) -> tuple[Dim, Any]:
        k = n.get("kind")
        if k == "const":
            return _DIMLESS, Fraction(1)
        if k == "sym":
            name = str(n["name"])
            if name not in symbol_units:
                raise RhsError("L1_UNBOUND_RHS_SYMBOL", f"symbol {name!r} has no known unit")
            return symbol_units[name]
        if k == "unary":
            return go(n["arg"])
        if k == "binary":
            op = n["op"]
            if op in ("add", "sub"):
                (da, sa), (db, sb) = go(n["lhs"]), go(n["rhs"])
                if da != db:
                    raise RhsError("L1_UNIT_DIMENSION_MISMATCH", f"cannot {op} quantities of dimension {_fmt(da)} and {_fmt(db)}")
                if not _same_scale(sa, sb):
                    raise RhsError("L1_UNIT_SCALE_MISMATCH", f"cannot {op} operands with different unit scales ({sa} vs {sb}); "
                                                             "write every symbol of one sum in the same unit")
                return da, sa
            if op in ("mul", "div"):
                (da, sa), (db, sb) = go(n["lhs"]), go(n["rhs"])
                if op == "mul":
                    return tuple(x + y for x, y in zip(da, db)), sa * sb
                return tuple(x - y for x, y in zip(da, db)), sa / sb
            if op == "pow":
                db, sb = go(n["rhs"])
                da, sa = go(n["lhs"])
                if db != _DIMLESS or sb != 1:
                    raise RhsError("L1_UNIT_DIMENSION_MISMATCH", "an exponent must be a pure number")
                e = _const_fraction(n["rhs"], getattr(symbol_units, "exact", None))
                if e is None:
                    if da != _DIMLESS or sa != 1:
                        raise RhsError("L1_UNIT_DIMENSION_MISMATCH",
                                       "a non-constant exponent requires a pure-number base")
                    return _DIMLESS, Fraction(1)
                if da == _DIMLESS and sa == 1:
                    return _DIMLESS, Fraction(1)  # e.g. (M_0 - 1)^1.35 over a Mach number
                out = tuple(x * e for x in da)
                try:
                    return out, scale_power(sa, e)
                except (ValueError, UnitError) as exc:
                    raise RhsError("L1_UNIT_SCALE_MISMATCH", f"scale {sa} ** {e}: {exc}") from exc
        if k == "call":
            fn, args = str(n["fn"]), [go(a) for a in n.get("args") or ()]
            if fn in _TRANSCENDENTAL:
                if any(d != _DIMLESS or s != 1 for d, s in args):
                    raise RhsError("L1_UNIT_DIMENSION_MISMATCH", f"{fn}() needs a pure-number argument")
                return _DIMLESS, Fraction(1)
            if fn == "abs":
                return args[0]
            if fn in ("max", "min", "clamp"):
                for d, s in args[1:]:
                    if d != args[0][0] or not _same_scale(s, args[0][1]):
                        raise RhsError("L1_UNIT_DIMENSION_MISMATCH", f"{fn}() arguments must share one unit")
                return args[0]
            if fn == "sqrt":
                d, s = args[0]
                return tuple(x / 2 for x in d), scale_power(s, Fraction(1, 2))
            if fn == "pow":
                synth = {"kind": "binary", "op": "pow", "lhs": n["args"][0], "rhs": n["args"][1]}
                return go(synth)
        raise RhsError("RHS_UNSUPPORTED_NODE", f"AST node {k!r}")

    dim, scale = go(node)
    return dim, scale


def eval_rhs_ast(node: Mapping[str, Any], env: Mapping[str, float]) -> float:
    """Pure, deterministic evaluation of a validated invar.expr.v1 AST (zero eval/exec/sympify)."""
    k = node.get("kind")
    if k == "const":
        return float(int(str(node["num"]))) / float(int(str(node.get("den", "1"))))
    if k == "sym":
        name = str(node["name"])
        if name not in env:
            return math.nan
        return float(env[name])
    if k == "unary":
        v = eval_rhs_ast(node["arg"], env)
        return -v if node.get("op") == "neg" else math.nan
    if k == "binary":
        a, b = eval_rhs_ast(node["lhs"], env), eval_rhs_ast(node["rhs"], env)
        if not (math.isfinite(a) and math.isfinite(b)):
            return math.nan
        op = node["op"]
        if op == "add":
            return a + b
        if op == "sub":
            return a - b
        if op == "mul":
            return a * b
        if op == "div":
            return a / b if b != 0.0 else math.nan
        if op == "pow":
            try:
                if a < 0.0 and not float(b).is_integer():
                    return math.nan
                return float(a ** b)
            except (ValueError, OverflowError, ZeroDivisionError):
                return math.nan
    if k == "call":
        fn = str(node.get("fn"))
        args = [eval_rhs_ast(a, env) for a in node.get("args") or ()]
        if not all(math.isfinite(x) for x in args):
            return math.nan
        try:
            if fn == "abs":
                return abs(args[0])
            if fn == "sqrt":
                return math.sqrt(args[0]) if args[0] >= 0.0 else math.nan
            if fn == "pow":
                return float(args[0] ** args[1]) if (args[0] >= 0.0 or float(args[1]).is_integer()) else math.nan
            if fn == "min":
                return min(args)
            if fn == "max":
                return max(args)
            if fn == "clamp":
                return max(args[1], min(args[2], args[0]))
            if fn in ("ln", "log"):
                return math.log(args[0]) if args[0] > 0.0 else math.nan
            if fn == "log10":
                return math.log10(args[0]) if args[0] > 0.0 else math.nan
            if fn == "exp":
                return math.exp(args[0])
            if fn == "sin":
                return math.sin(args[0])
            if fn == "cos":
                return math.cos(args[0])
            if fn == "tan":
                return math.tan(args[0])
            if fn == "sinh":
                return math.sinh(args[0])
            if fn == "cosh":
                return math.cosh(args[0])
            if fn == "tanh":
                return math.tanh(args[0])
            if fn == "erf":
                return math.erf(args[0])
            if fn == "erfc":
                return math.erfc(args[0])
            if fn in ("norm_cdf", "normal_cdf"):
                return 0.5 * (1.0 + math.erf(args[0] / math.sqrt(2.0)))
            if fn == "logistic_sigmoid":
                return 1.0 / (1.0 + math.exp(-args[0])) if args[0] >= -700 else 0.0
            if fn == "step":
                return 1.0 if args[0] >= 0.0 else 0.0
        except (ValueError, OverflowError, ZeroDivisionError):
            return math.nan
    return math.nan


def _fmt(dim: Dim, label: str | None = None) -> str:
    unit = label or UnitParse(dim, Fraction(1)).canonical_si_unit()
    return unit + " ([" + ", ".join(map(str, dim)) + "])"


def check_rhs_against_constraint(k: SystemConstraintSpec, symbol_units: Mapping[str, tuple[Dim, Any]]) -> None:
    """The rhs must carry exactly the constraint's Q^7 dimension and its unit scale (fail-closed)."""
    assert k.rhs_expr is not None
    expr = parse_rhs(k.rhs_expr).model_dump(mode="json")
    try:
        dim, scale = rhs_dimension(expr, symbol_units)
    except RhsError as exc:
        raise RhsError(exc.code, f"constraint {k.constraint_id} rhs_expr: {exc.message}") from exc
    want_dim, want_scale = _unit(k.unit_expr)
    if dim != q7_to_fractions(k.si_dim_q7) or dim != want_dim:
        raise RhsError("L1_UNIT_DIMENSION_MISMATCH",
                       f"constraint {k.constraint_id}: rhs_expr evaluates to {_fmt(dim)} but declared unit is "
                       f"{_fmt(q7_to_fractions(k.si_dim_q7), k.unit_expr)}")
    if not _same_scale(scale, want_scale):
        raise RhsError("L1_UNIT_SCALE_MISMATCH",
                       f"constraint {k.constraint_id}: rhs_expr evaluates in a unit of scale {scale} but the "
                       f"constraint is stated in {k.unit_expr} (scale {want_scale}); convert explicitly")


def check_definition_expr(label: str, expr_text: str, unit_expr: str,
                          symbol_units: Mapping[str, tuple[Dim, Any]]) -> None:
    """Validate that a locked definition_expr parses and matches unit_expr in exact Q^7 dimension and scale."""
    expr = parse_rhs(expr_text).model_dump(mode="json")
    try:
        dim, scale = rhs_dimension(expr, symbol_units)
    except RhsError as exc:
        raise RhsError(exc.code, f"{label}: {exc.message}") from exc
    want_dim, want_scale = _unit(unit_expr)
    if dim != want_dim:
        raise RhsError("L1_UNIT_DIMENSION_MISMATCH",
                       f"{label}: definition_expr {expr_text!r} has dimension {_fmt(dim)} but declared unit is "
                       f"{_fmt(want_dim, unit_expr)}")
    if not _same_scale(scale, want_scale):
        raise RhsError("L1_UNIT_SCALE_MISMATCH",
                       f"{label}: definition_expr {expr_text!r} evaluates in scale {scale} but declared unit is "
                       f"{unit_expr} (scale {want_scale})")


def _require_units(label: str, free: Iterable[str], symbol_units: Mapping[str, tuple[Dim, Any]]) -> None:
    """A law whose dimension cannot be computed is refused, never silently accepted."""
    unknown = sorted(s for s in free if s not in symbol_units)
    if unknown:
        raise RhsError("L1_UNIT_UNVERIFIABLE",
                       f"{label}: no unit is known for {', '.join(unknown)}, so its dimension cannot be checked. Declare "
                       "each as a constant, a design variable, a metric with a unit, or the single symbol on one side of "
                       "a governing equation (with one unit everywhere)")


def check_governing_equation(eq: GoverningEquationSpec, symbol_units: Mapping[str, tuple[Dim, Any]]) -> None:
    """Validate that lhs_expr and rhs_expr of a locked governing equation match eq.unit_expr (when symbols are known)."""
    want_dim, want_scale = _unit(eq.unit_expr)
    if want_dim != q7_to_fractions(eq.si_dim_q7):
        raise RhsError("L1_UNIT_DIMENSION_MISMATCH",
                       f"governing equation {eq.equation_id}: unit {eq.unit_expr!r} disagrees with si_dim_q7")
    for side_name, text in (("lhs_expr", eq.lhs_expr), ("rhs_expr", eq.rhs_expr)):
        ast = parse_rhs(text).model_dump(mode="json")
        _require_units(f"governing equation {eq.equation_id} ({side_name})", rhs_symbols(text), symbol_units)
        try:
            dim, scale = rhs_dimension(ast, symbol_units)
        except RhsError as exc:
            raise RhsError(exc.code, f"governing equation {eq.equation_id} ({side_name}): {exc.message}") from exc
        if dim != want_dim:
            raise RhsError("L1_UNIT_DIMENSION_MISMATCH",
                           f"governing equation {eq.equation_id} ({side_name}): has dimension {_fmt(dim)} but "
                           f"declared unit is {_fmt(want_dim, eq.unit_expr)}")
        if not _same_scale(scale, want_scale):
            raise RhsError("L1_UNIT_SCALE_MISMATCH",
                           f"governing equation {eq.equation_id} ({side_name}): scale {scale} != {want_scale} "
                           f"({eq.unit_expr})")


def symbol_units_from_task(task_like: TaskSpec | SystemModelIR,
                           components: Sequence[CertifiedComponent] = ()) -> dict[str, tuple[Dim, Any]]:
    """Units of every symbol an rhs may name: design variables, locked constants, then unique component outputs."""
    units = _Units()
    ports: dict[str, list[tuple[Dim, Any]]] = {}
    for c in components:
        for p in c.ports:
            if is_producing_port(p.role):
                ports.setdefault(p.name, []).append(_unit(p.unit_expr))
    for name, entries in ports.items():
        if len(entries) == 1:
            units[name] = entries[0]
    exact: dict[str, Fraction] = {}
    for name, (value, unit_label, _q7) in task_like.global_constants.items():
        units[name] = _unit(unit_label)
        if units[name] == (_DIMLESS, Fraction(1)) and math.isfinite(value):
            exact[name] = Fraction(str(float(value)))
    units.exact = exact
    for d in task_like.design_variables:
        units[d.name] = _unit(d.unit_expr)
    # A bare metric named by an objective / constraint carries the unit the lock itself declared for it (L1 later forces the
    # producing port to match). Resolving it here lets a definition built on that metric be dimension-checked at LOCK time
    # instead of failing every candidate component at Level 1 forever (an ill-posed lock can never certify). Two declarations
    # that disagree on the unit leave the symbol unresolved.
    declared: dict[str, tuple[Dim, Any] | None] = {}
    for item in (*task_like.objectives, *task_like.constraints):
        port = str(item.metric_port)
        if "." in port or port in units:
            continue
        try:
            u = _unit(item.unit_expr)
        except Exception:  # noqa: BLE001 - an unparseable unit is reported by its own lock check
            continue
        declared[port] = u if declared.get(port, u) == u else None
    units.update({k: v for k, v in declared.items() if v is not None})
    for port, unit in [(k, v) for k, v in units.items() if "." in k]:
        units.setdefault(port.rsplit(".", 1)[-1], unit)
    # `A_ch = w * h` declares the unit of A_ch: without it every later law that uses A_ch would go unchecked
    derived: dict[str, tuple[Dim, Any] | None] = {}
    for eq in getattr(task_like, "governing_equations", ()) or ():
        for side in (eq.lhs_expr, eq.rhs_expr):
            name = str(side).strip()
            if not name.isidentifier() or name in units:
                continue
            try:
                u = _unit(eq.unit_expr)
            except Exception:  # noqa: BLE001 - an unparseable unit is reported by its own lock check
                continue
            derived[name] = u if derived.get(name, u) == u else None
    units.update({k: v for k, v in derived.items() if v is not None})
    for name in BUILTIN_CONSTANTS:
        units.setdefault(name, (_DIMLESS, Fraction(1)))
    return units


def validate_definitions_for_task(task: TaskSpec, components: Sequence[CertifiedComponent] = ()) -> None:
    """Lock-time and gate-time validation of locked definition_exprs and governing_equations."""
    units = symbol_units_from_task(task, components)
    for o in task.objectives:
        if not o.definition_expr:
            continue
        _require_units(f"objective {o.objective_id}", rhs_symbols(o.definition_expr), units)
        check_definition_expr(f"objective {o.objective_id}", o.definition_expr, o.unit_expr, units)
    for k in task.constraints:
        if not k.definition_expr:
            continue
        _require_units(f"constraint {k.constraint_id}", rhs_symbols(k.definition_expr), units)
        check_definition_expr(f"constraint {k.constraint_id}", k.definition_expr, k.unit_expr, units)
    for eq in getattr(task, "governing_equations", ()) or ():
        check_governing_equation(eq, units)


def validate_rhs_for_task(task: TaskSpec, components: Sequence[CertifiedComponent] = ()) -> list[str]:
    """Lock-time and gate-time validation of every symbolic constraint. Returns ids still awaiting component ports.

    Raises RhsError on a defect that no later component can repair (parse error, unit mismatch among known symbols).
    A constraint naming a symbol that is neither a design variable, a constant nor an active component output is
    deferred (it stays an open B1 metric until a component produces it, then the L1 gate re-runs this check).
    """
    deferred: list[str] = []
    units = symbol_units_from_task(task, components)
    for k in task.constraints:
        if k.rhs_expr is None:
            continue
        free = rhs_symbols(k.rhs_expr)
        missing = sorted(s for s in free if s not in units)
        if missing:
            if components:
                raise RhsError("L1_UNBOUND_RHS_SYMBOL",
                               f"constraint {k.constraint_id}: rhs_expr symbols {missing} are neither locked design "
                               "variables, locked constants nor unique component outputs")
            deferred.append(k.constraint_id)
            continue
        check_rhs_against_constraint(k, units)
    return deferred


# ------------------------------------------------------------------------------------------- symbol resolution
def resolve_rhs_sources(model: Any, k: SystemConstraintSpec) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """(symbol -> (src_component, src_port), unresolved symbols) of one symbolic constraint.

    `model` is a TaskSpec (no component is active: only design variables and locked constants resolve) or a
    SystemModelIR. Resolution order: design variable, locked constant, unique producing component output port."""

    if k.rhs_expr is None:
        return {}, []
    dvs = {d.name for d in model.design_variables}
    comps = tuple(getattr(model, "components", ()) or ())
    sources: dict[str, tuple[str, str]] = {}
    unresolved: list[str] = []
    for s in sorted(rhs_symbols(k.rhs_expr)):
        if s in dvs:
            sources[s] = (DESIGN_VAR, s)
        elif s in model.global_constants:
            sources[s] = (GLOBAL_CONST, s)
        else:
            cands = _metric_sources(s, comps, None)
            if len(cands) == 1:
                sources[s] = cands[0]
            else:
                unresolved.append(s)
    return sources, unresolved


def rhs_variable_name(constraint_id: str) -> str:
    return f"__rhs_{constraint_id}"


def constraint_slack_sign(comparator: str) -> int:
    """+1: slack = lhs - rhs (for >=, >); -1: slack = rhs - lhs (for <=, <)."""
    return -1 if comparator.startswith("<") else 1


def finite_float(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def raise_as_config_error(exc: RhsError) -> None:
    raise ConfigError(exc.code, exc.message) from exc
