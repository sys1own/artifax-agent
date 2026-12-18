"""v1.2 M4 regression: a pre-verified shbt_pack.v1 law is admitted by DETERMINISTIC template instantiation. Call 2 names
the routed `law_id` (plus an optional sub-box); the application instantiates the sealed Mode B form (0 LLM tokens, no
projection call), Falsum re-proves it, Vault Manifest v2 admits it, and `artifax audit` passes (shbt_pack_0x18). Under
STANDARD physics nothing of the pack is reachable."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.cli import audit_workspace, main
from artifax_agent.control.llm_agent import OuterLLMAgent, TierConfig, TranslationFailed
from artifax_agent.extensions.shbt.loader import load_shbt_pack
from artifax_agent.extensions.shbt.router import instantiate_mode_b_form
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.llm_io import HypothesisProposal
from tests.artifax.campaign import setup_campaign, sweep
from tests.artifax.helpers import MOCK_PRICING, make_governor

REPO_ROOT = Path(__file__).resolve().parents[3]
LAW = "shbt_kdv_warp_stability_power"


def _law_prop(prefer: str, cid: str, sub: str, law_id: str, box=None) -> dict:
    return {"_prefer": prefer, "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "target_subsystem": sub,
            "candidate_component_id": cid, "supersedes_component_id": None, "fidelity_tier": 2,
            "falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
            "structured_target_form": None, "nl_hypothesis_brief": None, "shbt_law_id": law_id, "shbt_domain_box": box,
            "engineering_rationale": "admit the sealed shbt_pack.v1 law", "addresses_bottleneck_id": ""}


def _agent(tmp_path, laws):
    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=2.0, max_cycles=4), pricing=MOCK_PRICING)
    agent = OuterLLMAgent(TierConfig(provider="openai", reasoning_model="mock-pro", fast_model="mock-flash",
                                     api_key="sk-test"), gov)
    agent.shbt_laws = laws
    return agent


def test_template_instantiation_is_deterministic_and_dry_compiles():
    pack = load_shbt_pack()
    law = pack.laws[LAW]
    f1, f2 = instantiate_mode_b_form(law), instantiate_mode_b_form(law)
    assert f1 == f2 and f1["quantifier"] == "forall_domain"
    from artifax_agent.control.form_projection import preflight_form

    assert preflight_form(f1, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


def test_instantiation_needs_a_routed_law_and_is_unreachable_under_standard_physics(tmp_path):
    prop = HypothesisProposal.model_validate({k: v for k, v in _law_prop("B1", "kdv", "propulsion", LAW).items()
                                              if not k.startswith("_")} | {"addresses_bottleneck_id": "B1"})
    standard = _agent(tmp_path, {})                               # STANDARD: the FSM never routes any pack law
    with pytest.raises(TranslationFailed) as ei:
        standard._instantiate_shbt_law(prop)
    assert "not a routed SHBT law" in ei.value.error
    pack = load_shbt_pack()
    shbt = _agent(tmp_path, {LAW: pack.laws[LAW]})
    out = shbt._instantiate_shbt_law(prop)
    assert out.falsum_mode == "MODE_B_STRUCTURED" and out.structured_target_form["schema_version"].startswith("invar.form.")
    assert out.nl_hypothesis_brief is None and shbt.calls == []   # zero LLM tokens spent on the instantiation


def test_standard_mode_fsm_validator_refuses_a_law_id(tmp_path):
    from artifax_agent.control.fsm import ArtifaxFSM

    prop = HypothesisProposal.model_validate({k: v for k, v in _law_prop("B1", "kdv", "propulsion", LAW).items()
                                              if not k.startswith("_")} | {"addresses_bottleneck_id": "B1"})
    fake = type("F", (), {"agent": _agent(tmp_path, {})})()
    check = ArtifaxFSM._validate_proposal(fake, None, [type("B", (), {"bottleneck_id": "B1", "intent": "NEW_SUBSYSTEM_MODEL"})()])
    assert "shbt_law_id must be null" in (check(prop) or "") and "STANDARD" in check(prop)


def test_a_narrowed_box_must_stay_inside_the_laws_own_box(tmp_path):
    from artifax_agent.control.fsm import ArtifaxFSM

    pack = load_shbt_pack()
    law = pack.laws[LAW]
    lo, hi = (float(law.mode_b_target_form_template["searched"][0][k]) for k in ("low", "high"))
    name = law.mode_b_target_form_template["searched"][0]["name"]
    fake = type("F", (), {"agent": _agent(tmp_path, {LAW: law})})()
    bn = [type("B", (), {"bottleneck_id": "B1", "intent": "NEW_SUBSYSTEM_MODEL"})()]
    check = ArtifaxFSM._validate_proposal(fake, None, bn)

    def prop(box):
        d = {k: v for k, v in _law_prop("B1", "kdv", "propulsion", LAW, box).items() if not k.startswith("_")}
        return HypothesisProposal.model_validate(d | {"addresses_bottleneck_id": "B1"})

    assert check(prop({name: (lo + 0.1 * (hi - lo), hi - 0.1 * (hi - lo))})) is None
    assert "inside the law's own box" in (check(prop({name: (lo, hi * 10)})) or "")
    sub = instantiate_mode_b_form(law, domain_overrides={name: (lo + 0.1 * (hi - lo), hi)})
    assert sub["searched"][0]["low"] != law.mode_b_target_form_template["searched"][0]["low"]


@pytest.mark.cargo
def test_live_shaped_campaign_admits_a_pack_law_by_id_through_vault_v2_and_audits(tmp_path, monkeypatch, capsys):
    pack = load_shbt_pack()
    shunt_wired_form = sweep(
        "Stinespring symplectic shunted visible heat stays below 10% of KdV warp stability power",
        params=[("S_shunt", "1", "100/1089")], searched=[("P_stab", "W", "1000", "100000000")],
        formulas=[("P_vis_shunted", "W", "S_shunt * P_stab")], conds=[("P_vis_shunted", "<=", "0.1 * P_stab")], unit="W")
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
    shunt = {"_prefer": "B1_", "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "target_subsystem": "thermal",
             "candidate_component_id": "stinespring_shunt", "supersedes_component_id": None, "fidelity_tier": 2,
             "falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
             "structured_target_form": shunt_wired_form, "nl_hypothesis_brief": None,
             "engineering_rationale": "task-specific wiring of the shunt", "addresses_bottleneck_id": ""}
    bound = {"_prefer": "B5_", "hypothesis_intent": "CERTIFY_PHYSICAL_UPPER_BOUND", "target_subsystem": "thermal",
             "candidate_component_id": "shunt_bound", "supersedes_component_id": None, "fidelity_tier": 2,
             "falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
             "structured_target_form": None, "nl_hypothesis_brief": None,
             "engineering_rationale": "certify physical floor on shunted visible heat", "addresses_bottleneck_id": ""}
    script = [_law_prop("B1_", "kdv_warp_core", "propulsion", LAW), shunt, bound]
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, script, draft)
    rc = main(["run", "-w", str(ws), "--goal",
               "Design an SHBT KdV warp stability core with Stinespring shunted visible heat <= 500 kW",
               "--physics-profile", "shbt", "--max-cycles", "6", "--cargo-target-dir", str(REPO_ROOT / "target")])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["verdict"] in ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED")
    # no projection / translation call was spent on the instantiated law: only HypothesisProposal translations
    assert "PROJECT_TARGET_FORM" not in llm.steps and set(llm.steps) <= {"TaskSpecDraft", "HypothesisProposal"}
    import sqlite3

    con = sqlite3.connect(str(ws / ".artifax" / "workspace_state.sqlite"))
    try:
        kinds = [r[0] for r in con.execute("SELECT kind FROM diagnostics")]
        comps = [r[0] for r in con.execute("SELECT DISTINCT component_id FROM model_snapshots_components")] \
            if False else []
    finally:
        con.close()
    assert "SHBT_LAW_INSTANTIATED" in kinds
    dossier = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert "CONDITIONAL_SHBT_MODEL" in dossier and pack.pack_blake3 in dossier
    rep = audit_workspace(ws)
    assert rep["passed"] is True and rep["checks"]["shbt_pack_0x18"] is True and rep["checks"]["vault_bundles_blake3"] is True
    assert main(["audit", "-w", str(ws)]) == 0
    capsys.readouterr()
