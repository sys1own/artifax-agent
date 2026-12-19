"""v1.4 M1 + v1.5 stuck-DRAFT guard: real-browser regression tests (0 live tokens).

M1: clicking Audit then Pareto while the Audit response is slower must leave the Pareto tab selected WITH the Pareto body
(live repro 6/6 before the monotonic `inspectorLoadSeq` token). An ASGI wrapper delays only `/audit` by 1.2 s.

DRAFT: `POST /projects` followed by a failing `POST /run` used to leave an orphaned "Not started" project and lose the
user's directive. The page must roll the unstarted project back and put the directive back in the composer.
"""
from __future__ import annotations

import asyncio
import json
import socket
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


class _DelayAudit:
    """Pure ASGI wrapper: `/api/v1/projects/<id>/audit` answers 1.2 s late, everything else is untouched."""

    def __init__(self, app, delay_s: float = 1.2):
        self.app, self.delay_s = app, delay_s

    def __getattr__(self, name):
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].endswith("/audit"):
            await asyncio.sleep(self.delay_s)
        await self.app(scope, receive, send)


def _cfg(tmp_path: Path, port: int) -> WebConfig:
    return WebConfig(projects_dir=tmp_path / "projects", host="127.0.0.1", port=port, provider="test",
                     reasoning_model="fake-pro", fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")


@pytest.mark.browser
def test_inspector_tab_race_audit_then_pareto_keeps_the_pareto_body(tmp_path: Path) -> None:
    port = _free_port()
    cfg = _cfg(tmp_path, port)
    pid = "cryo-wall-a1b2"
    seed_workspace(cfg.projects_dir / pid, with_katex_dossier=True)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(_DelayAudit(app), port)
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
            page.click("#rail-toggle")
            page.locator(f'.pcard[data-project-id="{pid}"] button', has_text="Inspect").click()
            page.wait_for_selector("#insp-body .katex")
            for _ in range(3):  # the order Audit -> Pareto must never leave the Audit body under the Pareto tab
                page.click("#tab-audit")
                page.click("#tab-pareto")
                page.wait_for_timeout(2000)
                assert page.get_attribute("#tab-pareto", "aria-selected") == "true"
                body = page.locator("#insp-body").inner_text()
                assert "BLAKE3 Integrity Verified" not in body and "Integrity Check" not in body, body[:200]
                page.click("#tab-dossier")
                page.wait_for_selector("#insp-body .katex")
            page.click("#tab-audit")
            page.wait_for_selector("#insp-body .badge.ok", timeout=8000)  # the slow tab still renders when it is current
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_failed_run_start_rolls_back_the_draft_project_and_restores_the_directive(tmp_path: Path) -> None:
    port = _free_port()
    cfg = _cfg(tmp_path, port)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(app, port)
    base = f"http://127.0.0.1:{port}"
    goal = "Design a two layer cryogenic insulation wall that minimizes heat flux and total thickness."
    seen: dict[str, list[str]] = {"run": [], "delete": []}
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_page()

            def _run_fails(route):
                seen["run"].append(route.request.method)
                route.fulfill(status=409, content_type="application/json", body=json.dumps(
                    {"detail": {"code": "PREFLIGHT_BLOCKED", "message": "preflight blocked (test)"}}))

            page.route("**/api/v1/projects/*/run", _run_fails)
            page.on("request", lambda r: seen["delete"].append(r.url) if r.method == "DELETE" else None)
            page.goto(base, wait_until="networkidle")
            page.fill("#directive", goal)
            page.click("#send")
            try:
                page.wait_for_selector("text=nothing was run", timeout=8000)
            except Exception:
                raise AssertionError(page.locator("#feed").inner_text()[-600:] + str(seen))
            assert seen["run"] == ["POST"], "a 409 is final: no blind retry"
            assert len(seen["delete"]) == 1, "the unstarted project is rolled back"
            assert page.input_value("#directive") == goal, "the user's directive survives the failure"
            listing = page.evaluate("async () => (await (await fetch('/api/v1/projects')).json()).projects")
            assert [q for q in listing if q["status"] == "DRAFT"] == [], listing
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
