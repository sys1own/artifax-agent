"""Layer-5 expression parsing facade for interactive orchestration surfaces (zero LLM).

The authoritative grammar and lowering remain in `composition.rhs_expr`; this facade keeps web/control callers from
coupling directly to the deterministic composition package while preserving exactly the same fail-closed parser.
"""
from __future__ import annotations

from typing import Any

from ..composition.rhs_expr import canonical_expr_key, eval_rhs_ast, parse_rhs, rhs_ast, rhs_symbols

__all__ = [
    "parse_orchestration_rhs",
    "orchestration_rhs_symbols",
    "canonical_orchestration_rhs_key",
    "eval_orchestration_rhs",
    "orchestration_rhs_node",
    "eval_orchestration_node",
]


def parse_orchestration_rhs(expr: str) -> Any:
    return parse_rhs(expr)


def orchestration_rhs_symbols(expr: str) -> frozenset[str]:
    return rhs_symbols(expr)


def canonical_orchestration_rhs_key(expr: str) -> str:
    return canonical_expr_key(rhs_ast(expr))


def eval_orchestration_rhs(expr: str, env: dict[str, float]) -> float:
    return eval_rhs_ast(rhs_ast(expr), env)


def orchestration_rhs_node(expr: str) -> dict[str, Any]:
    """The validated AST of one expression, so a caller that evaluates it many times parses it once."""
    return rhs_ast(expr)


def eval_orchestration_node(node: dict[str, Any], env: dict[str, float]) -> float:
    return eval_rhs_ast(node, env)
