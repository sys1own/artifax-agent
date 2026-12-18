"""A `random_var` that is a combination of other draws is an observable (assembly repair). Zero LLM calls.

Found live: Stage 2 declared the difference of two counts as `random_var C_low_diff`, which has no distribution, so compilation failed
(`needs a supported distribution`). The repair is deterministic and strict: it applies only when ONE equation defines the name from at
least one random variable that does have a supported distribution (directly or through another repaired name).
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from tests.audit.authored import claim, core, eq, fn, q


def _core(quantities, equations, claims=None, functionals=()):
    return IntentCore.model_validate(core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="difference of draws", archetype_hint="MONTE_CARLO", question_kind="POLAR",
        quantities=quantities, equations=equations, functionals=list(functionals), claims=claims or []))


def _draws():
    return [q("C1", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.25)"),
            q("C2", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.5)")]


def test_a_difference_declared_as_a_random_var_becomes_an_observable_defined_by_its_equation():
    qs = _draws() + [q("D", "1", "random_var", "", low="-16", high="16", dist="difference of the two counts")]
    result = assemble_blueprint(_core(qs, [eq("d", "algebraic_explicit", "D", "C2 - C1")]))
    d = next(s for s in result.blueprint.symbols if s.name == "D")
    assert d.role != "AUXILIARY" and "random_var_is_a_combination_of_draws:D" in result.notes
    assert any(e.lhs == "D" and e.rhs.replace(" ", "") == "C2-C1" for e in result.blueprint.equations)
    assert not any(e.lhs == "D" and e.form == "monte_carlo_estimand" for e in result.blueprint.equations)  # no sampler for D


def test_the_repair_chains_through_another_repaired_name_and_the_estimand_over_it_compiles():
    qs = _draws() + [q("D", "1", "random_var", "", low="-16", high="16", dist=""), q("E", "1", "random_var", "", low="-17", high="17", dist="")]
    f = [dict(fn("P_hi", "prob_exceed", "E"), level="0")]
    result = assemble_blueprint(_core(qs, [eq("d", "algebraic_explicit", "D", "C2 - C1"), eq("e", "algebraic_explicit", "E", "D + 1")], functionals=f,
                                      claims=[claim("P_hi", ">=", "0.5", "the probability is at least 0.5", "1", quantifier="point_eval", time_scope="none")]))
    assert "random_var_is_a_combination_of_draws:D" in result.notes and "random_var_is_a_combination_of_draws:E" in result.notes


@pytest.mark.parametrize("equations", [
    [],                                                                                     # no defining equation: still an error
    [("d1", "D", "C2 - C1"), ("d2", "D", "C1 - C2")],                                       # two definitions: ambiguous, left alone
    [("d", "D", "3 + 4")],                                                                  # reads no draw: not a combination of draws
])
def test_unsafe_cases_still_fail_as_before(equations):
    qs = _draws() + [q("D", "1", "random_var", "", low="-16", high="16", dist="")]
    with pytest.raises(AssemblyError, match="needs a supported distribution"):
        assemble_blueprint(_core(qs, [eq(n, "algebraic_explicit", lhs, rhs) for n, lhs, rhs in equations]))


def test_a_genuine_random_var_with_a_distribution_is_never_touched():
    result = assemble_blueprint(_core(_draws(), []))
    assert not any(n.startswith("random_var_is_a_combination_of_draws") for n in result.notes)
    assert sum(1 for e in result.blueprint.equations if e.form == "monte_carlo_estimand") == 2


def test_the_name_alone_never_triggers_it():
    """Reading a random variable is required: a random_var with a bad distribution that merely shares a name with a diff stays an error."""
    qs = _draws() + [q("C_low_diff", "1", "random_var", "", low="-16", high="16", dist="Poisson(3)")]
    with pytest.raises(AssemblyError, match="needs a supported distribution"):
        assemble_blueprint(_core(qs, []))


def test_end_to_end_the_difference_as_a_random_var_now_reaches_the_certified_interval():
    """The exact shape of the failed live draw: two Binomial arms and their differences declared as random_vars, estimands over the
    differences, a contrast claim. It now compiles, runs, and the advisory interval encloses the exact probability difference."""
    import asyncio
    from math import comb

    from tests.test_capability_contract import _core_calls, _result_verdict, _run_result

    def pmf(n, p, k):
        return comb(n, k) * p**k * (1 - p) ** (n - k)

    exact_a = sum(pmf(8, 0.5, x) * pmf(8, 0.1, y) for x in range(9) for y in range(9) if x > y)
    exact_b = sum(pmf(8, 0.5, x) * pmf(8, 0.1, y) for x in range(9) for y in range(9) if y > x)
    qs = [q("X", "1", "random_var", "", low="0", high="8", dist="Binomial(8, 0.5)"),
          q("Y", "1", "random_var", "", low="0", high="8", dist="Binomial(8, 0.1)"),
          q("D1", "1", "random_var", "", low="-8", high="8", dist="difference X - Y"),
          q("D2", "1", "random_var", "", low="-8", high="8", dist="difference Y - X")]
    eqs = [eq("d1", "algebraic_explicit", "D1", "X - Y"), eq("d2", "algebraic_explicit", "D2", "Y - X")]
    f = [dict(fn("Pa", "prob_exceed", "D1"), level="0"), dict(fn("Pb", "prob_exceed", "D2"), level="0")]
    quote = "Is the probability that X exceeds Y larger than the reverse by at least 0.50?"
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="two arms, differences", archetype_hint="MONTE_CARLO",
                question_kind="POLAR", quantities=qs, equations=eqs, functionals=f,
                claims=[claim("Pa - Pb", ">=", "0.50", quote, "1", quantifier="point_eval", time_scope="none")])
    result = asyncio.run(_run_result(quote, _core_calls(resp)))
    assert type(result).__name__ == "ResearchRunState" and _result_verdict(result) == "COMPUTED_NO_CLAIM"
    [ev] = result.statistical_evidence["claims"]
    lo, hi = ev["interval"]
    assert ev["verdict"] == "SUPPORTED" and lo <= exact_a - exact_b <= hi
