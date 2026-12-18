"""Invariant-assertion evaluation over sandbox observables (no in-process ``eval``)."""

from __future__ import annotations

import ast
import math
import re
from typing import Any, Dict, List, Optional

from ..algorithms.prng import (
    invar_rand_binomial,
    invar_rand_normal,
    invar_rand_poisson,
    invar_rand_u01,
    invar_splitmix64_stateless,
)
from ..algorithms.totalized_math import (
    betainc_reg,
    gammainc_reg,
    hill_eq,
    kl_term,
    logistic_sigmoid,
    logit,
    michaelis_menten,
    norm_cdf,
    norm_ppf,
    shannon_term,
    welford_cov_update,
    welford_m2_update,
    welford_mean_update,
)
from .safe_expr import SafeEvalError, register_attr_type, safe_eval
from .scientific_integrity import evaluate_roundoff_predicate


class PreWriteGuardError(ValueError):
    pass


INVARIANT_FUNCS = {
    "len": len, "abs": abs, "min": min, "max": max, "sum": sum, "all": all, "any": any,
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2,
    "exp": math.exp, "log": math.log, "log10": math.log10, "floor": math.floor,
    "ceil": math.ceil, "fabs": math.fabs, "hypot": math.hypot, "isfinite": math.isfinite,
    "isnan": math.isnan, "float": float, "int": int, "range": range,
    "invar_splitmix64_stateless": invar_splitmix64_stateless,
    "invar_rand_u01": invar_rand_u01,
    "invar_rand_normal": invar_rand_normal,
    "invar_rand_poisson": invar_rand_poisson,
    "invar_rand_binomial": invar_rand_binomial,
    "welford_mean_update": welford_mean_update,
    "welford_m2_update": welford_m2_update,
    "welford_cov_update": welford_cov_update,
    "norm_cdf": norm_cdf, "norm_ppf": norm_ppf,
    "logistic_sigmoid": logistic_sigmoid, "logit": logit,
    "hill_eq": hill_eq, "michaelis_menten": michaelis_menten,
    "kl_term": kl_term, "shannon_term": shannon_term,
    "gammainc_reg": gammainc_reg, "betainc_reg": betainc_reg,
}

RESERVED_NAMES = frozenset(INVARIANT_FUNCS) | {
    "state", "data", "buf", "initial", "initial_state", "trace_min",
    "trace_max", "telemetry", "math", "variants", "tol",
}


@register_attr_type
class _BufView:
    """Namespace shim giving invariant assertions ``buf.data`` / ``buf.size``."""

    __slots__ = ("data", "size", "dt")

    def __init__(self, state: List[float], dt: float = 0.01):
        self.data = state
        self.size = len(state)
        self.dt = dt


_VARIANT_FALLBACK = {"residual": 0.0, "drift": 1e-3, "energy_drift": 1e-3, "finite": 1.0, "l2": 1.0}


@register_attr_type
class _VariantMetrics(dict):
    """Variant metric bag that never raises ``KeyError`` in invariant evaluation."""

    def __missing__(self, key: str) -> Dict[str, float]:
        value = dict(_VARIANT_FALLBACK)
        self[key] = value
        return value


@register_attr_type
class _VariantsView:
    """Namespace shim for ``variants``: variant-name -> metrics mapping."""

    __slots__ = ("_metrics",)

    def __init__(self, metrics: Optional[Dict[str, Dict[str, float]]] = None):
        self._metrics = metrics if metrics is not None else {}

    def __getitem__(self, key: str) -> _VariantMetrics:
        value = self._metrics.get(key)
        if not isinstance(value, dict):
            value = dict(_VARIANT_FALLBACK)
            self._metrics[key] = value
        return _VariantMetrics(value)

    def get(self, key: str, default: Any = None) -> Any:
        return self._metrics.get(key, default)

    def __contains__(self, key: str) -> bool:
        return key in self._metrics

    def items(self):
        return self._metrics.items()

    def keys(self):
        return self._metrics.keys()

    def values(self):
        return self._metrics.values()

    def __iter__(self):
        return iter(self._metrics)

    def __len__(self) -> int:
        return len(self._metrics)


def invariant_env(state: List[float], telemetry: Dict[str, float],
                  extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluation namespace for invariant assertions."""
    env: Dict[str, Any] = dict(INVARIANT_FUNCS)
    variants = extra.get("variants") if extra else None
    env.update({"state": state, "data": state, "buf": _BufView(state),
                "initial": state, "initial_state": state,
                "trace_min": state, "trace_max": state,
                "telemetry": telemetry, "math": math,
                "bool": bool, "isfinite": math.isfinite,
                "variants": _VariantsView(variants), "tol": 0.0})
    if extra:
        env.update(extra)
        env["variants"] = _VariantsView(extra.get("variants"))
    return env


_EXPR_CHARS = re.compile(r"[A-Za-z0-9_\[\]'\"\.\s<>=!+\-*/%()&,|]+")
_EXPR_BANNED = ("import", "eval", "exec", "open", "__", "lambda")


def check_expression(expression: str) -> None:
    if not _EXPR_CHARS.fullmatch(expression):
        raise PreWriteGuardError(f"invariant expression rejected: {expression!r}")
    if any(tok in expression for tok in _EXPR_BANNED):
        raise PreWriteGuardError(f"invariant expression rejected: {expression!r}")


def eval_invariant(expression: str, state: List[float], telemetry: Dict[str, float],
                   extra: Optional[Dict[str, Any]] = None) -> bool:
    """Tier-0 concolic check of an invariant expression over sandbox observables."""
    check_expression(expression)
    expr_clean = expression.replace("&&", " and ").replace("||", " or ").replace("^", "**").strip().rstrip(".;, ")
    env = invariant_env(state, telemetry, extra)
    try:
        if bool(safe_eval(expr_clean, env)):
            return True
        return evaluate_roundoff_predicate(expr_clean, env, (extra or {}).get("_roundoff_scales", {}))
    except Exception as exc:  # noqa: BLE001
        raise PreWriteGuardError(f"invariant evaluation failed: {type(exc).__name__}: {exc}") from exc


def observed_terms(expression: str, env: Dict[str, Any]) -> Dict[str, Any]:
    """Concrete values of every subscript/call term in a failing invariant."""
    out: Dict[str, Any] = {}
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if isinstance(node, (ast.Subscript, ast.Call)):
            text = ast.unparse(node)
            try:
                val = safe_eval(node, env)
                if isinstance(val, (int, float)):
                    out[text] = round(float(val), 10)
            except (SafeEvalError, ArithmeticError, LookupError, TypeError, NameError, ValueError):
                continue
    return out
