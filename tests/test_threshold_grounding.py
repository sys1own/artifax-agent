"""Grounding compares thresholds by VALUE, like the expression (P1-8 B0). Zero LLM calls.

`bind_obligation_provenance` used to compare the recorded claim thresholds against the quote's numbers as exact TEXT while the
expression's numbers were compared as Decimal, so a numerically identical threshold spelled differently ("0.5" vs "0.50", "0.50" vs
"+0.50", "0.1" vs "1e-1") was not grounded and the run was claimless. Both sides now compare by value. The smuggling controls below
are the soundness contract: a number that is not the quote's number, in any spelling, must never ground.
"""
from __future__ import annotations

import pytest

from hypo_verify.ir.provenance import bind_obligation_provenance


def _class(quote: str, expression: str, thresholds: list[str]) -> str:
    prompt = f"Does the gain g increase, that is, is {quote}?"
    out = bind_obligation_provenance(
        prompt, {"id": "c", "expression": expression,
                 "provenance": {"origin": "USER_PROMPT", "quote": quote, "thresholds": thresholds, "span": None}},
        question_kind="POLAR")
    return out["obligation_class"]


def test_control_identical_spelling_grounds():
    assert _class("g is at least 0.50", "g >= 0.50", ["0.50"]) == "HYPOTHESIS_TARGET"


@pytest.mark.parametrize("value", ["0.6", "0.05", "5.0", "-0.50"])
def test_control_a_genuinely_different_number_never_grounds(value):
    assert _class("g is at least 0.50", f"g >= {value}", [value]) == "AUXILIARY"


@pytest.mark.parametrize("quote, expression, thresholds", [
    ("g is at least 0.50", "g >= 0.5", ["0.5"]),          # trailing zero dropped by the predicate
    ("g is at least 0.5", "g >= 0.50", ["0.50"]),         # trailing zero added by the predicate
    ("g is at least +0.50", "g >= 0.50", ["0.50"]),       # explicit plus sign in the prompt (the test_4 wording)
    ("g is at least 1e-1", "g >= 0.1", ["0.1"]),          # scientific notation in the prompt
])
def test_numerically_equal_threshold_grounds(quote, expression, thresholds):
    assert _class(quote, expression, thresholds) == "HYPOTHESIS_TARGET"


def test_the_fidelity_and_lowering_passes_now_agree():
    """nl/fidelity.py and nl/normalize.py bind with thresholds=[] (vacuous); nl/lower_sciir.py records the predicate's spelling.
    They used to disagree on the same claim; with a value comparison both ground it."""
    assert _class("g is at least +0.50", "g >= 0.50", []) == "HYPOTHESIS_TARGET"
    assert _class("g is at least +0.50", "g >= 0.50", ["0.50"]) == "HYPOTHESIS_TARGET"


@pytest.mark.parametrize("thresholds", [["0.5000001"], ["0.50", "0.60"], ["0.60"], ["-0.50"], ["5e-1x"], ["abc"], [""], ["0.50", ""]])
def test_smuggling_controls_a_threshold_that_is_not_the_quotes_number_never_grounds(thresholds):
    """A recorded threshold the quote does not contain by value, or that is not a number at all, fails closed (any spelling)."""
    assert _class("g is at least +0.50", "g >= 0.50", thresholds) == "AUXILIARY"


def test_smuggling_control_an_expression_number_outside_the_quote_never_grounds_even_with_a_matching_threshold():
    assert _class("g is at least 0.50", "g >= 0.50 + 0.07", ["0.50"]) == "AUXILIARY"
    assert _class("g is at least 0.50", "g >= 0.5", ["0.50", "0.07"]) == "AUXILIARY"


def test_a_quote_with_several_numbers_grounds_only_the_ones_it_contains_by_value():
    q = "g is at least +0.50 and below 2.0"
    assert _class(q, "g >= 0.5", ["0.5"]) == "HYPOTHESIS_TARGET"
    assert _class(q, "g < 2", ["2"]) == "HYPOTHESIS_TARGET"
    assert _class(q, "g < 2.5", ["2.5"]) == "AUXILIARY"
