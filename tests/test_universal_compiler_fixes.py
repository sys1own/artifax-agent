"""Offline regression & anti-gaming tests for the 3 universal compiler/routing fixes (0 LLM calls):

1. Deterministic verbatim ``source_quote`` grounding & shared-sentence conjuncts (with anti-gaming claim-drop check).
2. ``FIXED_POINT_STABILITY`` vs ``EQUILIBRIUM_VALUE_CLAIM`` feasibility routing & ``tanh``/``sinh``/``cosh`` saddle certification.
3. Non-autonomous ODE time clock ``t`` lowering & ``T_CONST_PARAM_WRITE`` preservation on real parameters.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
from unittest import mock

import pytest

from hypo_verify import _native
from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.fidelity import check_fidelity
from hypo_verify.research.default_verification import UnsupportedVerification, _Kernel
from hypo_verify.research.feasibility import evaluate_research_feasibility
from hypo_verify.research.pipeline import HypothesisPipeline
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller

PROVIDER_ENV = (
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "HYPO_NL_API_KEY",
    "HYPO_API_KEY",
)

TEST1_PROMPT = (
    r"Consider an enzyme-catalyzed bioreactor operating at temperature $T \in [290.0, 360.0]\ \text{K}$, "
    r"with gas constant $R = 8.314\ \text{J/(mol}\cdot\text{K)}$, activation energy $E_a = 50000.0\ \text{J/mol}$, "
    r"reference temperature $T_{\text{ref}} = 300.0\ \text{K}$, reference catalytic rate "
    r"$r_0 = 1.0\ \text{mol/(m}^3\cdot\text{s)}$, denaturation midpoint temperature $T_m = 335.0\ \text{K}$, "
    r"and denaturation transition width $w_T = 5.0\ \text{K}$. The intrinsic catalytic rate is "
    r"$r_{\text{cat}} = r_0 \exp((E_a / R) (1.0 / T_{\text{ref}} - 1.0 / T))$, the active enzyme fraction is "
    r"$f_{\text{act}} = 1.0 / (1.0 + \exp((T - T_m) / w_T))$, and the effective reaction rate is "
    r"$r_{\text{eff}} = r_{\text{cat}} f_{\text{act}}$. Let $r_{\max}$ be the global maximum of $r_{\text{eff}}$ "
    r"over $T \in [290.0, 360.0]\ \text{K}$. Does there exist a temperature $T \in [290.0, 360.0]\ \text{K}$ "
    r"that simultaneously achieves $r_{\text{eff}} \ge 0.90\,r_{\max}$ and $f_{\text{act}} \ge 0.82$ (dimensionless)?"
)

TEST2_PROMPT = (
    r"Consider a two-node recurrent nonlinear voltage circuit with node voltages $v_1, v_2$ (in $\text{V}$) "
    r"governed by $dv_1/dt = -\gamma v_1 + \alpha \tanh(\beta v_2) + I_1$ and "
    r"$dv_2/dt = -\gamma v_2 + \alpha \tanh(\beta v_1) + I_2$, where leak rate $\gamma = 1.0\ \text{s}^{-1}$, "
    r"coupling gain $\alpha = 2.0\ \text{V/s}$, activation slope $\beta = 1.5\ \text{V}^{-1}$, and constant drive "
    r"inputs $I_1 = 0.1\ \text{V/s}$ and $I_2 = 0.1\ \text{V/s}$. Does this system admit a unique, locally "
    r"asymptotically stable equilibrium $(v_1^*, v_2^*)$ within the box $v_1 \in [-0.4, 0.6]\ \text{V}$ and "
    r"$v_2 \in [-0.4, 0.6]\ \text{V}$?"
)

TEST3_PROMPT = (
    r"Consider a periodically driven damped nonlinear pendulum with angular displacement $\theta(t)$ "
    r"(dimensionless) governed by $\ddot{\theta} + c \dot{\theta} + \omega_n^2 \sin(\theta) = a_0 \cos(\omega t)$ "
    r"over $t \in [0.0, 15.0]\ \text{s}$, with damping coefficient $c = 0.4\ \text{s}^{-1}$, natural angular "
    r"frequency $\omega_n = 2.0\ \text{s}^{-1}$, forcing amplitude $a_0 = 1.5\ \text{s}^{-2}$, initial conditions "
    r"$\theta(0) = 0.0$ (dimensionless) and $\dot{\theta}(0) = 0.0\ \text{s}^{-1}$, and swept driving frequency "
    r"$\omega \in [0.5, 4.5]\ \text{s}^{-1}$. Does the maximum absolute angular displacement over "
    r"$t \in [0.0, 15.0]\ \text{s}$ satisfy $\max |\theta(t)| \le 0.90$ (dimensionless) for every driving "
    r"frequency $\omega \in [0.5, 4.5]\ \text{s}^{-1}$?"
)


def _bioreactor_core(*, drop_second_conjunct: bool = False) -> dict:
    claims = [
        {**claim("r_eff", ">=", "0.90 * r_max", "r_eff >= 0.90 * r_max", "", quantifier="exists_domain", time_scope="none"), "name": "claim_1"},
    ]
    if not drop_second_conjunct:
        claims.append(
            {**claim("f_act", ">=", "0.82", "f_act >= 0.82", "1", quantifier="exists_domain", time_scope="none"), "name": "claim_2"},
        )
    return core(
        scientific_domain="BIOCHEM_SYSTEMS",
        problem_summary="enzyme bioreactor optimal temperature trade-off",
        question_kind="EXISTENTIAL",
        archetype_hint="PARAM_SWEEP",
        quantities=[
            q("T", "K", "sweep_param", "", low="290.0", high="360.0", sign="positive"),
            q("R", "J/(mol*K)", "parameter", "8.314", sign="positive"),
            q("E_a", "J/mol", "parameter", "50000.0", sign="positive"),
            q("T_ref", "K", "parameter", "300.0", sign="positive"),
            q("r_0", "mol/(m^3*s)", "parameter", "1.0", sign="positive"),
            q("T_m", "K", "parameter", "335.0", sign="positive"),
            q("w_T", "K", "parameter", "5.0", sign="positive"),
            q("r_cat", "mol/(m^3*s)", "observable"),
            q("f_act", "1", "observable"),
            q("r_eff", "mol/(m^3*s)", "observable"),
        ],
        equations=[
            eq("r_cat", "algebraic_explicit", "r_cat", "r_0 * exp((E_a / R) * (1.0 / T_ref - 1.0 / T))"),
            eq("f_act", "algebraic_explicit", "f_act", "1.0 / (1.0 + exp((T - T_m) / w_T))"),
            eq("r_eff", "algebraic_explicit", "r_eff", "r_cat * f_act"),
        ],
        functionals=[
            {
                "name": "r_max",
                "op": "global_max",
                "target": "r_eff",
                "window_low": "",
                "window_high": "",
                "box": [{"symbol": "T", "low": "290.0", "high": "360.0"}],
                "level": "",
            },
        ],
        claims=claims,
    )


async def _run_pipeline(prompt: str, core_payload: dict):
    calls = [
        _call("nl_stage1", None, "authored derivation"),
        _call("nl_stage2_core", core_payload),
    ]
    env = {
        "HYPO_NL_STAGE2": "core",
        "HYPO_MODE2B_BUDGET_MS": "30000",
        "HYPO_MODE1_BUDGET_S": "120",
        "HYPO_MODE1_CALL_MS": "30000",
    }
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(
            pathlib.Path(tmp),
            workspace_root=pathlib.Path(tmp),
            nl_caller=ReplayCaller({"calls": calls}),
        )
        return await pipe.plan_and_run(prompt)


# ---------------------------------------------------------------------------
# Fix 1: Verbatim source_quote grounding & anti-gaming conjunct lock
# ---------------------------------------------------------------------------


def test_fix1_latex_conjunct_grounding_and_verified_discovery():
    from hypo_verify.nl.target_schemas import classify_target

    assert classify_target(TEST1_PROMPT) == "PARAM_SWEEP_GLOBAL_EXTREMUM"
    payload = _bioreactor_core(drop_second_conjunct=False)
    asm = assemble_blueprint(IntentCore.model_validate(payload), user_prompt=TEST1_PROMPT)
    assert any(n.startswith("grounded_source_quote:") for n in asm.notes)
    assert any(n.startswith("existence_claims_rejoined:") for n in asm.notes)

    comp = compile_blueprint(asm.blueprint, user_prompt=TEST1_PROMPT, mode="research")
    assert comp.ok, [(d.error_code, d.math_explanation) for d in comp.diagnostics]

    result = asyncio.run(_run_pipeline(TEST1_PROMPT, payload))
    verdict = str(getattr(result.epistemic_verdict, "value", result.epistemic_verdict))
    assert verdict == "VERIFIED_DISCOVERY", verdict


def test_fix1_dropped_conjunct_still_triggers_gamed_claim_demotion():
    payload = _bioreactor_core(drop_second_conjunct=True)
    asm = assemble_blueprint(IntentCore.model_validate(payload), user_prompt=TEST1_PROMPT)
    fid = check_fidelity(asm.blueprint, user_prompt=TEST1_PROMPT, mode="research")
    assert not fid.ok
    codes = {d.error_code for d in fid.diagnostics}
    assert "E_GAMED_CLAIM_DEMOTION" in codes, codes


# ---------------------------------------------------------------------------
# Fix 2: FIXED_POINT_STABILITY routing + tanh/sinh/cosh + saddle falsification
# ---------------------------------------------------------------------------


def test_fix2_feasibility_routes_box_stability_and_refuses_root_value_claim():
    # 1. Offline heuristic routes box-bounded equilibrium stability to FIXED_POINT_STABILITY
    offline = asyncio.run(evaluate_research_feasibility(TEST2_PROMPT, llm_complete=None, use_llm=False))
    assert str(getattr(offline.verdict, "value", offline.verdict)) == "OPTIMAL_DIRECT"
    assert offline.matched_target_id == "FIXED_POINT_STABILITY"

    # 2. Even if an LLM wrongly returns EQUILIBRIUM_VALUE_CLAIM on TEST2_PROMPT, routing safeguards it
    async def _bad_llm(_prompt: str) -> str:
        return json.dumps({
            "verdict": "REFUSED_UNSUITABLE",
            "rationale": "Equilibrium value claim",
            "unsupported_class": "EQUILIBRIUM_VALUE_CLAIM",
            "matched_target_id": None,
            "missing_required_inputs": [],
        })

    rescued = asyncio.run(evaluate_research_feasibility(TEST2_PROMPT, llm_complete=_bad_llm, use_llm=True))
    assert str(getattr(rescued.verdict, "value", rescued.verdict)) == "OPTIMAL_DIRECT"
    assert rescued.matched_target_id == "FIXED_POINT_STABILITY"

    # 3. Scalar implicit root-value comparison STILL refuses as EQUILIBRIUM_VALUE_CLAIM
    root_val_prompt = "Does the root x* of x = cos(x) satisfy x* >= 0.75?"
    refused = asyncio.run(evaluate_research_feasibility(root_val_prompt, llm_complete=_bad_llm, use_llm=True))
    assert str(getattr(refused.verdict, "value", refused.verdict)) == "REFUSED_UNSUITABLE"
    assert refused.unsupported_class == "EQUILIBRIUM_VALUE_CLAIM"

    # 4. STATISTICAL_MONTE_CARLO_CLAIM remains fail-closed
    async def _mc_refusal(_prompt: str) -> str:
        return json.dumps({
            "verdict": "REFUSED_UNSUITABLE",
            "rationale": "Expectation over random inputs",
            "unsupported_class": "STATISTICAL_MONTE_CARLO_CLAIM",
            "matched_target_id": None,
            "missing_required_inputs": [],
        })

    mc_prompt = "For X ~ Normal(0, 1), does E[X^2] exceed 0.9?"
    mc_res = asyncio.run(evaluate_research_feasibility(mc_prompt, llm_complete=_mc_refusal, use_llm=True))
    assert str(getattr(mc_res.verdict, "value", mc_res.verdict)) == "REFUSED_UNSUITABLE"
    assert mc_res.unsupported_class == "STATISTICAL_MONTE_CARLO_CLAIM"


def test_fix2_tanh_toggle_saddle_certifies_verified_falsification_and_hyperbolic_derivatives():
    from hypo_verify.research import meaningfulness as m

    # Verify sinh and cosh certificate derivatives work in Rust Krawczyk
    sinh_expr = m._json(m._csel(m._parse("sinh(x0)")))
    k_sinh = json.loads(_native.py_certify_krawczyk_fixed_point([sinh_expr], [0.0], 0.1))
    assert k_sinh["certified"] is True

    cosh_minus_2 = m._json(m._csel(m._parse("cosh(x0) - 2")))
    k_cosh = json.loads(_native.py_certify_krawczyk_fixed_point([cosh_minus_2], [1.3169578969], 0.05))
    assert k_cosh["certified"] is True

    # End-to-end 2-node tanh toggle saddle system -> VERIFIED_FALSIFICATION
    quote = (
        r"Does this system admit a unique, locally asymptotically stable equilibrium $(v_1^*, v_2^*)$ "
        r"within the box $v_1 \in [-0.4, 0.6]\ \text{V}$ and $v_2 \in [-0.4, 0.6]\ \text{V}$?"
    )
    payload = core(
        scientific_domain="ENGINEERING_CTRL",
        problem_summary="two-node recurrent tanh voltage circuit equilibrium stability",
        question_kind="EXISTENTIAL",
        archetype_hint="FIXED_POINT",
        quantities=[
            q("v_1", "V", "state", "0.1", low="-0.4", high="0.6"),
            q("v_2", "V", "state", "0.1", low="-0.4", high="0.6"),
            q("gamma", "1/s", "parameter", "1.0", sign="positive"),
            q("alpha", "V/s", "parameter", "2.0"),
            q("beta", "1/V", "parameter", "1.5"),
            q("I_1", "V/s", "parameter", "0.1"),
            q("I_2", "V/s", "parameter", "0.1"),
        ],
        equations=[
            eq("b1", "implicit_residual", "0", "-gamma * v_1 + alpha * tanh(beta * v_2) + I_1", solve_for="v_1"),
            eq("b2", "implicit_residual", "0", "-gamma * v_2 + alpha * tanh(beta * v_1) + I_2", solve_for="v_2"),
        ],
        claims=[
            claim(
                "(v_1 >= -0.4) and (v_1 <= 0.6) and (v_2 >= -0.4) and (v_2 <= 0.6)",
                "",
                "",
                quote,
                "V",
                quantifier="exists_domain",
                time_scope="none",
            )
        ],
    )
    result = asyncio.run(_run_pipeline(TEST2_PROMPT, payload))
    verdict = str(getattr(result.epistemic_verdict, "value", result.epistemic_verdict))
    assert verdict == "VERIFIED_FALSIFICATION", verdict


# ---------------------------------------------------------------------------
# Fix 3: Non-autonomous ODE time clock t + T_CONST_PARAM_WRITE preservation
# ---------------------------------------------------------------------------


def _driven_pendulum_core() -> dict:
    quote = (
        r"Does the maximum absolute angular displacement over $t \in [0.0, 15.0]\ \text{s}$ "
        r"satisfy $\max |\theta(t)| \le 0.90$ (dimensionless) for every driving frequency "
        r"$\omega \in [0.5, 4.5]\ \text{s}^{-1}$?"
    )
    return core(
        scientific_domain="ENGINEERING_CTRL",
        problem_summary="driven damped nonlinear pendulum resonance bound",
        question_kind="UNIVERSAL",
        independent_var="t",
        horizon_low="0.0",
        horizon_high="15.0",
        archetype_hint="ODE_PDE",
        quantities=[
            # Deliberately leave value_expr empty to verify t initializes to domain_low=0.0, not midpoint 7.5
            q("t", "s", "independent_var", "", low="0.0", high="15.0"),
            q("theta", "1", "state", "0.0"),
            q("theta_dot", "1/s", "state", "0.0"),
            q("c", "1/s", "parameter", "0.4", sign="positive"),
            q("omega_n", "1/s", "parameter", "2.0", sign="positive"),
            q("a_0", "1/s^2", "parameter", "1.5"),
            q("omega", "1/s", "sweep_param", "", low="0.5", high="4.5", sign="positive"),
        ],
        equations=[
            eq("d_theta", "ode", "d(theta)/dt", "theta_dot"),
            eq("d_theta_dot", "ode", "d(theta_dot)/dt", "-c * theta_dot - omega_n^2 * sin(theta) + a_0 * cos(omega * t)"),
        ],
        functionals=[
            fn("theta_peak", "abs_max", "theta"),
        ],
        claims=[
            claim("theta_peak", "<=", "0.90", quote, "1", quantifier="forall_domain", time_scope="always"),
        ],
    )


def test_fix3_nonautonomous_ode_time_clock_certifies_and_protects_real_params():
    payload = _driven_pendulum_core()
    result = asyncio.run(_run_pipeline(TEST3_PROMPT, payload))
    verdict = str(getattr(result.epistemic_verdict, "value", result.epistemic_verdict))
    assert verdict == "VERIFIED_FALSIFICATION", verdict

    # Verify time clock started at 0.0 and stayed inside [0.0, 15.0]
    t_idx = result.blueprint.variable_map["t"]
    assert result.blueprint.contracts[0].initial_state[t_idx] == pytest.approx(0.0)
    assert result.ihcg.omega["t"] == (0.0, 15.0)

    # Anti-gaming: writing to a real constant parameter (`c`) MUST still trip T_CONST_PARAM_WRITE
    c_idx = result.blueprint.variable_map["c"]
    tampered_code = result.blueprint.code_template.replace(
        "buf.data[" + str(t_idx) + "] = t",
        f"buf.data[{t_idx}] = t\n    buf.data[{c_idx}] = c + 0.1 * dt",
    )
    from types import SimpleNamespace
    from hypo_verify.runtime.kernel_runner import IsolatedKernelRunner

    with tempfile.TemporaryDirectory() as tmp:
        machine = SimpleNamespace(bridge=IsolatedKernelRunner(pathlib.Path(tmp)))
        with pytest.raises(UnsupportedVerification, match="T_CONST_PARAM_WRITE"):
            _Kernel(machine, result, tampered_code)
