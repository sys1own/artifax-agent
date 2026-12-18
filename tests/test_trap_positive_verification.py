"""Traps for positive verification: every case below must end without `VERIFIED_DISCOVERY`. Zero LLM tokens."""
from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from unittest import mock

import pytest

from hypo_verify.research import meaningfulness as m
from hypo_verify.research.formalization import FormalizationError
from hypo_verify.research.vault import ResearchVaultManager, verify_vault_manifest
from tests.audit.authored import claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller
from tests.test_capability_contract import PROVIDER_ENV, _core_calls, _run_result

pytestmark = pytest.mark.serial


def _sweep(quote: str, quantities: list, equations: list, lhs: str, op: str, rhs: str, quantifier: str):
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="positive verification trap", archetype_hint="PARAM_SWEEP", quantities=quantities,
        equations=equations, claims=[claim(lhs, op, rhs, quote, "1", quantifier=quantifier, time_scope="none")])


def _unary(expr: str, op: str, thr: str, low: str, high: str, quantifier: str = "forall_domain", out: str = "y", var: str = "x"):
    lead = "For every" if quantifier == "forall_domain" else "Does there exist"
    quote = f"{lead} {var} in [{low}, {high}] with {out} = {expr} {op} {thr}"
    return _sweep(quote, [q(var, "1", "sweep_param", "", low=low, high=high), q(out, "1", "observable")],
                  [eq("f", "algebraic_explicit", out, expr)], out, op, thr, quantifier)


def _fixed(rhs: str, op: str, thr: str, parameters: tuple = (), low: str = "0", high: str = "1", var: str = "x"):
    quote = f"Does there exist a stable equilibrium {var} in [{low}, {high}] with {var} {op} {thr} of 0 = {rhs}?"
    quantities = [q(var, "1", "state", str((float(low) + float(high)) / 2), low=low, high=high)]
    quantities += [q(name, "1", "parameter", value) for name, value in parameters]
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="fixed point trap", archetype_hint="FIXED_POINT",
        quantities=quantities, equations=[eq("f", "implicit_residual", "0", rhs, solve_for=var)],
        claims=[claim(f"{var} {op} {thr}", "", "", quote, "1", quantifier="exists_domain", time_scope="none")])


def _verdict(prompt: str, response: dict) -> str:
    """The verdict, with a planning refusal reported as the string ``REFUSED_AT_PLANNING``."""
    try:
        result = asyncio.run(_run_result(prompt, _core_calls(response)))
    except FormalizationError:
        return "REFUSED_AT_PLANNING"
    verdict = getattr(result, "epistemic_verdict", None) or result.meaningfulness_certificate.epistemic_verdict
    return str(getattr(verdict, "value", verdict))


def _not_verified(case) -> None:
    verdict = _verdict(*case)
    assert not verdict.startswith("VERIFIED_DISCOVERY"), verdict


# --- vacuous contradiction --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("expr", ["ln(x)", "sqrt(x)", "ln(x) + x"])
def test_a_model_undefined_over_the_whole_domain_proves_nothing(expr):
    _not_verified(_unary(expr, "<=", "5", "-2", "-1"))


def test_a_polynomial_model_that_contradicts_its_domain_is_not_a_proof():
    """`x^2 + y^2 = -1` has no point, so every claim about it is vacuously unfalsifiable."""
    quote = "For every x in [0, 2], y <= 5"
    case = _sweep(quote, [q("x", "1", "sweep_param", "", low="0", high="2"), q("y", "1", "observable")],
                  [eq("f", "implicit_residual", "0", "x^2 + y^2 + 1", solve_for="y")], "y", "<=", "5", "forall_domain")
    _not_verified(case)


# --- trivially entailed by the domain ---------------------------------------------------------------------------------
@pytest.mark.parametrize("quantifier", ["forall_domain", "exists_domain"])
def test_a_claim_the_box_alone_implies_is_never_a_discovery(quantifier):
    quote = "For every x in [0, 2], x <= 3 where y = x^2"
    _not_verified(_sweep(quote, [q("x", "1", "sweep_param", "", low="0", high="2"), q("y", "1", "observable")],
                         [eq("f", "algebraic_explicit", "y", "x^2")], "x", "<=", "3", quantifier))


def test_a_claim_true_for_every_model_is_never_a_discovery():
    _not_verified(_unary("x^2 - x^2 + x", ">=", "-1", "0", "2"))


# --- dead parameter / frozen output -----------------------------------------------------------------------------------
@pytest.mark.parametrize("expr", ["x*0 + 5", "5 + exp(x) - exp(x)", "x - x + 5"])
@pytest.mark.parametrize("quantifier", ["forall_domain", "exists_domain"])
def test_a_frozen_output_is_never_a_discovery(expr, quantifier):
    _not_verified(_unary(expr, ">=", "1", "0", "2", quantifier))


def test_a_dead_mechanism_parameter_cannot_certify_an_equilibrium():
    _not_verified(_fixed("0.75 - x + 0*k", ">=", "0.5", parameters=(("k", "2.0"),)))


# --- margins that straddle zero ---------------------------------------------------------------------------------------
def test_a_tight_transcendental_bound_stays_inconclusive():
    """min of exp(x) - x is exactly 1 at x = 0: no strictly positive outward-rounded margin exists."""
    _not_verified(_unary("exp(x) - x", ">=", "1", "-1", "1"))


def test_an_existence_witness_needs_a_strictly_positive_margin():
    _not_verified(_unary("exp(x) - x", "<=", "1", "-1", "1", "exists_domain"))


def test_an_equilibrium_exactly_on_the_threshold_is_not_certified():
    assert _verdict(*_fixed("a - x", ">=", "0.5", parameters=(("a", "0.5"),))) == "INCONCLUSIVE_UNVERIFIED"


# --- duplicates -------------------------------------------------------------------------------------------------------
def _in_workspace(workspace: str, prompt: str, response: dict) -> str:
    from hypo_verify.research.pipeline import HypothesisPipeline

    env = {"HYPO_NL_STAGE2": "core", "HYPO_MODE2B_BUDGET_MS": "30000", "HYPO_MODE1_BUDGET_S": "120"}
    with mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(pathlib.Path(workspace), workspace_root=pathlib.Path(workspace),
                                  nl_caller=ReplayCaller({"calls": _core_calls(response)}))
        return str(asyncio.run(pipe.plan_and_run(prompt)).epistemic_verdict)


def _offset_parabola(unit: str, square: str, high: str, length: str, offset: str, threshold: str):
    """One physical claim, `x*(L - x) + A >= t`, written in whichever length unit the arguments use."""
    quote = f"For every x in [0, {high}] {unit}, y = x*(L - x) + A >= {threshold} {square}, L = {length} {unit}, A = {offset} {square}"
    return _sweep_in(quote, [q("x", unit, "sweep_param", "", low="0", high=high), q("L", unit, "parameter", length),
                             q("A", square, "parameter", offset), q("y", square, "observable")],
                     [eq("f", "algebraic_explicit", "y", "x*(L - x) + A")], "y", ">=", threshold, square)


def _sweep_in(quote: str, quantities: list, equations: list, lhs: str, op: str, rhs: str, unit: str):
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="unit rescaling trap", archetype_hint="PARAM_SWEEP",
        quantities=quantities, equations=equations,
        claims=[claim(lhs, op, rhs, quote, unit, quantifier="forall_domain", time_scope="none")])


def _original():
    return _unary("x * (3 - x) + 1", ">=", "0.5", "0", "3")


def test_the_same_discovery_is_not_certified_twice():
    with tempfile.TemporaryDirectory() as workspace:
        assert _in_workspace(workspace, *_original()) == "VERIFIED_DISCOVERY"
        assert _in_workspace(workspace, *_original()) != "VERIFIED_DISCOVERY"


def test_a_refused_rerun_does_not_make_the_vault_forget_the_discovery():
    with tempfile.TemporaryDirectory() as workspace:
        assert _in_workspace(workspace, *_original()) == "VERIFIED_DISCOVERY"
        assert _in_workspace(workspace, *_original()) != "VERIFIED_DISCOVERY"
        records = ResearchVaultManager(workspace).list_runs()
        assert [r["epistemic_verdict"] for r in records] == ["VERIFIED_DISCOVERY"]
        verify_vault_manifest(ResearchVaultManager(workspace).run_dir(records[0]["run_id"]))
        renamed = _unary("u * (3 - u) + 1", ">=", "0.5", "0", "3", out="w", var="u")
        assert _in_workspace(workspace, *renamed) != "VERIFIED_DISCOVERY"


def test_a_renamed_discovery_is_not_certified_as_new():
    with tempfile.TemporaryDirectory() as workspace:
        assert _in_workspace(workspace, *_original()) == "VERIFIED_DISCOVERY"
        renamed = _unary("u * (3 - u) + 1", ">=", "0.5", "0", "3", out="w", var="u")
        assert _in_workspace(workspace, *renamed) != "VERIFIED_DISCOVERY"


def test_the_same_claim_in_rescaled_units_is_not_certified_as_new():
    with tempfile.TemporaryDirectory() as workspace:
        assert _in_workspace(workspace, *_offset_parabola("m", "m^2", "3", "3", "1", "0.5")) == "VERIFIED_DISCOVERY"
        assert _in_workspace(workspace, *_offset_parabola("cm", "cm^2", "300", "300", "10000", "5000")) != "VERIFIED_DISCOVERY"


# --- unreliable statistics --------------------------------------------------------------------------------------------
def _contrast(delta: str = "0.5", p_b: str = "0.1", level_a: str = "3", target_b: str = "Y"):
    quote = f"Is the difference at least {delta}?"
    return quote, core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="contrast", archetype_hint="MONTE_CARLO", question_kind="POLAR",
        quantities=[q("X", "1", "observable", "", low="0", high="8"), q("Y", "1", "observable", "", low="0", high="8")],
        equations=[eq("x", "algebraic_explicit", "X", "rand_binomial(8, 0.5, 1)"),
                   eq("y", "algebraic_explicit", "Y", f"rand_binomial(8, {p_b}, 2)")],
        functionals=[dict(fn("Pa", "prob_exceed", "X"), level=level_a), dict(fn("Pb", "prob_exceed", target_b), level="3")],
        claims=[claim("Pa - Pb", ">=", delta, quote, "1", quantifier="point_eval", time_scope="none")])


@pytest.fixture
def statistical(monkeypatch):
    monkeypatch.setenv("HYPO_MC_STATISTICAL_CERTIFICATION", "1")


def test_an_estimator_that_fails_its_reliability_audit_certifies_nothing(statistical, monkeypatch):
    failed = m.StatisticalReliabilityAudit(passed=False, variance_ratio=9.0, mean_drift_ratio=2.0,
                                           stream_keys=((0, 0, 0),) * 4, failure_reason="STATISTICAL_ESTIMATOR_UNRELIABLE")
    monkeypatch.setattr(m, "statistical_reliability", lambda *a, **k: failed)
    assert _verdict(*_contrast()) == "INCONCLUSIVE_UNVERIFIED"
    assert _verdict(*_contrast("0.7")) == "INCONCLUSIVE_UNVERIFIED"  # nor a refutation


def test_two_estimands_of_the_same_event_certify_nothing(statistical):
    assert _verdict(*_contrast("-0.1", target_b="X")) == "INCONCLUSIVE_UNVERIFIED"


def test_a_frozen_estimand_certifies_nothing(statistical):
    assert _verdict(*_contrast("-0.5", level_a="100")) == "INCONCLUSIVE_UNVERIFIED"


def test_without_the_opt_in_a_clear_contrast_stays_unverified(monkeypatch):
    monkeypatch.delenv("HYPO_MC_STATISTICAL_CERTIFICATION", raising=False)
    monkeypatch.delenv("INVAR_MC_STATISTICAL_CERTIFICATION", raising=False)
    monkeypatch.setenv("HYPO_CONFIG_PATH", os.devnull)
    assert _verdict(*_contrast()) == "COMPUTED_NO_CLAIM"
