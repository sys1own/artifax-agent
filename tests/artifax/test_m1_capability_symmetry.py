"""M1 exit gate: polarity-symmetric certification through the embedded Mode B seam (zero LLM tokens)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.falsum_envelope import FalsumVerdict, ProofMode
from hypo_verify.api.embedded import render_form_question, run_structured_fastpath
from hypo_verify.research.vault import verify_vault_manifest
from hypo_verify.research.verification_positive import positive_routing, targets_with_positive_proof


def sweep_form(threshold: str, *, quantifier: str = "forall_domain", op: str = ">=", lhs: str = "pid") -> dict:
    return {
        "schema_version": "invar.form.sweep.v1", "problem_summary": "inlet recovery margin",
        "scientific_domain": "PHYSICS_THERMO", "quantifier": quantifier,
        "parameters": [{"name": "a", "unit": "1", "value": "0.05"}],
        "searched": [{"name": "M0", "unit": "1", "low": "2.5", "high": "4.0"}],
        "formulas": [{"name": "pid", "unit": "1", "expr": "1 - a*(M0 - 1)^1.35"}],
        "extrema": [], "conditions": [{"lhs": lhs, "op": op, "rhs": threshold}], "claim_unit": "1",
        "source_quote": f"For every M0 in [2.5, 4.0], {lhs} {op} {threshold}",
    }


def test_routing_table_reuses_upstream_positive_certifiers():
    routing = positive_routing()
    assert "DUAL_MODE2B_UNIVERSAL_INTERVAL" in routing["PARAM_SWEEP_UNIVERSAL"]
    assert routing["FIXED_POINT_STABILITY"] == ("FIXED_POINT_KRAWCZYK_HURWITZ",)
    assert routing["ODE_TRAJECTORY_CLAIM"] == ()  # universal ODE claims stay fail-closed
    assert set(targets_with_positive_proof()) >= {"PARAM_SWEEP_UNIVERSAL", "PARAM_SWEEP_EXISTENCE", "FIXED_POINT_STABILITY"}


def test_mode_b_question_grounds_every_literal():
    q = render_form_question(sweep_form("0.6"))
    for literal in ("0.05", "2.5", "4.0", "0.6", "1 - a*(M0 - 1)^1.35"):
        assert literal in q


@pytest.mark.serial
def test_true_claim_is_verified_with_all_eight_gates_and_zero_tokens(tmp_path: Path):
    env = FalsumSeam(tmp_path).invoke(mode="MODE_B_STRUCTURED", target_form=sweep_form("0.6"))
    assert env.verdict == FalsumVerdict.VERIFIED_DISCOVERY
    assert env.certification_basis == "FORMAL_DETERMINISTIC"
    assert env.proof_mode in (ProofMode.DUAL_MODE2B_INTERVAL_BB, ProofMode.DUAL_MODE1_Z3_UNSAT)
    assert env.gate_audit is not None and not env.gate_audit.failed_reason_codes
    assert env.llm_telemetry.input_tokens == 0 and env.llm_telemetry.call_count == 0
    manifest = verify_vault_manifest(Path(env.vault_dir))
    assert manifest["manifest_digest"] == env.vault_manifest_blake3
    box = {e.symbol: (e.lo, e.hi, e.role) for e in env.validity_domain_omega}
    assert box["M0"] == (2.5, 4.0, "input_port")


@pytest.mark.serial
def test_false_claim_is_falsified_with_a_counterexample(tmp_path: Path):
    env = FalsumSeam(tmp_path).invoke(mode="MODE_B_STRUCTURED", target_form=sweep_form("0.8"))
    assert env.verdict == FalsumVerdict.VERIFIED_FALSIFICATION
    assert env.counterexample_witness is not None
    assert env.counterexample_witness.point["M0"] == pytest.approx(4.0)


@pytest.mark.serial
def test_anti_gaming_domain_tautology_is_never_a_discovery(tmp_path: Path):
    """A claim the stated domain alone entails (M0 >= 2 on M0 in [2.5, 4]) must not pass the non-triviality gate."""
    form = sweep_form("2", lhs="M0")
    form["formulas"] = [{"name": "pid", "unit": "1", "expr": "1 - a*(M0 - 1)^1.35"}]
    out = run_structured_fastpath(form, workspace_root=tmp_path)
    assert out["verdict"] != "VERIFIED_DISCOVERY", json.dumps(out.get("gates"))


def test_invalid_mode_b_payload_fails_closed(tmp_path: Path):
    with pytest.raises(ValueError):
        run_structured_fastpath({"schema_version": "not.a.form"}, workspace_root=tmp_path)
