"""Offline real-browser tests for the Auto-fill & Run clarification flow."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE
from .test_browser_smoke import _free_port, _launch_kwargs, _start_server

GOAL = "Design a storage vessel."
DIRECTIVE_TEXT = (
    "Design a closed rectangular storage vessel. length, width and depth are each in [0.1, 0.2] m. "
    "rho = 800 kg/m^3. Maximize usable volume and minimize mass. depth <= 0.25 m."
)
TASK_SPEC = {
    "task_id": "auto_storage_vessel",
    "physical_regime": "0D steady rectangular storage vessel sizing",
    "required_subsystems": ["vessel_geometry", "material_stock"],
    "design_variables": [
        {"name": "length", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
        {"name": "width", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
        {"name": "depth", "unit_expr": "m", "lo": 0.1, "hi": 0.2},
    ],
    "objectives": [
        {"objective_id": "maximize_usable_volume", "metric_port": "usable", "direction": "MAXIMIZE",
         "unit_expr": "m^3", "definition_expr": "length*width*depth"},
        {"objective_id": "minimize_mass", "metric_port": "mass", "direction": "MINIMIZE",
         "unit_expr": "kg", "definition_expr": "rho*length*width*depth"},
    ],
    "constraints": [
        {"constraint_id": "depth_limit", "description": "Depth manufacturability limit", "metric_port": "depth",
         "comparator": "<=", "threshold": 0.25, "unit_expr": "m"}
    ],
    "global_constants": [{"name": "rho", "value": 800.0, "unit_expr": "kg/m^3"}],
    "governing_equations": [],
}
XSS_DEFAULT = '<img src=x onerror="window.__xss=1"> Working fluid density rho = 800 kg/m^3 (assumed)'


def _usage() -> dict:
    return {"input_tokens": 150, "output_tokens": 120, "cost_usd": 0.000189,
            "day_spent_usd": 0.000189, "day_cap_usd": 0.5, "calls_today": 1}


def _clarify_response() -> dict:
    return {
        "kind": "clarify",
        "message_md": "I need two details before this can run.",
        "questions": [
            {"id": "q1", "topic": "bounds_units", "question": "What width range should be used?",
             "suggested_answers": ["0.1 m to 0.2 m", "0.2 m to 0.4 m"]},
            {"id": "q2", "topic": "constants", "question": "What material density should be used?",
             "suggested_answers": ["800 kg/m^3", "1600 kg/m^3"]},
        ],
        "proposal": None,
        "usage": _usage(),
        "request_id": "ui-clarify",
        "assumed_defaults": [],
        "auto_completed": False,
    }


def _proposal(*, ready: bool) -> dict:
    return {
        "directive_text": DIRECTIVE_TEXT,
        "summary": {
            "task_id_hint": "auto_storage_vessel", "regime": "0D steady rectangular storage vessel sizing",
            "subsystems": ["vessel_geometry", "material_stock"],
            "objectives": [
                {"id": "maximize_usable_volume", "metric": "usable", "direction": "MAXIMIZE", "unit": "m^3", "target": None},
                {"id": "minimize_mass", "metric": "mass", "direction": "MINIMIZE", "unit": "kg", "target": None},
            ],
            "design_variables": [
                {"name": "length", "unit": "m", "lo": 0.1, "hi": 0.2},
                {"name": "width", "unit": "m", "lo": 0.1, "hi": 0.2},
                {"name": "depth", "unit": "m", "lo": 0.1, "hi": 0.2},
            ],
            "constraints": [{"id": "depth_limit", "metric": "depth", "cmp": "<=", "rhs_kind": "scalar",
                              "rhs": "0.25", "unit": "m"}],
            "locked_constants": [{"name": "rho", "value": 800.0, "unit": "kg/m^3"}],
        },
        "task_spec_draft": TASK_SPEC if ready else None,
        "recommended_physics_profile": "standard",
        "profile_rationale": "Standard continuum sizing physics.",
        "assumptions": [XSS_DEFAULT, "Interior dimensions: each dimension in [0.1, 0.2] m (assumed)",
                        "Manufacturing depth limit: depth <= 0.25 m (assumed)"],
        "warnings": [] if ready else ["AUTO_COMPLETE_FAILED: deterministic validation still rejects the draft."],
        "draft_errors": [] if ready else ["TASK_UNDEFINED_SYMBOL: rho is not declared"],
        "refines_project_id": None,
        "changes_vs_parent": [],
        "budget_fit": {"preset": "standard", "max_cost_usd": 2.0, "max_cycles": 40, "max_wall_clock_s": 7200,
                        "est_cost_usd_low": 0.1, "est_cost_usd_high": 0.5, "est_cycles_low": 5,
                        "est_cycles_high": 12, "verdict": "fits", "basis": "heuristic", "priced": True},
        "ready": ready,
        "preflight_digest": "preflight" if ready else None,
        "contract_digest": "contract",
        "repairs_applied": [],
        "preflight_findings": [],
        "handoff": None,
    }


def _auto_response(*, ready: bool) -> dict:
    return {
        "kind": "directive",
        "message_md": "AI-completed draft." if ready else "Auto-fill failed closed.",
        "questions": [],
        "proposal": _proposal(ready=ready),
        "usage": _usage(),
        "request_id": "ui-auto",
        "assumed_defaults": [XSS_DEFAULT, "Interior dimensions: each dimension in [0.1, 0.2] m (assumed)",
                              "Manufacturing depth limit: depth <= 0.25 m (assumed)"] if ready else [],
        "auto_completed": ready,
    }


def _server(tmp_path: Path, *, provider: str = "test"):
    port = _free_port()
    cfg = WebConfig(projects_dir=tmp_path / "projects", host="127.0.0.1", port=port,
                    provider=provider, reasoning_model="fake-pro", fast_model="fake-flash",
                    pricing=PRICING_FIXTURE, runner="thread")
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(app, port)
    return server, thread, f"http://127.0.0.1:{port}"


def _install_common_guards(page, base_url: str, console_errors: list[str], page_errors: list[str],
                           external_requests: list[str]) -> None:
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: page_errors.append(str(e)))

    def _route_guard(route):
        url = route.request.url
        if url.startswith((base_url, "data:", "blob:")):
            route.continue_()
        else:
            external_requests.append(url)
            route.abort()

    page.route("**/*", _route_guard)


def _install_planner_mock(page, planner_calls: list[dict], *, fail_closed: bool, second_round: bool = False) -> None:
    nonauto_count = {"n": 0}

    def _planner(route):
        body = json.loads(route.request.post_data or "{}")
        planner_calls.append(body)
        if body.get("auto_complete"):
            payload = _auto_response(ready=not fail_closed)
        else:
            nonauto_count["n"] += 1
            payload = _clarify_response()
            if second_round and nonauto_count["n"] > 1:
                payload["message_md"] = "One detail remains."
                payload["questions"] = [{"id": "q3", "topic": "constraint", "question": "What maximum mass is allowed?",
                                          "suggested_answers": ["100 kg", "200 kg"]}]
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    page.route("**/api/v1/planner/plan", _planner)


def _start_clarification(page, base_url: str, *, force_disabled_send: bool = False) -> None:
    page.goto(base_url, wait_until="networkidle")
    page.click("#planner-toggle")
    page.fill("#directive", GOAL)
    if force_disabled_send:
        page.locator("#send").evaluate("el => { el.disabled = false; }")
    page.click("#send")
    page.wait_for_selector(".clarify-actions", timeout=8000)


@pytest.mark.browser
def test_auto_fill_run_launches_from_partial_answers_and_neutralizes_xss(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            _install_planner_mock(page, planner_calls, fail_closed=False)
            _start_clarification(page, base_url)

            assert page.locator(".clarify-continue-btn").inner_text() == "Submit Answers"
            assert page.locator(".auto-fill-btn").inner_text() == "Auto-fill & Run"
            page.locator(".clarify-question").first.locator(".answer-chip").first.click()
            page.click(".auto-fill-btn")

            page.wait_for_selector(".auto-completed-card", timeout=8000)
            page.wait_for_selector(".run-card", timeout=8000)
            playwright_sync.expect(page.locator(".run-card .log .line").first).to_be_visible(timeout=10000)

            assert len(planner_calls) == 2
            auto_body = planner_calls[1]
            assert auto_body["auto_complete"] is True
            assert auto_body["draft"] == GOAL
            assert auto_body["physics_profile"] == "standard"
            assert auto_body["budget_preset"] == "standard"
            assert any(m["role"] == "user" and "0.1 m to 0.2 m" in m["text"] for m in auto_body["messages"])
            assert auto_body["clarification_state"]["answers"] == [{"question_id": "q1", "answer": "0.1 m to 0.2 m"}]
            assert [q["id"] for q in auto_body["clarification_state"]["questions"]] == ["q1", "q2"]

            assert page.locator(".auto-pill").inner_text() == "AI-completed"
            details = page.locator("details.assumed-defaults")
            assert "Assumed defaults (3)" in details.locator("summary").inner_text()
            details.locator("summary").click()
            assert XSS_DEFAULT in details.inner_text()
            assert details.locator("img").count() == 0
            assert page.evaluate("() => window.__xss === undefined") is True
            assert page.locator(".clarify-status-text").inner_text() == "Run launched"
            projects = page.evaluate("async () => (await (await fetch('/api/v1/projects')).json()).projects")
            assert len(projects) == 1

            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_auto_fill_fail_closed_unlocks_card_and_creates_no_project(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            _install_planner_mock(page, planner_calls, fail_closed=True)
            _start_clarification(page, base_url)

            page.locator(".clarify-question").first.locator(".answer-chip").first.click()
            page.click(".auto-fill-btn")
            page.wait_for_selector(".clarify-notice:not([hidden])", timeout=8000)

            notice = page.locator(".clarify-notice").inner_text()
            assert "TASK_UNDEFINED_SYMBOL" in notice
            assert page.locator(".auto-fill-btn").inner_text() == "Auto-fill & Run"
            assert page.is_disabled(".auto-fill-btn") is False
            assert page.is_disabled(".clarify-continue-btn") is False
            assert page.locator(".run-card").count() == 0
            projects = page.evaluate("async () => (await (await fetch('/api/v1/projects')).json()).projects")
            assert projects == []
            assert len(planner_calls) == 2 and planner_calls[1]["auto_complete"] is True

            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _sse(event_type: str, payload: dict) -> str:
    return "event: " + event_type + "\ndata: " + json.dumps(payload, separators=(",", ":")) + "\n\n"


@pytest.mark.browser
def test_cycle_counter_shows_substantive_cycles_and_retries_without_confusing_fraction(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            _install_planner_mock(page, planner_calls, fail_closed=False)

            def _stream(route):
                project_id = route.request.url.split("/projects/", 1)[1].split("/stream", 1)[0]
                frame = {
                    "event_version": "2.0", "type": "budget_update", "project_id": project_id,
                    "run_id": "run_mock", "eid": None, "ts": "2026-12-20T00:00:00Z",
                    "data": {"spent_usd": 0.01, "cap_usd": 0.2, "input_tokens": 100, "output_tokens": 20,
                              "cycles_used": 8, "cycles_cap": 6, "substantive_cycles_used": 4,
                              "retry_cycles_used": 4, "wall_clock_s": 10.0, "wall_clock_cap_s": 100.0,
                              "pct": 5.0, "pending_reservations": 0, "pending_reserved_usd": 0.0,
                              "reserved_usd": 0.0},
                }
                cycle_frame = {
                    "event_version": "2.0", "type": "cycle_update", "project_id": project_id,
                    "run_id": "run_mock", "eid": None, "ts": "2026-12-20T00:00:01Z",
                    "data": {"cycle": 8, "phase_step": "evaluate", "state": "EVALUATE_TERMINATION",
                              "closed": True, "outcome": "COMMITTED", "cycles_cap": 6,
                              "substantive_cycles_used": 4, "retry_cycles_used": 4},
                }
                bare_cycle_frame = dict(cycle_frame)
                bare_cycle_frame["data"] = {"cycle": 8, "phase_step": "evaluate", "state": "EVALUATE_TERMINATION"}
                route.fulfill(status=200, content_type="text/event-stream",
                              body=(_sse("budget_update", frame) + _sse("cycle_update", cycle_frame)
                                    + _sse("cycle_update", bare_cycle_frame)))

            page.route("**/api/v1/projects/*/stream", _stream)
            _start_clarification(page, base_url)
            page.click(".auto-fill-btn")
            playwright_sync.expect(page.locator(".run-card").first).to_be_visible(timeout=8000)
            playwright_sync.expect(page.locator(".run-controls > span").first).to_have_text("Cycle 4 / 6 · 4 retries", timeout=8000)
            assert "8 / 6" not in page.locator(".run-controls").inner_text()
            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_auto_fill_is_rendered_on_round_two_clarification_cards(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 900, "height": 750}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            _install_planner_mock(page, planner_calls, fail_closed=False, second_round=True)
            _start_clarification(page, base_url)
            playwright_sync.expect(page.locator(".auto-fill-btn").last).to_be_visible()
            page.locator(".clarify-question").first.locator(".answer-chip").first.click()
            page.click(".clarify-continue-btn")
            playwright_sync.expect(page.get_by_text("What maximum mass is allowed?")).to_be_visible(timeout=8000)
            round2 = page.locator(".msg.planner-card").last
            playwright_sync.expect(round2.locator(".auto-fill-btn")).to_be_visible()
            assert round2.locator(".auto-fill-btn").inner_text() == "Auto-fill & Run"
            round2.locator(".clarify-question").first.locator(".answer-chip").first.click()
            round2.locator(".auto-fill-btn").click()
            playwright_sync.expect(page.locator(".auto-completed-card").first).to_be_visible(timeout=8000)
            assert [q["id"] for q in planner_calls[2]["clarification_state"]["questions"]] == ["q1", "q2", "q3"]
            assert planner_calls[2]["clarification_state"]["answers"] == [
                {"question_id": "q1", "answer": "0.1 m to 0.2 m"},
                {"question_id": "q3", "answer": "100 kg"},
            ]
            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_auto_fill_remains_visible_but_disabled_on_preflight_downgraded_cards(tmp_path: Path, monkeypatch) -> None:
    for key in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    server, thread, base_url = _server(tmp_path, provider="openai")
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 900, "height": 750}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            _install_planner_mock(page, planner_calls, fail_closed=False)
            _start_clarification(page, base_url, force_disabled_send=True)
            button = page.locator(".auto-fill-btn").last
            playwright_sync.expect(button).to_be_visible()
            assert button.inner_text() == "Auto-fill & Run"
            playwright_sync.expect(button).to_be_disabled()
            assert "Run disabled by server preflight" in (button.get_attribute("title") or "")
            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


LONG_DIAGNOSTIC = (
    "AUTO_MODEB_BOX_INFEASIBLE: no point of the closed design box satisfies every hard constraint; wall_temp_limit "
    "(T_t3 <= 1600 K): best T_t3 = 4154.34 (limit 1600, 2.6x over the limit)\n"
    "Best design point: R_c=0.07, A_e_ratio=2.5\n"
    + "\n".join(f"- derived_quantity_{i} = a_very_long_identifier_{i}*another_identifier_{i} = {i}.5" for i in range(40))
    + "\nSuspect AI-assumed constant: cp_gas = 1150 J/(kg*K) <script>window.__xss=1</script> END_OF_DIAGNOSTIC"
)


@pytest.mark.browser
def test_long_failure_diagnostic_is_shown_whole_in_a_scrollable_block(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 900, "height": 750}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)

            def _planner(route):
                body = json.loads(route.request.post_data or "{}")
                payload = _clarify_response()
                if body.get("auto_complete"):
                    payload = _auto_response(ready=False)
                    payload["proposal"]["draft_errors"] = [LONG_DIAGNOSTIC]
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            page.route("**/api/v1/planner/plan", _planner)
            _start_clarification(page, base_url)
            page.click(".auto-fill-btn")
            notice = page.locator(".clarify-notice:not([hidden])")
            notice.wait_for(timeout=8000)

            headline = notice.evaluate("el => el.firstChild.textContent")
            first_line = LONG_DIAGNOSTIC.split("\n")[0]
            assert headline == first_line, "the headline is never cut mid-identifier"
            notice.locator("summary").click()
            block = notice.locator("pre.diag-block")
            playwright_sync.expect(block).to_be_visible()
            assert block.evaluate("el => el.textContent") == LONG_DIAGNOSTIC
            assert block.evaluate("el => el.scrollHeight > el.clientHeight") is True
            assert page.evaluate("() => window.__xss === undefined") is True
            assert external_requests == [] and console_errors == [] and page_errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_a_failed_auto_fill_shows_guidance_and_no_validator_output(tmp_path: Path) -> None:
    guidance = ("Auto-fill launched nothing: an assumed balance is written but never enforced. "
                "State the governing equations yourself, or narrow the physical scope.")
    server, thread, base_url = _server(tmp_path)
    console_errors: list[str] = []
    page_errors: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 900, "height": 750}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, [])

            def _planner(route):
                payload = _clarify_response()
                if (route.request.post_data_json or {}).get("auto_complete"):
                    payload = _auto_response(ready=False)
                    payload["message_md"] = guidance
                    payload["proposal"]["failure_guidance"] = guidance
                    payload["proposal"]["draft_errors"] = ["AUTO_MODEB_UNENFORCED_BALANCE: q_bal = q_in - q_out"]
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            page.route("**/api/v1/planner/plan", _planner)
            _start_clarification(page, base_url)
            page.click(".auto-fill-btn")
            notice = page.locator(".clarify-notice:not([hidden])")
            playwright_sync.expect(notice).to_have_text(guidance, timeout=8000)
            playwright_sync.expect(page.locator("body")).not_to_contain_text("AUTO_MODEB")
            assert page.locator(".run-card").count() == 0
            assert console_errors == [] and page_errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


# ---------------------------------------------------------------- approval gate for AI-assumed governing laws
REVIEW_LAWS = ["usable = length*width*depth  [m^3]", "mass = rho*length*width*depth  [kg]"]


def _review_response() -> dict:
    body = _auto_response(ready=True)
    body["proposal"]["assumed_laws"] = [x.split("  [")[0] for x in REVIEW_LAWS]
    body["proposal"]["review_laws"] = REVIEW_LAWS
    body["proposal"]["physics_audit"] = "passed"
    body["auto_completed"] = True
    return body


def _install_review_mock(page, planner_calls: list[dict]) -> None:
    def handle(route) -> None:
        body = route.request.post_data_json
        planner_calls.append(body)
        reply = _review_response() if body.get("auto_complete") else _clarify_response()
        route.fulfill(status=200, content_type="application/json", body=json.dumps(reply))

    page.route("**/api/v1/planner/plan", handle)


@pytest.mark.browser
def test_assumed_laws_stop_at_a_review_card_and_launch_only_on_approval(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    launches: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _install_common_guards(page, base_url, console_errors, page_errors, external_requests)
            page.on("request", lambda r: launches.append(r.url) if r.method == "POST"
                    and (r.url.endswith("/run") or r.url.endswith("/revisions")) else None)
            _install_review_mock(page, planner_calls)
            _start_clarification(page, base_url)
            page.click(".auto-fill-btn")

            review = page.locator(".law-review")
            playwright_sync.expect(review).to_be_visible(timeout=8000)
            playwright_sync.expect(review).to_contain_text("review before launch")
            for law in REVIEW_LAWS:
                playwright_sync.expect(review).to_contain_text(law)
            playwright_sync.expect(review).to_contain_text(
                "AI-reviewed (not formally proved \u2014 inspect assumed laws before running)")
            playwright_sync.expect(review).not_to_contain_text("Verified")
            card = page.locator(".planner-card", has=review)
            playwright_sync.expect(card.locator(".auto-pill")).to_have_text("AI-completed")
            playwright_sync.expect(card.locator("details.assumed-defaults summary")).to_contain_text("Assumed defaults (3)")
            playwright_sync.expect(card.get_by_role("button", name="Edit / Revise")).to_be_visible()
            playwright_sync.expect(card.get_by_role("button", name="Cancel", exact=True)).to_be_visible()
            approve = card.get_by_role("button", name="Approve Assumptions & Run")
            playwright_sync.expect(approve).to_be_enabled()
            page.wait_for_timeout(500)
            assert launches == [], "nothing launches before the assumptions are approved"
            assert page.locator(".run-card").count() == 0

            approve.click()
            playwright_sync.expect(page.locator(".run-card").first).to_be_visible(timeout=8000)
            launched = card.get_by_role("button", name="Launched")
            playwright_sync.expect(launched).to_be_disabled()
            playwright_sync.expect(approve).to_have_count(0)        # one launch only: the approval button is spent
            assert len([u for u in launches if u.endswith("/run")]) == 1, launches
            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_cancelling_the_review_launches_nothing(tmp_path: Path) -> None:
    server, thread, base_url = _server(tmp_path)
    planner_calls: list[dict] = []
    console_errors: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _install_common_guards(page, base_url, console_errors, [], [])
            _install_review_mock(page, planner_calls)
            _start_clarification(page, base_url)
            page.click(".auto-fill-btn")
            card = page.locator(".planner-card", has=page.locator(".law-review"))
            card.get_by_role("button", name="Cancel", exact=True).click()
            playwright_sync.expect(card).to_contain_text("nothing was launched")
            playwright_sync.expect(card.get_by_role("button", name="Approve Assumptions & Run")).to_be_disabled()
            assert page.locator(".run-card").count() == 0
            projects = page.evaluate("async () => (await (await fetch('/api/v1/projects')).json()).projects")
            assert projects == []
            assert console_errors == [], f"Console errors: {console_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
