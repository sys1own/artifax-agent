"""Three notation and bookkeeping slips seen in live full-contract drafts, each settled without a model call.

Zero LLM calls.
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.quote_anchor import reanchor_quote
from hypo_verify.nl.repair2 import DefineSymbol, RewriteEquation, resolve_edit_targets
from hypo_verify.nl.sample import evaluate_payload
from tests.nl.core_fixtures import q
from tests.test_capability_contract import claim, core, eq

LATEX = (r"Is there a stable equilibrium $(x_1^*, x_2^*)$ with $x_1 \in [0.5, 4.0]$ and $x_2 \in [0.5, 4.0]$, "
         r"where $k = x^2$?")


def test_a_quote_that_drops_subscript_and_star_notation_is_anchored_to_the_prompt_text():
    anchored = reanchor_quote(LATEX, "Is there a stable equilibrium (x1*, x2*) with x1 ∈ [0.5, 4.0] and x2 ∈ [0.5, 4.0]")
    assert anchored and anchored in LATEX and anchored.startswith("Is there") and anchored.endswith("[0.5, 4.0]")


@pytest.mark.parametrize("quote", ["x1 ∈ [0.5, 5.0]", "x3 ∈ [0.5, 4.0]", "where k = x2"])
def test_a_changed_number_name_or_power_is_still_not_in_the_prompt(quote):
    assert reanchor_quote(LATEX, quote) is None


QUESTION = "Does there exist a rod with a in [2, 4] m and b in [1, 3] s such that a >= 3 m and b >= 2 s?"


def _two_part_claim(first_unit: str, first_value: str = "3") -> dict:
    """One sentence, split by the model into two `exists` claims in different units."""
    parts = [claim("a", ">=", first_value, QUESTION, first_unit, quantifier="exists_domain", time_scope="none"),
             dict(claim("b", ">=", "2", QUESTION, "s", quantifier="exists_domain", time_scope="none"), name="claim_2")]
    return core(problem_summary="two ranges", archetype_hint="PARAM_SWEEP", claims=parts,
                quantities=[q("a", "m", "sweep_param", "", low="2", high="4"), q("b", "s", "sweep_param", "", low="1", high="3"),
                            q("y", "m", "observable", "")],
                equations=[eq("f", "algebraic_explicit", "y", "a")])


def test_parts_in_their_own_units_rejoin_into_a_claim_that_names_no_unit():
    candidate = evaluate_payload(0, "nl_stage2_core", _two_part_claim("m"), prompt=QUESTION)
    assert candidate.clean, candidate.compile and candidate.compile.diagnostics
    (hypothesis,) = [i for i in candidate.compile.blueprint.intent_items if i.role == "HYPOTHESIS_CLAIM"]
    assert hypothesis.unit == "" and "a >= 3" in hypothesis.predicate_expr and "b >= 2" in hypothesis.predicate_expr


def test_a_part_in_another_unit_than_its_quantity_still_fails_closed():
    candidate = evaluate_payload(0, "nl_stage2_core", _two_part_claim("mm"), prompt=QUESTION)
    assert not candidate.clean


def _compiled_with_d_2():
    prompt = "Does there exist x in [1, 2] m such that d_2 * x >= 1 m, with d_2 = 1.2?"
    payload = core(problem_summary="scaled length", archetype_hint="PARAM_SWEEP",
                   quantities=[q("x", "m", "sweep_param", "", low="1", high="2"), q("d2", "1", "parameter", "1.2"),
                               q("y", "m", "observable", "")],
                   equations=[eq("f", "algebraic_explicit", "y", "d2 * x")],
                   claims=[claim("y", ">=", "1", prompt, "m", quantifier="exists_domain", time_scope="none")])
    candidate = evaluate_payload(0, "nl_stage2_core", payload, prompt=prompt)
    assert candidate.clean, candidate.compile and candidate.compile.diagnostics
    return candidate.compile.blueprint


def test_repair_edits_that_write_d2_use_the_declared_d_2_and_a_redeclaration_is_dropped():
    bp = _compiled_with_d_2()
    assert "d_2" in {s.name for s in bp.symbols}
    edits, _, dropped = resolve_edit_targets(bp, [
        DefineSymbol(name="d2", unit="1", role="parameter", value_expr="1.2"),
        RewriteEquation(target_id=bp.equations[0].id, new_rhs="d2 * x + d2(x)")])
    assert [type(e) for e in edits] == [RewriteEquation] and dropped == ["DefineSymbol: 'd2' is the declared 'd_2'"]
    assert edits[0].new_rhs == "d_2 * x + d2(x)"  # the call is the operator and stays one


@pytest.mark.parametrize("written", ["same as claim_1", "(same quote as claim_1)"])
def test_a_quote_that_points_at_another_claim_takes_that_claims_quote(written):
    payload = _two_part_claim("m")
    payload["claims"][1]["source_quote"] = written
    candidate = evaluate_payload(0, "nl_stage2_core", payload, prompt=QUESTION)
    assert candidate.clean, candidate.compile and candidate.compile.diagnostics


@pytest.mark.parametrize("written", ["same as claim_9", "same as claim_2", "the same as before"])
def test_a_pointer_to_no_quoted_claim_stays_a_drifted_quote(written):
    payload = _two_part_claim("m")
    payload["claims"][1]["source_quote"] = written
    assert not evaluate_payload(0, "nl_stage2_core", payload, prompt=QUESTION).clean
