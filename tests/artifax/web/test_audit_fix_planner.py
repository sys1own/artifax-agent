"""Zero-token regressions for the live audit's planner and API items: P0-2, P1-4..P1-6, P2-1, P2-2, P2-5, P2-6, P3-6."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from artifax_agent.schemas.llm_io import TaskSpecDraft
from artifax_agent.service import ART
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.web.assumptions import (assumptions_in_core, attach_planner_record, draft_key, planner_record_path,
                                           project_record, record_sealed_run, write_record)
from artifax_agent.web.planner import PlannerDirectiveLLM, _auto_modeb_errors, _open_ended_errors
from artifax_agent.web.provenance import classify_provenance
from artifax_agent.web.revision_scope import inherited_keys, restore_untargeted, starts_new_design, targeted_items
from artifax_agent.web.server import create_app

from .conftest import sample_task_draft, seed_workspace
from .test_planner_auto_complete import _app, _post, _reply, _valid_payload

_CODE = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")
USER_TEXT = ("Design a wind turbine rotor achieving C_p >= 0.65 under Betz C_p = 4*a*(1 - a)^2. Choose reasonable rotor "
             "radius and wind speed bounds.")


def _plan(tmp_path: Path, replies: list[dict[str, Any]], prompt: str, **extra: Any):
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(r) for r in replies], seen)
    response = _post(app, {"mode": "draft", "draft": prompt, "auto_complete": True, **extra})
    assert response.status_code == 200, response.text
    return response.json(), seen


def _rotor(tip_law: str | None) -> dict[str, Any]:
    constraints = [{"constraint_id": "cp_floor", "description": "Power coefficient floor", "metric_port": "C_p",
                    "comparator": ">=", "threshold": 0.65, "unit_expr": "1", "definition_expr": "4*a*(1-a)^2"}]
    text = "Rotor with C_p = 4*a*(1-a)^2, a in [0.05, 0.5], R in [1, 10] m. C_p >= 0.65."
    equations: list[dict[str, str]] = []
    variables = [{"name": "a", "unit_expr": "1", "lo": 0.05, "hi": 0.5},
                 {"name": "R", "unit_expr": "m", "lo": 1.0, "hi": 10.0}]
    if tip_law:
        variables += [{"name": "V", "unit_expr": "m/s", "lo": 5.0, "hi": 15.0},
                      {"name": "tsr", "unit_expr": "1", "lo": 4.0, "hi": 10.0}]
        constraints.append({"constraint_id": "tip_speed_max", "description": "Blade tip speed limit",
                            "metric_port": "V_tip", "comparator": "<=", "threshold": 80.0, "unit_expr": "m/s"})
        equations.append({"equation_id": "tip", "lhs_expr": "V_tip", "rhs_expr": tip_law, "unit_expr": "m/s"})
        text += " V in [5, 15] m/s, tsr in [4, 10]. V_tip <= 80 m/s."
    return _valid_payload(
        task_id="betz_rotor", directive_text=text, regime="actuator disk", subsystems=["rotor"],
        objectives=[{"objective_id": "max_cp", "metric_port": "C_p", "direction": "MAXIMIZE", "unit_expr": "1",
                     "definition_expr": "4*a*(1-a)^2"},
                    {"objective_id": "min_radius", "metric_port": "R", "direction": "MINIMIZE", "unit_expr": "m"}],
        design_variables=variables, constraints=constraints, constants=[], governing_equations=equations,
        assumptions=["a in [0.05, 0.5] (assumed)", "R in [1, 10] m (assumed)", "rotor ranges (assumed)"])


# ------------------------------------------------------------------------------------------------------------ P0-2
def test_a_broken_assumed_law_is_repaired_before_the_users_impossibility_passes_through(tmp_path: Path) -> None:
    broken = _rotor("2*3.141592653589793*tsr*V")          # 2*pi too many: the assumed tip limit can never hold
    body, seen = _plan(tmp_path, [broken, _rotor("tsr*V")], USER_TEXT)
    assert len(seen) == 2, body["proposal"]["draft_errors"]
    draft = body["proposal"]["task_spec_draft"]
    assert draft and [c["rhs_expr"] for c in draft["governing_equations"]] == ["tsr*V"]
    assert next(c for c in draft["constraints"] if c["constraint_id"] == "cp_floor")["threshold"] == 0.65
    assert any("V_tip" in law for law in body["proposal"]["assumed_laws"]), "the assumed law is shown to the user"
    assert not any("C_p =" in law for law in body["proposal"]["assumed_laws"]), "the user's own law is not an assumption"


def test_a_purely_user_stated_impossibility_still_passes_through(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_rotor(None)], USER_TEXT)
    assert len(seen) == 1 and body["proposal"]["task_spec_draft"] is not None, body["proposal"]["draft_errors"]
    warnings = " ".join(body["proposal"]["warnings"])
    assert "0.65" in warnings or "C_p" in warnings


def test_parent_assumptions_stay_assumed_and_the_verdict_names_them(tmp_path: Path) -> None:
    cand = PlannerDirectiveLLM.model_validate(_rotor("tsr*V"))
    parent = {"constraints": [{"constraint_id": "tip_speed_max", "metric_port": "V_tip", "comparator": "<=",
                               "threshold": 80.0, "unit_expr": "m/s"}],
              "constants": [], "design_variables": [], "governing_equations": [],
              "assumed": {"constants": set(), "bounds": set(), "constraints": {"tip_speed_max"}, "laws": set()}}
    prov = classify_provenance(cand, "relax C_p to 0.45", parent)
    assert "tip_speed_max" not in prov.constraints, "a parent's AI assumption does not become the user's by inheritance"

    ws = seed_workspace(tmp_path / "ws", verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED",
                        fsm_state="DEFINITIVE_INFEASIBILITY_CERTIFIED")
    write_record(ws / ART / "web" / "provenance.json", {
        "schema": "artifax.web.provenance.v1", "constants": [],
        "bounds": [], "laws": [],
        "constraints": [{"id": "c_flux", "metric": "q_flux", "cmp": "<=", "rhs": "150", "unit": "W/m^2",
                         "source": "assumed"}]})
    from artifax_agent.storage.state_db import StateDB

    db = StateDB(ws / ART / "workspace_state.sqlite", read_only=False)
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO terminal_certificates (certificate_blake3, run_id, kind, payload_json) VALUES (?,?,?,?)",
                    ("0" * 64, "run_test0000000001", "INFEASIBILITY_0x17", json.dumps({"mus": ["constraint:c_flux"]})))
    db.close()
    items = assumptions_in_core(ws)
    assert items and "150" in " ".join(items), items


def test_a_planner_record_follows_the_project_and_survives_number_reformatting(tmp_path: Path) -> None:
    draft = sample_task_draft().model_dump(mode="json")
    as_browser_sends = json.loads(json.dumps(draft).replace("150.0", "150"))
    assert draft_key(draft) == draft_key(as_browser_sends)
    record = {"schema": "artifax.web.provenance.v1", "constants": [], "bounds": [], "constraints": [], "laws": []}
    write_record(planner_record_path(tmp_path / "private", draft_key(draft)), record)
    attach_planner_record(tmp_path / "private", tmp_path / "project", as_browser_sends)
    assert project_record(tmp_path / "project") == {**record, "approved": True}, "a launched draft is user-approved"

    ws = seed_workspace(tmp_path / "goal-run")
    record_sealed_run(ws, "Design a two-layer cryogenic insulation wall with q_flux <= 150 W/m^2.")
    sealed = project_record(ws)
    assert {c["id"]: c["source"] for c in sealed["constraints"]} == {"c_flux": "user"}
    assert all(c["source"] == "assumed" for c in sealed["constants"]), "constants the goal never states are assumptions"


# ------------------------------------------------------------------------------------------------------------ P1-4
@pytest.mark.parametrize("profile", ["auto-frontier", "shbt"])
def test_the_requested_physics_profile_is_echoed(tmp_path: Path, profile: str) -> None:
    body, _ = _plan(tmp_path, [_valid_payload()], "Design a storage vessel.", physics_profile=profile)
    assert body["proposal"]["recommended_physics_profile"] == profile


# ------------------------------------------------------------------------------------------------------------ P1-5
FOLLOW_UP = "Relax the lower bound of d_2 to 0.005 m, keep everything else unchanged."


def test_untargeted_parent_values_are_restored() -> None:
    parent = sample_task_draft()
    child = PlannerDirectiveLLM.model_validate(_valid_payload(
        task_id="cryo_wall_v2", directive_text="x", constants=[
            {"name": "k_1", "value": 0.02, "unit_expr": "W/(m*K)"}, {"name": "k_2", "value": 0.08, "unit_expr": "W/(m*K)"},
            {"name": "dT", "value": 223.0, "unit_expr": "K"}],
        design_variables=[{"name": "d_1", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
                          {"name": "d_2", "unit_expr": "m", "lo": 0.005, "hi": 0.15}],
        objectives=[o.model_dump(mode="json") for o in parent.objectives],
        constraints=[{**parent.constraints[0].model_dump(mode="json"), "threshold": 500.0}]))
    targets = targeted_items(parent, [FOLLOW_UP], (), "Design a two-layer cryogenic insulation wall.")
    restored, reverted = restore_untargeted(parent, child, targets)
    assert {c.name: c.value for c in restored.constants}["k_1"] == 0.03
    assert restored.constraints[0].threshold == 150.0
    assert {d.name: d.lo for d in restored.design_variables} == {"d_1": 0.01, "d_2": 0.005}
    assert len(reverted) == 2 and any("k_1" in r for r in reverted)


@pytest.mark.parametrize("auto", [True, False])
def test_a_revision_proposal_shows_only_the_requested_change(tmp_path: Path, auto: bool) -> None:
    seed_workspace(tmp_path / "projects" / "cryo-parent")
    parent = sample_task_draft()
    payload = _valid_payload(
        task_id="cryo_wall_v2",
        directive_text=("d_1 in [0.01, 0.15] m, d_2 in [0.005, 0.15] m, k_1 = 0.02 W/(m*K), k_2 = 0.08 W/(m*K), "
                        "dT = 223 K, q_flux <= 500 W/m^2."),
        regime=parent.physical_regime, subsystems=list(parent.required_subsystems),
        design_variables=[{"name": "d_1", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
                          {"name": "d_2", "unit_expr": "m", "lo": 0.005, "hi": 0.15}],
        objectives=[{"objective_id": "min_q", "metric_port": "q_flux", "direction": "MINIMIZE", "unit_expr": "W/m^2",
                     "definition_expr": "dT/(d_1/k_1 + d_2/k_2)"},
                    {"objective_id": "min_d", "metric_port": "d_tot", "direction": "MINIMIZE", "unit_expr": "m",
                     "definition_expr": "d_1 + d_2"}],
        constraints=[{**parent.constraints[0].model_dump(mode="json"), "threshold": 500.0}],
        constants=[{"name": "k_1", "value": 0.02, "unit_expr": "W/(m*K)"},
                   {"name": "k_2", "value": 0.08, "unit_expr": "W/(m*K)"},
                   {"name": "dT", "value": 223.0, "unit_expr": "K"}])
    body, _ = _plan(tmp_path, [payload] * 4, FOLLOW_UP, tagged_project_id="cryo-parent", auto_complete=auto)
    proposal = body["proposal"]
    assert proposal["task_spec_draft"], proposal["draft_errors"]
    assert proposal["task_spec_draft"]["constraints"][0]["threshold"] == 150.0
    assert {c["name"]: c["value"] for c in proposal["task_spec_draft"]["global_constants"]}["k_1"] == 0.03
    diff = " | ".join(proposal["changes_vs_parent"])
    assert "d_2 lower bound: 0.01 -> 0.005" in diff, diff
    assert not any(c.startswith(("k_1", "c_flux")) for c in proposal["changes_vs_parent"]), diff
    assert any("k_1" in c for c in proposal["unapplied_changes"])


# ------------------------------------------------------------------------------------------------------------ P1-6
def _state(answers: list[dict[str, str]]) -> dict[str, Any]:
    return {"questions": [{"id": "q1", "topic": "scope", "question": "Which liquid?", "suggested_answers": []},
                          {"id": "q2", "topic": "scope", "question": "Which depth limit?", "suggested_answers": []}],
            "answers": answers}


def test_a_typed_reply_reaches_the_planner_but_a_new_chip_alone_does_not(tmp_path: Path) -> None:
    state = _state([{"question_id": "q1", "answer": "water"}])
    for name, added, calls in (("typed", False, 1), ("chip", True, 0)):
        seen: list[list[dict[str, str]]] = []
        app = _app(tmp_path / name, [_reply(_valid_payload())], seen)
        reply = "It holds water and depth must stay below 0.18 m" if added is False else \
            "Clarification answers:\n- Which liquid? water"
        response = _post(app, {"mode": "draft", "draft": reply, "messages": [{"role": "user", "text": reply}],
                               "clarification_state": state, "added_structured_answer": added})
        assert response.status_code == 200, response.text
        assert len(seen) == calls, (name, response.json()["message_md"])
        if added is False:
            assert "Which depth limit?" in seen[0][-1]["content"], "the pending questions travel with the words"


# ------------------------------------------------------------------------------------------------------------ P2-1
def test_sealed_parent_exp_law_and_mpa_constant_are_not_newly_invented() -> None:
    payload = _valid_payload(
        constants=[{"name": "rho", "value": 800.0, "unit_expr": "kg/m^3"},
                   {"name": "sigma_allow", "value": 200.0, "unit_expr": "MPa"}],
        objectives=[{"objective_id": "max_gain", "metric_port": "gain", "direction": "MAXIMIZE", "unit_expr": "1",
                     "definition_expr": "exp(-length/width)"},
                    {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
                     "unit_expr": "kg", "definition_expr": "rho*length*width*depth"}])
    cand = PlannerDirectiveLLM.model_validate(payload)
    parent = TaskSpecDraft(
        task_id="parent_case", physical_regime=cand.regime, required_subsystems=tuple(cand.subsystems),
        design_variables=tuple(cand.design_variables), objectives=tuple(cand.objectives),
        constraints=tuple(cand.constraints), global_constants=tuple(cand.constants))
    fresh = _auto_modeb_errors(cand) + _open_ended_errors(cand, is_revision=True)
    assert any("exp" in e.lower() for e in fresh) and any("MPa" in e for e in fresh), fresh
    inherited = _auto_modeb_errors(cand, inherited=frozenset(inherited_keys(parent))) + \
        _open_ended_errors(cand, is_revision=True, parent=parent)
    assert not any("exp(" in e.lower() or "transcendental" in e.lower() or "MPa" in e for e in inherited), inherited


# ------------------------------------------------------------------------------------------------------------ P2-2
BUSBAR = ("Design a busbar plate. Q_in = 240 W, T_amb = 300 K, h_c = 1.42 W/(m^2*K^(5/4)), "
          "sigma = 5.670374419e-8 W/(m^2*K^4). A in [0.05, 0.40] m^2 and eps in [0.20, 0.95]. T_s is determined "
          "implicitly by Q_in = h_c*A*(T_s - T_amb)^(5/4) + eps*sigma*A*(T_s^4 - T_amb^4). Minimize A and minimize "
          "eps subject to T_s <= 363 K.")


def test_a_user_written_implicit_balance_is_accepted(tmp_path: Path) -> None:
    payload = _valid_payload(
        task_id="busbar_plate", directive_text=BUSBAR, regime="steady convection and radiation", subsystems=["plate"],
        objectives=[{"objective_id": "min_area", "metric_port": "A", "direction": "MINIMIZE", "unit_expr": "m^2"},
                    {"objective_id": "min_eps", "metric_port": "eps", "direction": "MINIMIZE", "unit_expr": "1"}],
        design_variables=[{"name": "A", "unit_expr": "m^2", "lo": 0.05, "hi": 0.40},
                          {"name": "eps", "unit_expr": "1", "lo": 0.20, "hi": 0.95}],
        constraints=[{"constraint_id": "surface_temp", "description": "Surface temperature limit", "metric_port": "T_s",
                      "comparator": "<=", "threshold": 363.0, "unit_expr": "K"}],
        constants=[{"name": "Q_in", "value": 240.0, "unit_expr": "W"}, {"name": "T_amb", "value": 300.0, "unit_expr": "K"},
                   {"name": "h_c", "value": 1.42, "unit_expr": "W/(m^2*K^(5/4))"},
                   {"name": "sigma", "value": 5.670374419e-8, "unit_expr": "W/(m^2*K^4)"}],
        governing_equations=[{"equation_id": "balance", "lhs_expr": "Q_in",
                              "rhs_expr": "h_c*A*(T_s - T_amb)^(5/4) + eps*sigma*A*(T_s^4 - T_amb^4)", "unit_expr": "W"}],
        assumptions=[])
    body, seen = _plan(tmp_path, [payload], BUSBAR)
    assert body["proposal"]["ready"] is True, body["proposal"]["draft_errors"]
    assert len(seen) == 1 and "PLANNER_DRAFT_INVALID" not in json.dumps(body)


def test_questions_never_carry_validator_codes(tmp_path: Path) -> None:
    broken = _valid_payload(objectives=[{"objective_id": "max_x", "metric_port": "usable", "direction": "MAXIMIZE",
                                         "unit_expr": "m^3", "definition_expr": "length*nothing_known"}])
    body, _ = _plan(tmp_path, [broken] * 5, "Design a storage vessel.")
    assert body["auto_completed"] is False
    for question in body["questions"]:
        assert not _CODE.search(question["question"]), question["question"]


# ------------------------------------------------------------------------------------------------------------ P2-6
def test_a_degenerate_assumed_box_gets_one_repair_turn_and_is_said_so(tmp_path: Path) -> None:
    slack = _valid_payload(constraints=[{"constraint_id": "depth_limit", "description": "Depth limit",
                                         "metric_port": "depth", "comparator": "<=", "threshold": 0.5, "unit_expr": "m"}],
                           directive_text=_valid_payload()["directive_text"].replace("0.18", "0.5"),
                           assumptions=["rho = 800 kg/m^3 (assumed)", "dimensions in [0.1, 0.2] m (assumed)",
                                        "depth <= 0.5 m (assumed)"])
    body, seen = _plan(tmp_path, [slack] * 4, "Design a storage vessel.")
    assert len(seen) == 2 and "degenerate" in seen[1][-1]["content"]
    assert body["auto_completed"] is True
    assert any("No constraint is active" in n for n in body["proposal"]["model_notes"])


# ------------------------------------------------------------------------------------------------------- P2-5, P3-6
def test_a_partial_probe_reports_the_full_point(web_cfg, sim_target_dir, certified_project: str) -> None:
    # the shared short target directory: a per-test one exceeds the Windows path limit inside cargo
    app = create_app(dataclasses.replace(web_cfg, cargo_target_dir=sim_target_dir))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.post(f"/api/v1/projects/{certified_project}/simulate", json={"point": {"d_1": 0.1}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["point"] == {"d_1": 0.1, "d_2": pytest.approx(0.08)} and body["defaulted"] == ["d_2"]


def test_audit_runs_on_an_unzipped_bundle_without_copying_the_database(client, certified_project: str,
                                                                       tmp_path: Path) -> None:
    response = client.get(f"/api/v1/projects/{certified_project}/export/bundle.zip")
    assert response.status_code == 200
    (tmp_path / "bundle.zip").write_bytes(response.content)
    with zipfile.ZipFile(tmp_path / "bundle.zip") as bundle:
        bundle.extractall(tmp_path / "unpacked")
        assert "Copy `.artifax/state" not in bundle.read("VERIFY.md").decode()
    assert not (tmp_path / "unpacked" / ART / "workspace_state.sqlite").exists()
    assert audit_workspace(tmp_path / "unpacked")["passed"] is True
    assert not (tmp_path / "unpacked" / ART / "workspace_state.sqlite").exists(), "audit writes no database"


def test_roundoff_noise_never_reaches_a_question() -> None:
    from artifax_agent.web.planner import _sanitize_clarify_questions
    from artifax_agent.web.schemas import ClarifyingQuestion

    noisy = ClarifyingQuestion(id="q1", topic="bounds_units",
                               question="Only a 6.94e-16 m margin separates them; is k_b = 1.380649e-23 J/K right?",
                               suggested_answers=[])
    cleaned = _sanitize_clarify_questions([noisy], "", None)[0].question
    assert cleaned == "Only no margin separates them; is k_b = 1.380649e-23 J/K right?"


@pytest.mark.parametrize("follow_up,repurposed", [
    ("Adapt this into a storage vessel.", True), ("Repurpose the design for cryogen storage.", True),
    ("Lower the converter loss limit.", False), ("Widen the transformer pivot bound of d_2.", False),
    ("Convert the result to millimetres and relax the d_2 lower bound.", False)])
def test_only_a_whole_design_repurposing_unpins_the_parent(follow_up: str, repurposed: bool) -> None:
    assert targeted_items(sample_task_draft(), [follow_up]).everything is repurposed


@pytest.mark.parametrize("message,new", [
    ("Design a compact solar boiler. Fill in any missing details.", True),
    ("Build me an electromagnetic linear actuator.", True),
    ("Design a thicker second layer for this stack.", False),
    ("Design a third cryogenic layer.", False),
    ("Design a variant where d_2 may reach 0.2 m.", False),
    ("Relax the d_2 lower bound.", False),
    ("Continue this project as a linked revision with a third layer.", False)])
def test_only_an_unrelated_new_design_is_detached_from_the_tag(message: str, new: bool) -> None:
    assert starts_new_design([message], sample_task_draft(), "Design a two-layer cryogenic insulation wall.") is new


def test_a_new_design_under_a_tag_gets_nothing_from_the_tagged_project(tmp_path: Path) -> None:
    seed_workspace(tmp_path / "projects" / "cryo-parent")
    body, seen = _plan(tmp_path, [_valid_payload()] * 4,
                       "Design a compact solar boiler. Fill in any missing details.", tagged_project_id="cryo-parent")
    assert body["tagged_project_id"] is None and body["target_action"] == "new_run"
    names = {v["name"] for v in body["proposal"]["task_spec_draft"]["design_variables"]}
    assert not names & {"d_1", "d_2"}
    assert body["proposal"]["warnings"][0].startswith("This reads as a new design")
    assert "cryo-parent" not in str(seen[0])


def _tree(ws: Path) -> dict[str, str]:
    return {p.relative_to(ws).as_posix(): (hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            for p in sorted(ws.rglob("*"))}


def test_probe_leaves_a_certified_workspace_byte_for_byte_untouched(tmp_path: Path, sim_target_dir: Path) -> None:
    from artifax_agent.service.readonly import probe_point

    ws = seed_workspace(tmp_path / "certified")
    before = _tree(ws)
    first = probe_point(ws, {"d_1": 0.05}, cargo_target_dir=sim_target_dir)
    again = probe_point(ws, {}, cargo_target_dir=sim_target_dir)
    assert first["point"]["d_1"] == 0.05 and again["objectives"]
    assert _tree(ws) == before, sorted(set(_tree(ws)) ^ set(before))


def test_the_web_probe_requests_add_nothing_to_the_project(web_cfg, client, certified_project: str) -> None:
    ws = web_cfg.projects_dir / certified_project
    before = _tree(ws)
    assert client.get(f"/api/v1/projects/{certified_project}/pareto").status_code == 200      # bare /probe
    assert client.post(f"/api/v1/projects/{certified_project}/simulate", json={"point": {"d_1": 0.1}}).status_code == 200
    assert _tree(ws) == before, sorted(set(_tree(ws)) ^ set(before))


@pytest.mark.parametrize("extra", [["--point", "d_1=0.05"], ["--optimize"]])
def test_cli_simulate_leaves_a_completed_workspace_byte_for_byte_untouched(
        tmp_path: Path, sim_target_dir: Path, capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    from artifax_agent import cli

    ws = seed_workspace(tmp_path / "certified")
    before = _tree(ws)
    for _run in range(2):
        assert cli.main(["simulate", "-w", str(ws), "--cargo-target-dir", str(sim_target_dir), *extra]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["model_blake3"] and out["result"]
        assert _tree(ws) == before, sorted(set(_tree(ws)) ^ set(before))
    assert audit_workspace(ws)["passed"] is True


@pytest.mark.parametrize("verdict", ["GOAL_ACHIEVED_CERTIFIED", "STALLED_CIRCUIT_BREAKER"])
def test_the_dossier_makes_certification_conditional_on_the_approved_assumed_laws(tmp_path: Path, verdict: str) -> None:
    from artifax_agent.docs_writer.reporter import refresh_documents
    from artifax_agent.service.readonly import latest_run, open_db

    ws = seed_workspace(tmp_path / "assumed", verdict=verdict, fsm_state=verdict)
    record = ws / ART / "web" / "provenance.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"approved": True, "laws": [{"symbol": "q_flux", "source": "assumed"},
                                                            {"symbol": "d_tot", "source": "user"}]}), encoding="utf-8")
    db = open_db(ws, read_only=False)
    try:
        refresh_documents(ws, db, latest_run(db)["run_id"])
    finally:
        db.close()
    notice = next(line for line in (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8").splitlines()
                  if "AI-ASSUMED LAWS NOTICE" in line)
    assert "any formal certification of this result holds only conditional on 1 user-approved AI-assumed" in notice
    assert "`q_flux`" in notice and "`d_tot`" not in notice and "verified" not in notice.lower()



def test_a_probe_given_under_the_users_symbol_is_not_reported_as_defaulted(
        tmp_path: Path, sim_target_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from artifax_agent.service import readonly

    monkeypatch.setattr(readonly, "design_variable_name", lambda typed, known: "d_1" if typed == "typed" else typed)
    out = readonly.probe_point(seed_workspace(tmp_path / "alias"), {"typed": 0.05}, cargo_target_dir=sim_target_dir)
    assert out["point"]["d_1"] == 0.05 and out["defaulted"] == ["d_2"]
