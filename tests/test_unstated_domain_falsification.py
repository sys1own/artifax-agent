"""No VERIFIED_FALSIFICATION over a range the prompt never states (docs/audit/unstated_domain_falsification.md).

The claim's domain comes from the intervals the prompt states (`claim_bounds`); the certified box falls back to whatever
the Stage 2 response put in domain_low/high or a global extremum's box. The falsification certifiers refuse when an input's
certified range does not cover its stated one (`CLAIM_DOMAIN_NOT_COVERED`), and the assumed ranges are disclosed.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.research import meaningfulness as m
from tests.audit.authored import claim, core, eq, fn, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result


def _run(prompt: str, quote: str, predicate: str, quantifier: str, expr: str, boxes: dict[str, tuple[str, str]],
         extremum_box: tuple[str, str] | None = None):
    functionals = []
    if extremum_box:
        functionals = [dict(fn("Ytop", "global_max", "y"), box=[dict(symbol="x", low=extremum_box[0], high=extremum_box[1])])]
    response = core(
        scientific_domain="MATHEMATICS", problem_summary="unstated box", archetype_hint="PARAM_SWEEP",
        quantities=[q(n, "1", "sweep_param", low=lo, high=hi, origin="assumed_default") for n, (lo, hi) in boxes.items()]
        + [q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", expr)], functionals=functionals,
        claims=[claim(predicate, "", "", quote, "1", quantifier=quantifier, time_scope="none")])
    return asyncio.run(_run_result(prompt, _core_calls(response)))


def _exists_sum(prompt_model: str):
    """`y = x + z`, the response supplies x in [2, 4] and z in [1, 3]; over unbounded inputs `y >= 9` is satisfiable."""
    quote = "Does there exist (x, z) with y >= 9"
    return _run(f"{prompt_model}. {quote}?", quote, "y >= 9", "exists_domain", "x + z", {"x": ("2", "4"), "z": ("1", "3")})


def _refused_for_domain(result) -> None:
    assert _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"
    assert result.meaningfulness_certificate.falsification_certificate.failure_reason == "CLAIM_DOMAIN_NOT_COVERED"


@pytest.mark.parametrize("model", ["y = x + z", "y = x + z with x in [2, 4]"])
def test_true_existence_claim_is_not_falsified_over_an_invented_box(model):
    _refused_for_domain(_exists_sum(model))


def test_true_universal_claim_is_not_falsified_outside_a_restriction_stated_in_words():
    quote = "For all positive x, y >= 0"
    _refused_for_domain(_run(f"y = x. {quote}.", quote, "y >= 0", "forall_domain", "x", {"x": ("-5", "5")}))


def test_counterexample_inside_the_stated_box_is_still_falsified():
    """The control for the gate."""
    quote = "For all x in [2, 4], y <= 3"
    result = _run(f"y = x. {quote}.", quote, "y <= 3", "forall_domain", "x", {"x": ("2", "4")})
    assert _result_verdict(result) == "VERIFIED_FALSIFICATION"


def test_true_claim_is_not_falsified_through_a_narrowed_extremum_box():
    """`y <= max of y` is true by definition. With the response maximising over [0, 2] instead of the stated [0, 10] the
    extremum is 16, x = 5 gives y = 25, and no swept input is left uncovered to show it."""
    quote = "For every x in [0, 10], y <= Ytop"
    result = _run(f"y = x*(10 - x) and Ytop is the maximum of y. {quote}.", quote, "y <= Ytop", "forall_domain",
                  "x*(10 - x)", {"x": ("0", "10")}, extremum_box=("0", "2"))
    _refused_for_domain(result)
    assert any(e.symbol_or_field == "x" and "extremum" in e.rationale for e in result.blueprint.assumptions_ledger)


def test_an_assumed_range_is_disclosed_on_the_ledgers_and_the_report():
    result = _exists_sum("y = x + z")
    anchor = result.meaningfulness_certificate.ihcg_anchor
    for ledger in (result.blueprint.assumptions_ledger, anchor.assumptions_ledger):
        assert {e.symbol_or_field: e.value_or_expr for e in ledger} == {"x": "[2.0, 4.0]", "z": "[1.0, 3.0]"}
    assert "Assumed range: the prompt does not state it" in result.report


def _graph(claim_bounds, *, quantifier="EXISTS", archetype="PARAM_SWEEP", **over):
    text = "y >= 9.0"
    roles = (("x", "CONTROL_PARAM"), ("z", "CONTROL_PARAM"), ("y", "DERIVED_OBSERVABLE"))
    evidence = dict(
        slots=[dict(slot_idx=i, symbol=s, si_dim=[0] * 7, role=role) for i, (s, role) in enumerate(roles)],
        equations={"y": dict(kind="ALGEBRAIC", expression="x + z", si_dim=[0] * 7)}, environmental_assumptions=[],
        obligations=[dict(id="o1", expression=text, obligation_class="HYPOTHESIS_TARGET", prompt_quote=text,
                          prompt_span=[0, len(text)], provenance=dict(origin="USER_PROMPT", span=[0, len(text)], quote=text))],
        quantifier_mode=quantifier, mechanism_parameters=[], control_values={}, **over)
    if claim_bounds is not None:
        evidence["claim_bounds"] = claim_bounds
    return m.IhcgCompiler().compile_from_prompt(text, evidence, {"x": [2.0, 4.0], "z": [1.0, 3.0], "y": [3.0, 7.0]}, archetype)


@pytest.mark.parametrize("claim_bounds, uncovered", [
    (None, ()),                                                      # legacy unsplit graph: Omega is the claim box
    ({}, ("x", "z")),
    ({"x": [2.0, 4.0]}, ("z",)),
    ({"x": [2.0, 4.0], "z": [1.0, 3.0]}, ()),
    ({"x": [2.5, 3.0], "z": [1.0, 3.0]}, ()),                        # certified range is wider than the claim's
    ({"x": [2.0, 4.0], "z": [0.0, 3.0]}, ("z",)),                    # certified range misses part of the claim's
])
def test_which_inputs_are_uncovered(claim_bounds, uncovered):
    assert _graph(claim_bounds).uncovered_claim_inputs() == uncovered


def test_clock_and_folded_inputs():
    assert _graph({"x": [2.0, 4.0]}, archetype="ODE_PDE", clock_symbols=["z"]).uncovered_claim_inputs() == ()
    assert _graph({"x": [2.0, 4.0], "z": [1.0, 3.0]}, unstated_claim_inputs=["w"]).uncovered_claim_inputs() == ("w",)
    with pytest.raises(ValueError, match="clock_symbols"):
        _graph({}, clock_symbols=["z"])  # a static model has no clock to exempt
