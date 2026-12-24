"""Real browser: `/probe` on an infeasible point names each violated constraint (simulate route mocked, zero LLM)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402

from .test_browser_smoke import _launch_kwargs  # noqa: E402
from .test_followup_ui_playwright import _boot_server, _guard, _tag_parent  # noqa: E402

pytestmark = pytest.mark.browser

_SIM = {"ok": True, "eval_status": "CertifiedInDomain", "objectives": {"min_q": 334.5}, "fidelity": "rust",
        "badge": "STD", "conditional_shbt": False, "point": {"d_1": 0.01, "d_2": 0.01}, "defaulted": ["d_2"],
        "constraints": [
            {"id": "c_flux", "metric": "q_flux", "comparator": "<=", "value": 486.1234567, "rhs": 150.0,
             "margin": -336.12, "passed": False, "unit": "W/m^2"},
            {"id": "c_size", "metric": "d_tot", "comparator": "<=", "value": 0.02, "rhs": 1.0, "margin": 0.98,
             "passed": True, "unit": "m"}]}


def test_probe_names_the_violated_constraint(tmp_path: Path) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)
            page.route("**/api/v1/projects/cryo-parent/simulate", lambda r: r.fulfill(
                status=200, content_type="application/json", body=json.dumps(_SIM)))
            _tag_parent(page, base_url)
            page.fill("#directive", "/probe d_1=0.01")
            page.click("#send")
            feed = page.locator("#feed")
            expect(feed).to_contain_text("FAIL: 1 of 2 constraints violated.", timeout=5000)
            expect(feed).to_contain_text("violated c_flux: q_flux = 486.123 W/m^2, required <= 150 W/m^2")
            expect(feed).not_to_contain_text("violated c_size")
            browser.close()
        assert not console_errors and not page_errors and not ext_reqs
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_a_typed_project_mention_goes_to_that_project_and_never_starts_a_new_one(tmp_path: Path) -> None:
    server, thread, base_url = _boot_server(tmp_path)
    console_errors: list[str] = []
    page_errors: list[str] = []
    ext_reqs: list[str] = []
    posts: list[str] = []
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
            _guard(page, base_url, console_errors, page_errors, ext_reqs)
            page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
            page.route("**/api/v1/projects/cryo-parent/simulate", lambda r: r.fulfill(
                status=200, content_type="application/json", body=json.dumps(_SIM)))
            page.goto(base_url + "/")
            expect(page.locator("#project-list li").first).to_be_attached(timeout=5000)
            page.fill("#directive", "@project:no-such-project widen d_1")
            page.click("#send")
            expect(page.locator("#feed")).to_contain_text("No project called no-such-project", timeout=5000)
            assert not posts
            page.fill("#directive", "@project:cryo-parent /probe d_1=0.01")
            page.click("#send")
            expect(page.locator("#feed")).to_contain_text("FAIL: 1 of 2 constraints violated.", timeout=5000)
            expect(page.locator("#tag-chip")).to_contain_text("@project:cryo-parent")
            assert posts == [base_url + "/api/v1/projects/cryo-parent/simulate"]
            browser.close()
        assert not console_errors and not page_errors and not ext_reqs
    finally:
        server.should_exit = True
        thread.join(timeout=10)
