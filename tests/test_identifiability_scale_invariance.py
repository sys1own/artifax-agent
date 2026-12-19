"""v1.5 P1-B: the identifiability audit is scale invariant (single authorised frozen-core file, zero tokens).

Live v1.4 evidence: an active law of order 1e-14..1e-26 (a Landauer power, a metrology length) failed
`IDENTIFIABILITY_FAILED` because its sensitivity columns were divided by max(1, |f|) while multiplied by a parameter factor
up to 1e9, so they fell under the SVD dead threshold. The audit now builds dimensionless elasticities
(df/dp * p_scale / y_scale). These tests pin both halves of the contract:

* every ACTIVE law passes `phi_active` (no dead parameter) over 60 orders of magnitude;
* every genuinely DEAD parameter (exactly zero influence, or floating-point noise) still fails closed at every magnitude.
"""
from __future__ import annotations

import json
import math

import pytest

from hypo_verify import _native
from hypo_verify.research.default_verification import scale_invariant_sensitivity_rows

SCALES = (1e-30, 9.57e-26, 1e-14, 1e-12, 1.0, 1e14, 1e30)
DEAD_TOL = 1e-10  # the native gate's column-norm threshold (py_compute_sensitivity_svd default)


def _audit(parameters, omega, margin_of, base):
    """Run the production row builder and the production SVD gate on a synthetic functional."""
    def evaluate(overrides):
        return [margin_of(overrides)]
    rows = scale_invariant_sensitivity_rows(parameters, omega, evaluate, [margin_of(base)])
    return json.loads(_native.py_compute_sensitivity_svd(rows))


@pytest.mark.parametrize("scale", SCALES)
def test_active_single_parameter_law_is_identifiable_at_every_magnitude(scale):
    bound = 2.2 * scale
    report = _audit(["p"], {"p": (1.0, 2.0)}, lambda o: bound - scale * o["p"], {"p": 1.5})
    assert report["dead_parameters"] == []
    assert report["column_norms"][0] > 1e-3, report  # O(1) elasticity, not ~1e-11
    assert report["singular_values"][0] > 1e-3


@pytest.mark.parametrize("scale", SCALES)
def test_active_two_parameter_product_law_is_identifiable_at_every_magnitude(scale):
    """P_vis = f_bit * kB * T * ln 2 shape: a huge-range input times a tiny constant."""
    kb_ln2 = 9.57e-24 / 1e1 * scale  # arbitrary tiny/huge coefficient carried by the scale
    omega = {"f_bit": (1e9, 1e11), "T": (250.0, 350.0)}
    bound = 1.1 * kb_ln2 * 1e11 * 350.0
    report = _audit(["f_bit", "T"], omega, lambda o: bound - kb_ln2 * o["f_bit"] * o["T"], {"f_bit": 5e10, "T": 300.0})
    assert report["dead_parameters"] == []
    assert min(report["column_norms"]) > 1e-3, report


def test_sql_metrology_law_is_identifiable():
    """sigma_sql = 1.75e-12 * exp(-r) over squeezing r in [0, 3]."""
    s0 = 1.75e-12
    report = _audit(["r"], {"r": (0.0, 3.0)}, lambda o: 1.8e-12 - s0 * math.exp(-o["r"]), {"r": 1.5})
    assert report["dead_parameters"] == [] and report["column_norms"][0] > 1e-2


@pytest.mark.parametrize("scale", (1e-30, 1e-26, 1e-14, 1.0, 1e20, 1e30))
def test_anti_gaming_exactly_dead_parameter_still_fails_closed(scale):
    """y = c + 0 * p_dead: the parameter does nothing at ANY magnitude, so the gate must still name it dead."""
    omega = {"q": (1.0, 2.0), "p_dead": (1.0, 2.0)}
    report = _audit(["q", "p_dead"], omega, lambda o: 2.5 * scale - (scale * o["q"] + 0.0 * o["p_dead"]),
                    {"q": 1.5, "p_dead": 1.5})
    assert report["dead_parameters"] == [1], report
    assert report["column_norms"][0] > 1e-3 and report["column_norms"][1] <= DEAD_TOL


@pytest.mark.parametrize("scale, eps", ((1e-26, 1e-15), (1e-26, 1e-16), (1.0, 1e-16), (1.0, 1e-15), (1e20, 1e-15), (1e30, 1e-16)))
def test_anti_gaming_roundoff_dead_parameter_still_fails_closed(scale, eps):
    """y = c * (1 + eps * p_dead): a relative influence at floating-point roundoff is not an active mechanism."""
    omega = {"q": (1.0, 2.0), "p_dead": (1.0, 2.0)}
    report = _audit(["q", "p_dead"], omega,
                    lambda o: 2.5 * scale - scale * o["q"] * (1.0 + eps * o["p_dead"]), {"q": 1.5, "p_dead": 1.5})
    assert 1 in report["dead_parameters"], report
    assert report["column_norms"][0] > 1e-3


def test_single_dead_parameter_alone_is_dead_at_tiny_scale():
    report = _audit(["p_dead"], {"p_dead": (1.0, 2.0)}, lambda o: 1e-26 - (1e-26 + 0.0 * o["p_dead"]), {"p_dead": 1.5})
    assert report["dead_parameters"] == [0]


def test_degenerate_or_zero_functional_never_divides_by_zero():
    rows = scale_invariant_sensitivity_rows(["p"], {"p": (0.0, 1.0)}, lambda o: [0.0], [0.0])
    assert all(math.isfinite(v) and v == 0.0 for r in rows for v in r)  # identically zero -> dead, finite


def test_domain_straddling_zero_keeps_a_live_parameter_alive():
    """p in [-1, 1] has anchor 0 at fraction 0.5: the scale is the domain magnitude, never the anchor, so it is not 'dead'."""
    report = _audit(["p"], {"p": (-1.0, 1.0)}, lambda o: 1e-26 * 3.0 - 1e-26 * o["p"], {"p": 0.0})
    assert report["dead_parameters"] == []


# ---- end to end through the real Falsum deep preflight (Mode B dry compile) --------------------------------------------
def _sweep(summary, params, searched, formulas, conds, unit):
    from tests.artifax.campaign import sweep
    return sweep(summary, params, searched, formulas, conds, unit)


def _preflight(form):
    from artifax_agent.control.form_projection import preflight_form
    return preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)


LANDAUER = [("kB", "J/K", "1.380649e-23"), ("ln2", "1", "0.6931471805599453")]


def test_wrong_bound_landauer_claim_reaches_verified_falsification():
    """E_erase = kB*Tb*ln2 over Tb in [5, 10] mK is up to 9.57e-26 J, so the bound 5e-26 J is false (the T5b chain).
    Before v1.5 this died as IDENTIFIABILITY_FAILED and never produced the falsification (0x17) the task needs."""
    form = _sweep("Landauer bit energy law check", LANDAUER, [("Tb", "K", "0.005", "0.01")],
                  [("E_erase", "J", "kB*Tb*ln2")], [("E_erase", "<=", "5e-26")], "J")
    msg = _preflight(form)
    assert msg is not None and "FALSIFIED" in msg and "IDENTIFIABILITY_FAILED" not in msg


def test_tiny_scale_active_law_is_no_longer_rejected_as_unidentifiable():
    form = _sweep("Landauer bit energy law check", LANDAUER, [("Tb", "K", "0.005", "0.01")],
                  [("E_erase", "J", "kB*Tb*ln2")], [("E_erase", "<=", "1.0e-25")], "J")
    msg = _preflight(form)
    assert msg is None or "IDENTIFIABILITY_FAILED" not in msg, msg


def test_sql_metrology_form_certifies_end_to_end():
    form = _sweep("squeezed readout floor law", [("s0", "m", "1.75e-12")], [("r", "1", "0.0", "3.0")],
                  [("sg", "m", "s0*exp(-r)")], [("sg", "<=", "1.8e-12")], "m")
    assert _preflight(form) is None


@pytest.mark.parametrize("expr, bound", [("1e-26*q + 0*p", "2.5e-26"), ("1e20*q + 0*p", "2.5e20"), ("1.0*q + 1e-16*p", "2.5")])
def test_anti_gaming_dead_searched_input_still_fails_closed_end_to_end(expr, bound):
    form = _sweep("two input scale check of a law", [], [("q", "1", "1.0", "2.0"), ("p", "1", "1.0", "2.0")],
                  [("y", "1", expr)], [("y", "<=", bound)], "1")
    msg = _preflight(form)
    assert msg is not None and "IDENTIFIABILITY_FAILED" in msg, msg


def test_anti_gaming_roundoff_dead_input_at_tiny_scale_is_never_certified():
    form = _sweep("two input scale check of a law", [], [("q", "1", "1.0", "2.0"), ("p", "1", "1.0", "2.0")],
                  [("y", "1", "1e-26*q*(1+1e-15*p)")], [("y", "<=", "2.5e-26")], "1")
    assert _preflight(form) is not None


# ------------------------------------------------- v1.5 R1: the positive-claim sensitivity floor is relative, not absolute
@pytest.mark.parametrize("bound", ["4.6e-26", "4.7e-26"])
def test_true_bound_landauer_scale_law_certifies(bound):
    form = _sweep("Landauer bit energy law check", LANDAUER, [("Tb", "K", "0.005", "0.01")],
                  [("E_erase", "J", "kB*Tb*ln2")], [("E_erase", ">=", bound)], "J")
    assert _preflight(form) is None


def test_true_bound_landauer_scale_law_over_a_wide_temperature_range_certifies():
    form = _sweep("Landauer bit energy law check", LANDAUER, [("Tb", "K", "0.005", "300")],
                  [("E_erase", "J", "kB*Tb*ln2")], [("E_erase", ">=", "4.6e-26")], "J")
    assert _preflight(form) is None


def test_false_bound_landauer_scale_law_is_still_falsified():
    form = _sweep("Landauer bit energy law check", LANDAUER, [("Tb", "K", "0.005", "0.01")],
                  [("E_erase", "J", "kB*Tb*ln2")], [("E_erase", ">=", "5e-26")], "J")
    msg = _preflight(form)
    assert msg is not None and "FALSIFIED" in msg


@pytest.mark.parametrize("expr, cond", [
    ("1e-26*(1 + 1e-15*q)", ("y", "<=", "2.5e-26")),        # round-off-flat tiny margin
    ("1e-26 + 0*q", ("y", "<=", "2.5e-26")),                 # constant tiny margin
    ("1e-26*(1 + 1e-15*q)", ("y", ">=", "0.5e-26")),
    ("1e20*(1 + 1e-15*q)", ("y", "<=", "2.5e20")),           # round-off-flat huge margin
])
def test_anti_gaming_flat_margins_are_never_certified_at_any_scale(expr, cond):
    form = _sweep("one input scale check of a law", [], [("q", "1", "1.0", "2.0")], [("y", "1", expr)], [cond], "1")
    assert _preflight(form) is not None  # refused (insensitive / unidentifiable / tautological), never certified


def test_sensitivity_floor_is_relative_in_the_frozen_core():
    from hypo_verify.research import positive
    positive._require_sensitive([1e-26, 9.6e-26])        # moves by O(1) of itself: sensitive
    positive._require_sensitive([1.0, 2.0])
    for flat in ([1e-26, 1e-26], [1e-26, 1e-26 * (1 + 1e-14)], [1e20, 1e20 * (1 + 1e-14)], [0.0, 0.0], [1.0, 1.0 + 1e-13]):
        with pytest.raises(positive._Refused):
            positive._require_sensitive(flat)
