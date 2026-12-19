"""Browser regression for the log-replay storm: duplicate `Cycle N done` frames render once, EOFs back off (0 live tokens)."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from .test_conn_pill import PID, TERMINAL, _Harness, _open, _tag


def _frame(kind: str, data: dict, *, eid: str | None, run: str = "run_x", ts: str = "2026-12-18T13:27:22Z") -> str:
    body = {"event_version": "2.0", "type": kind, "project_id": PID, "run_id": run, "eid": eid, "ts": ts, "data": data}
    return f"event: {kind}\ndata: {json.dumps(body)}\n\n"


def _done_block() -> str:
    """The observed 5-line block, as the old server sent it on every reconnect: eid null, re-stamped timestamps."""
    out = ""
    for c in range(1, 6):
        out += _frame("log", {"level": "info", "phase": "evaluate", "cycle": c, "text": f"Cycle {c} done · model updated · $0.01",
                               "count": 1, "tag": f"cycle_done:{c}"}, eid=None)
    return out


@pytest.mark.browser
def test_duplicate_cycle_done_blocks_render_once_and_eof_reconnects_back_off(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        with playwright_sync.sync_playwright() as p:
            browser, page, calls, errors, external = _open(
                p, h, lambda n: (200, _done_block()) if n <= 4 else (200, _done_block() + TERMINAL))
            page.goto(h.base, wait_until="networkidle")
            t0 = time.monotonic()
            _tag(page)
            page.wait_for_timeout(700)
            assert calls["stream"] <= 2, f"tight reconnect loop: {calls['stream']} fetches in 0.7 s"
            playwright_sync.expect(page.locator(".line", has_text="Cycle 5 done")).to_have_count(1, timeout=3000)
            # the 5th stream carries the terminal frame; 500 + 1000 + 2000 + 4000 ms of escalating backoff precede it
            page.wait_for_function("() => /GOAL_ACHIEVED_CERTIFIED/.test(document.body.innerText)", timeout=20000)
            assert calls["stream"] == 5 and time.monotonic() - t0 >= 6.0, "bounded exponential backoff, no zero-delay spin"
            for c in range(1, 6):
                assert page.locator(".line", has_text=f"Cycle {c} done").count() == 1, f"Cycle {c} done rendered more than once"
            assert external == [] and errors == []
            browser.close()
    finally:
        h.close()
