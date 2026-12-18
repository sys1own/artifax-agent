"""A claim on a formula that a rate reads is judged like a claim on any other formula.

Zero LLM calls: the forms are authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.test_capability_contract import _core_calls, _run_result


def _run(rate: str, quantifier: str, quote: str, threshold: str):
    prompt = f"Consider dx/dt = {rate} with y = 2 * x, k = 1, x(0) = 1, t from 0 to 1. {quote}?"
    form = dict(
        schema_version="invar.form.ode.v1", reasoning_notes="", verdict="FORMALISED", note="",
        problem_summary="decay", scientific_domain="MATHEMATICS", time_name="t", time_unit="1", t_start="0", t_end="1",
        parameters=[dict(name="k", unit="1", value="1", sign="unspecified", origin="user_explicit")], searched=[],
        states=[dict(name="x", unit="1", initial="1", sign="unspecified")],
        rates=[dict(state="x", expr=rate, guard="")],
        formulas=[dict(name="y", unit="1", expr="2 * x", origin="user_explicit")], functionals=[],
        quantifier=quantifier, conditions=[dict(lhs="y", op=">=", rhs=threshold)], claim_unit="1", source_quote=quote)
    return asyncio.run(_run_result(prompt, _core_calls(form)))


# Both rates are dx/dt = -x, so y falls from 2 to 0.736; only the second one reads y.
@pytest.mark.serial
@pytest.mark.parametrize("rate", ["-k * x", "-k * y / 2"])
@pytest.mark.parametrize("quantifier, question, threshold, expected", [
    ("at_final_time", "At t = 1, is y >= {}", "1", "VERIFIED_FALSIFICATION"),
    ("forall_domain", "On t in [0, 1], is y >= {}", "1", "VERIFIED_FALSIFICATION"),
    ("exists_domain", "Is there a t in [0, 1] with y >= {}", "3", "VERIFIED_FALSIFICATION"),
    ("at_final_time", "At t = 1, is y >= {}", "0.5", "INCONCLUSIVE_UNVERIFIED"),  # true: a claim is sealed, no ODE proof
])
def test_a_formula_claim_does_not_depend_on_whether_a_rate_reads_it(rate, quantifier, question, threshold, expected):
    result = _run(rate, quantifier, question.format(threshold), threshold)
    assert result.epistemic_verdict == expected, result
