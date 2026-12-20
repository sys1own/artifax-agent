"""Playwright real-browser offline smoke test (0 live tokens, 0 external requests, strict CSP check)."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")


def _launch_kwargs() -> dict:
    """Optional pre-installed Chromium (ARTIFAX_CHROMIUM) for hosts whose Playwright revision has no downloaded browser."""
    import os

    exe = os.environ.get("ARTIFAX_CHROMIUM")
    if not exe:
        import shutil

        exe = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    return {"headless": True, **({"executable_path": exe, "args": ["--no-sandbox"]} if exe else {})}

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_server(app, port: int):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn failed to start"
    return server, t


@pytest.mark.browser
def test_offline_browser_smoke_all_features(tmp_path: Path) -> None:
    port = _free_port()
    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        host="127.0.0.1",
        port=port,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
    )
    cert_pid = "cryo-wall-a1b2"
    cap_pid = "cryo-capped-c3d4"
    seed_workspace(cfg.projects_dir / cert_pid, with_katex_dossier=True)
    seed_workspace(
        cfg.projects_dir / cap_pid,
        verdict="BUDGET_EXHAUSTED_CHECKPOINTED",
        fsm_state="BUDGET_EXHAUSTED_CHECKPOINTED",
    )
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server, thread = _start_server(app, port)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            console_errors: list[str] = []
            page_errors: list[str] = []
            external_requests: list[str] = []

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
            page.goto(base_url, wait_until="networkidle")

            # 1. Title, vendored libs, new Artifax logo visual integrity
            assert page.title() == "Artifax"
            assert page.evaluate("() => Boolean(window.katex && window.marked)") is True
            logo_ok = page.evaluate(
                "() => { const img = document.getElementById('brand-logo'); "
                "return Boolean(img && img.complete && img.naturalWidth > 0 && img.naturalHeight > 0); }"
            )
            assert logo_ok is True, "brand-logo failed to load"

            # 2. Rail starts collapsed -> expand -> persists across reload -> overlay at 800px
            assert page.get_attribute("body", "data-rail") == "collapsed"
            assert page.get_attribute("#rail-toggle", "aria-expanded") == "false"
            page.click("#rail-toggle")
            assert page.get_attribute("body", "data-rail") == "expanded"
            assert page.get_attribute("#rail-toggle", "aria-expanded") == "true"
            page.reload(wait_until="networkidle")
            assert page.get_attribute("body", "data-rail") == "expanded"

            # 3. Click-to-tag capped project -> Auto -> Resume / Iterate / Ask -> untag
            cap_card = page.locator(f'.pcard[data-project-id="{cap_pid}"]')
            cap_card.click()
            assert page.evaluate("() => sessionStorage.getItem('artifax.tag')") == cap_pid
            assert "Auto → Resume" in page.locator('.intent-btn[data-intent="auto"]').inner_text()

            page.fill("#directive", "Lower mass cap to 1.0 kg")
            assert "Auto → Iterate" in page.locator('.intent-btn[data-intent="auto"]').inner_text()

            page.fill("#directive", "Why did it stop?")
            assert "Auto → Ask" in page.locator('.intent-btn[data-intent="auto"]').inner_text()

            page.click("#tag-chip button")
            assert page.evaluate("() => sessionStorage.getItem('artifax.tag')") is None
            assert "New project" in page.locator("#context-note").inner_text()

            # 4. Inspector on certified project: KaTeX renders, XSS inert, Audit passes
            cert_card = page.locator(f'.pcard[data-project-id="{cert_pid}"]')
            cert_card.locator("button", has_text="Inspect").click()
            page.wait_for_selector("#inspector:not([hidden])")
            page.wait_for_selector("#insp-body .katex")
            assert page.evaluate("() => window.__xss === undefined") is True

            page.click("#tab-progress")
            page.wait_for_selector("#insp-body .md")

            page.click("#tab-audit")
            page.wait_for_selector("#insp-body .badge.ok")
            assert "BLAKE3 Integrity Verified" in page.locator("#insp-body").inner_text()

            # Close inspector with Escape
            page.keyboard.press("Escape")
            assert page.is_hidden("#inspector")

            # 5. Responsive overlay check at 800px
            page.set_viewport_size({"width": 800, "height": 700})
            pos = page.evaluate("() => getComputedStyle(document.getElementById('rail')).position")
            assert pos == "absolute"

            assert external_requests == [], f"External requests attempted: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.browser
def test_offline_browser_missing_key_banner_disables_send(tmp_path: Path) -> None:
    port = _free_port()
    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        host="127.0.0.1",
        port=port,
        provider=None,
        pricing={},
        runner="thread",
    )
    app = create_app(cfg)
    server, thread = _start_server(app, port)
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**_launch_kwargs())
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
            assert page.locator("#banners .banner").count() >= 1
            assert page.is_disabled("#send") is True
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
