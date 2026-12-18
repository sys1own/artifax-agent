"""Sweep-7 E3: a non-negative term keeps its sign through products, so a resonance denominator is proven nonzero."""
from __future__ import annotations

import pytest

from hypo_verify.research import meaningfulness as m
from tests.test_edge_case_fixes import _formula, _given, _head, _run, _swept

AS_WRITTEN = "G_0 / sqrt(1.0 + Q**2 * (omega / omega_0 - omega_0 / omega)**2)"
REGROUPED = "G_0 / sqrt(1.0 + (Q * (omega / omega_0 - omega_0 / omega))**2)"


def _bandpass(tmp_path, formula: str, low: str, threshold: str, *, claim_unit: str = "1", wording: str = ", dimensionless"):
    clauses = (rf"separating the passband regime ($G \ge {threshold}${wording}) from the stopband regime "
               rf"($G < {threshold}${wording})")
    prompt = (r"Consider a resonant bandpass filter with quality factor $Q = 4.0$ (dimensionless), center angular "
              r"frequency $\omega_0 = 1000.0\ \text{rad/s}$, peak passband gain $G_0 = 1.0$ (dimensionless), and "
              rf"operating angular frequency $\omega \in [{low}, 1250.0]\ \text{{rad/s}}$. The magnitude transfer gain is "
              r"$G = G_0 / \sqrt{1.0 + Q^2 (\omega / \omega_0 - \omega_0 / \omega)^2}$ (dimensionless). Locate the "
              rf"critical angular frequency boundary $\omega_{{\text{{crit}}}} \in [{low}, 1250.0]\ \text{{rad/s}}$ "
              + clauses + ".")
    form = dict(
        _head("invar.form.boundary.v1", "ENGINEERING_CTRL"),
        swept=_swept("omega", "rad/s", low, "1250.0"),
        parameters=[_given("Q", "1", "4.0"), _given("omega_0", "rad/s", "1000.0"), _given("G_0", "1", "1.0")],
        formulas=[_formula("G", "1", formula)],
        requirement=dict(lhs="G", op=">=", rhs=threshold), claim_unit=claim_unit, source_quote=clauses,
        report=[dict(quantity="omega", source_quote="Locate the critical angular frequency boundary")])
    result = _run(prompt, form, tmp_path)
    report = "\n".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("report.md"))
    return result, report


@pytest.mark.parametrize("formula", [AS_WRITTEN, REGROUPED])
def test_a_single_crossing_is_certified_however_the_square_is_grouped(tmp_path, formula):
    result, report = _bandpass(tmp_path, formula, "1000.0", "0.60")
    certificate = result.meaningfulness_certificate
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY", report
    assert all(m.meaningfulness_gates(certificate).values())


@pytest.mark.parametrize("low,threshold", [("1000.0", "0.40"), ("1000.0", "0.48"), ("1000.0", "0.4856"),
                                           ("800.0", "0.40"), ("800.0", "0.60")])
def test_no_transition_and_two_crossings_never_yield_a_single_boundary(tmp_path, low, threshold):
    result, _ = _bandpass(tmp_path, AS_WRITTEN, low, threshold)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"


def test_a_claim_unit_the_quote_contradicts_does_not_block_the_boundary(tmp_path):
    result, report = _bandpass(tmp_path, AS_WRITTEN, "1000.0", "0.60", claim_unit="rad/s")
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY", report


def test_an_incompatible_claim_unit_without_that_wording_still_fails_closed(tmp_path):
    result, report = _bandpass(tmp_path, AS_WRITTEN, "1000.0", "0.60", claim_unit="rad/s", wording="")
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED" and "E_CLAIM_UNIT_MISMATCH" in report
