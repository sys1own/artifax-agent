"""Sweep-7 trust and archive fixes: planning-failure manifest, receipt reason codes, feasibility in the report, tracker
seeds out of telemetry, and the no-transition boundary message (zero LLM calls)."""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from hypo_verify.ir.evidence import AbsorbingVerdictState, InconclusiveReasonCode
from hypo_verify.research.pipeline import _reason_code, _telemetry
from hypo_verify.research.report import _ranges
from hypo_verify.research.reporter import fold_rationals
from hypo_verify.research.vault import (ResearchVaultManager, VaultAdmissionError, VaultIntegrityError,
                                        admit_vault_run, verify_vault_manifest, write_planning_record)
from tests import edge6_cases as c
from tests.test_sweep7_boundary_nonnegativity import AS_WRITTEN, _bandpass
from tests.test_edge_case_fixes import _given, _run


@pytest.mark.parametrize("failure,expected", [
    ("SI_OR_SEMANTIC_MISMATCH", InconclusiveReasonCode.DIMENSIONAL_INCONSISTENCY),
    ("BUDGET_EXHAUSTED", InconclusiveReasonCode.NONE),
    (None, InconclusiveReasonCode.NONE),
])
def test_the_receipt_reason_follows_the_certificate_failure(failure, expected):
    certificate = SimpleNamespace(failure_reason=None, fidelity_audit=SimpleNamespace(failure_reason=failure))
    assert _reason_code(AbsorbingVerdictState.INCONCLUSIVE_ILL_POSED, certificate) is expected
    assert _reason_code(AbsorbingVerdictState.VERIFIED, certificate) is InconclusiveReasonCode.NONE


def test_a_windowed_tracker_seed_never_reaches_telemetry():
    telemetry = _telemetry(dict(state=[2.0, 0.5, 1e300], finite=True, steps=3), [1.0, 1e300, 1e300])
    assert telemetry["energy_drift"] == telemetry["max_abs_change"] == 1.0
    assert telemetry["final_max"] == telemetry["final_min"] == 2.0
    assert all(math.isfinite(v) and abs(v) < 1e200 for v in telemetry.values())


def test_a_planning_failure_has_an_intact_manifest_and_tampering_is_still_detected(tmp_path):
    directory = tmp_path / "planning_x"
    write_planning_record(directory, run_id="planning_x", question="q", outcome="INCONCLUSIVE_UNVERIFIED",
                          certificate_json="{}", report_md="# no plan\n", metadata={"run_id": "planning_x"})
    assert verify_vault_manifest(directory)["epistemic_verdict"] == "INCONCLUSIVE_UNVERIFIED"
    (directory / "report.md").write_text("edited", encoding="utf-8")
    with pytest.raises(VaultIntegrityError):
        verify_vault_manifest(directory)


def test_a_claim_that_holds_everywhere_reports_no_transition(tmp_path):
    result, report = _bandpass(tmp_path, AS_WRITTEN, "800.0", "0.40")
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "no transition in the stated domain" in report
    directory = next(p.parent for p in tmp_path.rglob("manifest.json"))
    verify_vault_manifest(directory)
    workspace = directory
    while not (ResearchVaultManager(workspace).run_dir(directory.name) == directory):
        workspace = workspace.parent
    with pytest.raises(VaultAdmissionError):  # `vault verify`: manifest ok, not admissible as evidence
        admit_vault_run(workspace, directory.name)


def test_a_mislabelled_claim_unit_still_reaches_the_no_transition_message(tmp_path):
    _, report = _bandpass(tmp_path, AS_WRITTEN, "800.0", "0.40", claim_unit="rad/s")
    assert "no transition in the stated domain" in report


def test_the_report_shows_the_planner_feasibility_verdict(tmp_path):
    result, report = _bandpass(tmp_path, AS_WRITTEN, "1000.0", "0.60")
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY"
    assert "**Verdict:** `" in report and "No feasibility assessment recorded" not in report


def test_a_windowed_ode_run_archives_no_tracker_seed(tmp_path):
    result = _run(c.OSCILLATOR_PROMPT.replace("0.50", "0.10"), c.oscillator_form("0.10"), tmp_path)
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION"
    # the seed stays in the sealed contract's initial state; what the run measured and reported must not carry it
    reports = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("report.md"))
    assert reports and "e+300" not in reports and "e+299" not in reports
    measured = [value for result_ in result.results for value in result_.telemetry.values()]
    assert measured and all(abs(value) < 1e200 for value in measured)


def test_a_residual_balance_is_never_iterated_into_an_overflow(tmp_path):
    quote = "Does this system admit an equilibrium within the box x in [0.0, 1.0]"
    prompt = f"Consider the reactor dx/dt = exp(4*x) - a with a = 5. {quote}?"
    form = dict(
        schema_version="invar.form.fixed_point.v1", reasoning_notes="", verdict="FORMALISED", note="",
        problem_summary="existence", scientific_domain="MATHEMATICS",
        parameters=[_given("a", "1", "5")], searched=[], unknowns=[dict(name="x", unit="1", low="0.0", high="1.0")],
        balances=[dict(unknown="x", kind="zero_balance", expr="exp(4*x) - a")], formulas=[],
        conditions=[dict(lhs="x", op=">=", rhs="0.0"), dict(lhs="x", op="<=", rhs="1.0")], claim_unit="1",
        source_quote=quote)
    result = _run(prompt, form, tmp_path)
    assert [c.steps for c in result.blueprint.contracts] == [1]
    assert result.results and all(r.status != "ERROR" for r in result.results)
    # the only root, ln(5)/4, repels, so the certificate (not the kernel) says there is no stable equilibrium
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION"


def test_display_folds_rationals_and_keeps_narrow_intervals_apart():
    assert fold_rationals("v <= (21.0 / 20.0) and x >= -((1.0 / 2.0))") == "v <= 1.05 and x >= -0.5"
    assert fold_rationals("x <= (1.0 / 3.0) + f(2)") == "x <= (1.0 / 3.0) + f(2)"
    low, high = 0.40235947810852507, 0.40235947810852512 + 1e-16
    shown = _ranges({"x": [low, high]})
    assert shown.split("[")[1].split(", ")[0] != shown.split(", ")[1].rstrip("]")
    assert _ranges({"x": [0.5, 2.0]}) == "`x` in [0.5, 2]"


def test_the_report_labels_the_nominal_table_and_hides_claim_slots(tmp_path):
    result, report = _bandpass(tmp_path, AS_WRITTEN, "1000.0", "0.60")
    assert "Nominal-point kernel status" in report and "obs_claim_1" not in report
    assert "**Claim as asked:**" in report
