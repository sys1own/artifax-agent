"""v1.1 live-QA gap (L3): `10,000` must be ONE numeric literal for the fidelity gate, and only its full value counts.

Zero tokens. Layer 2 (`hypo_verify.nl.fidelity`, authorised single-file fix) is exercised through `check_fidelity`;
layer 1 (`artifax_agent.falsum_seam.client.normalize_thousands`) through the prose normaliser.
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.contracts import blueprint_from_wire
from hypo_verify.nl.fidelity import check_fidelity
from tests.fixtures.nl.golden_blueprints import TRACE2, TRACE2_PROMPT


def _with_constant(value: str):
    base = blueprint_from_wire(TRACE2, mode="research")
    extra = base.symbols[0].model_copy(update={"name": "p_load", "value_expr": value, "domain_low": "", "domain_high": ""})
    return base.model_copy(update={"symbols": [*base.symbols, extra]})


def _lost(bp, sentence: str) -> list[str]:
    res = check_fidelity(bp, user_prompt=TRACE2_PROMPT + " " + sentence, mode="research")
    return [d.offending_id for d in res.diagnostics if d.error_code == "E_NUMERIC_LITERAL_LOST"]


@pytest.mark.parametrize("sentence", [
    "The load p_load = 10,000 W applies.",
    "The loads run from 1,000 to 10,000 watts.",
    "The dwell is 10,000 s here.",
])
def test_thousands_grouped_literal_is_one_value(sentence):
    assert _lost(_with_constant("10000"), sentence) == []


@pytest.mark.parametrize("sentence", [
    "The loads run from 1,000 to 10,000 watts.",
    "The dwell is 10,000 s here.",
])
def test_anti_gaming_altered_or_dropped_digits_still_fail_closed(sentence):
    """`10,000` compiled as 1000 (dropped digit) or as the fragment 10 / 000 must NOT be accepted."""
    for wrong in ("1000", "10", "100000", "0"):
        lost = _lost(_with_constant(wrong), sentence)
        assert "10000" in lost, (wrong, lost)


def test_decimal_commas_and_lists_are_not_regrouped():
    # a decimal tail is never a thousands group: `1,000.5` keeps its old (fragment) treatment, no new acceptance
    from hypo_verify.nl.fidelity import _THOUSANDS_RE
    assert _THOUSANDS_RE.search("x = 1,000.5") is None
    assert _THOUSANDS_RE.search("x = 3.1,000") is None
    assert _THOUSANDS_RE.search("x = 1,0000") is None
    assert _THOUSANDS_RE.search("x = 12,345,678").group(0) == "12,345,678"


def test_layer1_prose_normaliser_rewrites_only_thousands_groups():
    from artifax_agent.falsum_seam.client import normalize_thousands
    assert normalize_thousands("from 1,000 to 10,000 watts") == "from 1000 to 10000 watts"
    assert normalize_thousands("5,100,200 Pa and 2.5,000 and 1,0000 and (1,2,3)") == \
        "5100200 Pa and 2.5,000 and 1,0000 and (1,2,3)"
    assert normalize_thousands("range 100,200 apart") == "range 100200 apart"
