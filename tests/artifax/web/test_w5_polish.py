"""W5 polish (I-18..I-26 of the post-push audit). Zero live tokens."""
from __future__ import annotations

from pathlib import Path

from artifax_agent.docs_writer.spec_context import _sanitize_text
from artifax_agent.governance.budget_governor import budget_stop_reason
from artifax_agent.schemas.llm_io import TaskSpecDraft
from artifax_agent.sim.cpp20_exporter import emit_cpp20
from artifax_agent.service.draft_lint import prose_number_conflicts, variables_without_trade_off

STATIC = Path(__file__).resolve().parents[3] / "artifax_agent" / "static" / "app.js"


def test_truncated_directive_text_ends_on_a_whole_word() -> None:
    text = "Design a matching stage. Objective: maximize load power for the resistive load"
    cut = _sanitize_text(text, 60)
    assert len(cut) <= 60 and cut == "Design a matching stage."
    assert not _sanitize_text("maximize " * 20, 50).rstrip("…").endswith("maxi")


def test_budget_stop_reason_is_plain_and_keeps_the_axis() -> None:
    assert budget_stop_reason("cost_usd") == "budget cap reached: the spending limit (cost_usd)"
    assert "during verification" in budget_stop_reason("falsum")


def _draft(**kw) -> TaskSpecDraft:
    base = dict(
        task_id="lint", physical_regime="wall", required_subsystems=("wall",),
        design_variables=({"name": "t", "unit_expr": "m", "lo": 0.01, "hi": 0.1},
                          {"name": "A", "unit_expr": "m^2", "lo": 1.0, "hi": 2.0}),
        objectives=({"objective_id": "o1", "metric_port": "m_wall", "direction": "MINIMIZE", "unit_expr": "kg"},
                    {"objective_id": "o2", "metric_port": "q", "direction": "MAXIMIZE", "unit_expr": "W"}),
        constraints=(),
        global_constants=({"name": "rho", "value": 100.0, "unit_expr": "kg/m^3"},
                          {"name": "dT", "value": 5.0, "unit_expr": "K"},
                          {"name": "h", "value": 3.0, "unit_expr": "W/(m^2*K)"}),
        governing_equations=({"equation_id": "a", "lhs_expr": "m_wall", "rhs_expr": "rho * t * A", "unit_expr": "kg"},
                             {"equation_id": "b", "lhs_expr": "q", "rhs_expr": "h * A * dT", "unit_expr": "W"}),
    )
    base.update(kw)
    return TaskSpecDraft(**base)


def test_variable_with_nothing_to_trade_off_is_flagged() -> None:
    warned = variables_without_trade_off(_draft())
    assert len(warned) == 1 and warned[0].startswith("t only changes m_wall")
    limit = {"constraint_id": "k", "description": "floor", "metric_port": "t", "comparator": ">=", "threshold": 0.02, "unit_expr": "m"}
    assert variables_without_trade_off(_draft(constraints=(limit,))) == []


def test_prose_that_contradicts_the_drafted_number_is_flagged() -> None:
    assert prose_number_conflicts(_draft(), ["Assume dT = 5 K.", "dT = 2*A is a definition"]) == []
    warned = prose_number_conflicts(_draft(), ["The panel gives a water lift dT of 10-15 K."])
    assert warned == ["The text says dT of 10-15, but the draft locks dT = 5."]


def test_choice_chips_allow_several_only_when_the_question_asks_for_several() -> None:
    js = STATIC.read_text(encoding="utf-8")
    assert "select all|all that apply" in js and "querySelectorAll('.answer-chip.selected')" in js


def test_cpp20_export_ships_one_markdown_readme() -> None:
    from tests.artifax.test_p2_exports_and_unverified import _direct_design_metric_ir

    names = set(emit_cpp20(_direct_design_metric_ir()))
    assert "README.md" in names and "README.txt" not in names


def test_a_value_the_user_stated_is_not_listed_as_an_assumed_default() -> None:
    from types import SimpleNamespace

    from artifax_agent.web.planner import _without_users_own

    draft = SimpleNamespace(global_constants=[SimpleNamespace(name="V_min", value=0.05), SimpleNamespace(name="k", value=2.0)])
    lines = ["V_min = 0.05 m^3 (assumed minimum internal volume)", "k = 2 (assumed)", "R = 0.05 to 0.60 m (assumed range)"]
    assert _without_users_own(lines, draft, frozenset({"V_min"})) == lines[1:]


def test_a_budget_stop_during_the_lock_says_it_was_the_budget() -> None:
    from artifax_agent.web.log_projector import ProjectorContext, project_event

    def text(reason: str) -> str:
        frames = project_event({"kind": "WEB_RUN_ENDED", "exit": "finished", "locked": False, "reason": reason},
                               ProjectorContext(project_id="p"))
        return " ".join(str(f.data.get("text", "")) for f in frames)

    assert text("budget cap reached: the dollar budget (usd)").startswith("Budget cap reached: the dollar budget")
    assert "before the task was locked" in text("budget cap reached: the dollar budget (usd)")
