"""Probability estimands (`prob_exceed`) and contrast claims: exact parsing, strict validation, fail-closed assembly."""
from __future__ import annotations

from fractions import Fraction

import pytest

from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.contrast import ContrastError, ProbabilityEstimand, parse_contrast_claim, plan_contrast
from hypo_verify.nl.core_schema import IntentCore
from tests.audit.authored import claim, core, eq, fn, q

QUOTE = "Does raising the noise raise P(C2 > C1) by at least 0.50?"
NAMES = ["P_hi", "P_lo"]


@pytest.mark.parametrize("text", ["P_hi - P_lo >= 0.5", "P_hi >= P_lo + 0.5", "P_lo + 0.5 <= P_hi", "0.5 <= P_hi - P_lo",
                                  "P_lo - P_hi <= -0.5", "P_hi - P_lo >= 1/2"])
def test_equivalent_spellings_normalise_to_one_exact_contrast(text):
    spec = parse_contrast_claim("c", text, NAMES)
    assert (spec.positive, spec.negative, spec.delta, spec.sense, spec.strict) == ("P_hi", "P_lo", Fraction(1, 2), "ge", False)


def test_strictness_and_single_probability_forms_are_preserved():
    assert parse_contrast_claim("c", "P_hi - P_lo > 0.25", NAMES).strict
    one = parse_contrast_claim("c", "0.25 < P_hi", NAMES)
    assert (one.positive, one.negative, one.delta, one.sense, one.strict) == ("P_hi", None, Fraction(1, 4), "ge", True)
    flipped = parse_contrast_claim("c", "-P_hi >= -0.25", NAMES)
    assert (flipped.delta, flipped.sense) == (Fraction(1, 4), "le")


@pytest.mark.parametrize("text, code", [
    ("P_hi - P_lo >= 1.5", "E_CONTRAST_THRESHOLD_OUT_OF_RANGE"),  # a difference of probabilities lies in [-1, 1]
    ("P_hi >= -0.1", "E_CONTRAST_THRESHOLD_OUT_OF_RANGE"),
    ("P_hi >= x", "E_CONTRAST_MIXED"),  # never mix a probability with a per-draw quantity
    ("P_hi * P_lo >= 0.1", "E_CONTRAST_FORM"),
    ("P_hi - P_lo == 0.5", "E_CONTRAST_FORM"),
    ("2 * P_hi - 2 * P_lo >= 1", "E_CONTRAST_FORM"),  # unit coefficients only: no hidden rescaling of the threshold
    ("P_hi + P_lo >= 1", "E_CONTRAST_FORM"),
    ("P_hi >= 0.1 and P_lo >= 0.1", "E_CONTRAST_FORM"),
])
def test_anything_else_fails_closed_with_a_stable_code(text, code):
    with pytest.raises(ContrastError) as err:
        parse_contrast_claim("c", text, NAMES)
    assert err.value.code == code


def test_indicator_is_exactly_one_iff_target_exceeds_level():
    est = ProbabilityEstimand("P", "C2 - C1", Fraction(0))
    assert est.indicator_expr == "1 - step((0) - (C2 - C1))"
    for target in (-2, -1, 0, 0.5, 1, 3):  # step(x) = 1 iff x >= 0, so the indicator is 1 iff target > level
        step = 1 if (0 - target) >= 0 else 0
        assert (1 - step) == (1 if target > 0 else 0)


def _core(claims, functionals=None):
    qs = [q("C1", "1", "observable"), q("C2", "1", "observable")]
    eqs = [eq("e1", "algebraic_explicit", "C1", "rand_binomial(4, 0.2)"), eq("e2", "algebraic_explicit", "C2", "rand_binomial(4, 0.6)")]
    f = functionals if functionals is not None else [
        dict(fn("P_hi", "prob_exceed", "C2 - C1"), level="0"), dict(fn("P_lo", "prob_exceed", "C1 - C2"), level="0")]
    return IntentCore.model_validate(core(quantities=qs, equations=eqs, functionals=f, claims=claims,
                                          archetype_hint="MONTE_CARLO", question_kind="POLAR"))


def test_plan_collects_estimands_and_the_contrast_claim():
    plan = plan_contrast(_core([claim("P_hi - P_lo", ">=", "0.5", QUOTE, "1", quantifier="point_eval", time_scope="none")]))
    assert [e.name for e in plan.estimands] == ["P_hi", "P_lo"]
    assert plan.estimands[0].level == 0 and plan.contrasts[0].delta == Fraction(1, 2)


def test_a_core_without_probability_estimands_has_no_plan():
    assert plan_contrast(_core([], functionals=[])) is None


@pytest.mark.parametrize("functionals, code", [
    ([dict(fn("P", "prob_exceed", "C2 - C1"), level="")], "E_CONTRAST_LITERAL"),
    ([dict(fn("P", "prob_exceed", "C2 - C1"), level="x")], "E_CONTRAST_LITERAL"),
    ([dict(fn("P", "prob_exceed", ""), level="0")], "E_CONTRAST_TARGET"),
    ([dict(fn("P", "prob_exceed", "C2 - C1", "0", "1"), level="0")], "E_CONTRAST_FORM"),  # no time window on a probability
])
def test_malformed_estimands_are_rejected(functionals, code):
    with pytest.raises(ContrastError) as err:
        plan_contrast(_core([claim("P", ">=", "0.5", QUOTE, "1")], functionals=functionals))
    assert err.value.code == code


def test_an_estimand_named_like_a_quantity_is_rejected_by_the_schema_itself():
    with pytest.raises(ValueError, match="collides with a declared quantity"):
        _core([claim("C1", ">=", "0", QUOTE, "1")], functionals=[dict(fn("C1", "prob_exceed", "C2"), level="0")])


def test_an_estimand_no_claim_compares_is_an_error():
    with pytest.raises(ContrastError) as err:
        plan_contrast(_core([claim("C1", ">=", "0", QUOTE, "1")]))
    assert err.value.code == "E_CONTRAST_NO_CLAIM"


def test_assembly_carries_estimands_as_indicator_observables_and_rewrites_the_claim():
    """A probability is never a per-draw quantity: assembly adds a structural 0/1 observable per estimand and the claim reads those."""
    result = assemble_blueprint(_core([claim("P_hi - P_lo", ">=", "0.5", QUOTE, "1", quantifier="point_eval", time_scope="none")]))
    bp = result.blueprint
    symbols = {s.name: s for s in bp.symbols}
    assert {"IND_P_hi", "IND_P_lo"} <= set(symbols) and "P_hi" not in symbols
    assert symbols["IND_P_hi"].role == "output_metric" and (symbols["IND_P_hi"].domain_low, symbols["IND_P_hi"].domain_high) == ("0", "1")
    rhs = {e.lhs: e.rhs for e in bp.equations}
    assert rhs["IND_P_hi"] == "1 - step((0) - (C2 - C1))" and rhs["IND_P_lo"] == "1 - step((0) - (C1 - C2))"
    assert [c.predicate_expr for c in bp.intent_items if c.role == "HYPOTHESIS_CLAIM"] == ["IND_P_hi - IND_P_lo >= 0.5"]
    assert not any(f.name in ("P_hi", "P_lo") for f in bp.functionals)
    assert "probability_estimands:P_hi,P_lo" in result.notes


def test_a_probability_estimand_outside_a_monte_carlo_model_is_refused():
    bad = _core([claim("P_hi - P_lo", ">=", "0.5", QUOTE, "1")]).model_copy(update={"archetype_hint": "PARAM_SWEEP"})
    with pytest.raises(AssemblyError, match="E_CONTRAST_ARCHETYPE"):
        assemble_blueprint(bad)


def test_assembly_reports_a_malformed_contrast_before_the_unwired_notice():
    with pytest.raises(AssemblyError, match="E_CONTRAST_THRESHOLD_OUT_OF_RANGE"):
        assemble_blueprint(_core([claim("P_hi - P_lo", ">=", "1.5", QUOTE, "1")]))


def test_estimand_indicators_are_accepted_by_the_certified_contrast_and_match_the_strict_inequality():
    """Bridge to the evidence route: the indicator a `prob_exceed` estimand lowers to is a structural 0/1 observable, and the
    exact Clopper-Pearson contrast on it agrees with a direct count of ``C2 > C1`` on the same replicates."""
    from hypo_verify.research.mc_contrast import certify_native_contrast, indicator_counts_from_native
    from tests.test_rand_binomial import _compile, _with

    plan = plan_contrast(_core([claim("P_hi - P_lo", ">=", "0.5", QUOTE, "1", quantifier="point_eval", time_scope="none")]))
    hi, lo = plan.estimands
    arm = lambda p, s0: " + ".join(f"rand_binomial(1, {p}, {s0 + i})" for i in range(8))  # noqa: E731
    quantities = [q(n, "1", "observable") for n in ("C1", "C2", "Ihi", "Ilo", "Gt")]
    equations = [eq("c1", "algebraic_explicit", "C1", arm(0.2, 0)), eq("c2", "algebraic_explicit", "C2", arm(0.8, 50)),
                 eq("ihi", "algebraic_explicit", "Ihi", hi.indicator_expr), eq("ilo", "algebraic_explicit", "Ilo", lo.indicator_expr),
                 eq("gt", "algebraic_explicit", "Gt", "step(C2 - C1 - 0.5)")]  # integer counts: C2 > C1  <=>  C2 - C1 >= 1 > 0.5
    ir = _with(_compile(quantities, equations), 512)
    n, counts = indicator_counts_from_native(ir, ["Ihi", "Ilo", "Gt"])
    assert counts["Ihi"] == counts["Gt"] and counts["Ihi"] > 0.9 * n and counts["Ilo"] < 0.01 * n
    assert certify_native_contrast(ir, "Ihi", "Ilo", 0.5).status == "SEPARATED_ABOVE"
    assert certify_native_contrast(ir, "Ihi", "Ilo", 0.999).status == "SEPARATED_BELOW"


@pytest.mark.parametrize("text", ["(1.0 if x >= 0.0 else 0.0)", "1.0 - (1.0 if x >= 0.0 else 0.0)",
                                  "(1.0 if x >= 0.0 else 0.0) + y", "1 - step(0 - (C2 - C1))"])
def test_a_parenthesised_conditional_normalises(text):
    """`step()` lowers to `(1.0 if c else 0.0)`; the claim-fidelity front end must accept it, or every indicator estimand is rejected
    at preflight with a misleading UNCLOSED_PAREN."""
    from hypo_verify.research.expr_frontend import normalize_expression

    assert normalize_expression(text).ok


def _random_var_core(restating_rhs: str | None):
    qs = [q("C1", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.25)"),
          q("C2", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.5)")]
    eqs = [] if restating_rhs is None else [eq("eq_C1_dist", "algebraic_explicit", "C1", restating_rhs)]
    f = [dict(fn("P_hi", "prob_exceed", "C2 - C1"), level="0"), dict(fn("P_lo", "prob_exceed", "C1 - C2"), level="0")]
    return IntentCore.model_validate(core(quantities=qs, equations=eqs, functionals=f, archetype_hint="MONTE_CARLO", question_kind="POLAR",
                                          claims=[claim("P_hi - P_lo", ">=", "0.5", QUOTE, "1", quantifier="point_eval", time_scope="none")]))


def test_an_equation_restating_a_random_var_distribution_is_absorbed():
    """Live failure: the model declared `Binomial(16, p)` random_vars AND wrote `C = Binomial(16, p)` equations; the parser rejected
    those as 'Unsupported function call Binomial' and repair could not strictly improve."""
    plain = assemble_blueprint(_random_var_core(None))
    restated = assemble_blueprint(_random_var_core("Binomial(16, 0.25)"))
    assert "redundant_distribution_equation:C1" in restated.notes
    assert [(e.lhs, e.rhs) for e in restated.blueprint.equations] == [(e.lhs, e.rhs) for e in plain.blueprint.equations]
    spaced = assemble_blueprint(_random_var_core("Binomial( 16 ,0.25 )"))
    assert "redundant_distribution_equation:C1" in spaced.notes


def test_a_different_definition_of_a_random_var_is_not_absorbed():
    different = assemble_blueprint(_random_var_core("Binomial(16, 0.75)"))
    assert "redundant_distribution_equation:C1" not in different.notes
    assert sum(1 for e in different.blueprint.equations if e.lhs == "C1") == 2  # the conflicting definition stays visible
