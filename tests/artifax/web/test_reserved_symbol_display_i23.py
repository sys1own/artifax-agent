"""R3 (I-23): a reserved variable the lock renamed (`t` -> `t_var`) reads as `t` everywhere the user looks (zero tokens)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from artifax_agent.schemas.engine_contract import display_symbols, with_user_symbols
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.web.config import WebConfig
from artifax_agent.web.planner import _in_user_symbols
from artifax_agent.web.schemas import BudgetFit, DirectiveProposal, DirectiveSummary
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace
from .test_planner_and_exports import _FakePlannerClient

GOAL = "Design a two-layer cryogenic insulation wall with wall thickness t in [0.01, 0.15] m."
BASE = "http://127.0.0.1:8000"


def _app(tmp_path: Path, replies: list[str], clients: list[Any]):
    seed_workspace(tmp_path / "projects" / "wall", first="t_var", goal=GOAL)

    def factory(*, provider: str, model: str, tier: Any, budget_hook: Any):
        clients.append(_FakePlannerClient(replies, model=model, tier=tier, budget_hook=budget_hook))
        return clients[-1]

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    return app


def test_the_mapping_only_touches_reserved_renames() -> None:
    assert with_user_symbols("t_var / R, $t_{var}$, t\\_var, t_{\\mathrm{var}}, pi_var2") == "t / R, $t$, t, t, pi"
    assert with_user_symbols("t_various t_var_max dt_var d_t_var") == "t_various t_var_max dt_var d_t_var"
    assert with_user_symbols("t_var stays", "the user named it t_var") == "t_var stays"
    assert display_symbols(["t_var", "R", "eta_t"]) == {"t_var": "t"}


def test_point_probe_pareto_and_documents_speak_the_users_symbol(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, [], []), base_url=BASE) as client:
        pareto = client.get("/api/v1/projects/wall/pareto").json()
        assert pareto["display_symbols"] == {"t_var": "t"}
        assert "t_var" in [v["name"] for v in pareto["design_variables"]]            # the sealed key is unchanged
        probe = client.post("/api/v1/projects/wall/simulate", json={"point": {"t": 0.05}, "allow_out_of_bounds": False})
        assert probe.status_code == 200, probe.text
        assert probe.json()["point"]["t_var"] == 0.05 and probe.json()["display_symbols"] == {"t_var": "t"}
        outside = client.post("/api/v1/projects/wall/simulate", json={"point": {"t": 9.0}, "allow_out_of_bounds": False})
        assert outside.status_code >= 400 and "t_var" not in outside.text
        unknown = client.post("/api/v1/projects/wall/simulate",
                              json={"point": {"thickness": 1.0}, "allow_out_of_bounds": False})
        assert "It has: t, d_2" in unknown.text and "t_var" not in unknown.text
        for path in ("dossier", "progress-log", "spec"):
            assert "t_var" not in client.get(f"/api/v1/projects/wall/{path}").text, path
        assert "t_var" not in json.dumps(client.get("/api/v1/projects/wall").json())
    assert audit_workspace(tmp_path / "projects" / "wall")["passed"] is True       # sealed files were never rewritten


def test_ask_is_given_and_answers_in_the_users_symbol(tmp_path: Path) -> None:
    clients: list[Any] = []
    answer = json.dumps({"kind": "answer", "message_md": "Thickening t_var lowers the flux.", "questions": []})
    with TestClient(_app(tmp_path, [answer], clients), base_url=BASE) as client:
        response = client.post("/api/v1/planner/plan", json={
            "mode": "ask", "draft": "What does the thickness do?", "tagged_project_id": "wall"})
        assert response.status_code == 200, response.text
    assert response.json()["message_md"].startswith("Thickening t lowers the flux.")
    sent = json.dumps([c.seen_messages for c in clients])
    assert "design variables: t [0.01, 0.15] m" in sent and "t_var" not in sent
    assert "margins at this point=" in sent                 # each listed point carries its own margins, not point #1's


def test_the_plan_card_drops_a_rename_that_reads_back_as_nothing() -> None:
    proposal = DirectiveProposal(
        directive_text="Minimize mass over t_var.",
        summary=DirectiveSummary(task_id_hint="wall", regime="static", subsystems=[], objectives=[], design_variables=[],
                                 constraints=[], locked_constants=[]),
        recommended_physics_profile="standard", profile_rationale="classical",
        warnings=["auto-repaired: renamed reserved identifiers t -> t_var", "t_var has nothing to trade off"],
        assumed_laws=["m = rho * A * t_var"],
        budget_fit=BudgetFit(preset="standard", max_cost_usd=1.0, max_cycles=4, max_wall_clock_s=600.0,
                             est_cost_usd_low=0.1, est_cost_usd_high=0.2, est_cycles_low=1, est_cycles_high=2,
                             verdict="fits", basis="heuristic", priced=True))
    shown = _in_user_symbols(proposal, "wall thickness t")
    assert shown.warnings == ["t has nothing to trade off"]
    assert shown.directive_text == "Minimize mass over t." and shown.assumed_laws == ["m = rho * A * t"]


def test_probe_panel_and_probe_command_label_the_users_symbol(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    from .test_browser_smoke import _launch_kwargs
    from .test_followup_ui_playwright import _free_port

    seed_workspace(tmp_path / "projects" / "wall", first="t_var", goal=GOAL)
    port = _free_port()
    cfg = WebConfig(projects_dir=tmp_path / "projects", host="127.0.0.1", port=port, provider="test",
                    reasoning_model="fake-pro", fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    errors: list[str] = []
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
            page.click("#rail-toggle")
            card = page.locator(".pcard[data-project-id='wall']")
            playwright.expect(card).to_be_visible(timeout=8000)
            posts: list[str] = []
            page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
            page.fill("#directive", "/probe")                   # nothing tagged yet: refused, no run is started
            page.click("#send")
            playwright.expect(page.locator("#feed")).to_contain_text("Commands act on one project", timeout=5000)
            assert not posts
            card.click()
            playwright.expect(page.locator("#tag-chip")).to_contain_text("@project:wall", timeout=5000)
            page.fill("#directive", "/probe")
            page.click("#send")
            feed = page.locator("#feed")
            playwright.expect(feed).to_contain_text("Usage: /probe t=<value> d_2=<value>", timeout=5000)
            page.fill("#directive", "/probe t=0.05 d_2=0.05")
            page.click("#send")
            playwright.expect(feed).to_contain_text("t=0.05", timeout=5000)
            page.fill("#directive", "/pareto")
            page.click("#send")
            panel = page.locator("#inspector")
            playwright.expect(panel).to_contain_text("t [0.01, 0.15] m", timeout=5000)
            playwright.expect(page.locator("body")).not_to_contain_text("t_var")
            browser.close()
        assert not errors
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_ask_is_told_each_objectives_best_point_not_the_first_stored_ones() -> None:
    """Found live: the first three points of a 96-point front were sent as a sample, and the coolest design was misread."""
    from artifax_agent.service.lineage import _front_ends

    objectives = [type("O", (), {"objective_id": i, "metric_port": m, "direction": d})()
                  for i, m, d in (("o_mass", "m", "MINIMIZE"), ("o_temp", "T_s", "MINIMIZE"))]
    rows = [{"design": {"R": r}, "objectives": {"o_mass": mass, "o_temp": temp}}
            for r, mass, temp in ((0.04, 1.0, 364.0), (0.05, 2.0, 350.0), (0.06, 3.0, 340.0), (0.14, 6.0, 323.0))]
    ends = _front_ends(objectives, rows)
    assert [(e["best_in"], e["design"]["R"], e["of_points"]) for e in ends] == [("m", 0.04, 4), ("T_s", 0.14, 4)]


def test_a_probe_before_anything_is_sealed_is_refused_not_crashed(tmp_path: Path) -> None:
    import sqlite3

    with TestClient(_app(tmp_path, [], []), base_url=BASE) as client:
        database = tmp_path / "projects" / "wall" / ".artifax" / "workspace_state.sqlite"
        with sqlite3.connect(database) as db:
            db.execute("UPDATE runs SET task_spec_json='{}', active_model_digest=NULL")
        response = client.post("/api/v1/projects/wall/simulate", json={"point": {"t": 0.05}, "allow_out_of_bounds": False})
    assert 400 <= response.status_code < 500 and "NO_ACTIVE_MODEL" in response.text, response.text


def test_the_plan_card_names_a_limit_the_user_never_stated() -> None:
    """Found live: an invented `V >= 0.5 m^3` was sealed as AI-assumed but missing from the card being approved."""
    from artifax_agent.web.planner import _card_assumptions, _limit_assumptions

    record = {"constraints": [
        {"id": "a", "metric": "V", "cmp": ">=", "rhs": "0.5", "unit": "m^3", "source": "assumed"},
        {"id": "b", "metric": "t_ins", "cmp": ">=", "rhs": "0.02", "unit": "m", "source": "user"}]}
    limits = _limit_assumptions(record)
    assert limits == ["limit V >= 0.5 m^3 (you did not state this limit)"]
    card = _card_assumptions([f"default {i}" for i in range(8)], ["coefficient 1.5 in k (assumed, no source)"], (), limits)
    assert len(card) == 9 and card[0] == limits[0] and card[-1].startswith("coefficient 1.5")
    assert "default 6" in card                                       # naming the limit displaced no default
