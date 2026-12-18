"""Replicate runner for probability-contrast claims (P1-7 item 2, piece 2): verdicts against exactly known probabilities. Zero LLM."""
from __future__ import annotations

import json
import math
from fractions import Fraction

import pytest

from hypo_verify.nl.contrast import ContrastPlan, ContrastSpec, ProbabilityEstimand, indicator_equations, indicator_symbol
from hypo_verify.research.mc_contrast import ContrastError
from hypo_verify.research.mc_replicates import BOUNDARY_SLACK, _decide, run_contrast_claims
from tests.audit.authored import eq, q
from tests.test_rand_binomial import _compile


def _tail(n: int, p: float, k: int) -> float:
    """Exact P(Binomial(n, p) > k)."""
    return sum(math.comb(n, j) * p**j * (1 - p) ** (n - j) for j in range(k + 1, n + 1))


PA, PB = _tail(8, 0.5, 3), _tail(8, 0.1, 3)  # P(X > 3) with X ~ Bin(8, .5);  P(Y > 3) with Y ~ Bin(8, .1)
TRUE_DIFF = PA - PB


def _plan(*claims: ContrastSpec) -> ContrastPlan:
    return ContrastPlan((ProbabilityEstimand("Pa", "X", Fraction(3)), ProbabilityEstimand("Pb", "Y", Fraction(3))), tuple(claims))


def _model(plan: ContrastPlan) -> str:
    quantities = [q("X", "1", "observable", "", low="0", high="8"), q("Y", "1", "observable", "", low="0", high="8")]
    equations = [eq("x", "algebraic_explicit", "X", "rand_binomial(8, 0.5, 1)"), eq("y", "algebraic_explicit", "Y", "rand_binomial(8, 0.1, 2)")]
    for sym, expr in indicator_equations(plan):
        quantities.append(q(sym, "1", "observable", "", low="0", high="1"))
        equations.append(eq(sym.lower(), "algebraic_explicit", sym, expr))
    return json.dumps(_compile(quantities, equations))


def _spec(delta, *, sense="ge", strict=False, neg="Pb", name="c") -> ContrastSpec:
    return ContrastSpec(name, "Pa", neg, Fraction(delta).limit_denominator(10**9), sense, strict)


def test_the_estimand_probabilities_are_what_the_test_assumes():
    assert PA == pytest.approx(0.63671875, abs=1e-12) and 0.004 < PB < 0.006


@pytest.mark.parametrize("delta, expected", [("0.5", "SUPPORTED"), ("0.7", "REFUTED")])
def test_a_clearly_true_claim_is_supported_and_a_clearly_false_one_refuted(delta, expected):
    plan = _plan(_spec(delta))
    [cert] = run_contrast_claims(_model(plan), plan, base_seed=11)
    assert cert.verdict == expected
    assert cert.lo <= TRUE_DIFF <= cert.hi  # the interval encloses the exact difference
    assert cert.provenance.engine == "native-sciir-mc" and len(cert.provenance.model_digest) == 64


def test_a_claim_at_the_exact_boundary_is_never_decided():
    """delta equals the true difference: any verdict would be a guess, so every look (and every seed) must stay UNDECIDED."""
    for sense, strict in (("ge", False), ("ge", True), ("le", False), ("le", True)):
        plan = _plan(ContrastSpec("c", "Pa", "Pb", Fraction(TRUE_DIFF), sense, strict))
        for seed in (1, 2, 3):
            [cert] = run_contrast_claims(_model(plan), plan, base_seed=seed, schedule=(512, 2048))
            assert cert.verdict == "UNDECIDED" and cert.provenance.looks == 2


def test_sense_and_strictness_flip_the_verdicts_consistently():
    plan = _plan(_spec("0.5", sense="ge", name="ge"), _spec("0.5", sense="le", name="le"),
                 _spec("0.7", sense="le", name="le_hi"), _spec("0.7", sense="ge", name="ge_hi", strict=True))
    got = {c.spec.claim_name: c.verdict for c in run_contrast_claims(_model(plan), plan, base_seed=5)}
    assert got == {"ge": "SUPPORTED", "le": "REFUTED", "le_hi": "SUPPORTED", "ge_hi": "REFUTED"}


def test_a_single_probability_claim_uses_one_interval_at_full_level():
    plan = _plan(ContrastSpec("hi", "Pa", None, Fraction(1, 2), "ge", False), ContrastSpec("lo", "Pb", None, Fraction(1, 2), "ge", False))
    got = {c.spec.claim_name: c for c in run_contrast_claims(_model(plan), plan, base_seed=2)}
    assert got["hi"].verdict == "SUPPORTED" and got["lo"].verdict == "REFUTED"
    assert set(got["hi"].estimates) == {"Pa"} and got["hi"].lo <= PA <= got["hi"].hi


def test_a_decided_claim_stops_early_and_an_undecided_one_escalates():
    plan = _plan(_spec("0.5", name="easy"), ContrastSpec("tight", "Pa", "Pb", Fraction(TRUE_DIFF) - Fraction(1, 200), "ge", False))
    easy, tight = run_contrast_claims(_model(plan), plan, base_seed=4, schedule=(64, 1024, 16384))
    assert easy.provenance.looks < tight.provenance.looks == 3 and easy.verdict == "SUPPORTED"
    assert tight.provenance.alpha_per_look == pytest.approx(0.05 / 3)  # alpha is spent across the scheduled looks


def test_no_seed_ever_contradicts_the_truth():
    """40 independent seeds each for a true and a false claim: a wrong verdict is an engine bug, not bad luck (alpha = 0.05 per run
    would allow ~2, but the true and false claims here are far from the boundary so the certified intervals never cross)."""
    plan = _plan(_spec("0.5", name="true"), _spec("0.7", name="false"))
    model = _model(plan)
    for seed in range(40):
        true, false = run_contrast_claims(model, plan, base_seed=seed, schedule=(256, 1024))
        assert true.verdict != "REFUTED" and false.verdict != "SUPPORTED", seed


def test_float_noise_at_the_threshold_can_only_make_a_verdict_less_decided():
    spec = ContrastSpec("c", "Pa", "Pb", Fraction(1, 2), "ge", False)
    assert _decide(spec, 0.5, 0.9) == "UNDECIDED"  # lo exactly at delta, minus the slack: not SUPPORTED
    assert _decide(spec, 0.5 + 2 * BOUNDARY_SLACK, 0.9) == "SUPPORTED"
    assert _decide(spec, 0.1, 0.5 - 2 * BOUNDARY_SLACK) == "REFUTED"
    assert _decide(spec, 0.1, 0.5) == "UNDECIDED"


@pytest.mark.parametrize("kwargs, code", [
    (dict(alpha=0.0), "CONTRAST_ALPHA_INVALID"), (dict(alpha=1.0), "CONTRAST_ALPHA_INVALID"),
    (dict(schedule=()), "REPLICATE_SCHEDULE_INVALID"), (dict(schedule=(100, 100)), "REPLICATE_SCHEDULE_INVALID"),
    (dict(schedule=(200, 100)), "REPLICATE_SCHEDULE_INVALID"), (dict(schedule=(0, 10)), "REPLICATE_SCHEDULE_INVALID"),
    (dict(base_seed=-1), "REPLICATE_SEED_INVALID"), (dict(base_seed=True), "REPLICATE_SEED_INVALID"),
])
def test_bad_arguments_fail_closed(kwargs, code):
    plan = _plan(_spec("0.5"))
    with pytest.raises(ContrastError) as err:
        run_contrast_claims(_model(plan), plan, **kwargs)
    assert str(err.value).startswith(code) or code in str(err.value)


def test_a_model_without_the_estimand_indicators_or_with_a_non_indicator_fails_closed():
    plan = _plan(_spec("0.5"))
    quantities = [q("X", "1", "observable", "", low="0", high="8"), q("Y", "1", "observable", "", low="0", high="8")]
    equations = [eq("x", "algebraic_explicit", "X", "rand_binomial(8, 0.5, 1)"), eq("y", "algebraic_explicit", "Y", "rand_binomial(8, 0.1, 2)")]
    with pytest.raises(ContrastError, match="UNBOUND"):
        run_contrast_claims(json.dumps(_compile(quantities, equations)), plan)
    for sym in (indicator_symbol("Pa"), indicator_symbol("Pb")):
        quantities.append(q(sym, "1", "observable", "", low="0", high="1"))
        equations.append(eq(sym.lower(), "algebraic_explicit", sym, "0.5"))  # a constant 0.5 mean is not a count of successes
    with pytest.raises(ContrastError, match="NOT_STRUCTURAL_INDICATOR"):
        run_contrast_claims(json.dumps(_compile(quantities, equations)), plan)


def test_a_plan_without_claims_is_refused():
    with pytest.raises(ContrastError, match="E_CONTRAST_NO_CLAIM"):
        run_contrast_claims(_model(_plan(_spec("0.5"))), _plan())
