"""Coupled, dimensioned rate balances must certify: each is read against the same state, in its own units.

Zero LLM calls: the form is authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.test_capability_contract import _core_calls, _run_result

QUOTE = "Does there exist a stable equilibrium with x1 >= 1.5 mol/m^3"
PROMPT = (f"{QUOTE} for dx1/dt = s1 - d*x1 - k*x2 and dx2/dt = s2 - d*x2 - k*x1, where s1 = 3.0 mol/(m^3*s), "
          "s2 = 2.0 mol/(m^3*s), d = 1.0 1/s, k = 0.5 1/s, x1 in [0, 4] mol/m^3 and x2 in [0, 4] mol/m^3?")


def _run(quote: str, prompt: str, formulas: list, conditions: list):
    parameter = lambda name, unit, value: dict(name=name, unit=unit, value=value, sign="positive", origin="user_explicit")
    form = dict(
        schema_version="invar.form.fixed_point.v1", reasoning_notes="", verdict="FORMALISED", note="",
        problem_summary="two cross-inhibited species", scientific_domain="PHYSICS_THERMO",
        parameters=[parameter("s1", "mol/(m^3*s)", "3.0"), parameter("s2", "mol/(m^3*s)", "2.0"),
                    parameter("d", "1/s", "1.0"), parameter("k", "1/s", "0.5")],
        searched=[],
        unknowns=[dict(name=name, unit="mol/m^3", low="0", high="4") for name in ("x1", "x2")],
        balances=[dict(unknown="x1", kind="zero_balance", expr="s1 - d * x1 - k * x2"),
                  dict(unknown="x2", kind="zero_balance", expr="s2 - d * x2 - k * x1")],
        formulas=formulas, conditions=conditions, claim_unit="mol/m^3", source_quote=quote)
    return asyncio.run(_run_result(prompt, _core_calls(form)))


@pytest.mark.serial
def test_coupled_rate_balances_certify_the_true_root():
    result = _run(QUOTE, PROMPT, [], [dict(lhs="x1", op=">=", rhs="1.5")])
    assert result.epistemic_verdict == "VERIFIED_DISCOVERY", result.meaningfulness_certificate.failure_reason
    box = result.meaningfulness_certificate.positive_certificate.equilibrium_box
    for name, root in (("x1", 8 / 3), ("x2", 2 / 3)):
        assert box[name][0] - 1e-9 <= root <= box[name][1] + 1e-9


@pytest.mark.serial
@pytest.mark.parametrize("threshold, expected", [("3", "VERIFIED_DISCOVERY"), ("4", "VERIFIED_FALSIFICATION")])
def test_a_formula_over_coupled_unknowns_is_judged_at_the_root(threshold, expected):
    quote = f"Does there exist a stable equilibrium with z >= {threshold} mol/m^3"
    result = _run(quote, PROMPT.replace(QUOTE, quote) + " Here z = x1 + x2.",
                  [dict(name="z", unit="mol/m^3", expr="x1 + x2", origin="user_explicit")],
                  [dict(lhs="z", op=">=", rhs=threshold)])
    assert result.epistemic_verdict == expected, result.meaningfulness_certificate  # z = 10/3 at the root
