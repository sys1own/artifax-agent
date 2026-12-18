"""Shared fixtures for the minimal-core / sampler / typed-repair tests (zero LLM calls)."""
from __future__ import annotations

import copy
from typing import Any

from hypo_verify.llm.structured import StructuredResult

TINY_PROMPT = "q(0) = 3.0 mM decays with k_rate = 0.1 1/s over t in [0, 5] s. Claim: q stays at least 1.0 mM."


def q(name, unit, role, value="", low="", high="", sign="unspecified", origin="user_explicit", dist="", desc=""):
    return dict(name=name, description=desc or name, unit=unit, role=role, value_expr=value, domain_low=low,
                domain_high=high, sign=sign, distribution=dist, origin=origin)


def tiny_core(**over: Any) -> dict[str, Any]:
    base = dict(
        schema_version="invar.intent_core.v2", feasibility_verdict="OPTIMAL_DIRECT", question_kind="UNIVERSAL",
        scientific_domain="PHYSICS_THERMO", problem_summary="decay", independent_var="t", horizon_low="0",
        horizon_high="5", archetype_hint="ODE_PDE",
        quantities=[q("t", "s", "independent_var", "0"), q("q", "mM", "state", "3.0", sign="nonnegative"),
                    q("k_rate", "1/s", "parameter", "0.1", sign="positive")],
        equations=[dict(name="decay", form="ode", lhs="d(q)/dt", rhs="-k_rate * q", solve_for="", guard="",
                        origin="user_explicit")],
        functionals=[dict(name="q_min", op="min", target="q", window_low="", window_high="", box=[], level="")],
        claims=[dict(name="claim_1", role="HYPOTHESIS_CLAIM", lhs="q_min", op=">=", rhs="1.0",
                     quantifier="forall_domain", time_scope="always", claim_unit="mM", config_key="none",
                     source_quote="q stays at least 1.0 mM")],
        families=[], conservation_pools=[], analyses=[], clarification_needed=[])
    base.update(over)
    return copy.deepcopy(base)


def broken_core(bad_name: str = "kk_unknown") -> dict[str, Any]:
    """Compiles with E_UNDEFINED_SYMBOL: the equation uses a name that is neither declared nor a unique alias."""
    c = tiny_core()
    c["equations"][0]["rhs"] = f"-{bad_name} * q"
    return c


def ok(parsed: dict[str, Any] | None = None, *, text: str = "", inp: int = 100, out: int = 50) -> StructuredResult:
    return StructuredResult(ok=True, raw_text=text, parsed=parsed, tier_used="reasoning", input_tokens=inp, output_tokens=out)


def bad(error: str = "invalid json") -> StructuredResult:
    return StructuredResult(ok=False, error=error, tier_used="reasoning", input_tokens=10, output_tokens=5)


class ScriptedCaller:
    """NLCaller double: pops one scripted StructuredResult per call (per stage-prefix) and records every call."""

    def __init__(self, script: dict[str, list[StructuredResult]]) -> None:
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[str] = []

    async def __call__(self, stage: str, messages, schema):
        self.calls.append(stage)
        for prefix in sorted(self.script, key=len, reverse=True):
            if stage.startswith(prefix) and self.script[prefix]:
                return self.script[prefix].pop(0)
        return bad(f"no script for {stage}")
