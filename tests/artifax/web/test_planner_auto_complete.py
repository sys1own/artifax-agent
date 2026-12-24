"""Zero-token regression tests for safe Flash planner auto_complete mode."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from hypo_verify.config import Tier

from artifax_agent.schemas.llm_io import TaskSpecDraft
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace, stage_reply

VALID_DIRECTIVE_TEXT = (
    "Design a closed rectangular storage vessel. length, width and depth are each in [0.1, 0.2] m. "
    "rho = 800 kg/m^3. Maximize usable volume and minimize mass. depth <= 0.18 m."
)


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": "auto_storage_vessel",
        "directive_text": VALID_DIRECTIVE_TEXT,
        "regime": "0D steady rectangular storage vessel sizing",
        "subsystems": ["vessel_geometry", "material_stock"],
        "objectives": [
            {"objective_id": "maximize_usable_volume", "metric_port": "usable", "direction": "MAXIMIZE",
             "unit_expr": "m^3", "definition_expr": "length*width*depth"},
            {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
             "unit_expr": "kg", "definition_expr": "rho*length*width*depth"},
        ],
        "design_variables": [
            {"name": "length", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
            {"name": "width", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
            {"name": "depth", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
        ],
        "constraints": [
            {"constraint_id": "depth_limit", "description": "Depth manufacturability limit", "metric_port": "depth",
             "comparator": "<=", "threshold": 0.18, "unit_expr": "m"}
        ],
        "constants": [{"name": "rho", "value": 800.0, "unit_expr": "kg/m^3"}],
        "governing_equations": [],
        "recommended_physics_profile": "standard",
        "profile_rationale": "Standard continuum sizing physics.",
        "assumptions": [
            "Material density: rho = 800 kg/m^3 (assumed)",
            "Interior vessel dimensions: each dimension in [0.1, 0.2] m (assumed)",
            "Manufacturing depth limit: depth <= 0.18 m (assumed)",
        ],
        "changes_vs_parent": [],
    }
    payload.update(overrides)
    return payload


def _reply(payload: dict[str, Any] | None, *, kind: str = "directive", questions: list[dict[str, Any]] | None = None) -> str:
    return json.dumps({
        "kind": kind,
        "message_md": "AI-completed draft." if kind == "directive" else "Need more detail.",
        "questions": questions or [],
        "directive": payload,
    })


class _RecordingPlannerClient:
    def __init__(self, responses: list[str], seen: list[list[dict[str, str]]], *, tier: Tier, model: str, budget_hook: Any) -> None:
        self.responses = responses
        self.seen = seen
        self.tier = tier
        self.model = model
        self.budget_hook = budget_hook
        self._last_response: Any = None

    def generate(self, messages: list[dict[str, str]], **kw: Any) -> str:
        if (stub := stage_reply(self.tier, messages)) is not None:
            return stub
        self.seen.append(messages)
        rid = self.budget_hook.reserve(
            scope="OUTER_AGENT", cycle_id=0, model_id=self.model, prompt_tokens_est=200, max_output_tokens=200)
        text = self.responses.pop(0) if self.responses else "{}"
        self.budget_hook.reconcile(rid, actual_input_tokens=150, actual_output_tokens=120, status="COMMITTED")
        self._last_response = type(
            "Resp", (), {"input_tokens": 150, "output_tokens": 120, "content": text, "refusal": None, "finish_reason": "stop"})()
        return text


def _app(tmp_path: Path, responses: list[str], seen: list[list[dict[str, str]]], *, planner_cap: float = 0.50):
    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any):
        return _RecordingPlannerClient(responses, seen, tier=tier, model=model, budget_hook=budget_hook)

    cfg = WebConfig(
        projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
        pricing=PRICING_FIXTURE, runner="thread", planner_max_cost_usd=planner_cap)
    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    return app


def _post(app, payload: dict[str, Any]):
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        return client.post("/api/v1/planner/plan", json=payload)


def test_zero_answer_auto_complete_returns_valid_ready_plan(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(_valid_payload())], seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True,
                           "want_task_spec_draft": False})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "directive"
    assert body["auto_completed"] is True
    assert body["questions"] == []
    assert len(body["assumed_defaults"]) == 4
    assert body["assumed_defaults"][0] == "limit depth <= 0.18 m (you did not state this limit)"   # the draft invents it
    assert body["proposal"]["ready"] is True
    assert body["proposal"]["task_spec_draft"] is not None
    flat = json.dumps(seen)
    assert "AUTO-COMPLETE OVERRIDE" in flat and "Design a storage vessel." in flat
    assert "Do not ask any more clarifying questions" in flat


def test_partial_answer_auto_complete_preserves_user_selection_in_prompt_and_plan(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    payload = _valid_payload()
    app = _app(tmp_path, [_reply(payload)], seen)
    messages = [
        {"role": "assistant", "text": "What is the vessel used for?"},
        {"role": "user", "text": "It stores liquid inventory."},
        {"role": "assistant", "text": "What material density should be used?"},
        {"role": "user", "text": "Use the AI default for density."},
        {"role": "assistant", "text": "What width range should the vessel use?"},
        {"role": "user", "text": "Use width bounds of 0.1 m to 0.2 m."},
    ]
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "messages": messages,
                           "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True
    width = next(d for d in body["proposal"]["task_spec_draft"]["design_variables"] if d["name"] == "width")
    assert (width["lo"], width["hi"]) == (0.1, 0.2)
    call = seen[0]
    roles = [m["role"] for m in call]
    assert roles[-1] == "user" and "AUTO-COMPLETE OVERRIDE" in call[-1]["content"]
    assert any(m["role"] == "user" and "Use width bounds of 0.1 m to 0.2 m." in m["content"] for m in call[:-1])
    assert any(m["role"] == "user" and "It stores liquid inventory." in m["content"] for m in call[:-1])


def test_tagged_project_context_survives_auto_complete(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    project_id = "tagged-src-a1"
    seed_workspace(tmp_path / "projects" / project_id)
    app = _app(tmp_path, [_reply(_valid_payload(changes_vs_parent=["Reuse the tagged wall geometry context."]))], seen)
    response = _post(app, {"mode": "draft", "draft": "Adapt this into a storage vessel.", "auto_complete": True,
                           "tagged_project_id": project_id})
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] is True
    system_prompt = seen[0][0]["content"]
    assert "PROJECT tagged-src-a1" in system_prompt and "LOCKED TASK" in system_prompt
    assert "AUTO-COMPLETE OVERRIDE" in seen[0][-1]["content"]


def test_auto_complete_preflight_repair_fixes_invalid_draft(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    invalid = _valid_payload(constants=[])
    replies = [_reply(invalid), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True and body["proposal"]["ready"] is True
    assert len(seen) >= 2
    repair_feedback = seen[1][-1]["content"]
    assert "previous draft failed the engine preflight" in repair_feedback
    assert "rho" in repair_feedback


def test_auto_complete_compacts_oversized_constraint_board_through_exact_repair_feedback(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    base_constraint = _valid_payload()["constraints"][0]
    oversized_constraints = [
        {**base_constraint, "constraint_id": f"limit_{i}", "description": f"Assumed manufacturability limit {i}"}
        for i in range(4)
    ]
    oversized = _valid_payload(constraints=oversized_constraints)
    replies = [_reply(oversized), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a passive heat sink.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True and body["proposal"]["ready"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "COMPACTNESS IS HARD" in feedback
    assert "never emit four or more" in feedback
    assert "got (2, 3, 4)" in feedback


def test_auto_complete_numeric_fidelity_repair_prompt_requires_exact_prose_lock_alignment(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    inconsistent = _valid_payload(
        directive_text=VALID_DIRECTIVE_TEXT
        + " The diameter range is 0.15–0.40 m and the ambient temperature is 288 K."
    )
    replies = [_reply(inconsistent), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a pressure vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True and body["proposal"]["ready"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "LOCK_NUMERIC_FIDELITY" in feedback and "288 K" in feedback
    assert "make every number in the directive text match the structured draft exactly" in feedback
    assert "either lock exactly the same value or remove/rewrite that prose mention" in feedback


def test_auto_complete_repairs_mismatched_assumed_range_from_structured_draft(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    payload = _valid_payload(directive_text=VALID_DIRECTIVE_TEXT + " width in [0.5, 2] m.")
    response = _post(_app(tmp_path, [_reply(payload)], seen), {
        "mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True,
    })
    assert response.status_code == 200, response.text
    proposal = response.json()["proposal"]
    assert proposal["ready"] and len(seen) == 1
    assert "width in [0.1, 0.2] m" in proposal["directive_text"]
    assert "[0.5, 2]" not in proposal["directive_text"]


def test_auto_complete_never_repairs_away_explicit_user_range(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    goal = "Design a storage vessel with width in [0.5, 2] m."
    response = _post(_app(tmp_path, [_reply(_valid_payload())] * 3, seen), {
        "mode": "draft", "draft": goal, "auto_complete": True,
        "messages": [{"role": "user", "text": "Use any other defaults."}],
    })
    assert response.status_code == 200, response.text
    assert not response.json()["proposal"]["ready"]
    assert "LOCK_NUMERIC_FIDELITY" in seen[1][-1]["content"]


def test_auto_complete_regenerates_law_using_named_nested_dimension_error(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    good = _valid_payload()
    bad = _valid_payload(objectives=[{**good["objectives"][0], "definition_expr": "(length+1)*width*depth"},
                                     good["objectives"][1]])
    response = _post(_app(tmp_path, [_reply(bad), _reply(good)], seen), {
        "mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] and len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "L1_UNIT_DIMENSION_MISMATCH" in feedback
    assert "subexpression '(length+1)'" in feedback.replace(" + ", "+")


def test_auto_complete_fail_closed_when_draft_remains_invalid(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    invalid = _valid_payload(constants=[])
    replies = [_reply(invalid)] * 5
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "directive"
    assert body["auto_completed"] is False
    assert body["questions"] == []
    assert body["proposal"]["ready"] is False
    assert body["proposal"]["task_spec_draft"] is None
    assert body["proposal"]["draft_errors"]
    assert "AUTO_COMPLETE_FAILED" in body["proposal"]["warnings"][0]
    assert len(seen) == 5, "one draft, the bounded three targeted repair passes and one independent redraw"


def test_auto_complete_budget_is_metered_and_exhaustion_fails_closed(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(_valid_payload())], seen)
    ok = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert ok.status_code == 200, ok.text
    usage = ok.json()["usage"]
    assert usage["cost_usd"] > 0 and usage["day_spent_usd"] >= usage["cost_usd"] and usage["calls_today"] >= 1

    seen2: list[list[dict[str, str]]] = []
    exhausted = _app(tmp_path / "exhausted", [_reply(_valid_payload())], seen2, planner_cap=0.0001)
    blocked = _post(exhausted, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert blocked.status_code == 200, blocked.text
    body = blocked.json()
    assert body["kind"] == "refusal"
    assert body["auto_completed"] is False
    assert body["proposal"]["ready"] is False
    assert body["proposal"]["task_spec_draft"] is None
    assert body["proposal"]["draft_errors"]
    assert body["questions"] == []
    assert "planner daily budget is exhausted" in body["message_md"]


def test_auto_complete_is_inert_for_ask_mode(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [json.dumps({"kind": "answer", "message_md": "That is not in the project record.", "questions": []})], seen)
    response = _post(app, {"mode": "ask", "draft": "What changed?", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "answer"
    assert body["auto_completed"] is False and body["assumed_defaults"] == []
    assert "AUTO-COMPLETE OVERRIDE" not in json.dumps(seen)


def test_auto_complete_repairs_forbidden_questions_before_preflight(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    forbidden_question = [{"id": "q1", "topic": "bounds_units", "question": "What bounds?", "suggested_answers": []}]
    replies = [_reply(_valid_payload(), questions=forbidden_question), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True and body["questions"] == [] and body["proposal"]["ready"] is True
    assert len(seen) == 2
    assert "AUTO_COMPLETE_QUESTIONS_FORBIDDEN" in seen[1][-1]["content"]


def _clarification_state(*, answered_q1: bool = True) -> dict[str, Any]:
    questions = [
        {"id": "q1", "topic": "objective", "question": "Which objective tradeoff matters most?",
         "suggested_answers": ["Prioritize minimizing mass", "Prioritize maximizing volume"]},
        {"id": "q2", "topic": "bounds_units", "question": "What width range should be used?",
         "suggested_answers": ["0.1 m to 0.2 m", "0.2 m to 0.4 m"]},
        {"id": "q3", "topic": "constants", "question": "What material density should be used?",
         "suggested_answers": ["800 kg/m^3", "1600 kg/m^3"]},
    ]
    answers = ([{"question_id": "q1", "answer": "Prioritize minimizing mass"}] if answered_q1 else [])
    return {"questions": questions, "answers": answers}


def test_partial_answer_without_delegation_stays_in_deterministic_clarification_mode(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [], seen)
    response = _post(app, {
        "mode": "draft",
        "draft": "Clarification answers:\n- Which objective tradeoff matters most? Prioritize minimizing mass",
        "messages": [{"role": "user", "text": "Clarification answers:\n- Which objective tradeoff matters most? Prioritize minimizing mass"}],
        "auto_complete": False,
        "clarification_state": _clarification_state(),
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "clarify"
    assert body["proposal"] is None
    assert [q["id"] for q in body["questions"]] == ["q2", "q3"]
    assert "remaining question" in body["message_md"]
    assert seen == [], "partial continuation is deterministic and consumes zero planner tokens"


def test_partial_answer_explicit_delegation_is_not_forced_back_to_clarification(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(_valid_payload())], seen)
    response = _post(app, {
        "mode": "draft",
        "draft": "Use the AI default for every remaining detail.",
        "auto_complete": False,
        "clarification_state": _clarification_state(),
    })
    assert response.status_code == 200, response.text
    assert seen, "explicit delegation remains a model-mediated close-out path"
    assert response.json()["kind"] == "directive"


def test_round1_objective_tradeoff_preference_is_carried_into_round2_auto_completed_lock(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    payload = _valid_payload()
    app = _app(tmp_path, [_reply(payload)], seen)
    messages = [
        {"role": "user", "text": "Design a storage vessel."},
        {"role": "assistant", "text": "Which objective tradeoff matters most?"},
        {"role": "user", "text": "Prioritize minimizing mass even if usable volume is lower."},
    ]
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "messages": messages,
                           "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True
    objectives = {o["objective_id"]: o for o in body["proposal"]["task_spec_draft"]["objectives"]}
    assert objectives["minimize_mass"]["direction"] == "MINIMIZE"
    assert objectives["maximize_usable_volume"]["direction"] == "MAXIMIZE"
    flat = json.dumps(seen)
    assert "Prioritize minimizing mass even if usable volume is lower." in flat
    assert "binding user input and must be preserved" in flat


def test_fixed_objective_selection_must_be_bound_not_just_quoted(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    choice = "Minimize mass at a given usable capacity"
    state = _clarification_state()
    state["answers"][0]["answer"] = choice
    omitted = _valid_payload(directive_text=choice + ". " + VALID_DIRECTIVE_TEXT)
    fixed = _valid_payload(
        objectives=[_valid_payload()["objectives"][0],
                    {**_valid_payload()["objectives"][1], "definition_expr": "rho*usable_capacity*(width/length)"}],
        constants=[*_valid_payload()["constants"], {"name": "usable_capacity", "value": 0.001, "unit_expr": "m^3"}],
    )
    response = _post(_app(tmp_path, [_reply(omitted), _reply(fixed)], seen), {
        "mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True, "clarification_state": state,
    })
    assert response.status_code == 200, response.text
    proposal = response.json()["proposal"]
    assert proposal["ready"], proposal["draft_errors"]
    assert "AUTO_COMPLETE_OBJECTIVE_TRADEOFF_NOT_BOUND" in seen[1][-1]["content"]
    assert choice in proposal["directive_text"]
    task = draft_to_task_spec(TaskSpecDraft.model_validate(proposal["task_spec_draft"]), proposal["directive_text"])
    assert choice in task.raw_goal_text
    assert task.global_constants["usable_capacity"][:2] == (0.001, "m^3")
    assert "usable_capacity" in task.objectives[1].definition_expr


def test_auto_complete_regenerates_objective_over_fixed_inputs_only(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    good = _valid_payload()
    bad = _valid_payload(
        objectives=[good["objectives"][0], {**good["objectives"][1], "definition_expr": "rho*fixed_volume"}],
        constants=[*good["constants"], {"name": "fixed_volume", "value": 0.001, "unit_expr": "m^3"}],
    )
    response = _post(_app(tmp_path, [_reply(bad), _reply(good)], seen), {
        "mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"]
    assert "AUTO_MODEB_CONSTANT_OBJECTIVE" in seen[1][-1]["content"]


def test_auto_complete_drops_conflicting_duplicate_metric_definition_zero_tokens(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    payload = _valid_payload(
        objectives=[
            {"objective_id": "maximize_usable_volume", "metric_port": "usable", "direction": "MAXIMIZE",
             "unit_expr": "m^3", "definition_expr": "(length+width)*depth"},
            *_valid_payload()["objectives"][1:],
        ],
        governing_equations=[{"equation_id": "usable_volume_law", "lhs_expr": "usable",
                              "rhs_expr": "length*width*depth", "unit_expr": "m^3"}],
    )
    app = _app(tmp_path, [_reply(payload)], seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    objectives = {o["objective_id"]: o for o in body["proposal"]["task_spec_draft"]["objectives"]}
    assert objectives["maximize_usable_volume"]["definition_expr"] is None
    assert body["proposal"]["task_spec_draft"]["governing_equations"][0]["rhs_expr"] == "length*width*depth"
    assert len(seen) == 1, "canonicalizing redundant auto-generated interface metadata must not consume a repair turn"


def test_auto_symbol_case_collision_repair_is_zero_token_and_preserves_physics() -> None:
    from artifax_agent.web.planner import PlannerDirectiveLLM, _rename_auto_symbol_case_collisions

    payload = _valid_payload(
        design_variables=[*_valid_payload()["design_variables"],
                          {"name": "t_base", "unit_expr": "m", "lo": 0.001, "hi": 0.01}],
        constants=[*_valid_payload()["constants"], {"name": "T_base", "value": 353.15, "unit_expr": "K"}],
        governing_equations=[{"equation_id": "case_use", "lhs_expr": "case_use",
                              "rhs_expr": "t_base*T_base", "unit_expr": "m*K"}],
    )
    cand = PlannerDirectiveLLM(**payload)
    fixed = _rename_auto_symbol_case_collisions(cand)
    names = [dv.name for dv in fixed.design_variables] + [c.name for c in fixed.constants]
    assert len({n.lower() for n in names}) == len(names)
    renamed = next(c.name for c in fixed.constants if c.name != "rho")
    assert renamed != "T_base" and renamed.lower().startswith("t_base")
    assert fixed.governing_equations[0].rhs_expr == f"t_base*{renamed}"
    assert [dv.lo for dv in fixed.design_variables] == [dv.lo for dv in cand.design_variables]
    assert next(c.value for c in fixed.constants if c.name == renamed) == 353.15


def test_auto_complete_rejects_closed_form_requirement_infeasible_over_own_box(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    impossible = _valid_payload(
        constraints=[{"constraint_id": "tiny_volume", "description": "Usable volume must stay below one cubic millimetre",
                       "metric_port": "usable", "comparator": "<=", "threshold": 1e-9, "unit_expr": "m^3",
                       "definition_expr": "length*width*depth"}])
    app = _app(tmp_path, [_reply(impossible), _reply(impossible), _reply(impossible)], seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_completed"] is False
    assert body["proposal"]["ready"] is False
    assert any("AUTO_MODEB_BOX_INFEASIBLE" in e for e in body["proposal"]["draft_errors"])


def test_auto_complete_modeb_preflight_repairs_unbacked_piecewise_or_unclosed_equations(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    invalid = _valid_payload(
        objectives=[
            {"objective_id": "maximize_usable_volume", "metric_port": "usable", "direction": "MAXIMIZE", "unit_expr": "m^3"},
            {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
             "unit_expr": "kg", "definition_expr": "rho*max(length,width)*depth + missing_property"},
        ]
    )
    replies = [_reply(invalid), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "AUTO_MODEB_UNBACKED_METRIC" in feedback
    assert "AUTO_MODEB_PIECEWISE_EXPRESSION" in feedback
    assert "AUTO_MODEB_SYMBOL_NOT_CLOSED" in feedback
    assert "smooth closed-form" in feedback


def test_auto_complete_compactness_is_exactly_two_objectives_and_two_to_four_variables(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    third = {"objective_id": "minimize_depth", "metric_port": "depth", "direction": "MINIMIZE", "unit_expr": "m"}
    invalid = _valid_payload(objectives=[*_valid_payload()["objectives"], third])
    replies = [_reply(invalid), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "Use exactly 2 objectives, 2–4 design variables" in feedback
    assert "got (3, 3, 1)" in feedback


def test_auto_complete_rejects_input_equality_that_only_holds_at_the_midpoint() -> None:
    from artifax_agent.web.planner import PlannerDirectiveLLM, _auto_closed_box_feasibility_errors

    eq = {"equation_id": "width_length_equilibrium", "lhs_expr": "width + depth",
          "rhs_expr": "2*length", "unit_expr": "m"}
    draft = PlannerDirectiveLLM.model_validate(_valid_payload(governing_equations=[eq]))
    finding, = _auto_closed_box_feasibility_errors(draft)
    assert "AUTO_MODEB_INPUT_EQUALITY_MISMATCH" in finding and eq["equation_id"] in finding
    draft = PlannerDirectiveLLM.model_validate(_valid_payload(
        governing_equations=[{**eq, "rhs_expr": "depth + width"}]))
    assert not _auto_closed_box_feasibility_errors(draft)


def test_auto_complete_modeb_preflight_rejects_closed_box_pole_risk(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    invalid = _valid_payload(
        objectives=[
            _valid_payload()["objectives"][0],
            {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
             "unit_expr": "kg", "definition_expr": "rho*length*width*depth/(length-width)"},
        ]
    )
    replies = [_reply(invalid), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "AUTO_MODEB_POLE_RISK" in feedback
    assert "strictly positive" in feedback


def test_auto_complete_modeb_preflight_rejects_transcendental_and_implicit_cycles(tmp_path: Path) -> None:
    seen: list[list[dict[str, str]]] = []
    cyclic = _valid_payload(
        objectives=[
            {"objective_id": "maximize_usable_volume", "metric_port": "intermediate_a", "direction": "MAXIMIZE",
             "unit_expr": "m^3", "definition_expr": "intermediate_b*length"},
            {"objective_id": "minimize_mass", "metric_port": "intermediate_b", "direction": "MINIMIZE",
             "unit_expr": "kg", "definition_expr": "intermediate_a*rho + exp(length)"},
        ]
    )
    replies = [_reply(cyclic), _reply(_valid_payload())]
    app = _app(tmp_path, replies, seen)
    response = _post(app, {"mode": "draft", "draft": "Design a storage vessel.", "auto_complete": True})
    assert response.status_code == 200, response.text
    assert response.json()["auto_completed"] is True
    assert len(seen) == 2
    feedback = seen[1][-1]["content"]
    assert "AUTO_MODEB_TRANSCENDENTAL_EXPRESSION" in feedback
    assert "AUTO_MODEB_IMPLICIT_EXPRESSION" in feedback
    assert "explicit acyclic closed-form" in feedback


def test_auto_modeb_preflight_allows_only_user_requested_transcendental_physics() -> None:
    from artifax_agent.web.planner import PlannerDirectiveLLM, _auto_modeb_errors

    payload = _valid_payload(
        constants=[*_valid_payload()["constants"], {"name": "length_ref", "value": 0.1, "unit_expr": "m"}],
        objectives=[
            _valid_payload()["objectives"][0],
            {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
             "unit_expr": "kg", "definition_expr": "rho*length*width*depth*exp(length/length_ref)"},
        ],
    )
    cand = PlannerDirectiveLLM.model_validate(payload)
    default_errors = _auto_modeb_errors(cand, user_text="Design a storage vessel.")
    assert any(e.startswith("AUTO_MODEB_TRANSCENDENTAL_EXPRESSION") for e in default_errors)
    explicit_errors = _auto_modeb_errors(cand, user_text="Use an exponential exp correction for mass.")
    assert not any(e.startswith("AUTO_MODEB_TRANSCENDENTAL_EXPRESSION") for e in explicit_errors)


def test_auto_modeb_preflight_distinguishes_equivalent_and_conflicting_governing_definitions() -> None:
    from artifax_agent.web.planner import PlannerDirectiveLLM, _auto_modeb_errors

    eq = {"equation_id": "volume_geometry", "description": "geometric usable volume",
          "lhs_expr": "usable", "rhs_expr": "depth*width*length", "unit_expr": "m^3"}
    candidate = PlannerDirectiveLLM.model_validate(_valid_payload(governing_equations=[eq]))
    assert not any(e.startswith("AUTO_MODEB_CONFLICTING_DEFINITIONS") for e in _auto_modeb_errors(candidate))
    candidate = PlannerDirectiveLLM.model_validate(_valid_payload(governing_equations=[
        eq, {**eq, "equation_id": "volume_duplicate", "rhs_expr": "2*depth*width*length"},
    ]))
    assert any(e.startswith("AUTO_MODEB_CONFLICTING_DEFINITIONS") and "volume_duplicate" in e
               for e in _auto_modeb_errors(candidate))
