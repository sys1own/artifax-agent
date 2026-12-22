"""Two-stage (reasoning -> fast) planner derivation and the independent physics review of AI-assumed laws (zero tokens)."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from hypo_verify.config import Tier

from artifax_agent.web.config import WebConfig
from artifax_agent.web.physics_stage import states_equations
from artifax_agent.web.planner import failure_guidance
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE
from .test_planner_auto_complete import _post, _reply

GOAL = "Design a compact high-efficiency supersonic nozzle and combustor keeping peak wall temperature <= 1600 K."
DERIVED = "## Model\nExit Mach number follows the isentropic area relation; T_wall = k_w * T_c [K]."
REJECT = json.dumps({"passed": False, "findings": [{
    "law_symbol": "M_e", "severity": "invalid", "reason": "an exit Mach number is not the area ratio",
    "fix_guidance": "use a relation between Mach number and area ratio"}]})
ACCEPT = json.dumps({"passed": True, "findings": []})


def _nozzle(mach_law: str = "A_e_ratio", **over: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": "auto_nozzle",
        "directive_text": ("Design a supersonic nozzle and combustor. A_e_ratio in [2, 6], T_c in [1200, 1800] K. "
                           "k_w = 0.95, a_0 = 340 m/s, T_ref = 300 K. Maximize v_e and minimize T_wall. T_wall <= 1600 K."),
        "regime": "0D steady nozzle sizing",
        "subsystems": ["combustor", "nozzle"],
        "objectives": [
            {"objective_id": "maximize_exit_velocity", "metric_port": "v_e", "direction": "MAXIMIZE", "unit_expr": "m/s",
             "definition_expr": "M_e*a_0*(T_c/T_ref)^(1/2)"},
            {"objective_id": "minimize_wall_temperature", "metric_port": "T_wall", "direction": "MINIMIZE",
             "unit_expr": "K", "definition_expr": "k_w*T_c"},
        ],
        "design_variables": [{"name": "A_e_ratio", "unit_expr": "1", "lo": 2, "hi": 6},
                             {"name": "T_c", "unit_expr": "K", "lo": 1200, "hi": 1800}],
        "constraints": [{"constraint_id": "wall_limit", "description": "Peak wall temperature limit",
                         "metric_port": "T_wall", "comparator": "<=", "threshold": 1600, "unit_expr": "K"}],
        "constants": [{"name": "k_w", "value": 0.95, "unit_expr": "1"}, {"name": "a_0", "value": 340, "unit_expr": "m/s"},
                      {"name": "T_ref", "value": 300, "unit_expr": "K"}],
        "governing_equations": [{"equation_id": "exit_mach", "lhs_expr": "M_e", "rhs_expr": mach_law, "unit_expr": "1"}],
        "recommended_physics_profile": "standard", "profile_rationale": "",
        "assumptions": ["k_w = 0.95 (assumed)", "a_0 = 340 m/s (assumed)", "T_ref = 300 K (assumed)"],
        "changes_vs_parent": [],
    }
    payload.update(over)
    return payload


FIXED = "1 + A_e_ratio^(1/2)"


class _Stages:
    """A fake provider with one script per planner stage; every call reserves and reconciles like a real one."""

    def __init__(self, drafts: list[str], reviews: list[str] | None = None) -> None:
        self.drafts = list(drafts)
        self.reviews = list(reviews if reviews is not None else [ACCEPT])
        self.calls: list[tuple[str, str, list[dict[str, str]], dict[str, Any]]] = []

    def factory(self, *, provider: str, model: str, tier: Tier, budget_hook: Any):
        stages = self

        class _Client:
            _last_response: Any = None

            def __init__(self) -> None:
                self.model, self.budget_hook = model, budget_hook

            def generate(self, messages: list[dict[str, str]], **kw: Any) -> str:
                head = messages[0]["content"]
                if head.startswith("PHYSICS-REVIEW EXTRACTION"):
                    stage = "extract"
                    text = stages.reviews.pop(0) if len(stages.reviews) > 1 else stages.reviews[0]
                elif tier is Tier.REASONING and head.startswith("You are a skeptical"):
                    stage, text = "audit", "Review: see findings."
                elif tier is Tier.REASONING:
                    stage, text = "derive", DERIVED
                else:
                    stage, text = "draft", (stages.drafts.pop(0) if len(stages.drafts) > 1 else stages.drafts[0])
                stages.calls.append((stage, tier.value, messages, kw))
                rid = budget_hook.reserve(scope="OUTER_AGENT", cycle_id=0, model_id=model, prompt_tokens_est=200,
                                          max_output_tokens=200)
                budget_hook.reconcile(rid, actual_input_tokens=150, actual_output_tokens=120, status="COMMITTED")
                self._last_response = type("Resp", (), {"input_tokens": 150, "output_tokens": 120, "content": text,
                                                        "refusal": None, "finish_reason": "stop"})()
                return text

        return _Client()

    def stages_called(self) -> list[str]:
        return [c[0] for c in self.calls]


def _plan(tmp_path: Path, stages: _Stages, draft: str = GOAL, **body: Any) -> dict[str, Any]:
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread", planner_max_cost_usd=0.50)
    app = create_app(cfg, planner_client_factory=stages.factory)
    app.state.rate_limits_enabled = False
    response = _post(app, {"mode": "draft", "draft": draft, "auto_complete": True, **body})
    assert response.status_code == 200, response.text
    return response.json()


def _ledger(tmp_path: Path) -> list[tuple[str, str]]:
    db = next((tmp_path / "projects").rglob("planner/*/workspace_state.sqlite"))
    with sqlite3.connect(db) as con:
        return con.execute("SELECT model_id, status FROM budget_reservations ORDER BY rowid").fetchall()


def test_invented_physics_is_derived_in_prose_then_projected_and_every_call_is_metered(tmp_path: Path) -> None:
    stages = _Stages([_reply(_nozzle(FIXED))])
    body = _plan(tmp_path, stages)
    assert stages.stages_called() == ["derive", "draft", "audit", "extract"]
    _, tier, derive_messages, derive_kw = stages.calls[0]
    flat = json.dumps(derive_messages)
    assert tier == "reasoning" and "No JSON" in flat and "output_schema" not in flat and '"properties"' not in flat
    assert "json_object" not in derive_kw and "extra_payload" not in derive_kw
    assert derive_kw["thinking"] is False, "hidden thinking would consume the whole answer budget"
    assert all(kw.get("thinking") is False for stage, _, _, kw in stages.calls if stage == "audit")
    assert GOAL in derive_messages[-1]["content"]
    projected = stages.calls[1][2][-1]["content"]
    assert "<model>" in projected and "isentropic area relation" in projected
    assert body["proposal"]["ready"] is True, body["proposal"]["draft_errors"]
    assert body["proposal"]["physics_audit"] == "passed"
    assert any(law.startswith("M_e = " + FIXED) for law in body["proposal"]["review_laws"])
    assert any(law.endswith("[m/s]") for law in body["proposal"]["review_laws"])
    ledger = _ledger(tmp_path)
    assert [m for m, _ in ledger] == ["fake-pro", "fake-flash", "fake-pro", "fake-flash"]
    assert {s for _, s in ledger} == {"COMMITTED"}, "no reservation is left pending"
    assert body["usage"]["input_tokens"] == 600 and body["usage"]["cost_usd"] > 2 * (150 * 0.3 + 120 * 1.2) / 1e6


def test_a_user_supplied_model_skips_the_derivation_stage(tmp_path: Path) -> None:
    stages = _Stages([_reply(_nozzle(FIXED))])
    body = _plan(tmp_path, stages, draft=GOAL + f" Use T_wall = k_w*T_c and M_e = {FIXED} and v_e = M_e*a_0*(T_c/T_ref)^(1/2).")
    assert stages.stages_called()[0] == "draft"
    assert body["proposal"]["ready"] is True, body["proposal"]["draft_errors"]
    assert body["proposal"]["review_laws"] == [], "the user's own laws need neither review nor approval"
    assert "audit" not in stages.stages_called() and body["proposal"]["physics_audit"] == "not_required"


def test_equation_detection_separates_laws_from_values() -> None:
    assert states_equations("C_p = 4*a*(1 - a)^2") and states_equations("total d_tot = d_1 + d_2.")
    assert not states_equations("T_amb = 300 K, h_c = 1.42 W/(m^2*K^(5/4)) and T_wall <= 1600 K")
    assert not states_equations(GOAL)


def test_physics_preflight_failures_go_back_to_the_reasoning_stage(tmp_path: Path) -> None:
    broken = _nozzle(FIXED, constants=[{"name": "k_w", "value": 0.95, "unit_expr": "1"},
                                       {"name": "a_0", "value": 340, "unit_expr": "m/s"}])     # T_ref undeclared
    stages = _Stages([_reply(broken), _reply(_nozzle(FIXED))])
    body = _plan(tmp_path, stages)
    assert stages.stages_called()[:4] == ["derive", "draft", "derive", "draft"]
    assert "T_ref" in stages.calls[2][2][-1]["content"], "the diagnostics reach the reasoning stage"
    assert "revised the engineering model" in stages.calls[3][2][-1]["content"]
    assert body["proposal"]["ready"] is True, body["proposal"]["draft_errors"]


def test_a_fabricated_law_is_rejected_repaired_and_reviewed_again(tmp_path: Path) -> None:
    stages = _Stages([_reply(_nozzle("A_e_ratio")), _reply(_nozzle(FIXED))], reviews=[REJECT, ACCEPT])
    body = _plan(tmp_path, stages)
    assert stages.stages_called() == ["derive", "draft", "audit", "extract", "derive", "draft", "audit", "extract"]
    assert "not the area ratio" in stages.calls[4][2][-1]["content"]
    assert "not the area ratio" in stages.calls[5][2][-1]["content"]
    audit_input = stages.calls[2][2][-1]["content"]
    assert "M_e = A_e_ratio" in audit_input and "EVALUATED OPERATING POINTS" in audit_input and "T_wall=" in audit_input
    assert body["proposal"]["ready"] is True, body["proposal"]["draft_errors"]
    assert f"M_e = {FIXED}" in body["proposal"]["review_laws"]
    assert not any(law == "M_e = A_e_ratio" for law in body["proposal"]["assumed_laws"])


def test_a_law_the_review_keeps_rejecting_is_never_accepted(tmp_path: Path) -> None:
    stages = _Stages([_reply(_nozzle("A_e_ratio"))], reviews=[REJECT])
    body = _plan(tmp_path, stages)
    assert stages.stages_called().count("audit") == 3, "the first review and two repair passes"
    assert body["auto_completed"] is False and body["proposal"]["ready"] is False
    assert any("PHYSICALLY_INVALID_LAW" in e for e in body["proposal"]["draft_errors"])
    assert body["message_md"] == body["proposal"]["failure_guidance"]
    assert body["message_md"] == ("Auto-fill launched nothing: an AI review rejected a law it had assumed for M_e. "
                                  "State the governing equations yourself, or narrow the physical scope.")
    assert {s for _, s in _ledger(tmp_path)} == {"COMMITTED"}


def test_an_unreadable_review_fails_closed(tmp_path: Path) -> None:
    stages = _Stages([_reply(_nozzle(FIXED))], reviews=["not json at all"])
    body = _plan(tmp_path, stages)
    assert body["proposal"]["ready"] is False
    assert any("PHYSICS_AUDIT_UNAVAILABLE" in e for e in body["proposal"]["draft_errors"])


def test_a_minor_remark_does_not_reject_a_simplified_model(tmp_path: Path) -> None:
    minor = json.dumps({"passed": True, "findings": [{"law_symbol": "M_e", "severity": "minor",
                                                      "reason": "a real-gas model would be more accurate"}]})
    body = _plan(tmp_path, _Stages([_reply(_nozzle(FIXED))], reviews=[minor]))
    assert body["proposal"]["ready"] is True and body["proposal"]["physics_audit"] == "passed"


@pytest.mark.parametrize("code,detail,why", [
    ("AUTO_MODEB_ALGEBRA_INCOMPATIBLE", "dimensional power requires an exact rational exponent", "cannot express"),
    ("AUTO_MODEB_BOX_INFEASIBLE", "AUTO_MODEB_BOX_INFEASIBLE: T = 2816 > 1600", "no design in the drafted ranges"),
    ("AUTO_MODEB_CONSTANT_OBJECTIVE", "I_sp does not depend on any design variable", "an objective does not change"),
    ("L1_UNIT_DIMENSION_MISMATCH", "", "units that do not check out"),
    ("PLANNER_DRAFT_INVALID", "something new", "failed the engine's checks")])
def test_failure_guidance_says_why_in_plain_words_and_what_to_do(code: str, detail: str, why: str) -> None:
    text = failure_guidance(code, detail)
    assert why in text and "state the governing equations yourself" in text.lower()
    assert text.startswith("Auto-fill launched nothing: ") and len(text) <= 240 and "\n" not in text
    assert code not in text and "AUTO_" not in text and "2816" not in text


def test_planner_attempts_are_traced_at_debug_level_without_their_content(tmp_path: Path,
                                                                          caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="artifax_agent.web.planner")
    _plan(tmp_path, _Stages([_reply(_nozzle("A_e_ratio"))], reviews=[REJECT]))
    records = [r for r in caplog.records if r.name == "artifax_agent.web.planner"]
    lines = [r.getMessage() for r in records]
    assert records and {r.levelno for r in records} == {logging.DEBUG}
    assert "planner attempt: stage=derivation outcome=ok" in lines
    assert "planner attempt: stage=preflight outcome=ok" in lines
    assert "planner attempt: stage=law_review outcome=PHYSICALLY_INVALID_LAW" in lines
    assert not any("nozzle" in line or "A_e_ratio" in line or "area ratio" in line for line in lines)

