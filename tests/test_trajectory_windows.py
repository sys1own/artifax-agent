"""Windowed / peak-magnitude trajectory functionals: dense output, Rust-vs-Python agreement, fail-closed windows, verdicts."""
from __future__ import annotations

import asyncio
import math
import os
import pathlib
import random
import tempfile
from unittest import mock

import pytest

from hypo_verify import _native
from hypo_verify.research.meaningfulness import windowed_quadratic_peak
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller


def _signal(rng: random.Random):
    a, w, d, p = rng.uniform(0.5, 2.0), rng.uniform(1.0, 4.0), rng.uniform(0.05, 0.4), rng.uniform(0.0, 3.0)
    times = [i * 0.02 for i in range(501)]
    return times, [a * math.exp(-d * t) * math.cos(w * t + p) for t in times]


def test_rust_and_python_windowed_peaks_agree_on_random_smooth_signals():
    rng = random.Random(20260101)
    for _ in range(40):
        times, values = _signal(rng)
        lo = rng.uniform(0.0, 4.0); hi = rng.uniform(lo + 0.5, 9.99)
        for minimum, fold in ((False, False), (True, False), (False, True)):
            py = windowed_quadratic_peak(times, values, (lo, hi), minimum=minimum, fold_abs=fold)
            rs = _native.py_windowed_trajectory_peak(times, values, lo, hi, minimum, fold)
            assert abs(py[0] - rs[0]) <= 1e-12 * max(1.0, abs(py[0])) and abs(py[1] - rs[1]) <= 1e-9


def test_window_is_a_real_restriction_and_matches_the_analytic_peak():
    times = [i * 0.01 for i in range(1001)]
    values = [math.exp(-0.3 * t) * math.cos(5 * t) for t in times]
    whole = windowed_quadratic_peak(times, values, None, fold_abs=True)[0]
    windowed = windowed_quadratic_peak(times, values, (3.0, 10.0), fold_abs=True)[0]
    truth = max(abs(math.exp(-0.3 * t) * math.cos(5 * t)) for t in (3 + i * 1e-5 for i in range(700001)))
    assert whole > 0.99 and abs(windowed - truth) < 1e-6 and windowed < 0.5 * whole


def test_windows_outside_the_horizon_or_malformed_fail_closed():
    times = [i * 0.1 for i in range(101)]; values = [math.sin(t) for t in times]
    for window in ((-1.0, 5.0), (3.0, 10.5), (5.0, 5.0), (6.0, 4.0), (math.nan, 5.0)):
        with pytest.raises(ValueError):
            windowed_quadratic_peak(times, values, window)
        with pytest.raises(ValueError):
            _native.py_windowed_trajectory_peak(times, values, window[0], window[1], False, False)
    with pytest.raises(ValueError):
        _native.py_windowed_trajectory_peak(times, values, 1.0, None, False, False)
    with pytest.raises(ValueError):  # abs fold of a minimum is not a defined functional
        windowed_quadratic_peak(times, values, (1.0, 5.0), minimum=True, fold_abs=True)


PROMPT = ("A damped mass-spring oscillator has m = 1.0 kg, k = 25 N/m and damping c = 0.6 N*s/m, released from x(0) = 0.10 m "
          "with v(0) = 0. Claim: the displacement amplitude max |x(t)| over the window t in [3, 10] s stays below {thr} m.")


def _oscillator(threshold: str, lo: str = "3", hi: str = "10", op: str = "abs_max"):
    return core(
        scientific_domain="PHYSICS_THERMO", problem_summary="Damped oscillator window amplitude", independent_var="t",
        horizon_low="0", horizon_high="10", archetype_hint="ODE_PDE",
        quantities=[q("t", "s", "independent_var", "0"), q("x", "m", "state", "0.10"), q("v", "m/s", "state", "0"),
                    q("m", "kg", "parameter", "1.0", sign="positive"), q("k", "N/m", "parameter", "25", sign="positive"),
                    q("c", "N*s/m", "parameter", "0.6", sign="positive")],
        equations=[eq("kin", "ode", "d(x)/dt", "v"), eq("dyn", "ode", "d(v)/dt", "-(k * x + c * v) / m")],
        functionals=[fn("A_win", op, "x", lo, hi)],
        claims=[claim("A_win", "<", threshold,
                      f"the displacement amplitude max |x(t)| over the window t in [3, 10] s stays below {threshold} m", "m")])


def _verdict(threshold: str, **kw) -> str:
    from hypo_verify.research.pipeline import HypothesisPipeline

    async def go() -> str:
        calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", _oscillator(threshold, **kw))]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
            for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY"):
                os.environ.pop(key, None)
            result = await HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp),
                                              nl_caller=ReplayCaller({"calls": calls})).plan_and_run(PROMPT.format(thr=threshold))
            return str(result.epistemic_verdict)

    return asyncio.run(go())


@pytest.mark.serial
def test_window_amplitude_claim_is_falsified_only_when_the_windowed_peak_exceeds_it():
    # envelope ~ 0.10 e^{-0.3 t}/sqrt(1-zeta^2): about 0.0407 at t = 3 (peak magnitude in [3, 10] is just below it)
    assert _verdict("0.02").endswith("VERIFIED_FALSIFICATION")
    assert _verdict("0.03").endswith("VERIFIED_FALSIFICATION")
    # 0.045 holds on [3, 10] although the whole-horizon peak (0.10) would violate it: a claim that is true must never be falsified
    assert not _verdict("0.045").endswith("VERIFIED_FALSIFICATION")


@pytest.mark.serial
def test_a_window_outside_the_horizon_is_refused_before_sealing():
    from hypo_verify.nl.core_schema import IntentCore  # noqa: F401  (schema accepts it; lowering must reject)
    assert not _verdict("0.02", lo="3", hi="12").endswith("VERIFIED_FALSIFICATION")
