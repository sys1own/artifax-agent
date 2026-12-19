"""Zero-token capability, operator and slot-role preflight (Layer 4, zero LLM, zero exec/eval/compile/sympify).

Reads the LIVE Falsum capability manifest (read-only: the function registry and the unsupported-class list) and the
expression's own syntax tree (`ast.parse` only), and returns ranked, actionable hints BEFORE any Falsum cycle is spent:
an operator outside the registry, an indexed sum / product / factorial, a non-constant exponent on a dimensional base,
or a slot role that cannot hold (`t` is the independent time axis, never a parameter to write).
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Collection, Mapping

from hypo_verify.ir.capabilities import get_manifest
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY

from ..composition.rhs_expr import RHS_FUNCTIONS
from .diagnostics import Diagnostic, rank_diagnostics

__all__ = ["DIVISOR_FLOOR", "PreflightFinding", "divisor_floor_findings", "blocking_findings", "preflight_expression", "preflight_slot_roles", "supported_functions", "ranked_hints"]

_CONSTANT_NAMES = frozenset({"pi", "e", "e_euler"})
_INDEXED = re.compile(r"(\\sum|\\prod|\bsum\s*_|\bprod\s*_|\bΣ|\bΠ|[∑∏]|\bfactorial\s*\(|\w!(?!=))")
_NUM_FUNC_ALIASES = {"ln": "log", "arcsin": "asin", "arccos": "acos", "arctan": "atan"}


@dataclass(frozen=True)
class PreflightFinding:
    code: str
    detail: str
    hint: str
    expression: str = ""


def supported_functions() -> frozenset[str]:
    """Names the verifier accepts in an expression, live from the capability manifest and the registry."""
    names = set(get_manifest().functions) | set(RHS_FUNCTIONS)
    names |= {n for n, s in FUNCTION_REGISTRY.items() if getattr(s, "formal_supported", False) and not s.is_stochastic}
    return frozenset(names)


def _py_syntax(expr: str) -> str:
    return expr.replace("^", "**").replace("\u00b7", "*").replace("\u00d7", "*")


def _has_symbol(node: ast.AST, names: Collection[str]) -> bool:
    return any(isinstance(n, ast.Name) and n.id in names for n in ast.walk(node))


def _free_symbols(node: ast.AST, funcs: frozenset[str]) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id not in funcs and n.id not in _CONSTANT_NAMES}


def preflight_expression(expr: str, *, dimensional_symbols: Collection[str] = (), known_symbols: Collection[str] | None = None
                         ) -> list[PreflightFinding]:
    """Findings for one expression; empty means nothing the preflight can see is wrong."""
    out: list[PreflightFinding] = []
    text = (expr or "").strip()
    if not text:
        return out
    m = _INDEXED.search(text)
    if m:
        out.append(PreflightFinding(
            "E_UNSUPPORTED_SYNTAX", f"indexed sum / product / factorial ({m.group(0).strip()!r})",
            "An expression is one closed-form scalar formula. Write the few terms out explicitly (a sum with integer-literal "
            "bounds and at most 64 terms is unrolled by the verifier), or restate per element.", text))
    try:
        tree = ast.parse(_py_syntax(text), mode="eval")
    except SyntaxError:
        out.append(PreflightFinding("E_UNSUPPORTED_SYNTAX", "the expression is not a closed-form infix formula",
                                    "Write one infix formula using + - * / ^ and the supported functions; no text, "
                                    "LHS, braces or relations.", text))
        return out
    funcs = supported_functions()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            name = n.func.id if isinstance(n.func, ast.Name) else ""
            canon = _NUM_FUNC_ALIASES.get(name, name)
            if not name:
                out.append(PreflightFinding("E_UNSUPPORTED_SYNTAX", "a call on a non-name", "Call only registry functions.", text))
            elif name not in funcs and canon not in funcs:
                near = sorted(f for f in funcs if f[:1] == name[:1])[:6] or sorted(funcs)[:6]
                out.append(PreflightFinding(
                    "E_UNSUPPORTED_OPERATOR", f"function `{name}` is not supported by the verifier",
                    "Rewrite with supported functions (" + ", ".join(near) + ") or an explicit series.", text))
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow):
            exp, base = n.right, n.left
            if dimensional_symbols and _has_symbol(base, dimensional_symbols) and _free_symbols(exp, funcs):
                out.append(PreflightFinding(
                    "E_DIMENSIONAL_POW", "a dimensional base is raised to a non-constant exponent",
                    "A power of a quantity with units needs a constant exponent (its unit would depend on the value). "
                    "Make the exponent a locked constant, or nondimensionalize the base first.", text))
            elif dimensional_symbols and _has_symbol(base, dimensional_symbols) and isinstance(exp, ast.Constant) \
                    and isinstance(exp.value, float) and not float(exp.value).is_integer() \
                    and re.fullmatch(r"\d+\.\d{6,}", repr(exp.value)):
                out.append(PreflightFinding(
                    "E_DIMENSIONAL_POW", f"irrational-looking exponent {exp.value} on a dimensional base",
                    "Use an exact rational exponent (e.g. 1.35 or 3/2) on a dimensional base.", text))
    if known_symbols is not None:
        unbound = sorted(_free_symbols(tree, funcs) - set(known_symbols))
        if unbound:
            out.append(PreflightFinding("E_UNBOUND_SYMBOL", "unbound symbol(s): " + ", ".join(unbound),
                                        "Declare each as a design variable or a locked constant with a unit.", text))
    return out


def preflight_slot_roles(*, time_symbol: str = "t", writable_parameters: Collection[str] = (), read_only_parameters: Collection[str] = (),
                         ode_dependent: bool = False) -> list[PreflightFinding]:
    """Slot-role legality: the independent time axis of an ODE system is never a writable parameter or a design variable,
    and a read-only parameter is never written."""
    out: list[PreflightFinding] = []
    if ode_dependent and time_symbol in set(writable_parameters):
        out.append(PreflightFinding("E_SLOT_ROLE", f"`{time_symbol}` is the independent time axis, not a parameter slot",
                                    f"Do not declare or write `{time_symbol}` as a parameter; rename a physical quantity that "
                                    "needs that name (e.g. t_wall)."))
    clash = sorted(set(writable_parameters) & set(read_only_parameters))
    if clash:
        out.append(PreflightFinding("E_SLOT_ROLE", "writes to read-only parameter(s): " + ", ".join(clash),
                                    "Locked constants are immutable; propose a derived quantity instead."))
    return out


def ranked_hints(findings: Collection[PreflightFinding], limit: int = 3) -> list[str]:
    """`CODE: detail — hint`, root causes first (syntax/operator -> unit -> unbound -> domain), at most `limit`."""
    by_key = {(f.code, f.detail): f for f in findings}
    roots = rank_diagnostics([Diagnostic(f.code, f.detail, f.expression) for f in findings], limit)
    return [f"{r.code}: {r.message} — {by_key[(r.code, r.message)].hint}" for r in roots]


def blocking_findings(expr: str) -> list[PreflightFinding]:
    """The high-confidence subset safe to refuse on: an operator outside the live registry or an indexed sum / product /
    factorial. (A parse failure or a Pow judgement needs unit context and is advisory only.)"""
    return [f for f in preflight_expression(expr) if f.code == "E_UNSUPPORTED_OPERATOR" or f.detail.startswith("indexed")]


# ------------------------------------------------------------------------------------------- swept-divisor floor
DIVISOR_FLOOR = 1e-12   # the verifier's totalized-division floor (hypo_verify.research.meaningfulness._native_equation_domain_valid)
_Iv = tuple[float, float]


def _iv_binop(op: ast.operator, a: _Iv, b: _Iv) -> _Iv | None:
    if isinstance(op, ast.Add):
        return a[0] + b[0], a[1] + b[1]
    if isinstance(op, ast.Sub):
        return a[0] - b[1], a[1] - b[0]
    if isinstance(op, ast.Mult):
        c = [a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1]]
        return min(c), max(c)
    if isinstance(op, ast.Div):
        if b[0] <= 0.0 <= b[1]:
            return None
        c = [a[0] / b[0], a[0] / b[1], a[1] / b[0], a[1] / b[1]]
        return min(c), max(c)
    if isinstance(op, ast.Pow) and b[0] == b[1] and float(b[0]).is_integer() and abs(b[0]) <= 64:
        n = int(b[0])
        try:
            lo, hi = a[0] ** n, a[1] ** n
        except (OverflowError, ZeroDivisionError):
            return None
        if n % 2 == 0 and a[0] < 0.0 < a[1]:
            return 0.0, max(lo, hi)
        return min(lo, hi), max(lo, hi)
    if isinstance(op, ast.Pow) and b[0] == b[1] and a[0] > 0.0:
        try:
            lo, hi = a[0] ** b[0], a[1] ** b[0]
        except (OverflowError, ZeroDivisionError):
            return None
        return min(lo, hi), max(lo, hi)
    return None


def _interval(node: ast.AST, ranges: Mapping[str, _Iv], defs: Mapping[str, ast.AST], seen: frozenset[str]) -> _Iv | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value), float(node.value)
    if isinstance(node, ast.Name):
        if node.id in ranges:
            return ranges[node.id]
        if node.id in defs and node.id not in seen:
            return _interval(defs[node.id], ranges, defs, seen | {node.id})
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _interval(node.operand, ranges, defs, seen)
        return None if v is None else ((-v[1], -v[0]) if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp):
        a, b = _interval(node.left, ranges, defs, seen), _interval(node.right, ranges, defs, seen)
        return None if a is None or b is None else _iv_binop(node.op, a, b)
    return None


def divisor_floor_findings(formulas: Mapping[str, str], ranges: Mapping[str, tuple[float, float]], *,
                           floor: float = DIVISOR_FLOOR) -> list[PreflightFinding]:
    """Swept divisors whose interval can fall below the verifier's absolute floor: a micro-scale SI model (`b*h^2` with
    h ~ 1e-6 m is 1e-17) is refused by the verifier although the physics is sound. A divisor made only of sealed constants
    (degenerate ranges) is a known number and exempt. `formulas` maps a formula name to its infix text (used to resolve a
    named intermediate); `ranges` maps a symbol to (lo, hi), with a constant as (v, v)."""
    defs: dict[str, ast.AST] = {}
    for name, text in formulas.items():
        try:
            defs[name] = ast.parse(_py_syntax(text), mode="eval").body
        except SyntaxError:
            continue
    out: list[PreflightFinding] = []
    for name, tree in defs.items():
        for n in ast.walk(tree):
            if not (isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)):
                continue
            d = _interval(n.right, ranges, defs, frozenset({name}))
            if d is None:
                continue
            swept = any(isinstance(x, ast.Name) and x.id in ranges and ranges[x.id][0] != ranges[x.id][1] for x in ast.walk(n.right))
            if swept and d[0] < floor and d[1] > -floor:
                out.append(PreflightFinding(
                    "E_DIVISOR_BELOW_FLOOR",
                    f"the divisor `{ast.unparse(n.right)}` of `{name}` spans [{d[0]:.3g}, {d[1]:.3g}], below the verifier's {floor:g} floor",
                    "Re-express the formula in scaled units so every swept divisor stays >= 1e-12 (lengths in um, forces in uN, "
                    "stresses in MPa, ...) or nondimensionalize by a reference scale; keep the physics and convert every threshold "
                    "to the new unit.", ast.unparse(n)))
    return out
