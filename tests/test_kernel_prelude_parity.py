"""The child-process kernel prelude must agree with the in-process reference implementations.

`runtime/kernel_runner.py::_PY_RUNNER_SOURCE` carries its own copy of the totalized scalar helpers and the stateless
SplitMix64 intrinsics (the child cannot import the parent package). `algorithms/totalized_math.py` and
`algorithms/prng.py` are the reference copies used by the verifiers. Any drift would make a kernel compute different
numbers than the verifier assumes, so each helper is executed inside the isolated child and compared bit-close.
"""
from __future__ import annotations

import math

import pytest

from hypo_verify.algorithms import prng, totalized_math as tm
from hypo_verify.runtime.kernel_runner import IsolatedKernelRunner

# name -> (child expression, reference callable, argument tuples)
CASES = {
    "welford_mean_update": ("welford_mean_update(1.5, 4.0, 3.0)", lambda: tm.welford_mean_update(1.5, 4.0, 3.0)),
    "welford_m2_update": ("welford_m2_update(2.0, 1.5, 2.0, 4.0)", lambda: tm.welford_m2_update(2.0, 1.5, 2.0, 4.0)),
    "welford_cov_update": ("welford_cov_update(0.5, 1.0, 2.0, 3.0, 4.0)", lambda: tm.welford_cov_update(0.5, 1.0, 2.0, 3.0, 4.0)),
    "norm_cdf": ("norm_cdf(0.7)", lambda: tm.norm_cdf(0.7)),
    "norm_cdf_neg": ("norm_cdf(-2.3)", lambda: tm.norm_cdf(-2.3)),
    "norm_ppf_mid": ("norm_ppf(0.3)", lambda: tm.norm_ppf(0.3)),
    "norm_ppf_tail": ("norm_ppf(0.001)", lambda: tm.norm_ppf(0.001)),
    "norm_ppf_clamped": ("norm_ppf(0.0)", lambda: tm.norm_ppf(0.0)),
    "logistic_sigmoid": ("logistic_sigmoid(1.25)", lambda: tm.logistic_sigmoid(1.25)),
    "logistic_sigmoid_saturated": ("logistic_sigmoid(1000.0)", lambda: tm.logistic_sigmoid(1000.0)),
    "logit": ("logit(0.2)", lambda: tm.logit(0.2)),
    "logit_clamped": ("logit(1.0)", lambda: tm.logit(1.0)),
    "hill_eq": ("hill_eq(2.0, 1.5, 3.0)", lambda: tm.hill_eq(2.0, 1.5, 3.0)),
    "hill_eq_zero": ("hill_eq(0.0, 1.5, 3.0)", lambda: tm.hill_eq(0.0, 1.5, 3.0)),
    "michaelis_menten": ("michaelis_menten(2.0, 5.0, 0.5)", lambda: tm.michaelis_menten(2.0, 5.0, 0.5)),
    "kl_term": ("kl_term(0.3, 0.6)", lambda: tm.kl_term(0.3, 0.6)),
    "kl_term_zero": ("kl_term(0.0, 0.6)", lambda: tm.kl_term(0.0, 0.6)),
    "shannon_term": ("shannon_term(0.25)", lambda: tm.shannon_term(0.25)),
    "gammainc_reg": ("gammainc_reg(2.5, 1.5)", lambda: tm.gammainc_reg(2.5, 1.5)),
    "betainc_reg": ("betainc_reg(2.0, 3.0, 0.4)", lambda: tm.betainc_reg(2.0, 3.0, 0.4)),
    "splitmix64": ("float(invar_splitmix64_stateless(42, 7, 3) % 1000003)", lambda: float(prng.invar_splitmix64_stateless(42, 7, 3) % 1000003)),
    "rand_u01": ("invar_rand_u01(42, 7, 3)", lambda: prng.invar_rand_u01(42, 7, 3)),
    "rand_normal": ("invar_rand_normal(42, 7, 3)", lambda: prng.invar_rand_normal(42, 7, 3)),
    "rand_poisson_small": ("invar_rand_poisson(42, 7, 4.5)", lambda: prng.invar_rand_poisson(42, 7, 4.5)),
    "rand_poisson_large": ("invar_rand_poisson(42, 7, 80.0)", lambda: prng.invar_rand_poisson(42, 7, 80.0)),
    "rand_binomial_small": ("invar_rand_binomial(42, 7, 20.0, 0.3)", lambda: prng.invar_rand_binomial(42, 7, 20.0, 0.3)),
    "rand_binomial_large": ("invar_rand_binomial(42, 7, 400.0, 0.3)", lambda: prng.invar_rand_binomial(42, 7, 400.0, 0.3)),
}


def _kernel() -> str:
    names = list(CASES)
    lines = ["def simulation_step(buf, dt):"]
    lines += [f"    buf.data[{i}] = {CASES[name][0]}" for i, name in enumerate(names)]
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def child_values(tmp_path_factory):
    runner = IsolatedKernelRunner(tmp_path_factory.mktemp("prelude_parity"))
    out = runner.run_python(_kernel(), [0.0] * len(CASES), 0.1, 1)
    assert out["finite"], out
    return dict(zip(CASES, out["state"]))


@pytest.mark.parametrize("name", list(CASES))
def test_child_prelude_matches_reference(name, child_values):
    expected = CASES[name][1]()
    assert math.isclose(child_values[name], expected, rel_tol=1e-12, abs_tol=1e-12), (name, child_values[name], expected)


def test_prelude_covers_every_reference_scalar_helper():
    import inspect

    helpers = {n for n, f in inspect.getmembers(tm, inspect.isfunction) if f.__module__ == tm.__name__ and not n.startswith("_")}
    prng_helpers = {n for n in ("invar_splitmix64_stateless", "invar_rand_u01", "invar_rand_normal", "invar_rand_poisson", "invar_rand_binomial")}
    exercised = " ".join(expr for expr, _ in CASES.values())
    missing = sorted(n for n in helpers | prng_helpers if f"{n}(" not in exercised)
    assert not missing, f"helpers without a prelude parity case: {missing}"
