"""A claim on a piecewise formula is sealed as the user's claim; only a matching 1/0 indicator claim becomes its condition.

Zero LLM calls: the forms are authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.research import nl_plan
from tests.test_capability_contract import _core_calls, _run_result, claim, core, eq, q


def _run(monkeypatch, formula: str, comparator: str, threshold: str, *, high: str = "1"):
    """Run ``y = formula`` of ``z = 2 * x`` over a box and return the result with the sealed obligation expressions."""
    sealed: list[str] = []
    lower = nl_plan.sciir_to_research_blueprint

    def spy(*args, **kwargs):
        blueprint = lower(*args, **kwargs)
        sealed.extend(o["expression"] for o in blueprint["ihcg_evidence"]["evidence"]["obligations"])
        return blueprint

    monkeypatch.setattr(nl_plan, "sciir_to_research_blueprint", spy)
    quote = f"For every x in [0, {high}] with y {comparator} {threshold}"
    form = core(
        scientific_domain="MATHEMATICS", problem_summary="piecewise", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", "", low="0", high=high), q("z", "1", "observable"), q("y", "1", "observable")],
        equations=[eq("g", "algebraic_explicit", "z", "2 * x"), eq("f", "algebraic_explicit", "y", formula)],
        claims=[claim(f"y {comparator} {threshold}", "", "", quote, "1", quantifier="forall_domain", time_scope="none")])
    result = asyncio.run(_run_result(f"Let z = 2 * x and y = {formula}. {quote}?", _core_calls(form)))
    return result, sealed


@pytest.mark.serial
@pytest.mark.parametrize("formula, comparator, threshold, expected", [
    # a 1/0 indicator, claimed where it holds at 1 and fails at 0
    ("if(z >= 3, 1, 0)", ">=", "1", "z >= 3.0"),
    ("if(z >= 3, 1, 0)", ">", "0.5", "z >= 3.0"),
    # the indicator claimed in any other sense
    ("if(z >= 3, 1, 0)", "<=", "0", "y <= 0.0"),
    ("if(z >= 3, 1, 0)", ">=", "0", "y >= 0.0"),
    ("if(z >= 3, 0, 1)", ">=", "1", "y >= 1.0"),
    # not an indicator
    ("if(z >= 3, 10, 5)", ">=", "3", "y >= 3.0"),
    ("if(z >= 3, 10, 5)", "<=", "3", "y <= 3.0"),
    ("if(z >= 3, 2, 0)", ">=", "1", "y >= 1.0"),
    ("if(z >= 1 and z <= 2, 1, 0)", ">=", "1", "y >= 1.0"),   # nested: the outer condition alone drops a requirement
])
def test_only_a_matching_indicator_claim_becomes_its_condition(monkeypatch, formula, comparator, threshold, expected):
    _, sealed = _run(monkeypatch, formula, comparator, threshold)
    assert sealed and set(sealed) == {expected}, sealed


# z stays below 3 on [0, 1], so y = 5 everywhere and the claim is true; sealing "z >= 3" falsified it.
@pytest.mark.serial
def test_a_true_claim_on_a_piecewise_formula_is_not_falsified_through_its_condition(monkeypatch):
    result, _ = _run(monkeypatch, "if(z >= 3, 10, 5)", ">=", "3")
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED", result


# z stays below 1 on [0, 0.25], so the indicator is 0 everywhere and the claim is false.
@pytest.mark.serial
def test_a_false_indicator_claim_is_still_falsified(monkeypatch):
    result, sealed = _run(monkeypatch, "if(z >= 1, 1, 0)", ">=", "1", high="0.25")
    assert set(sealed) == {"z >= 1.0"}, sealed
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION", result
