"""Authoring tool for deterministic (non-live) audit fixtures.

An authored fixture is a hand-written `IntentCore` response for a corpus prompt. It is replayed through the real compiler
and pipeline with zero tokens, so it proves a capability end to end (compile -> seal -> execute -> verdict) without making
any claim about how a live model behaves; its `origin` is therefore always "authored".

    python -m tests.audit.authored            # regenerate every authored fixture (recorded verdicts included)
"""
from __future__ import annotations

import asyncio
import copy
import os
import sys
from typing import Any
from unittest import mock

from tests.audit.harness import ReplayCaller, corpus_by_id, run_one, save_fixture


def q(name: str, unit: str, role: str, value: str = "", low: str = "", high: str = "", sign: str = "unspecified",
      origin: str = "user_explicit", dist: str = "") -> dict[str, Any]:
    return dict(name=name, description=name, unit=unit, role=role, value_expr=value, domain_low=low, domain_high=high,
                sign=sign, distribution=dist, origin=origin)


def eq(name: str, form: str, lhs: str, rhs: str, solve_for: str = "", guard: str = "") -> dict[str, Any]:
    return dict(name=name, form=form, lhs=lhs, rhs=rhs, solve_for=solve_for, guard=guard, origin="user_explicit")


def fn(name: str, op: str, target: str, lo: str = "", hi: str = "") -> dict[str, Any]:
    return dict(name=name, op=op, target=target, window_low=lo, window_high=hi, box=[], level="")


def claim(lhs: str, op: str, rhs: str, quote: str, unit: str, quantifier: str = "forall_domain",
          time_scope: str = "always", role: str = "HYPOTHESIS_CLAIM") -> dict[str, Any]:
    return dict(name="claim_1", role=role, lhs=lhs, op=op, rhs=rhs, quantifier=quantifier, time_scope=time_scope,
                claim_unit=unit, config_key="none", source_quote=quote)


def core(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        schema_version="invar.intent_core.v2", feasibility_verdict="OPTIMAL_DIRECT", question_kind="UNIVERSAL",
        scientific_domain="PHYSICS_THERMO", problem_summary="authored", independent_var="", horizon_low="", horizon_high="",
        archetype_hint="", quantities=[], equations=[], functionals=[], claims=[], families=[], conservation_pools=[],
        analyses=[], clarification_needed=[])
    base.update(over)
    return copy.deepcopy(base)


def _call(stage: str, parsed: dict[str, Any] | None, text: str = "") -> dict[str, Any]:
    return dict(stage=stage, ok=True, raw_text=text, parsed=parsed, error="", refused=False, refusal_reason="",
                tier_used="authored", input_tokens=0, output_tokens=0, finish_reason=None)


def author(item_id: str, response: dict[str, Any], draw: int = 0) -> dict[str, Any]:
    """Replay `response` as the Stage-2 core answer for corpus prompt `item_id` and persist the fixture."""
    item = corpus_by_id()[item_id]
    calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", response)]
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3"}):
        rec = asyncio.run(run_one(item, ReplayCaller({"calls": calls}), draw=draw, mode="replay", downstream=True))
    save_fixture(item, draw, calls, rec, origin="authored", stage2_mode="core")
    return dict(id=item_id, outcome=rec.outcome, reason=rec.reason, downstream=rec.downstream, summary=rec.summary)


def authored_responses() -> dict[str, dict[str, Any]]:
    from tests.audit.authored_cores import RESPONSES
    return RESPONSES


def main(argv: list[str]) -> int:
    only = set(argv)
    for item_id, resp in authored_responses().items():
        if only and item_id not in only:
            continue
        print(author(item_id, resp))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
