"""Stage 2 answers seen live: a threshold question written as a claim on `max(X)`, and a `d_2` declared as `d2`.

Zero LLM calls: the forms are authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.target_schemas import classify_target, target_form_to_intent_core
from tests.test_capability_contract import _core_calls, _run_result


def _given(name, value, unit="1"):
    return dict(name=name, unit=unit, value=value, sign="unspecified", origin="user_explicit")


def _formula(name, expr, unit="1"):
    return dict(name=name, unit=unit, expr=expr, origin="user_explicit")


def _sweep(quote, quantifier, searched, parameters, formulas, op, threshold, *, extremum="P_max", condition_on=None):
    target = formulas[-1]["name"]
    return dict(schema_version="invar.form.sweep.v1", reasoning_notes="", verdict="FORMALISED", note="",
                problem_summary="sweep", scientific_domain="ENGINEERING_CTRL", quantifier=quantifier, parameters=parameters,
                searched=[dict(name=searched[0], unit="1", low=searched[1], high=searched[2], sign="unspecified")],
                formulas=formulas, extrema=[dict(name=extremum, mode="global_max", of=target)],
                conditions=[dict(lhs=condition_on or extremum, op=op, rhs=threshold)], claim_unit="1", source_quote=quote)


def _power(threshold: str):
    quote = f"Does there exist R in [0.5, 50] with P >= {threshold}"
    prompt = f"With V = 24 * (12 * R / (12 + R)) / (4 + 12 * R / (12 + R)) and P = V * V / R. {quote}?"
    return prompt, _sweep(quote, "exists_domain", ("R", "0.5", "50"), [],
                          [_formula("V", "24 * (12 * R / (12 + R)) / (4 + 12 * R / (12 + R))"), _formula("P", "V * V / R")],
                          ">=", threshold)


def _rate(condition_on=None):
    quote = "For every tau in [0.5, 10] we have C <= 1.25"
    prompt = f"With C = 3 * (exp(-0.2 * tau) - exp(-0.6 * tau)). {quote}."
    return prompt, _sweep(quote, "forall_domain", ("tau", "0.5", "10"), [],
                          [_formula("C", "3 * (exp(-0.2 * tau) - exp(-0.6 * tau))")], "<=", "1.25",
                          extremum="max_C", condition_on=condition_on)


@pytest.mark.serial
@pytest.mark.parametrize("case, verdict, mode", [
    (lambda: _power("20"), "VERIFIED_DISCOVERY", "DUAL_MODE2A_EXISTENCE_WITNESS"),
    (lambda: _power("32"), "VERIFIED_FALSIFICATION", None),
    (lambda: _rate(), "VERIFIED_DISCOVERY", "DUAL_MODE2B_UNIVERSAL_INTERVAL"),
    (lambda: _rate(condition_on="C"), "VERIFIED_DISCOVERY", "DUAL_MODE2B_UNIVERSAL_INTERVAL"),  # an unread extremum
])
def test_a_threshold_written_on_the_maximum_is_judged_pointwise(case, verdict, mode):
    prompt, form = case()
    result = asyncio.run(_run_result(prompt, _core_calls(form)))
    certificate = result.meaningfulness_certificate
    assert result.epistemic_verdict == verdict, getattr(certificate, "failure_reason", certificate)
    if mode:
        assert certificate.positive_certificate.mode == mode


def _claims(form, prompt):
    assembled = assemble_blueprint(target_form_to_intent_core(form, prompt=prompt), user_prompt=prompt)
    return [(c.predicate_expr, c.quantifier) for c in assembled.blueprint.intent_items], assembled.notes


def test_the_restated_claim_keeps_its_comparator_and_threshold():
    prompt, form = _power("32")
    claims, notes = _claims(form, prompt)
    assert claims == [("P >= 32", "exists_domain")] and "extremum_claim_pointwise:P_max" in notes


@pytest.mark.parametrize("change", [
    {"quantifier": "forall_domain"},                                       # "max >= c" is not "every point >= c"
    {"conditions": [{"lhs": "P", "op": ">=", "rhs": "0.9 * P_max"}]},      # the extremum is compared with the model
])
def test_a_claim_that_is_not_an_equivalent_threshold_keeps_its_extremum(change):
    prompt, form = _power("20")
    _, notes = _claims({**form, **change}, prompt)
    assert not any(n.startswith("extremum_claim_pointwise") for n in notes)


def test_a_quantity_named_like_an_operator_takes_an_alias():
    quote = "Does there exist x in [0, 2] with y >= 1"
    prompt = f"With y = d_2 * x and d_2 = 1.2. {quote}?"
    form = _sweep(quote, "exists_domain", ("x", "0", "2"), [_given("d2", "1.2")], [_formula("y", "d2 * x")], ">=", "1",
                  condition_on="y")
    core = target_form_to_intent_core(form, prompt=prompt)
    assert "d_2" in {q.name for q in core.quantities} and "d2" not in {q.name for q in core.quantities}
    assert core.equations[0].rhs == "d_2 * x" and core.claims[0].source_quote == quote


def test_a_system_that_admits_a_stable_equilibrium_gets_the_stability_form():
    prompt = ("dx/dt = 1 - x. Does this system admit a unique, locally asymptotically stable equilibrium within the box "
              r"$x \in [0.5, 4.0]$?")
    assert classify_target(prompt) == "FIXED_POINT_STABILITY"
