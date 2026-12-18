"""`global_max` / `global_min` functionals end to end: certified binding, favourable-bound rule, fail-closed paths."""
from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from types import SimpleNamespace
from unittest import mock

import pytest

import hypo_verify.nl.extrema as extrema
import hypo_verify.research.global_opt as global_opt
from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.authored_cores import p1_core
from tests.audit.harness import ReplayCaller

P1_PROMPT = ("A series-series resonant inductive link has source voltage $V_s = 10\\ \\text{{V}}$, source resistance $R_s = 1.0\\ \\Omega$ and "
             "receiver coil resistance $R_2 = 0.5\\ \\Omega$. With mutual reactance $X_M$ and load resistance $R_L$ the source current is "
             "$I_1 = V_s/(R_s + X_M^2/(R_2+R_L))$, the load power $P_L = X_M^2 I_1^2 R_L/(R_2+R_L)^2$ and the efficiency "
             "$\\eta = P_L/(V_s I_1)$. Let $P_{{L,\\max}}$ be the maximum of $P_L$ over $X_M \\in [0.5, 5]\\ \\Omega$ and "
             "$R_L \\in [0.1, 100]\\ \\Omega$. Does there exist a pair in that box with $\\eta \\ge {eta}$ and $P_L \\ge 0.80\\,P_{{L,\\max}}$?")


def _verdict(eta: str) -> str:
    from hypo_verify.research.pipeline import HypothesisPipeline

    async def go() -> str:
        calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", p1_core(eta))]
        # The box budget is the deterministic work cap; the wall-clock guards only bound a hang, so a loaded host cannot flip the verdict.
        env = {"HYPO_NL_STAGE2": "core", "HYPO_MODE2B_BUDGET_MS": "30000", "HYPO_MODE1_BUDGET_S": "120", "HYPO_MODE1_CALL_MS": "30000"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
            for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY"):
                os.environ.pop(key, None)
            result = await HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp),
                                              nl_caller=ReplayCaller({"calls": calls})).plan_and_run(P1_PROMPT.format(eta=eta))
            return str(result.epistemic_verdict)

    return asyncio.run(go())


def test_the_certified_bracket_matches_the_independent_grid_and_the_favourable_end_is_used():
    asm = assemble_blueprint(IntentCore.model_validate(p1_core()))
    constant = next(s for s in asm.blueprint.symbols if s.name == "P_Lmax")
    assert constant.role == "constant" and constant.provenance == "derived" and constant.unit == "W"
    # P_L >= 0.8 * P_Lmax holds more easily for a SMALLER P_Lmax, so the lower end of the certified maximum is bound
    assert "global_max:P_Lmax:lower" in asm.notes
    assert abs(float(constant.value_expr) - 24.5098039) < 1e-6
    assert any(a.symbol_or_eq_ref == "P_Lmax" and "certified bracket" in a.assumption_text for a in asm.blueprint.assumptions_ledger)


@pytest.mark.serial
def test_true_existence_claim_is_never_falsified_and_false_one_is_certified_falsified():
    # eta reaches 0.67 while P_L >= 0.8 P_Lmax, so "eta >= 0.60" is TRUE: a falsifier must stay inconclusive
    assert not _verdict("0.60").endswith("VERIFIED_FALSIFICATION")
    # no pair reaches eta >= 0.70 at that power: the existence claim is false and certifiably so
    assert _verdict("0.70").endswith("VERIFIED_FALSIFICATION")


@pytest.mark.serial
def test_anti_gaming_a_loose_or_uncertified_extremum_can_not_manufacture_a_falsification():
    real = global_opt.certified_global_extremum
    try:
        # (1) certified but very loose bracket: the favourable (lower) end 10 W makes feasibility easy, so no verdict on slack
        extrema.register_extremum_oracle(lambda *a, **k: SimpleNamespace(
            mode="max", lower=10.0, upper=40.0, certified=True, budget_exhausted=False, boxes_evaluated=1, argext={}))
        assert not _verdict("0.70").endswith("VERIFIED_FALSIFICATION")
        # (2) an uncertified bracket is never bound: assembly fails closed
        extrema.register_extremum_oracle(lambda *a, **k: SimpleNamespace(
            mode="max", lower=24.5, upper=24.6, certified=False, budget_exhausted=True, boxes_evaluated=8, argext={}))
        with pytest.raises(AssemblyError, match="E_UNCERTIFIED_GLOBAL_EXTREMUM"):
            assemble_blueprint(IntentCore.model_validate(p1_core("0.70")))
        assert not _verdict("0.70").endswith("VERIFIED_FALSIFICATION")
    finally:
        extrema.register_extremum_oracle(real)


def _core_with(claim_text: str, **over):
    base = p1_core()
    base["claims"] = [claim(claim_text, "", "", "Does there exist a pair in that box with eta ge 0.60", "1", quantifier="exists_domain")]
    base.update(over)
    return IntentCore.model_validate(base)


def test_claims_the_bound_cannot_serve_are_refused():
    for text in ("eta >= 0.60 or P_L >= 0.80 * P_Lmax", "not (P_L >= 0.80 * P_Lmax)", "P_L == P_Lmax", "P_L * P_Lmax >= 1"):
        with pytest.raises(AssemblyError, match="E_UNCERTIFIED_GLOBAL_EXTREMUM"):
            assemble_blueprint(_core_with(text))
    # opposite ends needed by two comparisons
    with pytest.raises(AssemblyError, match="opposite ends"):
        assemble_blueprint(_core_with("P_L >= 0.80 * P_Lmax and P_L <= 1.2 * P_Lmax"))


def test_target_box_and_equation_hygiene_fail_closed():
    base = p1_core()
    broken = dict(base, functionals=[dict(base["functionals"][0], box=[base["functionals"][0]["box"][0]])])  # R_L left unbound
    with pytest.raises(AssemblyError, match="E_UNCERTIFIED_GLOBAL_EXTREMUM"):
        assemble_blueprint(IntentCore.model_validate(broken))
    reads = dict(base, equations=[*base["equations"], eq("reads", "algebraic_explicit", "I_1", "P_Lmax / V_s")])
    with pytest.raises(AssemblyError, match="E_UNCERTIFIED_GLOBAL_EXTREMUM"):
        assemble_blueprint(IntentCore.model_validate(reads))
    degenerate = dict(base, functionals=[dict(base["functionals"][0], box=[dict(symbol="X_M", low="5", high="0.5"), dict(symbol="R_L", low="0.1", high="100")])])
    with pytest.raises(AssemblyError, match="low < high"):
        assemble_blueprint(IntentCore.model_validate(degenerate))


def test_global_min_binds_the_upper_end_for_a_claim_that_wants_it_small_and_matches_closed_form():
    data = core(
        scientific_domain="MATHEMATICS", problem_summary="parabola minimum", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", "", low="-2", high="2"), q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", "(x - 0.5)^2 + 1.5")],
        functionals=[dict(fn("y_min", "global_min", "y"), box=[dict(symbol="x", low="-2", high="2")])],
        claims=[claim("y_min <= 1.4", "", "", "the minimum of y over x in [-2, 2] is at most 1.4", "1", quantifier="point_eval", time_scope="none")])
    asm = assemble_blueprint(IntentCore.model_validate(data))
    # "y_min <= 1.4" is most true for a SMALL y_min, so the lower end of the certified minimum (1.5 - tol) is bound
    assert "global_min:y_min:lower" in asm.notes
    assert 1.49 < float(next(s for s in asm.blueprint.symbols if s.name == "y_min").value_expr) <= 1.5
