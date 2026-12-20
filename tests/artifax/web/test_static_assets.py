"""Static asset integrity, checksums, logo validation, zero external URLs, and Node JS unit tests."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = REPO_ROOT / "artifax_agent" / "static"
VENDOR_DIR = STATIC_DIR / "vendor"
ASSETS_DIR = STATIC_DIR / "assets"


def test_vendor_checksums_match_disk() -> None:
    cs_path = VENDOR_DIR / "CHECKSUMS.sha256"
    assert cs_path.is_file(), "vendor/CHECKSUMS.sha256 missing"
    assert (VENDOR_DIR / "LICENSES.md").is_file(), "vendor/LICENSES.md missing"
    lines = [ln.strip() for ln in cs_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 23, f"expected 23 vendored files (marked + katex js/css + 20 woff2), got {len(lines)}"
    for ln in lines:
        expected, rel = ln.split(None, 1)
        target = VENDOR_DIR / rel
        assert target.is_file(), f"missing vendored file: {rel}"
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        assert actual == expected, f"checksum mismatch for {rel}"


def test_katex_css_font_urls_resolve_locally() -> None:
    css = (VENDOR_DIR / "katex" / "katex.min.css").read_text(encoding="utf-8")
    urls = re.findall(r"url\(([^)]+)\)", css)
    assert urls, "expected font url() references in katex.min.css"
    for raw in urls:
        cleaned = raw.strip().strip("'\"")
        assert not cleaned.startswith(("http://", "https://", "//")), f"external url in katex.min.css: {cleaned}"
        if cleaned.startswith("fonts/") and cleaned.endswith(".woff2"):
            assert (VENDOR_DIR / "katex" / cleaned).is_file(), f"missing local katex font: {cleaned}"


def test_new_artifax_logo_and_favicon_present() -> None:
    logo = ASSETS_DIR / "logo.png"
    fav = ASSETS_DIR / "favicon.png"
    assert logo.is_file() and logo.stat().st_size > 1000
    assert fav.is_file() and fav.stat().st_size > 200
    # PNG magic header
    assert logo.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert fav.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'src="/static/assets/logo.png"' in html
    assert 'alt="Artifax"' in html
    assert 'href="/static/assets/favicon.png"' in html


def test_no_external_urls_in_spa_files() -> None:
    url_re = re.compile(r"(?:https?://|//)[A-Za-z0-9._-]")
    for name in ("index.html", "styles.css", "app.js"):
        text = (STATIC_DIR / name).read_text(encoding="utf-8")
        hits = url_re.findall(text)
        assert not hits, f"external URL found in {name}: {hits}"


def test_no_inline_script_style_or_event_handlers() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "<style" not in html.lower(), "inline <style> is forbidden by strict CSP"
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I), "inline <script> is forbidden by strict CSP"
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "inline on*= event handler is forbidden by strict CSP"
    assert "javascript:" not in html.lower(), "javascript: URL is forbidden"
    assert '<form id="composer" autocomplete="off" novalidate>' in html
    assert 'id="custom-usd" type="number" step="0.01"' in html


def test_project_chip_shows_the_tagged_id_and_truncates_long_text() -> None:
    app = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    assert "txt.textContent = '@project:' + state.taggedId;" in app
    assert "txt.title = p ? (p.display_name + ' · ' + p.status) : state.taggedId;" in app
    assert (".tag-chip-text" in css and "max-width: 240px" in css and "overflow: hidden" in css
            and "text-overflow: ellipsis" in css and "white-space: nowrap" in css)


def test_auto_complete_ui_contract_is_safe_and_accessible() -> None:
    app = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    assert "auto_complete: !!autoComplete" in app
    assert "Let AI decide all remaining unspecified details and start execution immediately" in app
    assert "li.textContent = item;" in app
    assert "details.className = 'assumed-defaults';" in app
    assert "autoBtn.textContent = 'Resolving specs…';" in app
    assert "autoBtn.textContent = 'Launching run…';" in app
    assert "innerHTML" not in app[app.index("function renderAutoCompletedPlan"):app.index("async function submitClarification")]
    assert ".auto-fill-btn" in css and ".clarify-status" in css and ".assumed-defaults" in css
    assert "@media (max-width: 900px)" in css


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_node_syntax_and_pure_js_unit_tests(tmp_path: Path) -> None:
    app_js = STATIC_DIR / "app.js"
    chk = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, chk.stderr

    test_script = tmp_path / "app.test.mjs"
    test_script.write_text(
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const app = require({str(app_js)!r});

test('sanitizeHtml neutralizes XSS and strips style attributes', () => {{
  const bad = '<p style="position:fixed;inset:0">ok</p><img src=x onerror=alert(1)><script>alert(2)</script><a href="javascript:alert(3)">x</a><a href="https://example.com">safe</a>';
  const out = app.sanitizeHtml(bad);
  assert.ok(!out.includes('script'));
  assert.ok(!out.includes('onerror'));
  assert.ok(!out.includes('style='));
  assert.ok(!out.includes('javascript:'));
  assert.ok(out.includes('rel="noopener noreferrer"'));
}});

test('texFallback formats math cleanly without raw TeX', () => {{
  const out = app.texFallback('\\\\frac{{\\\\Delta T}}{{d_1}} \\\\le 150');
  assert.ok(out.includes('Δ'));
  assert.ok(out.includes('≤'));
  assert.ok(!out.includes('\\\\frac'));
}});

test('renderMarkdown preserves currency and code fences while converting math', () => {{
  const out = app.renderMarkdown('Cost is $1.50 and $2.00. Code: `$x^2$`. Math: $x^2$.');
  assert.ok(out.includes('$1.50'));
  assert.ok(out.includes('math-fallback'));
}});

test('parseSseBuffer handles split chunks, CRLF, comments, and ids', () => {{
  const st = {{ buf: '' }};
  const a = app.parseSseBuffer(st, ': keep-alive 123\\r\\n\\r\\nevent: log\\r\\nid: 7\\r\\ndata: {{"a":1}}');
  assert.equal(a.length, 0);
  const b = app.parseSseBuffer(st, '\\r\\n\\r\\n');
  assert.equal(b.length, 1);
  assert.equal(b[0].event, 'log');
  assert.equal(b[0].id, '7');
  assert.equal(b[0].data, '{{"a":1}}');
}});

test('milestoneKey identifies Cycle-done frames and nextBackoff is bounded and escalating', () => {{
  const done = {{ type: 'log', run_id: 'r1', data: {{ tag: 'cycle_done:2', cycle: 2, text: 'Cycle 2 done · x · $0.01' }} }};
  assert.equal(app.milestoneKey(done), app.milestoneKey(JSON.parse(JSON.stringify(done))));
  assert.notEqual(app.milestoneKey(done), app.milestoneKey({{ ...done, run_id: 'r2' }}));
  assert.equal(app.milestoneKey({{ type: 'log', data: {{ tag: null, cycle: 2, text: 'hi' }} }}), null);
  assert.ok(app.milestoneKey({{ type: 'cycle_update', run_id: 'r1', data: {{ closed: true, cycle: 2, outcome: 'COMMITTED' }} }}));
  assert.equal(app.milestoneKey({{ type: 'cycle_update', run_id: 'r1', data: {{ closed: false, cycle: 2 }} }}), null);
  let b = 500;
  const seq = [];
  for (let i = 0; i < 8; i++) {{ b = app.nextBackoff(b, 100); seq.push(b); }}
  assert.deepEqual(seq, [1000, 2000, 4000, 8000, 8000, 8000, 8000, 8000]);
  assert.equal(app.nextBackoff(8000, 60000), 500);
}});

test('resolveAutoIntent and stripProjectTag follow spec D4', () => {{
  assert.equal(app.resolveAutoIntent('', 'BUDGET_CAPPED'), 'resume');
  assert.equal(app.resolveAutoIntent('why did it fail?', 'CERTIFIED_GOAL'), 'ask');
  assert.equal(app.resolveAutoIntent('/audit', 'CERTIFIED_GOAL'), 'ask');
  assert.equal(app.resolveAutoIntent('lower mass to 1 kg', 'CERTIFIED_GOAL'), 'iterate');
  assert.equal(app.stripProjectTag('@project:wing-spar-a1b2 lower mass'), 'lower mass');
}});

test('dedupeEid and isRunnablePrompt work', () => {{
  const s = new Set();
  assert.equal(app.dedupeEid(s, '10:0'), true);
  assert.equal(app.dedupeEid(s, '10:0'), false);
  assert.equal(app.isRunnablePrompt('request failed: 500'), false);
  assert.equal(app.isRunnablePrompt('Design a cryogenic wall'), true);
}});

test('formatClarificationAnswers preserves partial answers as plain text', () => {{
  const out = app.formatClarificationAnswers([{{ question: 'Width?', answer: '<b>0.1 m</b>' }}]);
  assert.ok(out.startsWith('Clarification answers:'));
  assert.ok(out.includes('- Width? <b>0.1 m</b>'));
}});
""",
        encoding="utf-8",
    )
    res = subprocess.run(["node", "--test", str(test_script)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
