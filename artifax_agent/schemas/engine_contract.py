"""Single source of truth for what the engine will accept at INIT_LOCK (Layer 0, pure data, pydantic only).

The Planner prompt, the web capability snapshot, the lock pipeline and the form projection all read these constants and this
model instead of keeping their own hand-written copies. The data is *derived* (not hand-written) by
`composition.engine_contract_build.build_engine_contract` from the live capability manifest and function registry.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["RESERVED_SYMBOLS", "MAX_SYMBOL_LENGTH", "CLAIM_SYMBOL_MAX", "DIVISOR_FLOOR", "MAX_PROBES", "TOO_MANY_SLOTS", "COMPARATORS",
           "UnsupportedClass", "ContractLimits", "EngineContract", "contract_digest_of", "swept_long_symbols",
           "display_symbols", "with_user_symbols"]

#: identifiers the verifier reserves (independent time axis, circle constant); the one definition for lock + projection
RESERVED_SYMBOLS: frozenset[str] = frozenset({"t", "pi"})
# a reserved name the lock renamed (`t` -> `t_var`, `t_var2`), as written in text or in a formula (`t\_var`, `t_{var}`)
_RENAMED_RE = re.compile(r"(?<![A-Za-z0-9_\\])(?P<base>t|pi)(?:\\?_var\d*|_\{\s*(?:\\(?:text|mathrm|mathit)\{\s*)?var\d*\s*\}?\s*\})"
                         r"(?![A-Za-z0-9_])")


def with_user_symbols(text: str, stated: str = "") -> str:
    """Display only: show a renamed reserved symbol as the one the user wrote. Sealed records keep the locked name.
    A name the user typed themselves (in `stated`) is theirs and stays."""
    def shown(match: re.Match[str]) -> str:
        written = match.group(0)
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(written)}(?![A-Za-z0-9_])", stated):
            return written
        return match.group("base")
    return _RENAMED_RE.sub(shown, text or "")


def display_symbols(names: Any, stated: str = "") -> dict[str, str]:
    """{locked name: the user's symbol} for those of `names` that are renamed reserved symbols."""
    return {n: shown for n in sorted(set(names)) if (shown := with_user_symbols(n, stated)) != n
            and _RENAMED_RE.fullmatch(n)}


#: `LockedConstantAnnotation.symbol` pattern `^[A-Za-z][A-Za-z0-9_]{0,31}$`
MAX_SYMBOL_LENGTH = 32
# The longest identifier the frozen verifier reads in a claim (hypo_verify/research/claim_ledger.py). Its envelope accepts
# MAX_SYMBOL_LENGTH characters, but a longer swept name is later refused as SIGNIFICANCE_UNCERTIFIED on any law.
CLAIM_SYMBOL_MAX = 25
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


def swept_long_symbols(draft: Any, limit: int) -> set[str]:
    """Names longer than `limit` that a verifier claim has to sweep: design variables, and derived quantities another
    expression takes as an input. Constants and terminal outputs are never swept, so they keep the envelope's own limit."""
    expressions = [(e.lhs_expr.strip(), e.rhs_expr) for e in draft.governing_equations]
    expressions += [(str(x.metric_port).rsplit(".", 1)[-1], x.definition_expr)
                    for x in (*draft.objectives, *draft.constraints) if x.definition_expr]
    expressions += [(None, k.rhs_expr) for k in draft.constraints if k.rhs_expr]
    used: set[str] = set()
    for defined, text in expressions:
        used |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text or "")) - {defined}
    derived = {name for name, _ in expressions if name and name.isidentifier()}
    return {n for n in {d.name for d in draft.design_variables} | (derived & used) if len(n) > limit}
