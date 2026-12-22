"""Open-ended planner closure: the contract, the deterministic lint and the lock's symbol-completeness gate (0 tokens)."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from artifax_agent.schemas.errors import ConfigError
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.web.config import WebConfig
from artifax_agent.web.log_projector import ProjectorContext, project_event
from artifax_agent.web.planner import PLANNER_SYSTEM_PROMPT, PlannerDirectiveLLM, _open_ended_errors, open_ended_closure_lint
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, sample_task_draft
from .test_planner_and_exports import _FakePlannerClient


def _directive(**over):
    d = {"task_id": "open_task", "directive_text": "Minimise mass and maximise capacity.", "regime": "0D steady",
         "subsystems": ["a", "b", "c"],
         "objectives": [{"objective_id": "cap", "metric_port": "cap", "direction": "MAXIMIZE", "unit_expr": "J",
                         "hypervolume_ref": 0.0}],
         "design_variables": [{"name": "t", "unit_expr": "m", "lo": 0.001, "hi": 0.01}],
         "constraints": [{"constraint_id": "mass_cap", "description": "mass", "metric_port": "m", "comparator": "<=",
                          "threshold": 1.0, "unit_expr": "kg"}], "constants": [], "governing_equations": []}
    d.update(over)
    return PlannerDirectiveLLM(**d)


def test_prompt_contract_demands_closed_interior_compact_open_ended_directives():
    p = PLANNER_SYSTEM_PROMPT
    assert "OPEN-ENDED REQUESTS" in p
    assert 'declared in "constants" with a realistic numeric value and an SI unit' in p
    assert "- constants: fixed physical or requirement values" in p and "- locked_constants:" not in p
    assert "STRICTLY INTERIOR" in p and "0 < lo < hi" in p
    assert "2-3 objectives, 3-5 design variables, 1-3 physical sanity constraints" in p
    assert "never claim it came from the user" in p
    assert "Prefer asking, EXCEPT when the user delegated" in p
    assert "Never treat brevity or an incomplete prompt as delegation" in p
    assert "or names\n   only a goal" not in p


def test_auto_only_exact_compactness_does_not_restrict_valid_explicit_open_ended_specs():
    base_obj = dict(_directive().objectives[0].model_dump(mode="json"))
    explicit = _directive(
        objectives=[{**base_obj, "objective_id": f"obj{i}", "metric_port": f"m{i}"} for i in range(3)],
        design_variables=[{"name": f"v{i}", "unit_expr": "m", "lo": 0.001, "hi": 0.01} for i in range(5)],
    )
    assert not any("objectives" in e and "design variables" in e for e in _open_ended_errors(explicit))
    assert any("exactly 2 objectives" in e for e in _open_ended_errors(explicit, strict_compact=True))


def test_lint_flags_oversized_unconstrained_and_zero_touching_drafts_and_passes_a_compact_one():
    assert open_ended_closure_lint(_directive()) == []
    bad = _directive(constraints=[], design_variables=[{"name": f"v{i}", "unit_expr": "m", "lo": 0.0, "hi": 1.0}
                                                       for i in range(7)])
    msgs = " ".join(open_ended_closure_lint(bad))
    assert "large" in msgs and "No physical sanity constraint" in msgs and "strictly interior" in msgs and "v0" in msgs


@pytest.mark.parametrize("constant_key", ["constants", "locked_constants"])
def test_delegated_draft_retries_bad_scope_bounds_and_units_before_it_is_runnable(tmp_path, monkeypatch, constant_key):
    for provider_key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(provider_key, raising=False)

    good = _directive(
        objectives=[
            {"objective_id": "usable", "metric_port": "usable", "direction": "MAXIMIZE",
             "unit_expr": "m^3", "hypervolume_ref": 0.0, "definition_expr": "length*width*depth"},
            {"objective_id": "mass", "metric_port": "mass", "direction": "MINIMIZE",
             "unit_expr": "kg", "hypervolume_ref": 10.0, "definition_expr": "rho*length*width*depth"},
        ],
        design_variables=[{"name": name, "unit_expr": "m", "lo": 0.1, "hi": 0.2}
                          for name in ("length", "width", "depth")],
        constraints=[{"constraint_id": "depth_cap", "description": "Depth limit", "metric_port": "depth",
                      "comparator": "<=", "threshold": 0.25, "unit_expr": "m"}],
        constants=[{"name": "rho", "value": 800, "unit_expr": "kg/m^3"}],
    ).model_dump(mode="json")
    bad = {**good, "constraints": [], "design_variables": [
        {**good["design_variables"][0], "lo": 0, "unit_expr": "cm"}, *good["design_variables"][1:]]}
    replies = []
    for d in (bad, good):
        payload = dict(d)
        payload[constant_key] = payload.pop("constants")
        replies.append(json.dumps({"kind": "directive", "message_md": "Draft", "questions": [], "directive": payload}))
    clients = []

    def factory(**kw):
        clients.append(_FakePlannerClient(replies, **{key: kw[key] for key in ("tier", "model", "budget_hook")}))
        return clients[-1]

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    app = create_app(cfg, planner_client_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        ret = client.post("/api/v1/planner/plan", json={"draft": "Optimize a storage vessel; fill in reasonable defaults.",
                                                       "want_task_spec_draft": True})
        assert ret.status_code == 200
    clients = [c for c in clients if c.seen_messages]       # the two drafting calls; the physics review is stubbed
    assert len(clients) == 2
    feedback = str(clients[1].seen_messages)
    assert "physical sanity constraints" in feedback and "strictly interior" in feedback and "coherent SI" in feedback
    previous, repair = clients[1].seen_messages[-1][-2:]
    assert previous["role"] == "assistant" and json.loads(previous["content"])["directive"]["constraints"] == []
    assert "Repair the draft above" in repair["content"]
    assert "2-3 objectives, 3-5 design variables" in repair["content"]
    assert "return exactly 2 objectives" not in repair["content"]
    proposal = ret.json()["proposal"]
    assert proposal["draft_errors"] == []
    assert proposal["task_spec_draft"]["global_constants"] == good["constants"]


def test_lock_rejects_a_directive_whose_governing_equation_uses_an_undeclared_symbol_and_accepts_the_closed_one():
    draft = sample_task_draft()
    data = json.loads(draft.model_dump_json())
    data["governing_equations"] = [{"equation_id": "balance", "lhs_expr": "E_cap", "rhs_expr": "rho_e * V_cell",
                                    "unit_expr": "J"}]
    open_draft = type(draft)(**data)
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(open_draft, "Design a cell.")
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL" and "rho_e" in str(exc.value)
    data["global_constants"] = list(data.get("global_constants") or []) + [
        {"name": "rho_e", "value": 9.0e5, "unit_expr": "J/m^3"}]
    data["design_variables"] = list(data["design_variables"]) + [{"name": "V_cell", "unit_expr": "m^3", "lo": 1e-5, "hi": 1e-3}]
    closed = draft_to_task_spec(type(draft)(**data), "Design a cell.")
    assert "rho_e" in closed.global_constants


def test_loop_and_recovery_events_project_to_concise_user_friendly_milestones():
    ctx = ProjectorContext(project_id="loop-demo-01", run_id="r1")
    loop = project_event({"kind": "LOOP_DETECTED", "cycle": 4, "ts": "2026-12-18T13:00:00Z", "signal": "x"}, ctx)
    rec = project_event({"kind": "RECOVERY_DIRECTIVE_APPLIED", "cycle": 4, "pivot": "REMEDIATE", "rung": 1,
                         "ts": "2026-12-18T13:00:01Z", "detail": "SECRET_SENTINEL"}, ctx)
    rot = project_event({"kind": "RECOVERY_DIRECTIVE_APPLIED", "cycle": 5, "pivot": "ROTATE", "rung": 3,
                         "ts": "2026-12-18T13:00:02Z"}, ctx)
    assert loop[0].data["text"] == "Cycle 4 · repeated issue detected"
    assert rec[0].data["text"] == "Cycle 4 · switching approach to resolve a repeated issue"
    assert "another open bottleneck" in rot[0].data["text"]
    assert "SECRET_SENTINEL" not in json.dumps([f.data for f in loop + rec + rot])


def test_a_draft_that_contradicts_itself_is_returned_to_the_planner_before_any_run_is_paid_for():
    from artifax_agent.web.planner import self_infeasibility_errors
    from tests.artifax.test_partial_closure_infeasibility import _carnot_task

    assert self_infeasibility_errors(_carnot_task(0.30)) == []
    errs = self_infeasibility_errors(_carnot_task(0.80))
    assert len(errs) == 1 and errs[0].startswith("INFEASIBLE_AS_DRAFTED") and "eta_goal" in errs[0] and "carnot" in errs[0]
    assert ">= 25% margin" in errs[0]


def _metric_draft(obj_unit: str):
    from artifax_agent.schemas.llm_io import TaskSpecDraft

    return TaskSpecDraft(**{
        "task_id": "metric_units", "physical_regime": "0D", "required_subsystems": ["cell"],
        "global_constants": [{"name": "Q_c", "value": 12000.0, "unit_expr": "C"}, {"name": "V_n", "value": 3.7, "unit_expr": "V"}],
        "design_variables": [{"name": "L", "unit_expr": "m", "lo": 0.05, "hi": 0.3}],
        "objectives": [{"objective_id": "e_dens", "metric_port": "e_dens", "direction": "MAXIMIZE", "unit_expr": obj_unit,
                        "hypervolume_ref": 0.0, "definition_expr": "(Q_c*V_n)/A_s"}],
        "constraints": [{"constraint_id": "area_cap", "description": "area", "metric_port": "A_s", "comparator": "<=",
                         "threshold": 0.2, "unit_expr": "m^2"}]})


def test_a_definition_built_on_a_declared_metric_is_dimension_checked_at_lock_time_not_at_every_gate():
    """The live battery draft defined an energy-per-area objective as (Q*V)/A with the wrong declared unit: every candidate
    component was then refused at Level 1 forever. The metric A_s carries the unit the lock declared, so the lock sees it."""
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(_metric_draft("J/m^3"), "energy per area")
    assert exc.value.code == "L1_UNIT_DIMENSION_MISMATCH" and "e_dens" in str(exc.value)
    assert draft_to_task_spec(_metric_draft("J/m^2"), "energy per area").objectives[0].definition_expr == "(Q_c*V_n)/A_s"


def test_placeholder_constants_rejected_when_goal_states_no_value():
    from types import SimpleNamespace as N

    from artifax_agent.service.lock import placeholder_constants

    draft = N(global_constants=[N(name="rho", value=1.0, unit_expr="kg/m^3"), N(name="n", value=1.0, unit_expr="1")])
    assert placeholder_constants(draft, "design a cell, rho is fixed") == ["rho = 1 kg/m^3"]
    assert placeholder_constants(draft, "rho = 1 kg/m^3") == []
