"""Offline zero-token E2E SHBT design campaign and AUTO_FRONTIER escalation tests.

1. Scripted-mock SHBT design campaign (`--physics-profile shbt`, 0 live tokens):
   Runs a multi-subsystem SHBT warp-power + Stinespring thermal shunt task through the real CLI,
   certifying extracted shbt_pack.v1 laws via Falsum Mode B, compiling to Rust, passing 32-point
   differential parity, producing CONDITIONAL_SHBT_MODEL banners in DESIGN_DOSSIER.md + PROGRESS_LOG.md,
   and passing `artifax audit` (exit 0) including `shbt_pack_0x18`.
2. AUTO_FRONTIER escalation test (`--physics-profile auto-frontier`, 0 live tokens):
   Runs an infeasible-under-classical-physics task (propellantless reactionless hover) in AUTO_FRONTIER,
   proving it first certifies classical infeasibility (tag 0x17) in STANDARD mode before forking to
   the labeled CONDITIONAL_SHBT_MODEL branch and passing `artifax audit`.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.cli import audit_workspace, main
from artifax_agent.extensions.shbt.loader import load_shbt_pack
from artifax_agent.extensions.shbt.router import instantiate_mode_b_form
from tests.artifax.campaign import setup_campaign, sweep

REPO_ROOT = Path(__file__).resolve().parents[3]


def _prop(prefer: str, cid: str, sub: str, form: dict, *, tier: int = 2, supersedes: str | None = None) -> dict:
    return {
        "_prefer": prefer,
        "hypothesis_intent": "UPGRADE_MODEL_FIDELITY" if supersedes else "NEW_SUBSYSTEM_MODEL",
        "target_subsystem": sub,
        "candidate_component_id": cid,
        "supersedes_component_id": supersedes,
        "fidelity_tier": tier,
        "falsum_mode": "MODE_B_STRUCTURED",
        "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
        "structured_target_form": form,
        "nl_hypothesis_brief": None,
        "engineering_rationale": "Extracted from sealed shbt_pack.v1 and certified via Falsum Mode B",
        "addresses_bottleneck_id": "",
    }


@pytest.mark.cargo
def test_shbt_e2e_campaign_and_audit(tmp_path: Path, monkeypatch, capsys) -> None:
    pack = load_shbt_pack()
    warp_form = instantiate_mode_b_form(pack.laws["shbt_kdv_warp_stability_power"])
    # Ensure input port of shunt matches P_stab output name for deterministic zero-LLM auto-wiring
    shunt_wired_form = sweep(
        "Stinespring symplectic shunted visible heat stays below 10% of KdV warp stability power",
        params=[("S_shunt", "1", "100/1089")],
        searched=[("P_stab", "W", "1000", "100000000")],
        formulas=[("P_vis_shunted", "W", "S_shunt * P_stab")],
        conds=[("P_vis_shunted", "<=", "0.1 * P_stab")],
        unit="W",
    )

    draft = {
        "task_id": "shbt_warp_shunt_e2e",
        "physical_regime": "SHBT_TIER_A_PURE_DARK_KDV_WARP",
        "required_subsystems": ["propulsion", "thermal"],
        "global_constants": [
            {"name": "S_shunt", "value": 100.0 / 1089.0, "unit_expr": "1"},
        ],
        "design_variables": [
            {"name": "beta_s", "unit_expr": "1", "lo": 1.0, "hi": 100.0},
        ],
        "objectives": [
            {
                "objective_id": "min_shunted_heat",
                "metric_port": "stinespring_shunt.P_vis_shunted",
                "direction": "MINIMIZE",
                "unit_expr": "W",
                "target_value": 1.0e5,
                "hypervolume_ref": 1.0e7,
            },
        ],
        "constraints": [
            {
                "constraint_id": "cryo_cap",
                "description": "Shunted visible heat stays below 500 kW",
                "metric_port": "stinespring_shunt.P_vis_shunted",
                "comparator": "<=",
                "threshold": 5.0e5,
                "unit_expr": "W",
            },
        ],
    }
    script = [
        _prop("B1_", "kdv_warp_core", "propulsion", warp_form),
        _prop("B1_", "stinespring_shunt", "thermal", shunt_wired_form),
        {
            "_prefer": "B5_",
            "hypothesis_intent": "CERTIFY_PHYSICAL_UPPER_BOUND",
            "target_subsystem": "thermal",
            "candidate_component_id": "shunt_bound",
            "supersedes_component_id": None,
            "fidelity_tier": 2,
            "falsum_mode": "MODE_B_STRUCTURED",
            "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
            "structured_target_form": None,
            "nl_hypothesis_brief": None,
            "engineering_rationale": "certify physical floor on shunted visible heat",
            "addresses_bottleneck_id": "",
        },
    ]

    ws, llm, _ = setup_campaign(tmp_path, monkeypatch, script, draft)
    rc = main([
        "run", "-w", str(ws),
        "--goal", "Design an SHBT KdV warp stability core with Stinespring shunted visible heat <= 500 kW",
        "--physics-profile", "shbt",
        "--max-cycles", "6",
        "--cargo-target-dir", str(REPO_ROOT / "target"),
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["verdict"] in ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED")

    # Verify mandatory CONDITIONAL_SHBT_MODEL banners in DESIGN_DOSSIER.md and PROGRESS_LOG.md
    dossier = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    progress = (ws / "PROGRESS_LOG.md").read_text(encoding="utf-8")
    assert "CONDITIONAL_SHBT_MODEL" in dossier
    assert pack.pack_blake3 in dossier
    assert "does not constitute experimental validation" in dossier
    assert "CONDITIONAL_SHBT_MODEL" in progress
    assert pack.pack_blake3[:16] in progress

    # Verify Pro received routed SHBT context inside StatelessCycleBrief
    pro_text = "\n".join(m["content"] for req in llm.pro_requests for m in req["messages"])
    assert "shbt_pack.v1" in pro_text

    # Verify `artifax audit` passes with exit 0 and explicitly validates shbt_pack_0x18
    audit_rep = audit_workspace(ws)
    assert audit_rep["passed"] is True, audit_rep
    assert audit_rep["checks"]["shbt_pack_0x18"] is True
    rc_audit = main(["audit", "-w", str(ws)])
    assert rc_audit == 0


@pytest.mark.cargo
def test_auto_frontier_escalates_only_after_standard_infeasibility_0x17(tmp_path: Path, monkeypatch, capsys) -> None:
    """Propellantless reactionless hover: infeasible under classical physics (0x17), then escalates to SHBT."""
    pack = load_shbt_pack()

    # Classical photon-thrust law: F_hover = k_photon * P_drive (<= 0.1 N over [1kW, 100kW]),
    # while hard constraint requires F_hover >= 1000 N -> certified classical infeasibility (0x17).
    classical_form = sweep(
        "Classical photon-pressure thrust stays below 1 N over [1 kW, 100 kW]",
        params=[("k_photon", "N/W", "1e-6")],
        searched=[("P_drive", "W", "1000", "100000")],
        formulas=[("F_hover", "N", "k_photon * P_drive")],
        conds=[("F_hover", "<=", "1")],
        unit="N",
    )
    # SHBT conditional nonlinear metric-shift coupling law (structurally distinct from linear classical thrust)
    shbt_hover_form = sweep(
        "Conditional SHBT nonlinear metric-shift coupling delivers positive hover force across drive power box",
        params=[("alpha_shbt", "N/W", "0.05"), ("S_shunt", "1", "100/1089"), ("P_ref", "W", "100000")],
        searched=[("P_drive", "W", "1000", "100000")],
        formulas=[("F_hover", "N", "alpha_shbt * P_drive * (1 + S_shunt * (P_drive / P_ref))")],
        conds=[("F_hover", ">=", "50")],
        unit="N",
    )

    draft = {
        "task_id": "auto_frontier_hover",
        "physical_regime": "propellantless_reactionless_hover",
        "required_subsystems": ["propulsion"],
        "global_constants": [
            {"name": "k_photon", "value": 1e-6, "unit_expr": "N/W"},
            {"name": "alpha_shbt", "value": 0.05, "unit_expr": "N/W"},
            {"name": "P_ref", "value": 100000.0, "unit_expr": "W"},
        ],
        "design_variables": [
            {"name": "P_drive", "unit_expr": "W", "lo": 1000.0, "hi": 100000.0},
        ],
        "objectives": [
            {
                "objective_id": "max_hover",
                "metric_port": "F_hover",
                "direction": "MAXIMIZE",
                "unit_expr": "N",
                "target_value": 4500.0,
                "hypervolume_ref": 0.0,
            },
        ],
        "constraints": [
            {
                "constraint_id": "min_hover_force",
                "description": "Minimum hover thrust >= 1000 N without reaction mass",
                "metric_port": "F_hover",
                "comparator": ">=",
                "threshold": 1000.0,
                "unit_expr": "N",
            },
        ],
    }

    script = [
        _prop("B1_", "classical_thruster", "propulsion", classical_form, tier=1),
        _prop("B3_", "shbt_metric_thruster", "propulsion", shbt_hover_form, tier=2, supersedes="classical_thruster"),
        {
            "_prefer": "B5_",
            "hypothesis_intent": "CERTIFY_PHYSICAL_UPPER_BOUND",
            "target_subsystem": "propulsion",
            "candidate_component_id": "hover_bound",
            "supersedes_component_id": None,
            "fidelity_tier": 2,
            "falsum_mode": "MODE_B_STRUCTURED",
            "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
            "structured_target_form": None,
            "nl_hypothesis_brief": None,
            "engineering_rationale": "certify hover ceiling under conditional SHBT model",
            "addresses_bottleneck_id": "",
        },
    ]

    ws, llm, _ = setup_campaign(tmp_path, monkeypatch, script, draft)
    rc = main([
        "run", "-w", str(ws),
        "--goal", "Achieve propellantless reactionless hover >= 1000 N",
        "--physics-profile", "auto-frontier",
        "--max-cycles", "6",
        "--cargo-target-dir", str(REPO_ROOT / "target"),
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["verdict"] in ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED")

    # Cycle 1 Pro request (during STANDARD phase) must NOT contain SHBT context!
    c1_pro = "\n".join(m["content"] for m in llm.pro_requests[1]["messages"])
    assert "shbt_pack.v1" not in c1_pro

    # Later Pro request (after 0x17 escalation) MUST contain routed SHBT context!
    all_pro = "\n".join(m["content"] for req in llm.pro_requests for m in req["messages"])
    assert "shbt_pack.v1" in all_pro

    # Dossier must archive the STANDARD 0x17 certificate AND carry the CONDITIONAL_SHBT_MODEL notice
    dossier = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert "Archived STANDARD infeasibility certificate (0x17)" in dossier
    assert "CONDITIONAL_SHBT_MODEL" in dossier
    assert pack.pack_blake3 in dossier

    audit_rep = audit_workspace(ws)
    assert audit_rep["passed"] is True, audit_rep
    assert audit_rep["checks"]["infeasibility_certificates_0x17"] is True
    assert audit_rep["checks"]["shbt_pack_0x18"] is True
