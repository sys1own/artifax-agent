"""2-DOF autonomous nonlinear mechanical vibration (cubic nonlinear energy sink) with a derived energy-ratio functional.

Offline replay of the live failure `E_UNSUPPORTED_FUNCTIONAL@functionals:E_max_ratio (op=max, window=[8.0,8.0])`: the model
reduces the DERIVED observable `E_ratio = E / E0` (not a raw ODE state) at the single time t = 8.0 s. The functional is a point
query, so the horizon integrates exactly to t = 8 (never silently stretched) and the claim is verified / falsified on the
real sealed system. Zero network calls.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from typing import Any
from unittest import mock

import pytest

from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.sample import evaluate_payload
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller

QUOTE = "E(8.0 s) <= 0.15 E(0)"
PROMPT = ("Consider a 2-DOF autonomous mechanical vibration system: a primary oscillator (m1 = 10.0 kg, k1 = 400.0 N/m, "
          "c1 = 1.0 N*s/m) coupled to a purely cubic nonlinear energy sink (m2 = 1.0 kg, knl = 250.0 N/m^3, c2 = 1.2 N*s/m), "
          "starting from x1(0) = 0, x2(0) = 0, x2'(0) = 0 and x1'(0) = {v0} m/s. Total mechanical energy is "
          "E = m1 x1'^2/2 + m2 x2'^2/2 + k1 x1^2/2 + knl (x1 - x2)^4/4. Does the sink satisfy " + QUOTE + "?")


def _nes(v0: str, op: str = "max", lo: str = "8.0", hi: str = "8.0", horizon_high: str = "") -> dict[str, Any]:
    return core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="2-DOF cubic nonlinear energy sink energy ratio at t = 8 s",
        independent_var="t", horizon_low="0", horizon_high=horizon_high, archetype_hint="ODE_PDE",
        quantities=[q("t", "s", "independent_var", "0"), q("x1", "m", "state", "0"), q("y1", "m/s", "state", v0),
                    q("x2", "m", "state", "0"), q("y2", "m/s", "state", "0"),
                    q("m1", "kg", "parameter", "10.0", sign="positive"), q("k1", "N/m", "parameter", "400.0", sign="positive"),
                    q("c1", "N*s/m", "parameter", "1.0", sign="positive"), q("m2", "kg", "parameter", "1.0", sign="positive"),
                    q("knl", "N/m^3", "parameter", "250.0", sign="positive"), q("c2", "N*s/m", "parameter", "1.2", sign="positive"),
                    q("E0", "J", "parameter", repr(0.5 * 10.0 * float(v0) ** 2), sign="positive"),
                    q("E", "J", "observable"), q("E_ratio", "1", "observable")],
        equations=[eq("kin1", "ode", "d(x1)/dt", "y1"), eq("kin2", "ode", "d(x2)/dt", "y2"),
                   eq("dyn1", "ode", "d(y1)/dt", "-(c1 * y1 + k1 * x1 + c2 * (y1 - y2) + knl * (x1 - x2)^3) / m1"),
                   eq("dyn2", "ode", "d(y2)/dt", "-(c2 * (y2 - y1) + knl * (x2 - x1)^3) / m2"),
                   eq("energy", "algebraic_explicit", "E", "0.5 * m1 * y1^2 + 0.5 * m2 * y2^2 + 0.5 * k1 * x1^2 + 0.25 * knl * (x1 - x2)^4"),
                   eq("ratio", "algebraic_explicit", "E_ratio", "E / E0")],
        functionals=[fn("E_max_ratio", op, "E_ratio", lo, hi)],
        claims=[claim("E_max_ratio", "<=", "0.15", QUOTE, "1", quantifier="at_final_time", time_scope="at_end")])


def test_the_live_failing_shape_now_compiles_with_a_terminal_horizon_and_a_derived_observable() -> None:
    for kw in (dict(), dict(horizon_high="10"), dict(horizon_high="8.0"), dict(op="final"), dict(op="min")):
        ev = evaluate_payload(0, "t", _nes("3.0", **kw), prompt=PROMPT.format(v0="3.0"), locked_symbols=frozenset())
        res = ev.compile
        assert res is not None and res.ok, (kw, ev.error, res.diagnostics if res else None)
        assert res.horizon_override == (0.0, 8.0), kw  # the point query at t = 8 integrates exactly to t = 8
        assert res.blueprint.functionals[0].op == "final" and not res.blueprint.functionals[0].window_low
        assert res.sealed_sciir is not None
        again = compile_blueprint(res.blueprint, mode="research", user_prompt=PROMPT.format(v0="3.0"))
        assert again.ok and again.blueprint_digest == res.blueprint_digest  # idempotent: re-compiling the normal form is stable


def _run(v0: str):
    from hypo_verify.research.pipeline import HypothesisPipeline

    async def go():
        calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", _nes(v0))]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
            for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY"):
                os.environ.pop(key, None)
            return await HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp),
                                            nl_caller=ReplayCaller({"calls": calls})).plan_and_run(PROMPT.format(v0=v0))

    return asyncio.run(go())


@pytest.mark.serial
def test_the_energy_ratio_claim_is_decided_end_to_end() -> None:
    """P1-1c / P1-1e. Independent reference (RK45, rtol 1e-10): E(8)/E(0) = 0.175 at v0 = 0.3 and 5.0e-3 at v0 = 3.0.

    * v0 = 0.3: the claim `<= 0.15` is false; the pipeline reaches VERIFIED_FALSIFICATION (it compiles, passes nontriviality,
      the algebraic chain E -> E_ratio -> E_max_ratio executes in dependency order, and the canonical signature falls back to the
      finer dimensioned form because the Pi group needs a rational power of a sign-indefinite quantity).
    * v0 = 3.0: the claim is true, but a universal claim over an ODE with every control pinned cannot be verified (no swept
      mechanism parameter for a null intervention), so the run stays fail-closed INCONCLUSIVE_UNVERIFIED. It is NEVER falsified.
    """
    false_claim = _run("0.3")
    assert str(false_claim.epistemic_verdict).endswith("VERIFIED_FALSIFICATION")
    true_claim = _run("3.0")
    text = str(true_claim.meaningfulness_certificate)
    assert str(true_claim.epistemic_verdict).endswith("INCONCLUSIVE_UNVERIFIED")
    for gone in ("NONTRIVIALITY_UNDECIDED", "ALGEBRAIC_EXECUTABLE_VALUE_MISMATCH", "E_UNSUPPORTED_FUNCTIONAL", "Pi groups"):
        assert gone not in text, gone
    assert "no declared mechanism" in text
