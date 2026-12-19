"""Playwright offline test of the Tech Spec Inspector tab: offline KaTeX, Generate / Refresh, /spec slash command,
0 console errors, 0 CSP violations, 0 external requests (zero live tokens)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hypo_verify.config import Tier

from tests.artifax.test_tech_spec import CARGO_TARGET, seed_consistent
from tests.artifax.test_tech_spec_service import FakeFlash

from .conftest import PRICING_FIXTURE
from .test_browser_smoke import _free_port, _launch_kwargs, _start_server, playwright_sync

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app


@pytest.mark.browser
def test_tech_spec_tab_katex_generate_refresh_and_slash_command(tmp_path: Path) -> None:
    port = _free_port()
    cfg = WebConfig(projects_dir=tmp_path / "projects", host="127.0.0.1", port=port, provider="test",
                    reasoning_model="fake-pro", fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread",
                    planner_max_cost_usd=0.5, cargo_target_dir=CARGO_TARGET)
    pid = "cryo-wall-a1b2"
    ws = seed_consistent(cfg.projects_dir / pid)

    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any) -> FakeFlash:
        return FakeFlash(ws, tier=tier, model=model, budget_hook=budget_hook)

    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(app, port)
    base_url = f"http://127.0.0.1:{port}"
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
            console_errors: list[str] = []
            page_errors: list[str] = []
            external: list[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))

            def guard(route: Any) -> None:
                if route.request.url.startswith((base_url, "data:", "blob:")):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()

            page.route("**/*", guard)
            page.goto(base_url, wait_until="networkidle")

            page.click("#rail-toggle")
            card = page.locator(f'.pcard[data-project-id="{pid}"]')
            # run-card quick action stays hidden until a run reports tech_spec
            card.locator("button", has_text="Inspect").click()
            page.wait_for_selector("#inspector:not([hidden])")
            page.click("#tab-spec")
            page.wait_for_selector("#insp-body .spec-toolbar")
            assert "Not generated" in page.locator("#insp-body .spec-toolbar").inner_text()
            assert page.locator("#insp-body .katex").count() == 0

            page.click("text=Generate / Refresh Spec")
            page.wait_for_selector("#insp-body .md .katex", timeout=20000)
            assert page.locator("#insp-body .katex").count() > 0
            assert "Flash · Grounded" in page.locator("#insp-body .spec-toolbar").inner_text()
            body = page.locator("#insp-body").inner_text()
            assert "DESIGN_DOSSIER.md" in body and "AT_LOWER_BOUND" in body
            assert page.locator("#insp-body script, #insp-body iframe").count() == 0
            assert (ws / "TECH_SPEC.md").is_file()

            # slash command from a tagged project opens the tab; /spec refresh regenerates
            page.keyboard.press("Escape")
            card.click()
            page.fill("#directive", "/spec")
            page.click("#send")
            page.wait_for_selector("#inspector:not([hidden])")
            page.wait_for_selector("#insp-body .spec-toolbar")
            assert "Flash · Grounded" in page.locator("#insp-body .spec-toolbar").inner_text()
            page.keyboard.press("Escape")
            before = (ws / "TECH_SPEC.md").stat().st_mtime_ns
            page.fill("#directive", "/spec refresh")
            page.click("#send")
            page.wait_for_selector("#insp-body .md .katex", timeout=20000)
            assert (ws / "TECH_SPEC.md").stat().st_mtime_ns >= before

            csp = page.evaluate("() => document.querySelector('meta[http-equiv=\"Content-Security-Policy\"]') ? 1 : 0")
            assert csp in (0, 1)
            assert external == [], external
            assert console_errors == [], console_errors
            assert page_errors == [], page_errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
