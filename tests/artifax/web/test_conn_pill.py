"""`#conn-pill` ("Reconnecting…") regression tests (real browser, 0 live tokens, 0 external requests).

Root causes locked here:
* `.pill { display: inline-flex }` overrode the user-agent `[hidden]` rule, so the pill was rendered permanently;
* the stream loop left the pill stranded on abort / exit and let a clean close before `run_terminal` re-enter at zero delay.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace
from .test_browser_smoke import _free_port, _launch_kwargs, _start_server

PID = "cryo-wall-a1b2"
TERMINAL = ('id: 1\ndata: ' + json.dumps({"event_version": "2.0", "eid": "e1", "type": "run_terminal", "ts": "2026-01-01T00:00:00Z",
                                         "data": {"status": "finished", "verdict": "GOAL_ACHIEVED_CERTIFIED"}}) + "\n\n")


class _Harness:
    def __init__(self, tmp_path: Path):
        port = _free_port()
        cfg = WebConfig(projects_dir=tmp_path / "projects", host="127.0.0.1", port=port, provider="test",
                        reasoning_model="fake-pro", fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
        seed_workspace(cfg.projects_dir / PID)
        app = create_app(cfg)
        app.state.rate_limits_enabled = False
        self.server, self.thread = _start_server(app, port)
        self.base = f"http://127.0.0.1:{port}"

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def _open(p, h: _Harness, stream_plan):
    """Open the page with `/stream` answered by `stream_plan(n)` (n = 1-based request count) and the project reported RUNNING."""
    browser = p.chromium.launch(**_launch_kwargs())
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    errors: list[str] = []
    external: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "503" not in m.text and "404" not in m.text
            and "Failed to load resource" not in m.text else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    calls = {"stream": 0}

    def on_stream(route):
        calls["stream"] += 1
        status, body = stream_plan(calls["stream"])
        route.fulfill(status=status, body=body, headers={"content-type": "text/event-stream; charset=utf-8"})

    def on_detail(route):
        resp = route.fetch()
        data = resp.json()
        data["status"] = "RUNNING"
        route.fulfill(response=resp, body=json.dumps(data), headers={**resp.headers, "content-type": "application/json"})

    def guard(route):
        if route.request.url.startswith((h.base, "data:", "blob:")):
            route.fallback()
        else:
            external.append(route.request.url)
            route.abort()

    page.route("**/*", guard)
    page.route(f"**/api/v1/projects/{PID}/stream", on_stream)
    page.route(f"**/api/v1/projects/{PID}", on_detail)
    return browser, page, calls, errors, external


def _tag(page) -> None:
    page.click("#rail-toggle")           # the rail starts collapsed
    page.locator(f'.pcard[data-project-id="{PID}"]').click()


@pytest.mark.browser
def test_idle_conn_pill_and_other_hidden_controls_are_not_rendered(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_page()
            errors: list[str] = []
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(h.base, wait_until="networkidle")
            assert page.evaluate("() => document.getElementById('conn-pill').hasAttribute('hidden')") is True
            playwright_sync.expect(page.locator("#conn-pill")).to_be_hidden()
            assert page.evaluate("() => getComputedStyle(document.getElementById('conn-pill')).display") == "none"
            # the whole class of bug: EVERY [hidden] element is display:none whatever its class says
            leaked = page.evaluate("""() => [...document.querySelectorAll('[hidden]')]
                .filter(el => getComputedStyle(el).display !== 'none').map(el => el.id || el.className)""")
            assert leaked == []
            for sel in ("#inspector", "#budget-popover", "#physics-popover", "#typeahead", "#tag-bar"):
                assert page.is_hidden(sel), sel
            assert errors == []
            browser.close()
    finally:
        h.close()


@pytest.mark.browser
def test_conn_pill_shows_while_the_stream_fails_and_hides_once_it_recovers(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        with playwright_sync.sync_playwright() as p:
            browser, page, calls, errors, external = _open(
                p, h, lambda n: (503, "") if n <= 2 else (200, TERMINAL))
            page.goto(h.base, wait_until="networkidle")
            _tag(page)
            playwright_sync.expect(page.locator("#conn-pill")).to_be_visible(timeout=5000)
            assert page.evaluate("() => getComputedStyle(document.getElementById('conn-pill')).display") != "none"
            playwright_sync.expect(page.locator("#conn-pill")).to_be_hidden(timeout=10000)
            page.wait_for_timeout(1500)
            assert calls["stream"] == 3, "a terminal run stops the loop: no further reconnects"
            assert external == [] and errors == []
            browser.close()
    finally:
        h.close()


@pytest.mark.browser
def test_conn_pill_is_cleared_when_the_stream_is_abandoned_during_backoff(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        with playwright_sync.sync_playwright() as p:
            browser, page, calls, errors, external = _open(
                p, h, lambda n: (503, "") if n <= 2 else (404, ""))      # then the project is gone: the loop must stop
            page.goto(h.base, wait_until="networkidle")
            _tag(page)
            playwright_sync.expect(page.locator("#conn-pill")).to_be_visible(timeout=5000)
            playwright_sync.expect(page.locator("#conn-pill")).to_be_hidden(timeout=10000)
            seen = calls["stream"]
            page.wait_for_timeout(1500)
            assert calls["stream"] == seen == 3, "no reconnect after the stream was abandoned"
            assert external == [] and errors == []
            browser.close()
    finally:
        h.close()


@pytest.mark.browser
def test_clean_close_before_terminal_backs_off_instead_of_spinning(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        with playwright_sync.sync_playwright() as p:
            browser, page, calls, errors, external = _open(
                p, h, lambda n: (200, ": keep-alive\n\n") if n <= 3 else (200, TERMINAL))
            page.goto(h.base, wait_until="networkidle")
            t0 = time.monotonic()
            _tag(page)
            page.wait_for_timeout(800)
            assert calls["stream"] <= 2, f"zero-delay reconnect spin: {calls['stream']} requests in 0.8 s"
            playwright_sync.expect(page.locator("#conn-pill")).to_be_visible()
            playwright_sync.expect(page.locator("#conn-pill")).to_be_hidden(timeout=12000)
            assert calls["stream"] == 4 and time.monotonic() - t0 >= 1.5, "bounded exponential backoff between attempts"
            assert external == [] and errors == []
            browser.close()
    finally:
        h.close()
