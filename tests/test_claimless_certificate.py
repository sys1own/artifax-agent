"""The compute-only certificate must not claim a bound nobody computed (P1-8 follow-up). Zero LLM calls.

It used to store every observable as `lo == hi == value`, `epsilon_total = 0`, method `ALGEBRAIC_INTERVAL`: a zero-width interval around a
plain kernel float. Now a value carries a real enclosure only when the sealed model is fixed-input and the enclosure contains the kernel
value; every other value says `UNENCLOSED_KERNEL_VALUE`.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.research.epistemic import parse_run_certificate
from tests.audit.authored import claim, core, eq, q
from tests.nl.test_sum_unroll import _exact_gain
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result
from tests.test_mc_statistical_evidence import QUOTE, _response

M = 8
PROMPT = ("An array of M = 8 identical 1-bit threshold comparators with hard threshold 0.50 V measures two sub-threshold DC signals, "
          "s1 = 0.25 V and s2 = 0.40 V. Does increasing per-sensor RMS noise tenfold from 0.02 V to 0.20 V increase the single-shot "
          "discrimination probability P(C(s2) > C(s1)) by at least +0.50?")
SR_QUOTE = "increase the single-shot discrimination probability P(C(s2) > C(s1)) by at least +0.50"


def _exact_run():
    """Compute-only run of the exact M = 8 model (no claim, so nothing is graded and the certificate is the computation's)."""
    from tests.nl.test_sum_unroll import _exact_sr_core

    quote = "Compute the correct-ordering probability of the two readouts at noise 0.02 V and at 0.20 V"
    prompt = ("An array of M = 8 identical 1-bit threshold comparators with hard threshold 0.50 V measures two sub-threshold DC signals, "
              "s1 = 0.25 V and s2 = 0.40 V. " + quote + ".")
    claims = [claim("P_hi", "", "", quote, "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")]
    return asyncio.run(_run_result(prompt, _core_calls(_exact_sr_core(M, claims, "COMPUTE"))))


def test_a_fixed_input_model_carries_real_enclosures_that_contain_the_exact_values():
    result = _exact_run()
    assert _result_verdict(result) == "COMPUTED_NO_CLAIM"
    cert = parse_run_certificate(result.meaningfulness_certificate)  # the receipt verifies
    by_name = {x.name: x for x in cert.quantities}
    assert {x.method for x in cert.quantities} == {"ALGEBRAIC_INTERVAL"}
    for x in cert.quantities:
        assert x.lo <= x.value <= x.hi and x.epsilon_total >= max(x.value - x.lo, x.hi - x.value)
    p_hi = by_name["P_hi"]
    exact = _exact_gain(M, 0.25, 0.40, 0.20)
    assert p_hi.lo <= exact <= p_hi.hi  # the exact probability is inside the certified enclosure
    assert 0 < p_hi.hi - p_hi.lo < 1e-9  # a real interval: not zero width, and tight
    assert "unenclosed" not in result.report and "carry certified enclosures" in result.report


def test_a_sampled_model_is_labelled_unenclosed_and_the_report_does_not_invent_an_interval():
    from tests.test_mc_statistical_evidence import _run

    result = _run("0.5")  # a Monte Carlo contrast: kernel values of one replicate, no certified bound exists
    cert = parse_run_certificate(result.meaningfulness_certificate)
    assert cert.quantities and {x.method for x in cert.quantities} == {"UNENCLOSED_KERNEL_VALUE"}
    assert all(x.lo == x.hi == x.value and x.epsilon_total == 0.0 for x in cert.quantities)
    assert "unenclosed (no certified bound)" in result.report
    assert "carry certified enclosures" not in result.report and "without a certified enclosure" in result.report
    assert "ALGEBRAIC_INTERVAL" not in result.report.split("Computation Certificate")[1]


def test_a_kernel_value_outside_its_enclosure_is_never_forced_into_one(monkeypatch):
    """If the interval evaluator and the kernel disagree, the honest outcome is 'unenclosed', not a widened or shifted interval."""
    import hypo_verify.research.fixed_claims as fc

    real = fc.enclosures
    monkeypatch.setattr(fc, "enclosures", lambda ir: {k: (v[1] + 1.0, v[1] + 2.0) for k, v in (real(ir) or {}).items()})
    result = _exact_run()
    cert = parse_run_certificate(result.meaningfulness_certificate)
    assert cert.quantities and {x.method for x in cert.quantities} == {"UNENCLOSED_KERNEL_VALUE"}


def test_old_certificates_with_zero_width_intervals_still_verify():
    """The schema change is additive: the closed method set only gained a member, so earlier sealed certificates parse unchanged."""
    from hypo_verify.research.claims import ComputationCertificate, ComputedQuantity, seal_computation_certificate

    cert = seal_computation_certificate(ComputationCertificate(
        run_id="old", ihcg_digest="0" * 64, uast_digest="0" * 64, purity_audit={}, quantities=(
            ComputedQuantity(name="x", expression="x", unit="1", value=1.0, lo=1.0, hi=1.0, epsilon_total=0.0, method="ALGEBRAIC_INTERVAL"),),
        claim_set_digest="0" * 64, blake3_receipt="0" * 64))
    assert parse_run_certificate(cert).quantities[0].method == "ALGEBRAIC_INTERVAL"
