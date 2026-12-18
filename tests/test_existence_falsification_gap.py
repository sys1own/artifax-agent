"""False claims over a small algebraic model: which the certified path falsifies, and which it leaves inconclusive.

Root causes: docs/audit/existence_falsification_gap.md. Cause A (the model-derived range of an observable standing in for
the model) and cause B (the identifiability gate, which a product never passes) are fixed. Cause B is lifted for
refutation only at the time. Since docs/audit/edge4_engine_fixes_2026-12-15.md a static sweep is identified when no input is dead,
so a TRUE claim over live inputs that act jointly (a product) is VERIFIED_DISCOVERY. A TRUE claim never comes out
VERIFIED_FALSIFICATION, and a dead input still blocks both.

A claim is only false here when the prompt states the box. With no stated box the inputs are unbounded and an existence
claim such as `y >= 9` is true: see docs/audit/unstated_domain_falsification.md.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from hypo_verify import _native
from hypo_verify.research import meaningfulness as m
from hypo_verify.research.falsification import _model_constraints, run_mode1_deductive_falsification
from tests.audit.authored import claim, core, eq, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result
from tests.test_falsification_uniqueness_core import fidelity

SUM, PRODUCT, RATIONAL = "x + z", "x * z", "x * z / (1 + x)"  # over x in [2, 4], z in [1, 3]: max 7, 12, 2.4


def _verdict(expr: str, op: str, threshold: float, quantifier: str, boxed: bool) -> str:
    quote = (f"Does there exist (x, z) with y {op} {threshold}" if quantifier == "exists_domain"
             else f"For all (x, z), y {op} {threshold}")
    prompt = f"y = {expr} with x in [2, 4] and z in [1, 3]. {quote}?" if boxed else quote
    response = core(
        scientific_domain="MATHEMATICS", problem_summary="existence", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", low="2", high="4"), q("z", "1", "sweep_param", low="1", high="3"),
                    q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", expr)],
        claims=[claim(f"y {op} {threshold}", "", "", quote, "1", quantifier=quantifier, time_scope="none")])
    return _result_verdict(asyncio.run(_run_result(prompt, _core_calls(response))))


def test_false_universal_claim_is_falsified_when_the_box_is_stated():
    """The control: a counterexample inside the stated box is found today."""
    assert _verdict(SUM, "<=", 5, "forall_domain", boxed=True) == "VERIFIED_FALSIFICATION"


@pytest.mark.parametrize("expr, threshold", [(SUM, 9), (PRODUCT, 20), (RATIONAL, 5)])
def test_false_existence_claim_is_falsified_when_the_box_is_stated(expr, threshold):
    assert _verdict(expr, ">=", threshold, "exists_domain", boxed=True) == "VERIFIED_FALSIFICATION"


@pytest.mark.parametrize("threshold", [
    5,     # the executed base point already violates it
    10,    # only a point near the corner (4, 3) does, which the counterexample search has to find
])
def test_false_universal_claim_over_a_product_is_falsified(threshold):
    assert _verdict(PRODUCT, "<=", threshold, "forall_domain", boxed=True) == "VERIFIED_FALSIFICATION"


@pytest.mark.parametrize("op, threshold, quantifier", [
    ("<=", 12, "forall_domain"),      # true: the maximum is 12
    (">=", 2, "forall_domain"),       # true: the minimum is 2
    (">=", 6, "exists_domain"),       # true at the executed point
])
def test_true_claim_over_a_product_is_verified_never_falsified(op, threshold, quantifier):
    """Both inputs move y (neither column of the sensitivity matrix is dead), so a rank-one Jacobian no longer blocks the proof."""
    assert _verdict(PRODUCT, op, threshold, quantifier, boxed=True) == "VERIFIED_DISCOVERY"


def test_a_false_claim_over_a_model_with_a_dead_parameter_stays_inconclusive():
    """`z` never acts on y over [1, 3]: that is still an identifiability failure, for refutation too. The claim is false
    only for x > 2.5, so the deductive proof (which needs no sensitivity analysis) does not apply."""
    assert _verdict("x + max(0, z - 10)", "<=", 2.5, "forall_domain", boxed=True) == "INCONCLUSIVE_UNVERIFIED"


@pytest.mark.parametrize("op, threshold, expected", [
    ("<=", 20, "VERIFIED_FALSIFICATION"),       # only near the corner (2, 3, 4), where all three inputs have moved
    (">=", 2.44, "VERIFIED_FALSIFICATION"),     # only near the corner (1, 1, 2)
    ("<=", 24, "VERIFIED_DISCOVERY"),           # true: the maximum
    (">=", 2, "VERIFIED_DISCOVERY"),            # true: the minimum
])
def test_a_product_of_three_inputs_is_searched_over_all_three(op, threshold, expected):
    """Only the first two swept inputs are declared as mechanisms; the counterexample search still moves the third."""
    quote = f"For all (a, b, h), y {op} {threshold}"
    prompt = f"y = a * b * h with a in [1, 2], b in [1, 3] and h in [2, 4]. {quote}?"
    response = core(
        scientific_domain="MATHEMATICS", problem_summary="box claim", archetype_hint="PARAM_SWEEP",
        quantities=[q("a", "1", "sweep_param", low="1", high="2"), q("b", "1", "sweep_param", low="1", high="3"),
                    q("h", "1", "sweep_param", low="2", high="4"), q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", "a * b * h")],
        claims=[claim(f"y {op} {threshold}", "", "", quote, "1", quantifier="forall_domain", time_scope="none")])
    assert _result_verdict(asyncio.run(_run_result(prompt, _core_calls(response)))) == expected


def test_the_waiver_covers_only_a_collinear_static_model():
    collinear = m.IdentifiabilityAudit(coupling_passed=False, singular_values=(1.4, 0.0))
    assert m.collinear_only("PARAM_SWEEP", collinear)
    assert not m.collinear_only("ODE_PDE", collinear)
    assert not m.collinear_only("PARAM_SWEEP", collinear.model_copy(update={"dead_parameters": ("z",)}))
    assert not m.collinear_only("PARAM_SWEEP", m.IdentifiabilityAudit(coupling_passed=False))  # no analysis ran


@pytest.mark.parametrize("expr, op, threshold, quantifier, boxed", [
    (SUM, ">=", 7, "exists_domain", True),          # holds only at the corner (4, 3)
    (SUM, ">=", 6.999999, "exists_domain", True),
    (PRODUCT, ">=", 12, "exists_domain", True),
    (PRODUCT, ">=", 12, "exists_domain", False),
    (RATIONAL, ">=", 2.4, "exists_domain", True),
    (PRODUCT, "<=", 12, "forall_domain", False),
    (PRODUCT, "<=", 5, "forall_domain", False),   # no stated box: the invented one must not refute it
    (SUM, "<=", 7, "forall_domain", True),
])
def test_true_claim_is_never_falsified(expr, op, threshold, quantifier, boxed):
    assert _verdict(expr, op, threshold, quantifier, boxed) != "VERIFIED_FALSIFICATION"


@pytest.mark.parametrize("expr, threshold", [(SUM, 9), (PRODUCT, 20)])
def test_true_claim_with_one_input_unbounded_is_never_falsified(expr, threshold):
    """Only x is stated, so z is unbounded and the claim holds; [1, 3] for z is the response's invention. The stated-domain
    gate is what keeps these inconclusive: without it the repair of cause A falsifies both."""
    quote = f"Does there exist (x, z) with y >= {threshold}"
    response = core(
        scientific_domain="MATHEMATICS", problem_summary="existence", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", low="2", high="4"),
                    q("z", "1", "sweep_param", low="1", high="3", origin="assumed_default"), q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", expr)],
        claims=[claim(f"y >= {threshold}", "", "", quote, "1", quantifier="exists_domain", time_scope="none")])
    prompt = f"y = {expr} with x in [2, 4]. {quote}?"
    assert _result_verdict(asyncio.run(_run_result(prompt, _core_calls(response)))) != "VERIFIED_FALSIFICATION"


def _sum_graph(claim_bounds):
    """`exists (x, z): y >= 9` with y = x + z, as the core compiler seals it: y's certified range [3, 7] comes from the model."""
    zero, text = [0] * 7, "y >= 9.0"
    roles = (("x", "CONTROL_PARAM"), ("z", "CONTROL_PARAM"), ("y", "DERIVED_OBSERVABLE"))
    evidence = dict(
        slots=[dict(slot_idx=i, symbol=s, si_dim=zero, role=role) for i, (s, role) in enumerate(roles)],
        equations={"y": dict(kind="ALGEBRAIC", expression="x + z", si_dim=zero)},
        environmental_assumptions=["x >= 2.0 and x <= 4.0", "z >= 1.0 and z <= 3.0"],
        obligations=[dict(id="o1", expression=text, obligation_class="HYPOTHESIS_TARGET", prompt_quote=text,
                          prompt_span=[0, len(text)], provenance=dict(origin="USER_PROMPT", span=[0, len(text)], quote=text))],
        quantifier_mode="EXISTS", mechanism_parameters=[], control_values={}, claim_bounds=claim_bounds)
    domain = {"x": [2.0, 4.0], "z": [1.0, 3.0], "y": [3.0, 7.0]}
    return m.IhcgCompiler().compile_from_prompt(text, evidence, domain, "PARAM_SWEEP")


def _classification(graph) -> str:
    return m.classify_contract_vacuity(graph, list(_model_constraints(graph).values())).classification


def test_without_claimed_inputs_the_model_is_what_refutes_the_claim():
    assert _classification(_sum_graph({})) == "INFEASIBLE_UNDER_MODEL"


def test_claimed_inputs_do_not_move_the_refutation_out_of_the_model():
    assert _classification(_sum_graph({"x": [2.0, 4.0], "z": [1.0, 3.0]})) == "INFEASIBLE_UNDER_MODEL"


def test_mode1_refutes_through_the_model_not_through_the_observable_range():
    graph = _sum_graph({"x": [2.0, 4.0], "z": [1.0, 3.0]})
    certificate = run_mode1_deductive_falsification(graph, fidelity=fidelity())
    assert certificate.passed, certificate.failure_reason


def test_a_monomial_is_collinear_and_not_dead():
    """y = x * z: both relative sensitivities equal y at every anchor, so the rank is 1 while neither parameter is dead.
    The native report calls that active coupling; `default_verification` additionally demands full rank."""
    report = json.loads(_native.py_compute_sensitivity_svd([[t, t] for t in (0.3, 0.6, 1.1)]))
    assert report["rank"] == 1 and report["dead_parameters"] == []
    assert report["active_coupling"] and report["dimensionless_group_collinearity"]
