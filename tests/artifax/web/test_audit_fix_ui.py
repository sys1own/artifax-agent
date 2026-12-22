"""Zero-token browser and Node regressions for the live audit's UI items: P0-2, P1-2..P1-4, P1-6, P2-3..P2-5."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect

from artifax_agent.service import ART
from artifax_agent.storage.state_db import StateDB
from artifax_agent.web.assumptions import write_record

from .conftest import seed_workspace
from .test_browser_smoke import _launch_kwargs
from .test_followup_ui_playwright import _boot_server, _clarify_rev, _guard, _ready_rev

APP_JS = Path(__file__).parents[3] / "artifax_agent" / "static" / "app.js"


def _clarify(questions: int = 1) -> dict[str, Any]:
    body = _clarify_rev("unused")
    body.update(target_action="new_run", tagged_project_id=None)
    body["questions"] = [{"id": f"q{i}", "topic": "scope", "question": f"Question {i}?", "suggested_answers": []}
                         for i in range(1, questions + 1)]
    return body


def _new_design(*, auto: bool, profile: str = "standard") -> dict[str, Any]:
    body = _ready_rev("unused", auto_completed=auto)
    body.update(target_action="new_run", tagged_project_id=None, assumed_defaults=["d_1 range (assumed)"] if auto else [])
    body["proposal"].update(refines_project_id=None, changes_vs_parent=[], recommended_physics_profile=profile,
                            assumed_laws=["q_flux = dT/(d_1/k_1)"], model_notes=[])
    return body


def _run_browser(tmp_path: Path, scenario: Callable[..., None], planner: Callable[[list], dict] | None = None) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    calls: list[dict] = []
    posts: list[tuple[str, dict]] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)

            def _planner(route):
                calls.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=200, content_type="application/json", body=json.dumps(planner(calls)))

            def _create(route):
                if route.request.method != "POST":
                    return route.fallback()
                posts.append((route.request.url, json.loads(route.request.post_data or "{}")))
                route.fulfill(status=201, content_type="application/json", body=json.dumps({"project_id": "new-proj"}))

            def _launch(route):
                posts.append((route.request.url, json.loads(route.request.post_data or "{}")))
                route.fulfill(status=202, content_type="application/json", body=json.dumps({
                    "project_id": "new-proj", "parent_project_id": "cryo-parent", "child_project_id": "new-proj",
                    "intent": "start", "status": "RUNNING"}))

            if planner is not None:
                page.route("**/api/v1/planner/plan", _planner)
                page.route("**/api/v1/projects", _create)
                page.route("**/api/v1/projects/*/run", _launch)
                page.route("**/api/v1/projects/*/revisions", _launch)
                page.route("**/api/v1/projects/new-proj", lambda r: r.fulfill(
                    status=200, content_type="application/json", body=json.dumps({
                        "project_id": "new-proj", "display_name": "new-proj", "status": "RUNNING", "run": {}})))
                page.route("**/api/v1/projects/new-proj/stream", lambda r: r.fulfill(
                    status=200, content_type="text/event-stream", body=(
                        'event: run_terminal\nid: 1\ndata: {"event_version":"2.0","eid":"1","run_id":"r","type":'
                        '"run_terminal","data":{"verdict":"PARETO_CONVERGED_CERTIFIED","status":"completed"}}\n\n')))
            scenario(page, base_url, tmp_path, calls, posts)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert console_errors == [] and page_errors == [] and ext_reqs == [], (console_errors, page_errors, ext_reqs)


def _plan(page, text: str) -> None:
    if not page.locator("#planner-toggle").is_checked():
        page.click("#planner-toggle")
    page.fill("#directive", text)
    page.click("#send")


@pytest.mark.browser
def test_cancelled_goal_is_forgotten_and_typed_reply_is_marked_unstructured(tmp_path: Path) -> None:
    def scenario(page, base_url, _tmp, calls, _posts) -> None:
        page.goto(base_url, wait_until="networkidle")
        _plan(page, "Goal A: a solar boiler.")
        page.locator(".clarify-cancel-btn").click()
        _plan(page, "Goal B: a cryogenic wall.")
        expect(page.locator(".clarify-actions")).to_have_count(2)
        page.locator(".auto-fill-btn").nth(1).click()
        expect(page.locator(".auto-completed-card")).to_be_visible(timeout=8000)
        assert calls[2]["draft"] == "Goal B: a cryogenic wall."
        assert "Goal A" not in json.dumps(calls[2]["messages"]) and "Goal A" not in json.dumps(calls[1]["messages"])

        page.goto(base_url, wait_until="networkidle")
        _plan(page, "Goal C: a two-question design.")
        expect(page.locator(".clarify-question")).to_have_count(2)
        page.fill("#directive", "water, and depth below 0.2 m")
        page.click("#send")
        expect(page.locator(".clarify-actions")).to_have_count(2)
        assert calls[-1]["added_structured_answer"] is False
        assert [q["id"] for q in calls[-1]["clarification_state"]["questions"]] == ["q1", "q2"]
        assert calls[-1]["clarification_state"]["answers"] == []

    def planner(calls: list) -> dict[str, Any]:
        if calls[-1].get("auto_complete"):
            return _new_design(auto=True)
        return _clarify(2 if "Goal C" in json.dumps(calls[-1]["messages"]) else 1)

    _run_browser(tmp_path, scenario, planner)


@pytest.mark.browser
def test_a_card_launches_its_own_target_once_with_the_selected_profile(tmp_path: Path) -> None:
    def scenario(page, base_url, _tmp, _calls, posts) -> None:
        page.goto(base_url, wait_until="networkidle")
        _plan(page, "Design a new cryogenic wall.")
        run = page.get_by_role("button", name="Run Directive")
        expect(run).to_be_visible()
        expect(page.locator("details.assumed-defaults summary")).to_contain_text("Assumed defaults")
        page.click("#physics-btn")
        page.locator("#physics-option-list button", has_text="Auto-frontier").click()
        page.click("#rail-toggle")
        page.locator(".pcard[data-project-id='cryo-parent']").click()   # tag changes after the card was drawn
        expect(page.locator("#tag-chip")).to_contain_text("@project:cryo-parent")
        run.dblclick()
        expect(page.get_by_role("button", name="Launched")).to_be_disabled()
        urls = [u.split("/api/v1")[1] for u, _ in posts]
        assert urls == ["/projects", "/projects/new-proj/run"], urls
        assert posts[1][1]["physics_profile"] == "auto-frontier"

    _run_browser(tmp_path, scenario, lambda calls: _new_design(auto=False))


@pytest.mark.browser
def test_finished_projects_show_their_real_run_card_and_assumed_core(tmp_path: Path) -> None:
    def scenario(page, base_url, tmp, _calls, _posts) -> None:
        ws = tmp / "projects" / "cryo-infeasible"
        seed_workspace(ws, verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", fsm_state="DEFINITIVE_INFEASIBILITY_CERTIFIED")
        write_record(ws / ART / "web" / "provenance.json", {
            "schema": "artifax.web.provenance.v1", "constants": [], "bounds": [], "laws": [],
            "constraints": [{"id": "c_flux", "metric": "q_flux", "cmp": "<=", "rhs": "150", "unit": "W/m^2",
                             "source": "assumed"}]})
        db = StateDB(ws / ART / "workspace_state.sqlite", read_only=False)
        with db.begin_immediate() as cur:
            cur.execute("INSERT INTO terminal_certificates (certificate_blake3, run_id, kind, payload_json) "
                        "VALUES (?,?,?,?)", ("0" * 64, "run_test0000000001", "INFEASIBILITY_0x17",
                                             json.dumps({"mus": ["constraint:c_flux"]})))
        db.close()
        page.goto(base_url, wait_until="networkidle")
        page.click("#rail-toggle")
        page.locator(".pcard[data-project-id='cryo-infeasible']").click()
        card = page.locator("#run-cryo-infeasible")
        expect(card.locator(".run-title")).to_contain_text("DEFINITIVE_INFEASIBILITY_CERTIFIED")
        expect(card.get_by_role("button", name="Pause")).to_be_disabled()
        expect(card.get_by_role("button", name="Stop")).to_be_disabled()
        expect(card.locator(".meter-wrap")).not_to_contain_text("$0.000 / $0.00")
        expect(card.locator(".assumed-core")).to_contain_text("Infeasible given these assumptions")
        expect(card.locator(".assumed-core li")).to_contain_text("150")

        # units in Inspector tables are superscripted; a bare /probe explains itself without a failing request
        card.get_by_role("button", name="Inspect").click()
        expect(page.locator("td sup").first).to_have_text("2")
        page.keyboard.press("Escape")
        page.fill("#directive", "/probe")
        page.click("#send")
        expect(page.locator("#feed")).to_contain_text("Usage: /probe d_1=<value> d_2=<value>")

    _run_browser(tmp_path, scenario)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_closed_number_math_renders_and_prose_money_stays_text() -> None:
    script = (f"const a=require({json.dumps(str(APP_JS))});"
              "process.stdout.write(JSON.stringify([a.renderMarkdown('eps = $0.95$ and $0.319563$.'),"
              "a.renderMarkdown('costs $1.50 and $2 more')]));")
    math, money = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert math.count("math-fallback") == 2 and "$" not in math, math
    assert "math-fallback" not in money and "$1.50 and $2" in money, money
