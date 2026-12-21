"""Offline real-browser Playwright tests for tagged-project follow-up continuity, linked revision Auto-fill & Run,
Cancel plan / slash-command escape, and desktop/mobile layout hygiene (zero live tokens)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace
from .test_browser_smoke import _free_port, _launch_kwargs, _start_server

XSS_ASSUMPTION = '<img src=x onerror="window.__xss_rev=1"> d_2 lower bound = 0.005 m (assumed)'

REV_TASK_SPEC = {
    "task_id": "cryo_wall_v2",
    "physical_regime": "Steady-state 1D two-layer cryogenic insulation wall.",
    "required_subsystems": ["thermal_conduction", "geometry"],
    "design_variables": [
        {"name": "d_1", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
        {"name": "d_2", "unit_expr": "m", "lo": 0.005, "hi": 0.15},
    ],
    "objectives": [
        {"objective_id": "min_q", "metric_port": "q_flux", "direction": "MINIMIZE",
         "unit_expr": "W/m^2", "definition_expr": "dT / (d_1 / k_1 + d_2 / k_2)"},
        {"objective_id": "min_d", "metric_port": "d_tot", "direction": "MINIMIZE",
         "unit_expr": "m", "definition_expr": "d_1 + d_2"},
    ],
    "constraints": [
        {"constraint_id": "c_flux", "description": "Heat flux cap", "metric_port": "q_flux",
         "comparator": "<=", "threshold": 150.0, "unit_expr": "W/m^2"},
    ],
    "global_constants": [
        {"name": "k_1", "value": 0.03, "unit_expr": "W/(m*K)"},
        {"name": "k_2", "value": 0.08, "unit_expr": "W/(m*K)"},
        {"name": "dT", "value": 223.0, "unit_expr": "K"},
    ],
    "governing_equations": [],
}


def _usage() -> dict:
    return {"input_tokens": 120, "output_tokens": 90, "cost_usd": 0.000144,
            "day_spent_usd": 0.000144, "day_cap_usd": 0.5, "calls_today": 1}


def _clarify_rev(parent_id: str) -> dict:
    return {
        "kind": "clarify",
        "message_md": "What thinner lower bound should be used for layer-2 thickness d_2?",
        "questions": [{
            "id": "q1",
            "topic": "bounds_units",
            "question": "What new lower bound should be used for d_2?",
            "suggested_answers": ["0.005 m", "0.002 m", "0.001 m"],
        }],
        "proposal": None,
        "usage": _usage(),
        "request_id": "rev-clarify",
        "assumed_defaults": [],
        "auto_completed": False,
        "target_action": "revision",
        "tagged_project_id": parent_id,
    }


def _ready_rev(parent_id: str, *, auto_completed: bool) -> dict:
    return {
        "kind": "directive",
        "message_md": "Linked revision plan ready.",
        "questions": [],
        "proposal": {
            "directive_text": (
                "Linked revision of cryo_wall_v1 with d_1 in [0.01, 0.15] m and d_2 in [0.005, 0.15] m, "
                "k_1 = 0.03 W/(m*K), k_2 = 0.08 W/(m*K), dT = 223 K. Minimize q_flux and d_tot subject to q_flux <= 150 W/m^2."
            ),
            "summary": {
                "task_id_hint": "cryo_wall_v2",
                "regime": "Steady-state 1D two-layer cryogenic insulation wall.",
                "subsystems": ["thermal_conduction", "geometry"],
                "objectives": [
                    {"id": "min_q", "metric": "q_flux", "direction": "MINIMIZE", "unit": "W/m^2", "target": None},
                    {"id": "min_d", "metric": "d_tot", "direction": "MINIMIZE", "unit": "m", "target": None},
                ],
                "design_variables": [
                    {"name": "d_1", "unit": "m", "lo": 0.01, "hi": 0.15},
                    {"name": "d_2", "unit": "m", "lo": 0.005, "hi": 0.15},
                ],
                "constraints": [{"id": "c_flux", "metric": "q_flux", "cmp": "<=", "rhs_kind": "scalar",
                                 "rhs": "150.0", "unit": "W/m^2"}],
                "locked_constants": [
                    {"name": "k_1", "value": 0.03, "unit": "W/(m*K)"},
                    {"name": "k_2", "value": 0.08, "unit": "W/(m*K)"},
                    {"name": "dT", "value": 223.0, "unit": "K"},
                ],
            },
            "task_spec_draft": REV_TASK_SPEC,
            "recommended_physics_profile": "standard",
            "profile_rationale": "Standard continuum physics.",
            "assumptions": [XSS_ASSUMPTION] if auto_completed else [],
            "warnings": [],
            "draft_errors": [],
            "refines_project_id": parent_id,
            "changes_vs_parent": ["Relaxed d_2 lower bound from 0.01 m to 0.005 m."],
            "budget_fit": {"preset": "standard", "max_cost_usd": 2.0, "max_cycles": 40, "max_wall_clock_s": 7200,
                           "est_cost_usd_low": 0.05, "est_cost_usd_high": 0.15, "est_cycles_low": 2,
                           "est_cycles_high": 4, "verdict": "fits", "basis": "parent_history", "priced": True},
            "ready": True,
            "preflight_digest": "pf123",
            "contract_digest": "cd123",
            "repairs_applied": [],
            "preflight_findings": [],
            "handoff": None,
        },
        "usage": _usage(),
        "request_id": "rev-ready",
        "assumed_defaults": [XSS_ASSUMPTION] if auto_completed else [],
        "auto_completed": auto_completed,
        "target_action": "revision",
        "tagged_project_id": parent_id,
    }


def _boot_server(tmp_path: Path):
    projects_dir = tmp_path / "projects"
    seed_workspace(projects_dir / "cryo-parent")
    port = _free_port()
    cfg = WebConfig(
        projects_dir=projects_dir,
        host="127.0.0.1",
        port=port,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
    )
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(app, port)
    return server, thread, f"http://127.0.0.1:{port}"


def _guard(page, base_url: str, console_errors: list[str], page_errors: list[str], ext_reqs: list[str]) -> None:
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: page_errors.append(str(e)))

    def _route(route):
        url = route.request.url
        if url.startswith((base_url, "data:", "blob:")):
            route.continue_()
        else:
            ext_reqs.append(url)
            route.abort()

    page.route("**/*", _route)


def _mock_revision_launch(page, rev_calls: list[dict]) -> None:
    def _rev(route):
        body = json.loads(route.request.post_data or "{}")
        rev_calls.append({"url": route.request.url, "body": body})
        route.fulfill(
            status=202,
            content_type="application/json",
            body=json.dumps({
                "project_id": "cryo-parent-r2",
                "parent_project_id": "cryo-parent",
                "child_project_id": "cryo-parent-r2",
                "inherited_context_blake3": "a" * 64,
                "parent_task_lock_blake3": "b" * 64,
                "run_id": "run_child_1",
                "intent": "iterate",
                "status": "RUNNING",
                "stream_url": "/api/v1/projects/cryo-parent-r2/stream",
                "estimate": None,
            }),
        )

    page.route("**/api/v1/projects/*/revisions", _rev)
    page.route("**/api/v1/projects/cryo-parent-r2", lambda r: r.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({
            "project_id": "cryo-parent-r2",
            "display_name": "cryo-parent (rev)",
            "status": "RUNNING",
            "status_label": "Running",
            "verdict": None,
            "scope": "STD",
            "conditional_shbt": False,
            "cycle": 0,
            "spent_usd": 0.0,
            "cap_usd": 2.0,
            "created_utc": "2026-12-21T00:00:00Z",
            "updated_utc": "2026-12-21T00:00:00Z",
            "parent_id": "cryo-parent",
            "child_count": 0,
            "pinned": False,
            "archived": False,
            "origin": "linked_revision",
            "run": {"run_id": "run_child_1", "state": "INIT", "cycle": 0, "phase_step": "understand", "worker": "alive"},
            "allowed_intents": ["ask"],
        }),
    ))
    page.route("**/api/v1/projects/cryo-parent-r2/stream", lambda r: r.fulfill(
        status=200,
        content_type="text/event-stream",
        body='event: run_terminal\nid: 1\ndata: {"event_version":"2.0","eid":"1","run_id":"run_child_1","ts":"2026-12-21T00:00:00Z","type":"run_terminal","data":{"verdict":"PARETO_CONVERGED_CERTIFIED","status":"completed"}}\n\n',
    ))


def _tag_parent(page, base_url: str) -> None:
    page.goto(base_url, wait_until="networkidle")
    page.click("#rail-toggle")
    card = page.locator(".pcard[data-project-id='cryo-parent']")
    expect(card).to_be_visible(timeout=8000)
    card.click()
    expect(page.locator("#tag-chip")).to_contain_text("@project:cryo-parent", timeout=5000)


@pytest.mark.browser
def test_followup_chip_reply_and_composer_continuity_launches_revision(tmp_path: Path) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    planner_calls: list[dict] = []
    rev_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)
            _mock_revision_launch(page, rev_calls)

            def _planner(route):
                body = json.loads(route.request.post_data or "{}")
                planner_calls.append(body)
                if len(planner_calls) == 1:
                    payload = _clarify_rev("cryo-parent")
                else:
                    payload = _ready_rev("cryo-parent", auto_completed=False)
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            page.route("**/api/v1/planner/plan", _planner)
            _tag_parent(page, base_url)
            page.click("#planner-toggle")
            page.fill("#directive", "Continue as a linked revision and relax d_2 lower bound.")
            page.click("#send")
            expect(page.locator(".clarify-actions")).to_be_visible(timeout=8000)

            # Even if user toggles Plan with Flash OFF and types short answer in main composer, activePlanSession stays sticky!
            page.click("#planner-toggle")
            expect(page.locator("#send")).to_have_text("Reply to Plan")
            page.fill("#directive", "0.005 m")
            page.click("#send")

            expect(page.locator("button.primary", has_text="Run Linked Revision")).to_be_visible(timeout=8000)
            assert len(planner_calls) == 2
            assert planner_calls[1]["mode"] == "iterate"
            assert planner_calls[1]["tagged_project_id"] == "cryo-parent"

            page.locator("button.primary", has_text="Run Linked Revision").click()
            expect(page.locator("#run-cryo-parent-r2")).to_be_visible(timeout=8000)
            assert len(rev_calls) == 1
            assert rev_calls[0]["url"].endswith("/api/v1/projects/cryo-parent/revisions")
            assert rev_calls[0]["body"]["directive_mode"] == "task_spec_draft"
            assert rev_calls[0]["body"]["task_spec_draft"]["task_id"] == "cryo_wall_v2"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    assert console_errors == []
    assert page_errors == []
    assert ext_reqs == []


@pytest.mark.browser
@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 760, "height": 800}])
def test_followup_autofill_launches_revision_and_layout_clean(tmp_path: Path, viewport: dict[str, int]) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    planner_calls: list[dict] = []
    rev_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport=viewport).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)
            _mock_revision_launch(page, rev_calls)

            def _planner(route):
                body = json.loads(route.request.post_data or "{}")
                planner_calls.append(body)
                payload = _ready_rev("cryo-parent", auto_completed=True) if body.get("auto_complete") else _clarify_rev("cryo-parent")
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            page.route("**/api/v1/planner/plan", _planner)
            _tag_parent(page, base_url)
            # Collapse rail on narrow viewport so feed is unobstructed
            if viewport["width"] < 900:
                page.click("#rail-toggle")
            page.click("#planner-toggle")
            page.fill("#directive", "Continue as a linked revision and add areal mass budget.")
            page.click("#send")
            expect(page.locator(".auto-fill-btn")).to_be_visible(timeout=8000)

            # Check zero horizontal clipping/overflow on clarify footer buttons
            overflow = page.evaluate("""() => {
              const card = document.querySelector('.planner-card');
              const cardRect = card.getBoundingClientRect();
              const btns = Array.from(card.querySelectorAll('.clarify-actions button'));
              return btns.some(b => {
                const r = b.getBoundingClientRect();
                return r.right > cardRect.right + 2 || r.width === 0 || r.height === 0;
              });
            }""")
            assert overflow is False

            # Click Auto-fill & Run with 0 answers -> launches POST /revisions automatically!
            page.click(".auto-fill-btn")
            expect(page.locator(".auto-pill")).to_have_text("AI-completed", timeout=8000)
            expect(page.locator("details.assumed-defaults summary")).to_contain_text("Assumed defaults (1)")
            expect(page.locator("#run-cryo-parent-r2")).to_be_visible(timeout=8000)

            assert page.evaluate("() => Boolean(window.__xss_rev)") is False
            assert planner_calls[-1]["auto_complete"] is True
            assert planner_calls[-1]["tagged_project_id"] == "cryo-parent"
            assert len(rev_calls) == 1
            assert rev_calls[0]["url"].endswith("/api/v1/projects/cryo-parent/revisions")
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    assert console_errors == []
    assert page_errors == []
    assert ext_reqs == []


@pytest.mark.browser
def test_cancel_plan_and_slash_command_escape_clear_session(tmp_path: Path) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)
            page.route("**/api/v1/planner/plan", lambda r: r.fulfill(
                status=200, content_type="application/json", body=json.dumps(_clarify_rev("cryo-parent"))
            ))
            _tag_parent(page, base_url)
            page.click("#planner-toggle")
            page.fill("#directive", "Relax d_2 lower bound.")
            page.click("#send")
            expect(page.locator(".clarify-cancel-btn")).to_be_visible(timeout=8000)

            # 1. Cancel plan clears activePlanSession
            page.click(".clarify-cancel-btn")
            expect(page.locator("#send")).to_have_text("Plan", timeout=5000)

            # 2. Re-open clarify session and escape via /status slash command
            page.fill("#directive", "Relax d_2 lower bound.")
            page.click("#send")
            expect(page.locator("#send")).to_have_text("Reply to Plan", timeout=8000)
            page.fill("#directive", "/status")
            page.click("#send")
            expect(page.locator("#feed")).to_contain_text("Status:", timeout=8000)
            expect(page.locator("#send")).to_have_text("Plan", timeout=5000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    assert console_errors == []
    assert page_errors == []
    assert ext_reqs == []
