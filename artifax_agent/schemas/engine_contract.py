"""Single source of truth for what the engine will accept at INIT_LOCK (Layer 0, pure data, pydantic only).

The Planner prompt, the web capability snapshot, the lock pipeline and the form projection all read these constants and this
model instead of keeping their own hand-written copies. The data is *derived* (not hand-written) by
`composition.engine_contract_build.build_engine_contract` from the live capability manifest and function registry.
"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["RESERVED_SYMBOLS", "MAX_SYMBOL_LENGTH", "DIVISOR_FLOOR", "MAX_PROBES", "TOO_MANY_SLOTS", "COMPARATORS",
           "UnsupportedClass", "ContractLimits", "EngineContract", "contract_digest_of"]

#: identifiers the verifier reserves (independent time axis, circle constant); the one definition for lock + projection
RESERVED_SYMBOLS: frozenset[str] = frozenset({"t", "pi"})
#: `LockedConstantAnnotation.symbol` pattern `^[A-Za-z][A-Za-z0-9_]{0,31}$`
MAX_SYMBOL_LENGTH = 32
#: the verifier's totalized-division floor (hypo_verify.research.meaningfulness._native_equation_domain_valid)
DIVISOR_FLOOR = 1e-12
#: zero-LLM domain probe size shared by the lock and the planner preflight
MAX_PROBES = 4096
#: one component may carry at most this many symbols / terms (the Mode B projection refuses larger ones)
TOO_MANY_SLOTS = 20
COMPARATORS: tuple[str, ...] = ("<=", ">=", "<", ">")


class UnsupportedClass(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    class_id: str
    title: str
    example: str = Field(..., max_length=200)


class ContractLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    max_design_variables: int = 64
    max_constraints: int = 64
    max_symbols_per_component: int = TOO_MANY_SLOTS
    domain_probe_points: int = MAX_PROBES
    directive_chars: int = 8000


class EngineContract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.engine_contract.v1"] = "artifax.engine_contract.v1"
    functions: tuple[str, ...]
    constants: tuple[str, ...]
    reserved_symbols: tuple[str, ...]
    comparators: tuple[str, ...] = COMPARATORS
    unit_grammar: str
    unit_examples: tuple[str, ...]
    max_symbol_length: int = MAX_SYMBOL_LENGTH
    divisor_floor: float = DIVISOR_FLOOR
    unsupported_classes: tuple[UnsupportedClass, ...]
    limits: ContractLimits = ContractLimits()
    contract_digest: str = Field("", pattern=r"^[0-9a-f]{0,32}$")


def contract_digest_of(payload: dict) -> str:
    """blake2b-16 (hex) of the canonical JSON of the contract body (the digest field itself excluded)."""
    body = {k: v for k, v in payload.items() if k != "contract_digest"}
    return hashlib.blake2b(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"),
                           digest_size=16).hexdigest()
