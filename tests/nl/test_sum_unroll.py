"""Short sums with literal bounds are unrolled into explicit terms (P1-7 item 4); everything else fails closed."""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.sum_unroll import SumUnrollError, has_indexed_sum, unroll_sums
from tests.audit.authored import claim, core, eq, fn, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result
from tests.test_rand_binomial import _compile, _slot_mean, _with


def test_a_sum_becomes_exactly_its_explicit_terms():
    text, n = unroll_sums("sum_{i=1}^{4} (i * x)")
    assert n == 4 and text == "(((1) * x) + ((2) * x) + ((3) * x) + ((4) * x))"
    assert unroll_sums("\\sum_{k=2}^{3} (k)")[0] == "(((2)) + ((3)))"
    assert unroll_sums("no sum here")[0] == "no sum here" and not has_indexed_sum("no sum here")


def test_bounds_may_be_declared_integer_constants_and_outer_indices():
    assert unroll_sums("sum_{k=0}^{M} (k)", {"M": 2})[1] == 3
    text, n = unroll_sums("sum_{k=1}^{3} (sum_{j=0}^{k-1} (j))")
    assert n == 9  # 3 outer + (1 + 2 + 3) inner terms; the inner bound depends on the outer index


@pytest.mark.parametrize("bad", [
    "sum_{i=1}^{4} i + x",            # unparenthesised body followed by more terms: where it ends is ambiguous
    "sum_{i=1}^{n} (i)",              # symbolic bound
    "sum_{i=1}^{2.5} (i)",            # non-integer bound
    "sum_{i=1}^{65} (i)",             # over the per-sum limit
    "sum_{i=3}^{1} (i)",              # empty
    "sum_{i=1}^{3} (i",               # unbalanced
    "sum_{i=1}^{__import__('os')} (i)",  # not integer arithmetic
    "sum_{i=1}^{8} (sum_{j=1}^{64} (sum_{k=1}^{64} (1)))",  # nested blow-up
])
def test_anything_unreadable_or_unbounded_fails_closed(bad):
    with pytest.raises(SumUnrollError):
        unroll_sums(bad)


def test_the_unrolled_sum_has_the_exact_numeric_value():
    text, _ = unroll_sums("sum_{i=1}^{10} (i * i) + sum_{k=0}^{3} (pow(2, k))")
    ir = _compile([q("G", "1", "observable", "", low="0", high="1000"), q("R", "1", "observable", "", low="0", high="1")],
                  [eq("g", "algebraic_explicit", "G", text), eq("r", "algebraic_explicit", "R", "rand_uniform01()")])
    assert _slot_mean(_with(ir, 4), "G") == pytest.approx(385 + 15)  # sum of squares 1..10 + (1 + 2 + 4 + 8)


def test_unrolled_random_terms_are_independent_draws():
    """Sixteen Bernoulli(0.3) trials: mean 4.8 and E[C^2] = 26.4 when independent (76.8 if the 16 copies were one draw)."""
    text, _ = unroll_sums("sum_{i=1}^{16} (step(rand_uniform01() - 0.7))")
    ir = _compile([q("C", "1", "observable", "", low="0", high="16"), q("V", "1", "observable", "", low="0", high="256")],
                  [eq("c", "algebraic_explicit", "C", text), eq("v", "algebraic_explicit", "V", "C * C")])
    j = _with(ir, 20000)
    assert _slot_mean(j, "C") == pytest.approx(4.8, abs=0.05)
    assert _slot_mean(j, "V") == pytest.approx(26.4, abs=0.4)


def _sum_core(rhs: str, params=("16",)):
    qs = [q("M", "1", "parameter", params[0]), q("C", "1", "observable", "", low="0", high="64")]
    return IntentCore.model_validate(core(quantities=qs, equations=[eq("count", "algebraic_explicit", "C", rhs)], functionals=[],
                                          archetype_hint="MONTE_CARLO", question_kind="COMPUTE", claims=[]))


def test_assembly_unrolls_with_declared_integer_constants_and_records_a_note():
    result = assemble_blueprint(_sum_core("sum_{i=1}^{M} (step(rand_uniform01() - 0.5))"))
    rhs = next(e.rhs for e in result.blueprint.equations if e.lhs == "C")
    assert "sum_" not in rhs and rhs.count("rand_uniform01()") == 16
    assert "unrolled_sum:count:16_terms" in result.notes


def test_assembly_refuses_a_non_integer_constant_bound_with_the_rule():
    with pytest.raises(AssemblyError, match="integer"):
        assemble_blueprint(_sum_core("sum_{i=1}^{M} (i)", params=("2.5",)))


def test_a_stochastic_resonance_array_written_as_sixteen_explicit_comparators_gets_the_certified_interval():
    """The prompt's array, as a sum of 16 independent comparator draws (no closed-form p needed); analytic gain 0.8942."""
    from tests.test_mc_statistical_evidence import SR_PROMPT, SR_QUOTE, _exact_discrimination

    def count(name: str, s: float, sigma: float):
        return eq(f"eq_{name}", "algebraic_explicit", name, f"sum_{{i=1}}^{{M}} (step({s} + {sigma} * rand_normal01() - 0.5))")

    names = ["C1_lo", "C2_lo", "C1_hi", "C2_hi"]
    quantities = [q("M", "1", "parameter", "16"), *[q(n, "1", "observable", "", low="0", high="16") for n in names]]
    equations = [count("C1_lo", 0.25, 0.02), count("C2_lo", 0.40, 0.02), count("C1_hi", 0.25, 0.20), count("C2_hi", 0.40, 0.20)]
    functionals = [dict(fn("P_lo", "prob_exceed", "C2_lo - C1_lo"), level="0"), dict(fn("P_hi", "prob_exceed", "C2_hi - C1_hi"), level="0")]
    response = core(scientific_domain="ENGINEERING_CTRL", problem_summary="stochastic resonance of a 16-comparator threshold array",
                    archetype_hint="MONTE_CARLO", question_kind="POLAR", quantities=quantities, equations=equations, functionals=functionals,
                    claims=[claim("P_hi - P_lo", ">=", "0.50", SR_QUOTE, "1", quantifier="point_eval", time_scope="none")])
    result = asyncio.run(_run_result(SR_PROMPT, _core_calls(response)))
    assert type(result).__name__ == "ResearchRunState" and _result_verdict(result) == "COMPUTED_NO_CLAIM"
    [ev] = result.statistical_evidence["claims"]
    truth = _exact_discrimination(0.20) - _exact_discrimination(0.02)
    assert ev["verdict"] == "SUPPORTED" and ev["interval"][0] <= truth <= ev["interval"][1]


# ---------------------------------------------------------------------------------------------------------------------
# comb / binom_pmf: exact expansion into integer powers (no new primitive in the trusted path)
# ---------------------------------------------------------------------------------------------------------------------
import math  # noqa: E402

from hypo_verify.nl.sum_unroll import expand_binomials, lower_combinatorics  # noqa: E402


def _eval(expr: str) -> float:
    ir = _compile([q("G", "1", "observable", "", low="-1e30", high="1e30"), q("R", "1", "observable", "", low="0", high="1")],
                  [eq("g", "algebraic_explicit", "G", expr), eq("r", "algebraic_explicit", "R", "rand_uniform01()")])
    return _slot_mean(_with(ir, 4), "G")


@pytest.mark.parametrize("n, k", [(0, 0), (5, 2), (16, 8), (40, 17), (64, 32), (6, 7), (6, -1)])
def test_comb_is_the_exact_integer_and_zero_outside_the_range(n, k):
    assert expand_binomials(f"comb({n}, {k})") == f"({math.comb(n, k) if 0 <= k <= n else 0})"


@pytest.mark.parametrize("k, n, p", [(0, 4, 0.3), (2, 4, 0.3), (4, 4, 0.9), (7, 16, 0.4), (3, 3, 1.0), (0, 5, 0.0)])
def test_binom_pmf_expands_to_the_exact_probability_mass(k, n, p):
    got = _eval(expand_binomials(f"binom_pmf({k}, {n}, {p})"))
    assert got == pytest.approx(math.comb(n, k) * p**k * (1 - p) ** (n - k), rel=1e-12, abs=1e-15)


def test_binom_pmf_of_an_unrolled_index_and_a_declared_constant():
    text, _ = unroll_sums("sum_{k=0}^{M} (binom_pmf(k, M, 0.25))", {"M": 6})
    assert _eval(expand_binomials(text, {"M": 6})) == pytest.approx(1.0, abs=1e-12)  # a pmf sums to one


def _exact_gain(m: int, s1: float, s2: float, sigma: float) -> float:
    phi = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))  # noqa: E731
    a, b = 1 - phi((0.5 - s1) / sigma), 1 - phi((0.5 - s2) / sigma)
    pmf = lambda k, p: math.comb(m, k) * p**k * (1 - p) ** (m - k)  # noqa: E731
    return sum(pmf(k, b) * sum(pmf(j, a) for j in range(k)) for k in range(m + 1))


def test_the_exact_pmf_convolution_matches_the_analytic_probability():
    """P(C2 > C1) for two independent binomial counts, written the way a model writes it (nested sums, empty inner sum at k=0)."""
    m = 6
    pe = lambda s: f"(1 - normal_cdf((0.5 - {s}) / 0.2))"  # noqa: E731
    expr = f"sum_{{k=0}}^{{M}} binom_pmf(k, M, {pe(0.40)}) * sum_{{j=0}}^{{k-1}} binom_pmf(j, M, {pe(0.25)})"
    text, _ = unroll_sums(expr, {"M": m})
    assert _eval(expand_binomials(text, {"M": m})) == pytest.approx(_exact_gain(m, 0.25, 0.40, 0.2), rel=1e-9)


@pytest.mark.parametrize("bad, match", [
    ("comb(65, 3)", "outside"),
    ("comb(5)", "takes"),
    ("binom_pmf(1, 5)", "takes"),
    ("binom_pmf(k, 5, 0.5)", "integer"),
    ("comb(2.5, 1)", "integer"),
])
def test_binomial_calls_fail_closed_with_the_rule(bad, match):
    with pytest.raises(SumUnrollError, match=match):
        expand_binomials(bad)


def test_an_ambiguous_unparenthesised_body_is_refused_but_an_unambiguous_one_is_read():
    with pytest.raises(SumUnrollError, match="ambiguous"):
        unroll_sums("sum_{i=1}^{3} f(i) + 2")
    assert unroll_sums("sum_{i=1}^{3} f(i) * 2")[1] == 3
    assert unroll_sums("2 * (sum_{i=1}^{2} i) + 1")[0].endswith("+ 1")  # an unmatched ')' ends the body


def test_a_nested_sum_that_is_empty_at_an_outer_index_is_zero_but_a_literal_empty_range_is_refused():
    assert unroll_sums("sum_{k=0}^{2} (sum_{j=0}^{k-1} (1))")[0].count("(0)") >= 1
    with pytest.raises(SumUnrollError, match="empty"):
        unroll_sums("sum_{j=2}^{1} (1)")


def test_probability_expressions_are_hoisted_once_and_deduplicated():
    qs = [q("M", "1", "parameter", "4"), q("P", "1", "observable", "", low="0", high="1")]
    rhs = "sum_{k=0}^{M} binom_pmf(k, M, (1 - normal_cdf((0.5 - 0.4) / 0.2))) * sum_{j=0}^{k-1} binom_pmf(j, M, (1 - normal_cdf((0.5 - 0.25) / 0.2)))"
    out, notes = lower_combinatorics(IntentCore.model_validate(core(quantities=qs, equations=[eq("p", "algebraic_explicit", "P", rhs)],
                                                                     functionals=[], archetype_hint="", question_kind="COMPUTE", claims=[])))
    hoisted = [x for x in out.quantities if x.name.startswith("BPR_")]
    assert len(hoisted) == 2 and "hoisted_quantities:2" in notes and all(x.unit == "1" and x.role == "derived" for x in hoisted)
    assert "normal_cdf" not in next(e.rhs for e in out.equations if e.lhs == "P")  # written once, in the hoisted equation


def test_an_exact_convolution_too_large_for_the_engine_is_refused_with_the_alternative():
    qs = [q("M", "1", "parameter", "16"), q("P", "1", "observable", "", low="0", high="1")]
    rhs = "sum_{k=0}^{M} binom_pmf(k, M, 0.4) * sum_{j=0}^{k-1} binom_pmf(j, M, 0.2)"
    with pytest.raises(AssemblyError, match="Binomial"):
        assemble_blueprint(IntentCore.model_validate(core(quantities=qs, equations=[eq("p", "algebraic_explicit", "P", rhs)],
                                                          functionals=[], archetype_hint="", question_kind="COMPUTE", claims=[])))


def _exact_sr_core(m, claims, question_kind):
    def conv(sigma: float) -> str:
        pe = lambda s: f"(1 - normal_cdf((0.5 - {s}) / {sigma}))"  # noqa: E731
        return f"sum_{{k=0}}^{{M}} binom_pmf(k, M, {pe(0.40)}) * sum_{{j=0}}^{{k-1}} binom_pmf(j, M, {pe(0.25)})"

    return core(scientific_domain="ENGINEERING_CTRL", problem_summary="stochastic resonance threshold array, exact", archetype_hint="",
                question_kind=question_kind,
                quantities=[q("M", "1", "parameter", str(m)), q("P_lo", "1", "observable", "", low="0", high="1"),
                            q("P_hi", "1", "observable", "", low="0", high="1")],
                equations=[eq("p_lo", "algebraic_explicit", "P_lo", conv(0.02)), eq("p_hi", "algebraic_explicit", "P_hi", conv(0.20))],
                functionals=[], claims=claims)


_SR_PROMPT = ("An array of M = 8 identical 1-bit threshold comparators with hard threshold 0.50 V measures two sub-threshold DC signals, "
              "s1 = 0.25 V and s2 = 0.40 V. Does increasing per-sensor RMS noise tenfold from 0.02 V to 0.20 V increase the single-shot "
              "discrimination probability P(C(s2) > C(s1)) by at least +0.50?")


def test_the_exact_route_claim_is_now_grounded_and_refused_with_an_advisory_never_graded():
    """After P1-8 B0 (thresholds compare by value) the claim "+0.50" grounds, so the engine treats it as a fixed-value claim: it is
    never falsified or verified (engine limit), and the planning failure carries the advisory enclosure statement instead."""
    m = 8
    for thr, taut in (("0.95", False), ("0.50", True)):
        quote = f"increase the single-shot discrimination probability P(C(s2) > C(s1)) by at least +{thr}"
        resp = _exact_sr_core(m, [claim("P_hi - P_lo", ">=", thr, quote, "1", quantifier="point_eval", time_scope="none")], "POLAR")
        result = asyncio.run(_run_result(_SR_PROMPT.replace("+0.50", f"+{thr}"), _core_calls(resp)))
        text = str(result.meaningfulness_certificate)
        assert type(result).__name__ == "ResearchPlanningFailure" and _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"
        assert "VERIFIED_" not in text.replace("INCONCLUSIVE_UNVERIFIED", "")
        if taut:
            assert "TAUTOLOGICAL_TARGET" in text
        else:  # the false claim: the advisory says what the enclosure shows
            assert "advisory claim check, not a verdict" in text and "REFUTED" in text


def test_the_exact_route_computes_certified_values_when_no_claim_is_made():
    m = 8
    quote = "Compute the correct-ordering probability of the two readouts at noise 0.02 V and at 0.20 V"
    prompt = ("An array of M = 8 identical 1-bit threshold comparators with hard threshold 0.50 V measures two sub-threshold DC signals, "
              "s1 = 0.25 V and s2 = 0.40 V. " + quote + ".")
    claims = [claim("P_hi", "", "", quote, "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")]
    result = asyncio.run(_run_result(prompt, _core_calls(_exact_sr_core(m, claims, "COMPUTE"))))
    assert type(result).__name__ == "ResearchRunState" and _result_verdict(result) == "COMPUTED_NO_CLAIM"
    assert f"{_exact_gain(m, 0.25, 0.40, 0.20):.6g}" in result.report  # the exact P_hi, to the report's six digits
