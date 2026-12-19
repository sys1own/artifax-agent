"""Regression: a reconnecting / re-polling SSE stream never replays `Cycle N done` (the 13:27:22 log-replay storm).

Root cause locked here: `Cycle N done` frames came from SQLite with `eid=None`, were stamped `utc_now()` by the 1 s poll
tick and, on a resume with `Last-Event-ID`, the skipped journal lines left the projector context empty, so every reconnect
re-announced every closed cycle again (client could not dedupe an `eid=None` frame).
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from artifax_agent.service import ART, DB_NAME
from artifax_agent.storage.state_db import StateDB
from artifax_agent.web.config import WebConfig
from artifax_agent.web.event_bridge import stream_project_events
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace

PID = "storm-guard-01"
DONE_RE = re.compile(r"^Cycle (\d+) done")


def _cycle_ts(c: int) -> str:
    return f"2026-12-18T13:2{c}:00.000000Z"


def _build(tmp_path: Path):
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    ws = seed_workspace(cfg.projects_dir / PID, verdict=None, fsm_state="PROPOSE_WIRING")
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        with db.begin_immediate() as cur:
            run_id = cur.execute("SELECT run_id FROM runs").fetchone()[0]
            for c in range(3, 6):
                cur.execute("INSERT INTO cycles (run_id, cycle_id, phase, bottleneck_json, outcome, hypervolume, cost_usd) "
                            "VALUES (?,?,?,?,?,?,?)", (run_id, c, "MODEL_BUILD", "[]", "COMMITTED", 0.5, 0.01))
            for c in range(1, 6):
                cur.execute("UPDATE cycles SET completed_at_utc=? WHERE run_id=? AND cycle_id=?", (_cycle_ts(c), run_id, c))
            cur.execute("INSERT INTO cycles (run_id, cycle_id, phase, bottleneck_json) VALUES (?,?,?,?)",
                        (run_id, 6, "MODEL_BUILD", "[]"))      # cycle 6 in progress: no outcome yet
            cur.execute("UPDATE runs SET current_cycle=6 WHERE run_id=?", (run_id,))
    finally:
        db.close()
    lines = [{"ts": "2026-12-18T13:20:00.000000Z", "kind": "WEB_RUN_STARTED", "intent": "start"}]
    for c in range(1, 6):
        lines.append({"ts": "2026-12-18T13:20:01Z", "kind": "STATE", "state": "PROPOSE_HYPOTHESIS", "cycle": c})
        lines.append({"ts": "2026-12-18T13:20:02Z", "kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": c})
    lines.append({"ts": "2026-12-18T13:27:21.000000Z", "kind": "STATE", "state": "PROPOSE_WIRING", "cycle": 6})
    (ws / ART / "events.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    return app, len(lines)


async def _collect(app, *, last_event_id: int, seconds: float, once: bool = False) -> list[dict]:
    gen = stream_project_events(project_id=PID, store=app.state.store, run_manager=app.state.run_manager,
                                registry=app.state.stream_registry, last_event_id=last_event_id, poll_s=0.05, once=once)
    app.state.stream_registry.acquire(PID)
    out: list[dict] = []

    async def pump() -> None:
        async for chunk in gen:
            for ln in chunk.splitlines():
                if ln.startswith("data: "):
                    out.append(json.loads(ln[6:]))

    try:
        await asyncio.wait_for(pump(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    finally:
        await gen.aclose()
    return out


def _done(frames: list[dict]) -> list[dict]:
    return [f for f in frames if f["type"] == "log" and DONE_RE.match(f["data"]["text"])]


def test_closed_cycles_are_emitted_once_with_true_timestamps_and_stable_ids(tmp_path: Path) -> None:
    app, n_lines = _build(tmp_path)
    first = asyncio.run(_collect(app, last_event_id=0, seconds=2.6))
    done = _done(first)
    assert [DONE_RE.match(f["data"]["text"]).group(1) for f in done] == ["1", "2", "3", "4", "5"]   # once each, in order
    for f in done:
        c = f["data"]["cycle"]
        assert f["ts"] == _cycle_ts(c), "the cycle's recorded completion time, never the poll's now()"
        assert f["eid"] == f"cycle:{f['run_id']}:{c}:0", "a deterministic per-(run, cycle) identity"
    closed = [f for f in first if f["type"] == "cycle_update" and f["data"]["closed"]]
    assert sorted(f["data"]["cycle"] for f in closed) == [1, 2, 3, 4, 5]


def test_repeated_reconnects_with_last_event_id_never_replay_closed_cycles(tmp_path: Path) -> None:
    app, n_lines = _build(tmp_path)
    total_done = 0
    for _ in range(6):                       # six reconnects, each running several 1 s poll ticks
        frames = asyncio.run(_collect(app, last_event_id=n_lines, seconds=1.4))
        total_done += len(_done(frames))
        assert not [f for f in frames if f["type"] == "cycle_update" and f["data"]["closed"]]
    assert total_done == 0, "already-delivered cycle summaries are never re-announced after a resume"


def test_mid_stream_resume_delivers_only_undelivered_cycles_with_true_timestamps(tmp_path: Path) -> None:
    app, n_lines = _build(tmp_path)
    # the client saw the journal through cycle 3's last line (line 1 + 2 lines per cycle): `Cycle 3 done` is only announced
    # once cycle 4's first event shows up, so cycles 1-2 were delivered and 3-5 were not
    resumed = asyncio.run(_collect(app, last_event_id=1 + 2 * 3, seconds=1.6))
    cycles = [int(DONE_RE.match(f["data"]["text"]).group(1)) for f in _done(resumed)]
    assert cycles == [3, 4, 5], cycles
    for f in _done(resumed):
        assert f["ts"] == _cycle_ts(f["data"]["cycle"])


def test_resume_right_after_done_keeps_only_the_rest_of_that_milestone(tmp_path: Path) -> None:
    app, _ = _build(tmp_path)
    path = app.state.store.resolve_dir(PID) / ART / "events.jsonl"
    path.write_text("\n".join(path.read_text(encoding="utf-8").splitlines()[:-1]) + "\n", encoding="utf-8")
    url = f"/api/v1/projects/{PID}/stream?once=true"
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.get(url)
        frames = [block for block in response.text.split("\n\n") if block]
        done = next(block for block in frames if "Cycle 5 done" in block)
        resume = next(line[4:] for line in done.splitlines() if line.startswith("id: "))
        resumed = client.get(url, headers={"Last-Event-ID": resume})
        payloads = [json.loads(line[6:]) for line in resumed.text.splitlines() if line.startswith("data: ")]
        assert _done(payloads) == []
        assert [f["data"]["cycle"] for f in payloads if f["type"] == "cycle_update" and f["data"]["closed"]] == [5]
        closed = next(block for block in frames if '"closed":true' in block and '"cycle":5' in block)
        caught_up = next(line[4:] for line in closed.splitlines() if line.startswith("id: "))
        assert "Cycle 5 done" not in client.get(url, headers={"Last-Event-ID": caught_up}).text
