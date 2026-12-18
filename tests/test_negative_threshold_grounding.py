"""A negative threshold is grounded by the negative number in the quote, and only by it.

The exact-decimal lowering renders `-6` as `(-(6.0))`, so grounding read `6`, found it missing from the quote and dropped
the user's claim: the run ended with no claim at all. Zero LLM calls.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.ir.provenance import bind_obligation_provenance, collapse_exact_decimal_ratios
from tests.audit.authored import claim, core, eq, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result
from tests.test_trap_positive_verification import _unary, _verdict


@pytest.mark.parametrize("rendered, read", [
    ("y >= (-(6.0))", "y >= -6.0"),
    ("y >= (-((57.0 / 10.0)))", "y >= -5.7"),
    ("y >= (-((x + 6.0)))", "y >= (-((x + 6.0)))"),   # not a numeral: untouched
    ("y >= x - (6.0)", "y >= x - (6.0)"),             # a subtraction: the number keeps its sign
])
def test_a_negated_numeral_is_read_with_its_sign(rendered, read):
    assert collapse_exact_decimal_ratios(rendered) == read


@pytest.mark.parametrize("expression, written, grounded", [
    ("y >= (-(6.0))", "-6", True),
    ("y >= (-(6.0))", "−6", True),     # typographic minus
    ("y >= (-(6.0))", "6", False),          # the sign was flipped: not the user's number
    ("y >= 6.0", "-6", False),
    ("y >= (-(7.0))", "-6", False),
])
def test_only_the_quoted_signed_number_grounds_the_claim(expression, written, grounded):
    quote = f"For all points, y >= {written}"
    bound = bind_obligation_provenance(quote, {
        "expression": expression, "provenance": {"origin": "USER_PROMPT", "quote": quote, "thresholds": []},
    }, question_kind="UNIVERSAL")
    assert (bound["obligation_class"] == "HYPOTHESIS_TARGET") is grounded


@pytest.mark.parametrize("op, threshold, quantifier, expected", [
    (">=", "-5.7", "forall_domain", "VERIFIED_FALSIFICATION"),
    (">=", "-6", "forall_domain", "VERIFIED_DISCOVERY"),           # true: the minimum
    ("<=", "-5.7", "forall_domain", "VERIFIED_FALSIFICATION"),
    ("<=", "-6.5", "exists_domain", "VERIFIED_FALSIFICATION"),
])
def test_a_claim_with_a_negative_threshold_is_judged(op, threshold, quantifier, expected):
    """y = x * z over x in [-2, 3], z in [1, 3] ranges over [-6, 9]."""
    quote = (f"Does there exist a point with y {op} {threshold}" if quantifier == "exists_domain"
             else f"For all points, y {op} {threshold}")
    prompt = f"y = x * z with x in [-2, 3], z in [1, 3]. {quote}?"
    response = core(
        scientific_domain="MATHEMATICS", problem_summary="box claim", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", low="-2", high="3"), q("z", "1", "sweep_param", low="1", high="3"),
                    q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", "x * z")],
        claims=[claim(f"y {op} {threshold}", "", "", quote, "1", quantifier=quantifier, time_scope="none")])
    assert _result_verdict(asyncio.run(_run_result(prompt, _core_calls(response)))) == expected


@pytest.mark.parametrize("expr, op, threshold, low, high, expected", [
    ("x", ">=", "1", "2", "4", "INCONCLUSIVE_UNVERIFIED"),                # the range alone implies it
    ("x^2 - x^2 + x", ">=", "-1", "0", "2", "INCONCLUSIVE_UNVERIFIED"),   # so does this, once reduced to x
    ("x", ">=", "3", "2", "4", "VERIFIED_FALSIFICATION"),                 # a false claim is still refuted
])
def test_an_output_that_only_renames_an_input_is_judged_like_the_input(expr, op, threshold, low, high, expected):
    assert _verdict(*_unary(expr, op, threshold, low, high)) == expected
