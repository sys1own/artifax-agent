"""Offline regression and anti-gaming tests (0 LLM calls) for two universal gaps:

1. ``min`` / ``max`` / ``clamp`` are unit-covariant (positively homogeneous of degree one) on arguments that share ONE SI
   dimension, yet the formal dimensional pass demanded dimensionless arguments, so a current-clamped model was never certified.
2. A ``global_min`` of a model written with ``log10`` and ``pi`` could not be bound (the certified extremum parser knew neither),
   and the claim that reads it then could not be decided (a logarithm of a domain-proven argument above one is a legal
   denominator; a transcendental existence refutation falls back to the native interval enclosure).

Nothing here weakens dimensional soundness or the Claim Lock: mismatched dimensions, transcendental functions of a dimensional
argument, and dropped or altered thresholds all still fail closed.
"""
from __future__ import annotations

import asyncio
import math
import os
import pathlib
from unittest import mock

import pytest

import hypo_verify.research.global_opt  # noqa: F401  (registers the certified extremum oracle)
from hypo_verify.nl import run_frontend
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.extrema import bind_global_functional
from hypo_verify.nl.fidelity import check_fidelity
from hypo_verify.research import meaningfulness as m
from hypo_verify.research.pipeline import HypothesisPipeline
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller

PROVIDER_ENV = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY",
                "HYPO_API_KEY", "INVAR_API_KEY")

CHARGER_PROMPT = (
    r"Consider a current-clamped battery charger supplying a cell with open-circuit voltage $V_{\text{oc}} \in [3.0, 4.25]\ "
    r"\text{V}$ and internal resistance $R_{\text{int}} = 0.08\ \Omega$, regulated toward target voltage $V_{\text{target}} = "
    r"4.25\ \text{V}$ with controller transconductance $g_m = 10.0\ \text{A/V}$, minimum trickle current $I_{\min} = 0.5\ "
    r"\text{A}$, and maximum current limit $I_{\max} = 5.0\ \text{A}$. The unclamped command current is $I_{\text{cmd}} = g_m "
    r"(V_{\text{target}} - V_{\text{oc}})$, the clamped output current is $I_{\text{out}} = \operatorname{clamp}(I_{\text{cmd}}, "
    r"I_{\min}, I_{\max})$, the terminal voltage is $V_{\text{term}} = V_{\text{oc}} + I_{\text{out}} R_{\text{int}}$, and the "
    r"total input power is $P_{\text{in}} = V_{\text{term}} I_{\text{out}}$. Does the total input power satisfy "
    r"$P_{\text{in}} \le 22.0\ \text{W}$ for all open-circuit voltages $V_{\text{oc}} \in [3.0, 4.25]\ \text{V}$?")
CHARGER_QUOTE = (r"Does the total input power satisfy $P_{\text{in}} \le 22.0\ \text{W}$ for all open-circuit voltages "
                 r"$V_{\text{oc}} \in [3.0, 4.25]\ \text{V}$?")

COAX_PROMPT = (
    r"Consider a coaxial transmission line with outer-to-inner conductor radius ratio $r \in [1.5, 12.0]$ (dimensionless), "
    r"free-space wave impedance $Z_{\text{vac}} = 376.730313\ \Omega$, conductor surface resistance $R_s = 0.05\ \Omega$, cable "
    r"length $L = 50.0\ \text{m}$, and outer shield inner radius $b = 0.01\ \text{m}$. The characteristic impedance is $Z_0 = "
    r"(Z_{\text{vac}} / (2.0 \pi)) \ln(r)$, the dimensionless resistive loss factor is $g = (R_s / Z_0) (L / b) (1.0 + r)$, and "
    r"the logarithmic power loss index is $L_{\text{loss}} = 10.0 \log_{10}(1.0 + g)$ (dimensionless). Let $L_{\min}$ be the "
    r"global minimum of $L_{\text{loss}}$ over $r \in [1.5, 12.0]$. Does there exist a radius ratio $r \in [1.5, 12.0]$ that "
    r"simultaneously achieves $L_{\text{loss}} \le 1.03\,L_{\min}$ (dimensionless) and $Z_0 \ge 125.0\ \Omega$?")
COAX_QUOTE = (r"Does there exist a radius ratio $r \in [1.5, 12.0]$ that simultaneously achieves $L_{\text{loss}} \le "
              r"1.03\,L_{\min}$ (dimensionless) and $Z_0 \ge 125.0\ \Omega$?")


def _charger(out_expr: str = "clamp(I_cmd, I_min, I_max)") -> dict:
    return core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="Current-clamped charger input power", archetype_hint="PARAM_SWEEP",
        question_kind="UNIVERSAL",
        quantities=[q("V_oc", "V", "sweep_param", low="3.0", high="4.25"), q("R_int", "Ohm", "parameter", "0.08", sign="positive"),
                    q("V_target", "V", "parameter", "4.25", sign="positive"), q("g_m", "A/V", "parameter", "10.0", sign="positive"),
                    q("I_min", "A", "parameter", "0.5", sign="positive"), q("I_max", "A", "parameter", "5.0", sign="positive"),
                    q("I_cmd", "A", "derived"), q("I_out", "A", "derived"), q("V_term", "V", "derived"), q("P_in", "W", "derived")],
        equations=[eq("cmd", "algebraic_explicit", "I_cmd", "g_m * (V_target - V_oc)"),
                   eq("out", "algebraic_explicit", "I_out", out_expr),
                   eq("term", "algebraic_explicit", "V_term", "V_oc + I_out * R_int"),
                   eq("pin", "algebraic_explicit", "P_in", "V_term * I_out")],
        claims=[claim("P_in <= 22.0", "", "", CHARGER_QUOTE, "W", quantifier="forall_domain", time_scope="none")])


def _coax(predicate: str = "L_loss <= 1.03 * L_min and Z_0 >= 125.0") -> dict:
    functional = dict(fn("L_min", "global_min", "L_loss"), box=[dict(symbol="r", low="1.5", high="12.0")])
    return core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="Coaxial line loss versus impedance", archetype_hint="PARAM_SWEEP",
        question_kind="EXISTENTIAL",
        quantities=[q("r", "1", "sweep_param", low="1.5", high="12.0"), q("Z_vac", "Ohm", "parameter", "376.730313", sign="positive"),
                    q("R_s", "Ohm", "parameter", "0.05", sign="positive"), q("L", "m", "parameter", "50.0", sign="positive"),
                    q("b", "m", "parameter", "0.01", sign="positive"), q("Z_0", "Ohm", "derived", sign="positive"),
                    q("g", "1", "derived", sign="positive"), q("L_loss", "1", "derived")],
        equations=[eq("z0", "algebraic_explicit", "Z_0", "(Z_vac / (2.0 * pi)) * ln(r)"),
                   eq("g", "algebraic_explicit", "g", "(R_s / Z_0) * (L / b) * (1.0 + r)"),
                   eq("loss", "algebraic_explicit", "L_loss", "10.0 * log10(1.0 + g)")],
        functionals=[functional],
        claims=[claim(predicate, "", "", COAX_QUOTE, "", quantifier="exists_domain", time_scope="none")])


def _pipeline(prompt: str, form: dict, root: pathlib.Path):
    calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", form),
             _call("nl_stage2_core_sample", form), _call("nl_stage2_core_sample", form)]
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3", "HYPO_MODE2B_BUDGET_MS": "30000"}):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(root, workspace_root=root, nl_caller=ReplayCaller({"calls": calls}))
        return asyncio.run(pipe.plan_and_run(prompt))


def _frontend(prompt: str, form: dict):
    calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", form),
             _call("nl_stage2_core_sample", form), _call("nl_stage2_core_sample", form)]
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3"}):
        return asyncio.run(run_frontend(prompt, mode="research", llm_caller=ReplayCaller({"calls": calls})))


# ---------------------------------------------------------------------------------------------------------------------
# Fix 1: dimension-homogeneous min / max / clamp
# ---------------------------------------------------------------------------------------------------------------------

def test_current_clamped_charger_is_certified_with_all_eight_gates(tmp_path):
    result = _pipeline(CHARGER_PROMPT, _charger(), tmp_path)
    certificate = result.meaningfulness_certificate
    gates = m.meaningfulness_gates(certificate)
    assert all(gates.values()), gates
    assert str(result.epistemic_verdict) == "VERIFIED_DISCOVERY"
    assert certificate.positive_certificate.mode == "DUAL_MODE2B_UNIVERSAL_INTERVAL"


@pytest.mark.parametrize("out_expr", [
    "max(V_oc, I_max)",             # V against A
    "clamp(I_cmd, V_oc, I_max)",    # A, V, A
    "exp(V_oc)",                    # a transcendental function of a dimensional argument
])
def test_dimension_mismatches_still_fail_closed(out_expr):
    fe = _frontend(CHARGER_PROMPT, _charger(out_expr))
    assert not fe.ok
    assert "E_DIMENSIONAL_MISMATCH" in fe.failure_summary()


def test_the_rejected_charger_is_never_verified(tmp_path):
    result = _pipeline(CHARGER_PROMPT, _charger("max(V_oc, I_max)"), tmp_path)
    assert str(result.epistemic_verdict) == "INCONCLUSIVE_UNVERIFIED"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 2: global_min with log10 / pi, a logarithmic denominator, and the claim lock around the conjunct
# ---------------------------------------------------------------------------------------------------------------------

def _fidelity(predicate: str):
    blueprint = assemble_blueprint(IntentCore.model_validate(_coax(predicate)), user_prompt=COAX_PROMPT).blueprint
    return check_fidelity(blueprint, user_prompt=COAX_PROMPT, mode="research")


def test_global_min_of_a_log10_pi_model_binds_to_the_independent_closed_form():
    c = IntentCore.model_validate(_coax())
    bound = bind_global_functional(c, c.functionals[0], ["L_loss <= 1.03 * L_min and Z_0 >= 125.0"])
    # independent dense grid of 10 log10(1 + g) over r in [1.5, 12]
    best = min(10.0 * math.log10(1.0 + 0.05 / (376.730313 / (2.0 * math.pi) * math.log(r)) * (50.0 / 0.01) * (1.0 + r))
               for r in (1.5 + 10.5 * i / 200000 for i in range(200001)))
    assert bound.lower <= best + 1e-9 and best <= bound.upper + 1e-9
    assert bound.upper - bound.lower < 2e-6
    # `L_loss <= 1.03 * L_min` is most true for a LARGE L_min: the upper end is used, so a falsification holds a fortiori
    assert bound.side == "upper" and bound.value == bound.upper


def test_conjunct_claim_over_a_global_min_passes_fidelity_without_repair():
    assert _fidelity("L_loss <= 1.03 * L_min and Z_0 >= 125.0").ok
    fe = _frontend(COAX_PROMPT, _coax())
    assert fe.ok and fe.compile_repair_count == 0


@pytest.mark.parametrize("predicate", [
    "L_loss <= 1.03 * L_min",                      # the Z_0 >= 125.0 conjunct is dropped
    "Z_0 >= 125.0",                                # the loss clause is dropped
    "L_loss <= 1.10 * L_min and Z_0 >= 125.0",     # the 1.03 threshold is altered
    "L_loss <= 1.03 * L_min and Z_0 >= 100.0",     # the 125.0 threshold is altered
])
def test_dropped_or_altered_clauses_still_trip_the_claim_lock(predicate):
    result = _fidelity(predicate)
    assert not result.ok
    assert "E_GAMED_CLAIM_DEMOTION" in {d.error_code for d in result.diagnostics}


def test_coaxial_line_claim_is_falsified_with_all_eight_gates(tmp_path):
    result = _pipeline(COAX_PROMPT, _coax(), tmp_path)
    certificate = result.meaningfulness_certificate
    gates = m.meaningfulness_gates(certificate)
    assert all(gates.values()), gates
    assert str(result.epistemic_verdict) == "VERIFIED_FALSIFICATION"
    assert certificate.falsification_certificate.mode == "MODE2B_EXHAUSTIVE_ENCLOSURE"
    # independent check: no radius satisfies both clauses
    def loss(r: float) -> float:
        z0 = 376.730313 / (2.0 * math.pi) * math.log(r)
        return 10.0 * math.log10(1.0 + 0.05 / z0 * (50.0 / 0.01) * (1.0 + r))
    grid = [1.5 + 10.5 * i / 100000 for i in range(100001)]
    lmin = min(loss(r) for r in grid)
    assert not any(loss(r) <= 1.03 * lmin and 376.730313 / (2.0 * math.pi) * math.log(r) >= 125.0 for r in grid)


def test_a_true_conjunct_claim_is_not_falsified(tmp_path):
    """The Mode 2B fallback may only ever refute: loosen the impedance requirement so witnesses exist (r ~ 3.6 has Z_0 ~ 77)."""
    form = _coax("L_loss <= 1.03 * L_min and Z_0 >= 70.0")
    form["claims"][0]["source_quote"] = COAX_QUOTE.replace("125.0", "70.0")
    prompt = COAX_PROMPT.replace("125.0", "70.0")
    result = _pipeline(prompt, form, tmp_path)
    assert str(result.epistemic_verdict) != "VERIFIED_FALSIFICATION"
