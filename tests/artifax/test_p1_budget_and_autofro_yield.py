"""Offline regression tests for tight-cap adaptive INIT_LOCK budgeting and AUTO_FRONTIER repair yield."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from artifax_agent import cli
from artifax_agent.control import llm_agent
from artifax_agent.control.form_projection import (canonicalize_scientific_literals, form_guidance, merge_repair_skeleton,
    preflight_form, prune_unknown_form_fields)
from artifax_agent.governance.budget_governor import estimate_min_lock_budget_usd
from artifax_agent.schemas.budget import ModelPricingRate
from tests.artifax.campaign import setup_campaign, sweep
from tests.artifax.helpers import MockProvider
from tests.artifax.test_e2e_ramjet import DRAFT, GOAL, SCRIPT
from tests.artifax.test_v17_mode_b_projection_and_mode_a_fallback import _hollow_form, SWEEP

DEEPSEEK_PRICING = {
    "deepseek-v4-pro": {"input_usd_per_1m": 1.32, "output_usd_per_1m": 3.96},
    "deepseek-flash": {"input_usd_per_1m": 0.30, "output_usd_per_1m": 1.20},
}


def _deepseek_campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: list[dict]):
    for key in ("HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "deepseek-v4-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "deepseek-flash")
    pricing = tmp_path / "deepseek_pricing.json"
    pricing.write_text(json.dumps(DEEPSEEK_PRICING), encoding="utf-8")
    monkeypatch.setenv("ARTIFAX_PRICING_FILE", str(pricing))
    ws = tmp_path / "ws"
    ws.mkdir()

    scripted = copy.deepcopy(script)

    def responder(body: dict) -> str:
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        if body["model"] == "deepseek-v4-pro":
            return "Engineering assessment in prose: continue with the next certified physical law."
        schema = re.search(r"TARGET SCHEMA (\w+)", user).group(1)
        if schema == "TaskSpecDraft":
            return json.dumps(DRAFT)
        if schema == "HypothesisProposal":
            if not scripted:
                return "not json"
            p = dict(scripted.pop(0))
            prefer = p.pop("_prefer")
            inv = json.loads(re.search(r"VALID INVENTORY\n(.*?)\n\nTARGET SCHEMA", user, re.S).group(1))
            ids = inv["bottleneck_ids"]
            p["addresses_bottleneck_id"] = next((i for i in ids if i.startswith(prefer)), ids[0])
            return json.dumps(p)
        if schema == "AssumptionReconciliation":
            return json.dumps({"action": "SUPERSEDE_OLD", "conflicting_old_component_id": "combustor",
                               "physical_justification": "scripted supersession"})
        raise AssertionError(f"unexpected translation {schema}")

    class ReportedUsageProvider(MockProvider):
        def handler(self, request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            self.requests.append(body)
            content = self.responder(body)
            completion = min(int(body.get("max_tokens") or 1024), 1024)
            return httpx.Response(200, json={
                "id": "mock", "model": body.get("model"),
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": self.prompt_tokens, "completion_tokens": completion,
                          "total_tokens": self.prompt_tokens + completion}})

    mock = ReportedUsageProvider(responder, prompt_tokens=1500)
    mock.install(monkeypatch)
    return ws, mock


def test_minimum_lock_budget_estimate_is_below_tight_but_viable_cap() -> None:
    pricing = {k: ModelPricingRate(model_id=k, **v) for k, v in DEEPSEEK_PRICING.items()}
    estimate = estimate_min_lock_budget_usd(pricing, "deepseek-v4-pro", "deepseek-flash", 200)
    assert 0.001 < estimate < 0.02


def test_tight_cap_clamps_init_lock_then_hits_clean_post_lock_cost_wall(tmp_path, monkeypatch, capsys, sim_target_dir):
    ws, mock = _deepseek_campaign(tmp_path, monkeypatch, SCRIPT)
    code = cli.main([
        "run", "-w", str(ws), "--goal", GOAL + " " + "Use the stated JP-7 margins exactly. " * 10, "--max-cost-usd", "0.02",
        "--cargo-target-dir", str(sim_target_dir), "--no-tech-spec",
    ])
    out = json.loads(capsys.readouterr().out)
    assert code == 3 and out["verdict"] == "BUDGET_EXHAUSTED_CHECKPOINTED"
    pro = [r for r in mock.requests if r["model"] == "deepseek-v4-pro"]
    fast = [r for r in mock.requests if r["model"] == "deepseek-flash"]
    assert pro and fast, "mocked INIT_LOCK must complete before the wall"
    assert pro[0]["max_tokens"] < 4096
    assert pro[0]["max_tokens"] >= 1024
    assert fast[0]["max_tokens"] <= 4096
    assert (ws / ".artifax" / "workspace_state.sqlite").is_file()
    import sqlite3
    con = sqlite3.connect(ws / ".artifax" / "workspace_state.sqlite")
    try:
        pending = con.execute("SELECT COUNT(*) FROM budget_reservations WHERE status='PENDING'").fetchone()[0]
    finally:
        con.close()
    assert pending == 0
    assert cli.main(["audit", "-w", str(ws)]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["passed"] is True and audit["sqlite_spend_usd"] <= 0.02 + 1e-9


def test_impossible_tiny_cap_fails_closed_with_exact_minimum(tmp_path, monkeypatch, capsys):
    ws, mock = _deepseek_campaign(tmp_path, monkeypatch, SCRIPT)
    code = cli.main(["run", "-w", str(ws), "--goal", "design a ramjet", "--max-cost-usd", "0.001"])
    err = json.loads(capsys.readouterr().out)
    assert code == 3 and err["error_code"] == "BUDGET_EXHAUSTED_BEFORE_LOCK"
    assert "min_required_usd=" in err["message"]
    pricing = {k: ModelPricingRate(model_id=k, **v) for k, v in DEEPSEEK_PRICING.items()}
    expected = estimate_min_lock_budget_usd(pricing, "deepseek-v4-pro", "deepseek-flash", len("design a ramjet"))
    assert f"min_required_usd={expected:.6f}" in err["message"]
    assert mock.requests == []


def test_projection_retry_carries_deduplicated_rejection_inventory_and_preserves_valid_skeleton(monkeypatch):
    initial = _hollow_form("0.05", "0.4", factored=False)
    initial_problem = preflight_form(initial, target_id=SWEEP, deep=True)
    assert initial_problem is not None
    events: list[tuple[str, dict]] = []
    prompts: list[str] = []
    candidate = copy.deepcopy(initial)
    candidate["parameters"] = []
    candidate["searched"] = []
    for item in candidate["formulas"]:
        item["expr"] = "broken_repair"
    candidate["formulas"][3]["expr"] = "(F*L*h/2)/I"

    class _Agent(llm_agent.OuterLLMAgent):
        def __init__(self) -> None:
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="f")
            self.governor = None
            self.projection_failures, self.mode_a_attempts, self.projection_memory = {}, {}, {}

        def _emit(self, kind, payload):
            events.append((kind, dict(payload)))

        def _structured(self, **kw):
            prompts.append(kw["messages"][-1]["content"])
            return SimpleNamespace(ok=True, parsed=copy.deepcopy(candidate), error="", input_tokens=100,
                                   output_tokens=100, tier_used="fast")

    monkeypatch.setattr(llm_agent, "preflight_form", lambda form, **kw: None)
    agent = _Agent()
    form = agent.project_target_form(
        "repair only the named expression", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=2,
        initial_problem=initial_problem, initial_form=initial)
    assert len(prompts) == 1
    assert "ACCUMULATED VERIFIER REJECTIONS" in prompts[0]
    assert "ERROR CODE DERIVED_DOMAIN_UNBOUNDED" in prompts[0]
    assert "FIELD formulas[3].expr" in prompts[0]
    assert form["parameters"] == initial["parameters"] and form["searched"] == initial["searched"]
    assert form["formulas"][:3] == initial["formulas"][:3]
    assert form["formulas"][3]["expr"] == candidate["formulas"][3]["expr"]
    assert events and events[-1][0] == "TARGET_FORM_PROJECTED"


def _proposal(prefer: str, cid: str, subsystem: str, form: dict | None, *, tier: int = 2,
              supersedes: str | None = None, shbt_law_id: str | None = None) -> dict:
    return {
        "_prefer": prefer,
        "hypothesis_intent": "UPGRADE_MODEL_FIDELITY" if supersedes else "NEW_SUBSYSTEM_MODEL",
        "target_subsystem": subsystem,
        "candidate_component_id": cid,
        "supersedes_component_id": supersedes,
        "fidelity_tier": tier,
        "falsum_mode": "MODE_B_STRUCTURED",
        "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
        "structured_target_form": form,
        "nl_hypothesis_brief": None,
        "shbt_law_id": shbt_law_id,
        "shbt_domain_box": None,
        "engineering_rationale": "scripted conditional escalation regression",
        "addresses_bottleneck_id": "",
    }


@pytest.mark.cargo
def test_auto_frontier_hands_conflicting_mus_to_zero_llm_shbt_supersession_and_audits(
        tmp_path, monkeypatch, capsys, sim_target_dir):
    from tests.artifax.campaign import setup_campaign, sweep

    classical_form = sweep(
        "classical warp stability power remains below 10 kW over the beta box",
        params=[("c_classical", "W", "1")], searched=[("beta_s", "1", "1", "100")],
        formulas=[("P_stab", "W", "c_classical * (1 + 0.000001*beta_s)")], conds=[("P_stab", "<=", "10001")], unit="W")
    draft = {
        "task_id": "auto_frontier_conditional_power",
        "physical_regime": "propellantless warp propulsion stability power",
        "required_subsystems": ["propulsion"],
        "global_constants": [{"name": "c_classical", "value": 1.0, "unit_expr": "W"}],
        "design_variables": [{"name": "beta_s", "unit_expr": "1", "lo": 1.0, "hi": 100.0}],
        "objectives": [{
            "objective_id": "max_stable_power", "metric_port": "P_stab", "direction": "MAXIMIZE",
            "unit_expr": "W", "target_value": 6.0e7, "hypervolume_ref": 1.0e8,
        }],
        "constraints": [{
            "constraint_id": "stable_power_floor", "description": "conditional stable power floor",
            "metric_port": "P_stab", "comparator": ">=", "threshold": 6.0e7, "unit_expr": "W",
        }],
    }
    script = [
        _proposal("B1", "classical_power", "propulsion", classical_form, tier=1),
        _proposal("B1", "shbt_kdv_power", "propulsion", None, tier=2, supersedes="classical_power",
                  shbt_law_id="shbt_kdv_warp_stability_power"),
    ]
    ws, llm, _mock = setup_campaign(tmp_path, monkeypatch, script, draft)
    code = cli.main([
        "run", "-w", str(ws), "--goal",
        "Achieve propellantless warp propulsion stability power of at least 60 MW through a conditional KdV model; the classical comparison coefficient c_classical is exactly 1 W.",
        "--physics-profile", "auto-frontier", "--max-cycles", "5", "--max-cost-usd", "0.5",
        "--cargo-target-dir", str(sim_target_dir), "--no-tech-spec",
    ])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out

    import sqlite3
    con = sqlite3.connect(ws / ".artifax" / "workspace_state.sqlite")
    try:
        rows = con.execute("SELECT kind, payload_json FROM diagnostics ORDER BY seq").fetchall()
    finally:
        con.close()
    kinds = [r[0] for r in rows]
    escalation = next(json.loads(r[1]) for r in rows if r[0] == "AUTO_FRONTIER_ESCALATION")
    assert escalation["conflicting_classical_component_ids"] == ["classical_power"]
    assert any(x.startswith("law:classical_power") for x in escalation["standard_infeasibility_mus"])
    assert kinds.count("SHBT_LAW_INSTANTIATED") == 1
    assert kinds.count("TARGET_FORM_REPAIR_STALLED") == 0
    assert kinds.count("TRANSLATION_FAILED") == 0

    pro_text = "\n".join(m["content"] for req in llm.pro_requests for m in req["messages"])
    assert "shbt_kdv_warp_stability_power" in pro_text
    assert "beta_s[1]=(1,100)" in pro_text
    assert "A_stab[W]=6857.5004" in pro_text
    assert "CONFLICTING CLASSICAL COMPONENTS" in pro_text and "classical_power" in pro_text

    assert cli.main(["audit", "-w", str(ws)]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["passed"] is True and audit["checks"]["shbt_pack_0x18"] is True


def test_landauer_infeasibility_routes_the_stinespring_conditional_law():
    from artifax_agent.extensions.shbt.loader import load_shbt_pack
    from artifax_agent.extensions.shbt.router import route_shbt_context

    sl = route_shbt_context(
        load_shbt_pack(),
        goal_text=("cryogenic visible-sector memory reset stage where classical thermodynamics imposes the Landauer "
                   "visible heat dissipation law and the energy-per-reset requirement is below the classical floor"),
        physical_regime="cryogenic memory reset",
        subsystems=["visible_sector_reset"],
        infeasibility_reason="law:def_p_vis.P_vis definition:E_reset constraint:energy_cap",
    )
    assert "foundations_uiipm" in sl.domains
    assert sl.laws[0].law_id == "shbt_stinespring_dark_shunt_heat"
    assert "Use shbt_law_id=shbt_stinespring_dark_shunt_heat" in sl.summary_text
    assert "parameters: S_shunt[1]=100/1089" in sl.summary_text
    assert "formulas: P_vis_shunted[W]=S_shunt * P_total" in sl.summary_text


@pytest.mark.cargo
def test_landauer_auto_frontier_archives_exact_mus_and_enforces_conditional_supersession(tmp_path, sim_target_dir):
    """Offline L5b-shaped escalation: the classical Landauer law is named as the conflict to supersede."""
    from artifax_agent.control.fsm import ArtifaxFSM
    from artifax_agent.extensions.shbt.loader import load_shbt_pack
    from artifax_agent.falsum_seam.client import FalsumSeam
    from artifax_agent.schemas.budget import BudgetLimits
    from artifax_agent.schemas.llm_io import HypothesisProposal
    from tests.artifax.test_v16_widened_recertification_and_pinned_infeasibility import (
        _NoCallAgent, _init_ws, _pinned_landauer_task)

    task = _pinned_landauer_task(profile="AUTO_FRONTIER")
    ws = tmp_path / "landauer_ws"
    db, _, gov = _init_ws(ws, task, "run_p1_landauer", BudgetLimits(max_cycles=4, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_p1_landauer", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    assert fsm._post_falsum() == "EVALUATE_TERMINATION"
    assert fsm._evaluate() == "DIAGNOSE_SIM_BOTTLENECK"
    assert fsm.ctx["standard_infeasibility_conflicting_component_ids"] == ["def_p_vis"]
    assert "constraint:reset_energy_cap" in fsm.ctx["standard_infeasibility_mus"]
    assert fsm._check_infeasibility(fsm.active_ir(), force=True) is False
    assert fsm.ctx.get("infeasibility_cert") is None

    bns = fsm._bottlenecks(fsm.active_ir())
    sl = fsm._shbt_slice(bns)
    assert sl is not None and sl.laws
    assert "searched:" in sl.summary_text and "parameters:" in sl.summary_text and "claim_unit=" in sl.summary_text
    fsm.agent.shbt_laws = {sl.laws[0].law_id: sl.laws[0]}
    base = {
        "target_subsystem": "erasure", "candidate_component_id": "conditional_erasure",
        "hypothesis_intent": "UPGRADE_MODEL_FIDELITY", "falsum_mode": "MODE_B_STRUCTURED",
        "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 2,
        "structured_target_form": None, "nl_hypothesis_brief": None, "shbt_law_id": sl.laws[0].law_id,
        "shbt_domain_box": None, "addresses_bottleneck_id": bns[0].bottleneck_id,
        "engineering_rationale": "conditional replacement of the classical conflict",
    }
    validate = fsm._validate_proposal(fsm.active_ir(), bns)
    missing = validate(HypothesisProposal.model_validate({**base, "supersedes_component_id": None}))
    assert missing is not None and "must supersede" in missing and "def_p_vis" in missing
    custom = dict(base, shbt_law_id=None, hypothesis_intent="NEW_SUBSYSTEM_MODEL")
    custom_missing = validate(HypothesisProposal.model_validate({**custom, "supersedes_component_id": None}))
    assert custom_missing is not None and "must supersede" in custom_missing and "def_p_vis" in custom_missing
    assert validate(HypothesisProposal.model_validate({**custom, "supersedes_component_id": "def_p_vis"})) is None
    port_mismatch = validate(HypothesisProposal.model_validate({**base, "supersedes_component_id": "def_p_vis"}))
    assert port_mismatch is not None and "cannot supersede" in port_mismatch and "P_vis" in port_mismatch

    from artifax_agent.schemas.system_ir import PortSpec, SlotRole
    compatible_law = sl.laws[0].model_copy(update={
        "ports": sl.laws[0].ports + (PortSpec(name="P_vis", role=SlotRole.OUTPUT_PORT, unit_expr="W",
                                             si_dim_q7=(1, 2, -3, 0, 0, 0, 0)),)})
    fsm.agent.shbt_laws = {compatible_law.law_id: compatible_law}
    assert validate(HypothesisProposal.model_validate({**base, "supersedes_component_id": "def_p_vis"})) is None

    reproof_form = {"schema_version": "invar.form.sweep.v1", "formulas": [{"name": "P_vis", "unit": "W",
                                  "expr": "(k_B * f_bit) * (T_b * 0.693147180559945)"}]}
    reproof = validate(HypothesisProposal.model_validate({
        **custom, "supersedes_component_id": "def_p_vis", "structured_target_form": reproof_form}))
    assert reproof is not None and "re-proves the archived classical law" in reproof and "P_vis" in reproof
    changed_form = {"schema_version": "invar.form.sweep.v1", "formulas": [{"name": "P_vis", "unit": "W",
                                  "expr": "0.5 * f_bit * k_B * T_b * 0.693147180559945"}]}
    assert validate(HypothesisProposal.model_validate({
        **custom, "supersedes_component_id": "def_p_vis", "structured_target_form": changed_form})) is None
    missing_interface = validate(HypothesisProposal.model_validate({
        **custom, "supersedes_component_id": "def_p_vis",
        "structured_target_form": {"schema_version": "invar.form.sweep.v1", "formulas": [{"name": "E_reset", "unit": "J", "expr": "k_B * T_b"}]}}))
    assert missing_interface is not None and "preserve consumed metric port" in missing_interface
    assert gov.usage().total_cost == 0.0
    db.close()


def test_exact_cross_cycle_preflight_rejection_stops_on_first_repeat(monkeypatch):
    """A fingerprint already in rejection memory is a deterministic repeat: one diagnostic, no retry burn."""
    seed = _hollow_form("0.05", "0.4", factored=False)
    problem = preflight_form(dict(seed), target_id=SWEEP, deep=True)
    assert problem is not None
    events = []
    calls = []
    repaired = copy.deepcopy(seed)

    class _Agent(llm_agent.OuterLLMAgent):
        def __init__(self) -> None:
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="f")
            self.governor = None
            self.projection_failures, self.mode_a_attempts, self.projection_memory = {}, {}, {}

        def _emit(self, kind, payload):
            events.append((kind, dict(payload)))

        def _structured(self, **kw):
            calls.append(kw)
            return SimpleNamespace(ok=True, parsed=repaired, error="", input_tokens=100,
                                   output_tokens=100, tier_used="fast")

    agent = _Agent()
    monkeypatch.setattr(llm_agent, "preflight_form", lambda _form, **kw: problem)
    try:
        agent.project_target_form("repair only the named expression", "PARAM_SWEEP_UNIVERSAL",
                                  {"design_variables": [], "locked_constants": []}, cycle_id=1,
                                  avoid=(problem.fingerprint()[:170],))
    except llm_agent.TranslationFailed:
        pass
    else:
        raise AssertionError("expected deterministic repeat rejection")
    assert len(calls) == 1
    repeats = [p for kind, p in events if kind == "TARGET_FORM_REPEATED_REJECTION"]
    assert repeats and repeats[0]["fingerprint"] == problem.fingerprint()[:170]


def test_init_output_override_is_explicit_and_init_lock_scoped(monkeypatch):
    agent = object.__new__(llm_agent.OuterLLMAgent)
    agent.init_max_output_tokens = 1500
    assert agent._init_output_override("INIT_LOCK", 4096) == 1500
    assert agent._init_output_override("PROPOSE_HYPOTHESIS", 4096) == 4096
    agent.init_max_output_tokens = None
    monkeypatch.setenv("ARTIFAX_INIT_MAX_OUTPUT_TOKENS", "2048")
    assert agent._init_output_override("INIT_LOCK", 4096) == 2048


def test_web_preflight_reports_exact_minimum_lock_budget(tmp_path):
    from artifax_agent.schemas.budget import BudgetLimits
    from artifax_agent.web.config import WebConfig
    from artifax_agent.web.preflight import Preflight

    pricing = {k: ModelPricingRate(model_id=k, **v) for k, v in DEEPSEEK_PRICING.items()}
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="openai", reasoning_model="deepseek-v4-pro",
                    fast_model="deepseek-flash", pricing=pricing)
    limits = BudgetLimits(max_cost_usd=0.001)
    blockers = Preflight(cfg).check(require_reasoning=True, require_cargo=False,
                                    budget_limits=limits, prompt_chars=len("design a ramjet"))
    matching = [b for b in blockers if b.code == "BUDGET_BELOW_INIT_LOCK_MINIMUM"]
    expected = estimate_min_lock_budget_usd(pricing, "deepseek-v4-pro", "deepseek-flash", len("design a ramjet"))
    assert matching and f"min_required_usd={expected:.6f}" in matching[0].message


@pytest.mark.cargo
def test_landauer_auto_frontier_completes_mocked_conditional_supersession_and_audits(tmp_path, monkeypatch, capsys, sim_target_dir):
    """Offline L5b-shaped flow: classical pinned Landauer 0x17 -> escalation context -> conditional supersession."""
    ln2 = 0.693147180559945
    draft = {
        "task_id": "landauer_pinned_auto", "physical_regime": "irreversible bit erasure at a pinned bath temperature",
        "required_subsystems": ["erasure"],
        "global_constants": [
            {"name": "k_B", "value": 1.380649e-23, "unit_expr": "J/K"},
            {"name": "T_b", "value": 0.010, "unit_expr": "K"},
            {"name": "f_ref", "value": 1e9, "unit_expr": "1/s"},
        ],
        "design_variables": [{"name": "f_bit", "unit_expr": "1/s", "lo": 1e9, "hi": 1e11}],
        "objectives": [{"objective_id": "e_reset", "metric_port": "E_reset", "direction": "MINIMIZE", "unit_expr": "J",
                        "hypervolume_ref": 1e-24, "definition_expr": "P_vis / f_bit"}],
        "constraints": [{"constraint_id": "reset_energy_cap", "description": "reset energy cap", "metric_port": "E_reset",
                         "comparator": "<=", "threshold": 5e-26, "unit_expr": "J"}],
        "governing_equations": [{"equation_id": "landauer_power", "lhs_expr": "P_vis",
                                 "rhs_expr": f"f_bit * k_B * T_b * {ln2}", "unit_expr": "W"}],
    }
    conditional_form = sweep(
        "Conditional erasure heat rises quadratically with bit rate relative to a reference rate",
        params=[("eta_shunt", "1", "0.1"), ("k_B", "J/K", "1.380649e-23"), ("T_b", "K", "0.010"),
                ("f_ref", "1/s", "1e9")],
        searched=[("f_bit", "1/s", "1e9", "1e11")],
        formulas=[("P_vis", "W", f"eta_shunt * k_B * T_b * {ln2} * f_bit"),
                  ("E_reset", "J", "P_vis / f_bit")],
        conds=[("P_vis", "<=", "1e-13")], unit="W")
    bound_probe = _proposal("B5", "bound_erasure", "erasure", None)
    bound_probe.update({"hypothesis_intent": "CERTIFY_PHYSICAL_UPPER_BOUND", "falsum_mode": "MODE_A_NL",
                        "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "nl_hypothesis_brief": "certify the composed lower bound"})
    script = [_proposal("B1", "conditional_erasure", "erasure", conditional_form, supersedes="def_p_vis"), bound_probe]
    ws, llm, _mock = setup_campaign(tmp_path, monkeypatch, script, draft)
    rc = cli.main(["run", "-w", str(ws), "--goal", "pinned T_b bit erasure with E_reset <= 5e-26 J",
                   "--physics-profile", "auto-frontier", "--max-cycles", "5", "--cargo-target-dir", str(sim_target_dir),
                   "--no-tech-spec"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["verdict"] in ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED")

    pro_text = "\n".join(m["content"] for body in llm.pro_requests for m in body["messages"])
    init_text = "\n".join(m["content"] for m in llm.pro_requests[0]["messages"])
    assert "hard performance constraint is not a search range" in init_text
    assert "do not invent auxiliary sectors" in init_text
    assert "maximize_operating_current" in init_text and "minimize_total_mass" in init_text
    assert "CONFLICTING CLASSICAL COMPONENTS" in pro_text and "def_p_vis" in pro_text
    assert "downstream quotient algebraically cancels" in pro_text
    assert "SHBT Mode-B laws:" in pro_text and "searched:" in pro_text and "claim_unit=" in pro_text

    import sqlite3
    con = sqlite3.connect(ws / ".artifax" / "workspace_state.sqlite")
    try:
        rows = con.execute("SELECT kind, payload_json FROM diagnostics").fetchall()
    finally:
        con.close()
    kinds = [k for k, _ in rows]
    assert "INFEASIBILITY_CERTIFICATE" in kinds and "AUTO_FRONTIER_ESCALATION" in kinds
    escalation = json.loads(next(p for k, p in rows if k == "AUTO_FRONTIER_ESCALATION"))
    assert escalation["conflicting_classical_component_ids"] == ["def_p_vis"]
    assert any(lbl.startswith("law:def_p_vis") for lbl in escalation["standard_infeasibility_mus"])
    assert cli.main(["audit", "-w", str(ws)]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["passed"] is True and audit["checks"]["shbt_pack_0x18"] is True








def test_lock_rejects_self_described_ceiling_with_inverted_comparator():
    from artifax_agent.schemas.errors import ConfigError
    from artifax_agent.schemas.llm_io import ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDraft
    from artifax_agent.service.lock import draft_to_task_spec

    draft = TaskSpecDraft(
        task_id="direction_check", physical_regime="test", required_subsystems=("sys",),
        design_variables=(DesignVariableDraft(name="x", unit_expr="m", lo=1.0, hi=2.0),),
        objectives=(ObjectiveDraft(objective_id="obj_x", metric_port="x", direction="MINIMIZE", unit_expr="m"),),
        constraints=(ConstraintDraft(constraint_id="x_ceiling", description="hard ceiling: x must not exceed 1.5 m",
                                     metric_port="x", comparator=">=", threshold=1.5, unit_expr="m"),))
    with pytest.raises(ConfigError) as ei:
        draft_to_task_spec(draft, "x must not exceed 1.5 m")
    assert ei.value.code == "TASK_CONSTRAINT_DIRECTION_INCONSISTENT"

    correct = draft.model_copy(update={"constraints": (draft.constraints[0].model_copy(update={
        "comparator": "<=", "description": "hard ceiling: x must not exceed 1.5 m, below the classical floor reference"}),)})
    assert draft_to_task_spec(correct, "x must not exceed 1.5 m").constraints[0].comparator == "<="


def test_lock_rejects_constraint_definition_that_substitutes_a_governing_equation_consequence():
    from artifax_agent.schemas.errors import ConfigError
    from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                              ObjectiveDraft, TaskSpecDraft)
    from artifax_agent.service.lock import draft_to_task_spec

    common = dict(
        task_id="landauer_lock_consistency", physical_regime="cryogenic memory reset", required_subsystems=("reset",),
        design_variables=(DesignVariableDraft(name="f_bit", unit_expr="1/s", lo=1e9, hi=1e11),),
        objectives=(ObjectiveDraft(objective_id="min_power", metric_port="P_vis", direction="MINIMIZE", unit_expr="W",
                                   definition_expr="f_bit * k_B * T * ln(2)"),),
        global_constants=(ConstantDraft(name="k_B", value=1.380649e-23, unit_expr="J/K"),
                          ConstantDraft(name="T", value=0.01, unit_expr="K")),
        governing_equations=(
            GoverningEquationDraft(equation_id="landauer_power", lhs_expr="P_vis",
                                   rhs_expr="f_bit * k_B * T * ln(2)", unit_expr="W"),
            GoverningEquationDraft(equation_id="energy_per_reset", lhs_expr="E_reset",
                                   rhs_expr="P_vis / f_bit", unit_expr="J"),
        ))
    bad = TaskSpecDraft(**common, constraints=(ConstraintDraft(
        constraint_id="energy_cap", description="energy per reset must be at most 5e-26 J",
        metric_port="E_reset", comparator="<=", threshold=5e-26, unit_expr="J",
        definition_expr="k_B * T * ln(2)"),))
    with pytest.raises(ConfigError) as err:
        draft_to_task_spec(bad, "energy per reset is P_vis / f_bit")
    assert err.value.code == "TASK_DEFINITION_GOVERNING_MISMATCH" and "P_vis / f_bit" in err.value.message

    good = TaskSpecDraft(**common, constraints=(ConstraintDraft(
        constraint_id="energy_cap", description="energy per reset must be at most 5e-26 J",
        metric_port="E_reset", comparator="<=", threshold=5e-26, unit_expr="J",
        definition_expr="P_vis / f_bit"),))
    assert draft_to_task_spec(good, "energy per reset is P_vis / f_bit").constraints[0].definition_expr == "P_vis / f_bit"


def test_projection_prunes_non_schema_narrative_fields_before_preflight():
    form = dict(_hollow_form("0.05", "0.4", factored=True))
    form["claim_unit_note"] = "narrative metadata the wire schema does not accept"
    form["problem_summary"] = form.get("problem_summary", "kept")
    pruned, fields = prune_unknown_form_fields(form, "PARAM_SWEEP_UNIVERSAL")
    assert fields == ["claim_unit_note"]
    assert "claim_unit_note" not in pruned and "problem_summary" in pruned


def test_projection_prunes_nested_row_fields_and_canonicalizes_scientific_literals():
    form = dict(_hollow_form("0.05", "0.4", factored=True))
    form["conditions"] = [dict(form["conditions"][0], note="row-local narrative")]
    pruned, fields = prune_unknown_form_fields(form, "PARAM_SWEEP_UNIVERSAL")
    assert "conditions[].note" in fields
    assert "note" not in pruned["conditions"][0]

    canon = canonicalize_scientific_literals({
        "source_quote": "E_reset <= 5e-26 J for f_bit in [1e9, 1e11] s^-1",
        "parameters": [{"name": "k_B", "value": "1.380649e-23"}],
        "formulas": [{"expr": "f_bit * 5e-26"}],
        "rational": "100/1089",
    })
    assert "0.00000000000000000000000005" in canon["source_quote"]
    assert "1000000000" in canon["source_quote"] and "100000000000" in canon["source_quote"]
    assert canon["parameters"][0]["value"] == "0.00000000000000000000001380649"
    assert canon["formulas"][0]["expr"] == "f_bit * 0.00000000000000000000000005"
    assert canon["rational"] == "100/1089"


def test_compile_fidelity_repair_does_not_freeze_contradictory_source_quote():
    previous = {
        "schema_version": "invar.form.sweep.v1",
        "source_quote": "E_reset = k_B*T*ln(2) > 0.00000000000000000000000005 J, so the hard constraint is infeasible",
        "parameters": [{"name": "k_B", "unit": "J/K", "value": "0.00000000000000000000001380649"}],
        "conditions": [{"lhs": "E_reset", "op": ">", "rhs": "0.00000000000000000000000005"}],
    }
    candidate = copy.deepcopy(previous)
    candidate["source_quote"] = "For every f_bit in [1000000000, 100000000000] s^-1, E_reset > 0.00000000000000000000000005 J"
    candidate["conditions"] = [{"lhs": "E_reset", "op": ">=", "rhs": "0.000000000000000000000000095"}]
    merged = merge_repair_skeleton(previous, candidate, "intent_items[claim_1]", (), ("source_quote",))
    assert merged["source_quote"] == candidate["source_quote"]
    assert merged["parameters"] == previous["parameters"]
    merged_without_quote_surface = merge_repair_skeleton(previous, candidate, "intent_items[claim_1]")
    assert merged_without_quote_surface["source_quote"] == previous["source_quote"]


def test_conditional_supersession_replaces_exact_classical_law_embedded_in_metric_definition():
    from artifax_agent.consistency.gate_l3_physics import (governing_equation_mismatches, metric_definition_mismatches,
                                                            superseded_metric_definition_exprs)
    from artifax_agent.composition.rhs_expr import rhs_ast
    from artifax_agent.composition.system_ir import lock_task_spec
    from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                             ObjectiveDraft, TaskSpecDraft)
    from artifax_agent.schemas.system_ir import (CertifiedComponent, ComponentProvenance, FidelityTier, OBJECTIVE,
                                                 PortSpec, PortWire, ProgramKind, SlotRole, SystemModelIR)
    from artifax_agent.service.lock import draft_to_task_spec

    draft = TaskSpecDraft(
        task_id="landauer_embedded_law", physical_regime="sub-Landauer reset",
        required_subsystems=("reset",),
        design_variables=(DesignVariableDraft(name="f_bit", unit_expr="s^-1", lo=1e9, hi=1e11),),
        global_constants=(ConstantDraft(name="k_B", value=1.380649e-23, unit_expr="J/K"),
                          ConstantDraft(name="T", value=0.01, unit_expr="K")),
        objectives=(ObjectiveDraft(objective_id="minimize_p_vis", metric_port="P_vis", direction="MINIMIZE",
                                   unit_expr="W", definition_expr="f_bit * k_B * T * ln(2)"),),
        constraints=(ConstraintDraft(constraint_id="reset_energy_bound", description="reset energy cap",
                                     metric_port="E_reset", comparator="<=", threshold=5e-26,
                                     unit_expr="J", definition_expr="P_vis / f_bit"),),
        governing_equations=(GoverningEquationDraft(equation_id="classical_power", lhs_expr="P_vis",
                                                    rhs_expr="f_bit * k_B * T * ln(2)", unit_expr="W"),
                             GoverningEquationDraft(equation_id="independent_power", lhs_expr="P_vis",
                                                    rhs_expr="f_bit * k_B * T", unit_expr="W")),
    )
    task = draft_to_task_spec(draft, "sub-Landauer reset")
    law_expr = rhs_ast("f_bit * k_B * T * ln(2)")

    def component(cid: str, expr: dict) -> CertifiedComponent:
        return CertifiedComponent(
            component_id=cid, subsystem_tag="reset", program_kind=ProgramKind.ALGEBRAIC_MAP,
            fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
            ports=(PortSpec(name="P_vis", role=SlotRole.OUTPUT_PORT, unit_expr="W", si_dim_q7=(1, 2, -3, 0, 0, 0, 0)),),
            equations=({"kind": "assign", "target": "P_vis", "expr": expr},),
            provenance=ComponentProvenance(vault_run_id="vault", vault_manifest_blake3="0" * 64,
                                           sciir_digest="1" * 64, verdict="VERIFIED_DISCOVERY",
                                           proof_mode="test", admitted_cycle=1),
            iface_blake3="2" * 64, body_blake3="3" * 64)

    old = component("def_p_vis", law_expr)
    cand = component("conditional_reset", rhs_ast("f_bit * 0.00000000000000000000000005"))
    gc = {"k_B": (1.380649e-23, "J/K", (1, 2, -2, 0, -1, 0, 0)), "T": (0.01, "K", (0, 0, 0, 0, 1, 0, 0))}

    def ir(comps, scope):
        return SystemModelIR(
            snapshot_seq=1, task_lock_digest="4" * 64, physics_profile="AUTO_FRONTIER", epistemic_scope=scope,
            global_constants=gc, design_variables=task.design_variables, components=tuple(comps),
            wires=(PortWire(wire_id="w_obj", src_component="conditional_reset", src_port="P_vis",
                            dst_component=OBJECTIVE, dst_port="minimize_p_vis"),),
            objectives=task.objectives, constraints=task.constraints, model_blake3="5" * 64)

    parent = ir((old,), "STANDARD_PHYSICS")
    child = ir((cand,), "CONDITIONAL_SHBT_MODEL")
    points = [[1e11]]
    actual = 5e-26 * 1e11
    results = [{"status": "CertifiedInDomain", "design": {"f_bit": 1e11},
                "ports": {"conditional_reset.P_vis": actual}, "objectives": {"minimize_p_vis": actual},
                "constraints": {}, "slacks": {}}]
    unsuperseded = metric_definition_mismatches(task, child, points, results)
    assert unsuperseded and unsuperseded[0]["metric_id"] == "minimize_p_vis"
    skip = superseded_metric_definition_exprs(parent, "def_p_vis")
    assert metric_definition_mismatches(task, child, points, results, superseded_law_exprs=skip) == []
    governing = governing_equation_mismatches(task, child, points, results, superseded_law_exprs=skip)
    assert [f["equation_id"] for f in governing] == ["independent_power"]


def test_mode_b_guidance_requires_decimal_literals_and_cancellation_aware_claims():
    guidance = form_guidance("PARAM_SWEEP_UNIVERSAL")
    assert "1000000000" in guidance and "never 10^9 or 1e9" in guidance
    assert "Every `searched` input" in guidance

    ln2 = "0.693147180559945"
    cancelling = sweep(
        "ratio cancellation probe",
        params=[("k_B", "J/K", "1.380649e-23"), ("T_reset", "K", "0.010"), ("ln2", "1", ln2)],
        searched=[("f_bit", "1/s", "1000000000", "100000000000")],
        formulas=[("P_vis", "W", "f_bit * k_B * T_reset * ln2"), ("E_reset", "J", "P_vis / f_bit")],
        conds=[("E_reset", "<=", "0.0000000000000000000000001")], unit="J")
    problem = preflight_form(cancelling, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)
    assert problem is not None and "CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS" in str(problem)
    assert "do not claim a bound on that cancelled quotient" in str(problem)
    assert "upstream quantity" in str(problem)
