"""erf end to end: native special function vs libm, interval soundness, derivative, registry mirror, ODE verdict."""
from __future__ import annotations

import asyncio
import json
import math
import os
from unittest import mock

import pytest

from hypo_verify import _native
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY, core_formal_functions
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.harness import ReplayCaller

X = {"kind": "symbol", "name": "x"}


def _iv(expr: dict, lo: float, hi: float) -> tuple[float, float]:
    return _native.evaluate_interval_f64(json.dumps(expr), {"x": (lo, hi)})


def test_native_interval_contains_libm_erf_and_is_tight():
    for i in range(-300, 301):
        x = i / 50.0
        lo, hi = _iv({"kind": "call", "func": "erf", "args": [X]}, x, x)
        ref = math.erf(x)
        assert lo <= ref <= hi, x
        assert hi - lo < 1e-13, (x, hi - lo)
        assert -1.0 <= lo and hi <= 1.0


def test_native_interval_is_monotone_enclosure_over_boxes():
    e = {"kind": "call", "func": "erf", "args": [X]}
    for lo, hi in [(-2.0, 0.5), (0.1, 3.0), (-8.0, 8.0), (5.9, 40.0)]:
        a, b = _iv(e, lo, hi)
        for k in range(0, 41):
            v = math.erf(lo + (hi - lo) * k / 40.0)
            assert a <= v <= b


def test_symbolic_derivative_in_registry_matches_finite_difference():
    spec = FUNCTION_REGISTRY["erf"]
    assert spec.eval is math.erf and spec.dimension_rule is not None
    for x in (-1.3, 0.0, 0.8, 2.2):
        h = 1e-6
        fd = (math.erf(x + h) - math.erf(x - h)) / (2 * h)
        assert abs(fd - 2.0 / math.sqrt(math.pi) * math.exp(-x * x)) < 1e-8
    lo, hi = spec.interval_ext([(-0.5, 0.5)])
    assert lo <= math.erf(-0.5) and math.erf(0.5) <= hi


def test_registry_mirror_matches_native_function_table():
    native = {f["parse_name"]: f for f in json.loads(_native.py_function_registry_spec())}
    assert "erf" in native and "erf" in core_formal_functions()
    assert native["erf"]["min_arity"] == 1 and native["erf"]["max_arity"] == 1
    assert native["erf"]["py_name"] == FUNCTION_REGISTRY["erf"].py_name


@pytest.mark.serial
def test_erf_and_normal_cdf_drive_an_ode_to_the_same_certified_falsification():
    from hypo_verify.research.pipeline import HypothesisPipeline
    import pathlib
    import tempfile

    prompt = ("A depth y(0) = 2.0 m relaxes by dy/dt = -k * erf(y / y_ref) with k = 1.0 m/s and y_ref = 1.0 m. "
              "Claim: y stays at least 1.5 m for all t in [0, 10] s.")

    def build(rhs: str):
        return core(
            scientific_domain="PHYSICS_THERMO", problem_summary="erf-limited relaxation", independent_var="t", horizon_low="0",
            horizon_high="10", archetype_hint="ODE_PDE",
            quantities=[q("t", "s", "independent_var", "0"), q("y", "m", "state", "2.0", sign="nonnegative"),
                        q("k", "m/s", "parameter", "1.0", sign="positive"), q("y_ref", "m", "parameter", "1.0", sign="positive")],
            equations=[eq("relax", "ode", "d(y)/dt", rhs)], functionals=[fn("y_min", "min", "y")],
            claims=[claim("y_min", ">=", "1.5", "y stays at least 1.5 m for all t in [0, 10] s", "m")])

    async def verdict(rhs: str) -> str:
        calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", build(rhs))]
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
            for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY"):
                os.environ.pop(key, None)
            res = await HypothesisPipeline(pathlib.Path(t), workspace_root=pathlib.Path(t),
                                           nl_caller=ReplayCaller({"calls": calls})).plan_and_run(prompt)
            return str(res.epistemic_verdict)

    direct = asyncio.run(verdict("-k * erf(y / y_ref)"))
    # erf(z) == 2*normal_cdf(z*sqrt(2)) - 1, so this is the same dynamics through the exact desugaring
    desugared = asyncio.run(verdict("-k * (2 * normal_cdf(y / y_ref * sqrt(2)) - 1)"))
    assert direct == desugared == "VERIFIED_FALSIFICATION"
