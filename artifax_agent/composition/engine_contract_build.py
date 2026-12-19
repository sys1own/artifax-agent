"""Derive the `EngineContract` from the live Falsum capability manifest and registries (Layer 2, zero LLM)."""
from __future__ import annotations

from functools import lru_cache

from hypo_verify.ir.capabilities import UNSUPPORTED_CLASSES, get_manifest
from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS, FUNCTION_REGISTRY

from ..schemas.engine_contract import RESERVED_SYMBOLS, EngineContract, UnsupportedClass, contract_digest_of
from ..sim.lowering import INTRINSICS
from .rhs_expr import RHS_FUNCTIONS

__all__ = ["supported_function_names", "build_engine_contract", "UNIT_GRAMMAR", "UNIT_EXAMPLES"]

UNIT_GRAMMAR = ("SI base symbols (m, kg, s, K, A, mol, cd) and coherent derived ones (N, Pa, J, W, V, Hz), products with '*', "
                "quotients with '/', integer or exact rational exponents with '^' (m^2, kg^(1/2)), parentheses, and '1' for "
                "dimensionless; no prefixes other than coherent SI")
UNIT_EXAMPLES = ("1", "m", "kg", "s", "K", "W", "N", "Pa", "m^2", "W/(m^2*K)", "kg/m^3")


def supported_function_names() -> frozenset[str]:
    """Names the verifier accepts inside an expression, live from the capability manifest and the registry."""
    names = set(get_manifest().functions) | set(RHS_FUNCTIONS)
    names |= {n for n, s in FUNCTION_REGISTRY.items() if getattr(s, "formal_supported", False) and not s.is_stochastic}
    return frozenset(names)


@lru_cache(maxsize=1)
def build_engine_contract() -> EngineContract:
    unsupported = tuple(
        UnsupportedClass(class_id=u.class_id, title=u.title, example=" ".join(str(u.triggers).split())[:200])
        for u in UNSUPPORTED_CLASSES)
    # the Planner may only name functions every consumer accepts: the simulator intrinsics that the verifier also supports
    # (equal sets today; `RHS_FUNCTIONS`, the constraint-rhs evaluator, is a subset of both)
    functions = tuple(sorted(set(INTRINSICS) & supported_function_names()))
    c = EngineContract(functions=functions, constants=tuple(sorted(BUILTIN_CONSTANTS)),
                       reserved_symbols=tuple(sorted(RESERVED_SYMBOLS)), unit_grammar=UNIT_GRAMMAR,
                       unit_examples=UNIT_EXAMPLES, unsupported_classes=unsupported)
    return c.model_copy(update={"contract_digest": contract_digest_of(c.model_dump(mode="json"))})
