"""A comparison claim must not read a quantity that depends on a random draw (P1-8 / P1-7). Zero LLM calls.

A per-draw obligation over a sampled quantity would be judged on ONE replicate. `assemble_blueprint` refuses it with a typed,
repairable message, whether the 0/1 indicators are hand-written or estimand-derived; a probability is stated with `prob_exceed`.
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.contrast import claim_reads_sampled_quantity, sampled_names
from hypo_verify.nl.core_schema import IntentCore
from tests.audit.authored import claim, core, eq, q
from tests.test_rand_binomial import _comparator_arm


def _assemble(quantities, equations, claims, functionals=(), archetype="MONTE_CARLO"):
    return assemble_blueprint(IntentCore.model_validate(core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="sampled", archetype_hint=archetype, question_kind="POLAR",
        quantities=quantities, equations=equations, functionals=list(functionals), claims=claims)))


def test_sampled_names_propagate_through_definitions_to_a_fixed_point():
    eqs = [("C", "rand_binomial(4, 0.5, 1)"), ("I", "1 - step(0 - C)"), ("G", "I - J"), ("K", "2 * a"), ("L", "K + 1")]
    assert sampled_names(eqs) == {"C", "I", "G"}
    assert sampled_names([("A", "x"), ("B", "A + 1")], seeds={"x"}) == {"x", "A", "B"}  # a declared random variable seeds the closure


def test_the_hand_written_indicator_claim_is_refused_with_a_typed_message():
    qs = [q(n, "1", "observable", "", low="0", high="16") for n in ("C1", "C2")] + [q(n, "1", "observable", "", low="0", high="1") for n in ("Ihi", "Ilo", "Gap")]
    eqs = [eq("c1", "algebraic_explicit", "C1", _comparator_arm(0.02, 0)), eq("c2", "algebraic_explicit", "C2", _comparator_arm(0.20, 100)),
           eq("ihi", "algebraic_explicit", "Ihi", "1 - step(0 - (C2 - C1))"), eq("ilo", "algebraic_explicit", "Ilo", "1 - step(0 - (C1 - C2))"),
           eq("gap", "algebraic_explicit", "Gap", "Ihi - Ilo")]
    with pytest.raises(AssemblyError, match="E_CLAIM_OVER_SAMPLED_QUANTITY") as exc:
        _assemble(qs, eqs, [claim("Gap", ">=", "0.5", "probability rises by at least 0.5", "1", quantifier="point_eval", time_scope="none")])
    assert len(" ".join(str(exc.value).split())) < 300  # the whole instruction survives the 300-character re-ask cut


def test_a_random_variable_claim_is_refused():
    with pytest.raises(AssemblyError, match="E_CLAIM_OVER_SAMPLED_QUANTITY"):
        _assemble([q("C", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.25)")], [],
                  [claim("C >= 5", "", "", "the count is at least 5", "1", quantifier="point_eval", time_scope="none")])


@pytest.mark.parametrize("predicate, expected", [
    ("IND_P_hi - IND_P_lo >= 0.5", []),                     # a pure probability-estimand claim is certified statistically
    ("IND_P_hi - Gap >= 0.5", ["Gap", "IND_P_hi"]),                      # mixing an indicator with a per-draw quantity is not
    ("a >= 1", []),                                           # a fixed input is not sampled
    ("a + C >= 1", ["C"]),
])
def test_claim_reads_sampled_quantity(predicate, expected):
    assert claim_reads_sampled_quantity(predicate, {"C", "Gap", "IND_P_hi", "IND_P_lo"}) == expected


def test_false_positive_controls_a_fixed_input_claim_in_a_sampling_model_and_a_pure_estimand_claim_still_assemble():
    qs = [q("a", "1", "parameter", "2"), q("C1", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.25)"),
          q("C2", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.5)")]
    f = [dict(__import__("tests.audit.authored", fromlist=["fn"]).fn("P_hi", "prob_exceed", "C2 - C1"), level="0"),
         dict(__import__("tests.audit.authored", fromlist=["fn"]).fn("P_lo", "prob_exceed", "C1 - C2"), level="0")]
    _assemble(qs, [], [claim("P_hi - P_lo", ">=", "0.5", "the probability rises by at least 0.5", "1", quantifier="point_eval", time_scope="none")], f)
    _assemble(qs, [], [claim("a", ">=", "1", "the input a is at least 1", "1", quantifier="point_eval", time_scope="none")])


def test_a_deterministic_model_is_never_affected():
    _assemble([q("a", "1", "parameter", "2"), q("y", "1", "observable", "")], [eq("e", "algebraic_explicit", "y", "a * 3")],
              [claim("y", ">=", "1", "y is at least 1", "1", quantifier="point_eval", time_scope="none")], archetype="ALGEBRAIC_CLOSURE")
