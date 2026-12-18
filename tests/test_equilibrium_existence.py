"""'Is there a stable equilibrium in these ranges?' is decided by the model, and only that question skips the tautology gate.

Zero LLM calls: the forms are authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.research.meaningfulness import asks_only_existence
from tests.test_capability_contract import _core_calls, _run_result


def _run(balance: str, *, adjective: str = "stable", extra: str = "", a: str = "1", condition=None, formula=None):
    quote = f"Does this system admit a {adjective} equilibrium within the box x in [0.5, 4.0]"
    if condition:
        quote += f" with {'y' if formula else 'x'} {condition[0]} {condition[1]}"
    if formula:
        extra += f" and y = {formula}"
    prompt = f"Consider the reactor dx/dt = {balance} with a = {a}{extra}. {quote}?"
    form = dict(
        schema_version="invar.form.fixed_point.v1", reasoning_notes="", verdict="FORMALISED", note="",
        problem_summary="existence", scientific_domain="MATHEMATICS",
        parameters=[dict(name="a", unit="1", value=a, sign="unspecified", origin="user_explicit")], searched=[],
        unknowns=[dict(name="x", unit="1", low="0.5", high="4.0")],
        balances=[dict(unknown="x", kind="zero_balance", expr=balance)],
        formulas=[dict(name="y", unit="1", expr=formula, origin="user_explicit")] if formula else [],
        conditions=[dict(lhs="y" if formula else "x", op=condition[0], rhs=condition[1])] if condition else [
            dict(lhs="x", op=">=", rhs="0.5"), dict(lhs="x", op="<=", rhs="4.0")], claim_unit="1",
        source_quote=quote)
    return asyncio.run(_run_result(prompt, _core_calls(form)))


@pytest.mark.serial
@pytest.mark.parametrize("adjective, balance", [("stable", "a - x"), ("unique stable", "a - x")])
def test_an_existing_equilibrium_is_verified(adjective, balance):
    result = _run(balance, adjective=adjective)
    assert result.epistemic_verdict == "VERIFIED_DISCOVERY", result
    assert result.meaningfulness_certificate.positive_certificate.mode == "FIXED_POINT_KRAWCZYK_HURWITZ"


def _outcome(result) -> str:
    certificate = result.meaningfulness_certificate
    positive = getattr(certificate, "positive_certificate", None)
    return " ".join(str(part) for part in (result.epistemic_verdict, getattr(positive, "failure_reason", None),
                                           (getattr(certificate, "diagnostics", None) or {}).get("error")))


@pytest.mark.serial
@pytest.mark.parametrize("case, expected", [
    (dict(balance="a - x", a="5"), "VERIFIED_FALSIFICATION"),                       # the root is outside the range
    (dict(balance="(x - a) * (x + a)", a="2"), "VERIFIED_FALSIFICATION"),           # the only root is unstable
    (dict(balance="(x - a)^2 + 1"), "VERIFIED_FALSIFICATION"),                      # no real root at all
    (dict(balance="-(x - a) * (x - 2) * (x - 3)", adjective="unique stable"), "VERIFIED_FALSIFICATION"),  # two disjoint certified roots
    (dict(balance="a - x", extra=", with x greater than a"), "TAUTOLOGICAL_TARGET"),  # the form dropped a requirement
])
def test_nothing_else_is_verified(case, expected):
    result = _run(**case)
    assert result.epistemic_verdict != "VERIFIED_DISCOVERY"
    assert expected in _outcome(result), _outcome(result)


def test_only_an_equilibrium_existence_claim_over_its_own_ranges_qualifies():
    equations = {"res_x": {"kind": "FIXED_POINT_RESIDUAL", "state_symbol": "x"}}
    ranges = {"x": (0.0, 4.0), "a": (1.0, 1.0)}
    ask = lambda claim, archetype="FIXED_POINT", quantifier="EXISTS": asks_only_existence(
        archetype, quantifier, equations, ranges, [claim])
    assert ask("x >= 0") and ask("x <= 4 and x >= 0") and ask("-1 < x") and ask("x < 5")
    assert not ask("x >= 1.5")          # a real threshold is judged by the usual gates
    assert not ask("x > 0")             # the closed range reaches 0
    assert not ask("a >= 1")            # not an unknown
    assert not ask("x * x >= 0")        # true for every value, not a range
    assert not ask("x >= 0", archetype="PARAM_SWEEP")
    assert not ask("x >= 0", quantifier="FORALL")


# The balance at the middle of the range is a value outside it in each of these, which used to end them inconclusive.
@pytest.mark.serial
@pytest.mark.parametrize("balance, a, condition", [
    ("a - x", "9", None),                        # no root in the range
    ("(x - a) * (x + a)", "3", None),            # the only root is unstable
    ("a - x", "1", (">=", "1.5")),               # a stable root exists and misses the threshold
])
def test_certified_absence_is_a_falsification(balance, a, condition):
    result = _run(balance, a=a, condition=condition)
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION", _outcome(result)
    assert result.meaningfulness_certificate.falsification_certificate.mode == "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"


# A declared formula is evaluated at the unknown, not at the balance written into the unknown's slot.
@pytest.mark.serial
@pytest.mark.parametrize("balance, a, threshold, expected", [
    ("a - x", "2", "3", "VERIFIED_DISCOVERY"),          # y = 4 at the root
    ("a - x", "9", "3", "VERIFIED_FALSIFICATION"),      # no root in the range
    ("a - x", "2", "5", "VERIFIED_FALSIFICATION"),      # the root misses the threshold
    # The balance reads the formula the claim names: the claim stays on y, not on y's formula.
    ("a - y", "4", "3", "VERIFIED_DISCOVERY"),          # x = 2, y = 4
    ("a - y", "12", "3", "VERIFIED_FALSIFICATION"),     # the root x = 6 is outside the range
    ("a - y", "4", "5", "VERIFIED_FALSIFICATION"),      # the root misses the threshold
])
def test_a_derived_formula_is_judged_at_the_equilibrium(balance, a, threshold, expected):
    result = _run(balance, a=a, condition=(">=", threshold), formula="2 * x")
    assert result.epistemic_verdict == expected, _outcome(result)


# A piecewise formula read by the balance is a quantity too. No certifier binds its kernel yet, and none may decide the
# claim through the formula's condition: these claims are true (y = 5 at x = 2, and x = y = 5).
@pytest.mark.serial
@pytest.mark.parametrize("balance, a, formula", [
    ("a - x + 0 * y", "2", "if(x >= 3, 10, 5)"),
    ("a - y", "5", "if(x >= 3, 10, x)"),
])
def test_a_true_claim_on_a_piecewise_formula_read_by_a_balance_is_not_falsified(balance, a, formula):
    result = _run(balance, a=a, condition=(">=", "3"), formula=formula)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED", _outcome(result)
