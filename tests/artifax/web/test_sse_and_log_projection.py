"""Log projector whitelist, sentinel leak guard, and durable SSE Last-Event-ID replay tests."""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.service import ART, LEDGER_NAME
from artifax_agent.service.readonly import latest_run, open_db
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import utc_now
from artifax_agent.web.config import WebConfig
from artifax_agent.web.log_projector import ProjectorContext, project_event
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace

ALLOWED_SSE_TYPES = {"log", "cycle_update", "budget_update", "artifact_updated", "run_terminal", "error"}
SAFE_LOG_RE = re.compile(r"^[^\x00-\x08\x0b-\x1f\x7f]{1,240}$")


def test_log_projector_whitelists_known_events_and_drops_unknown() -> None:
    ctx = ProjectorContext(project_id="demo-1234", run_id="run_1")
    samples = [
        {"kind": "WEB_RUN_STARTED", "intent": "start", "ts": "2026-12-18T10:00:00Z"},
        {"kind": "WEB_PHASE", "phase": "init_lock_start", "ts": "2026-12-18T10:00:01Z"},
        {"kind": "WEB_PHASE", "phase": "init_lock_done", "n_objectives": 2, "n_design_variables": 3, "n_constraints": 1, "ts": "2026-12-18T10:00:02Z"},
        {"kind": "STATE", "state": "DIAGNOSE_SIM_BOTTLENECK", "cycle": 1, "ts": "2026-12-18T10:00:03Z"},
        {"kind": "CYCLE_BRIEF", "tokens": 1234, "cycle": 1, "ts": "2026-12-18T10:00:04Z"},
        {"kind": "STATE", "state": "PROPOSE_HYPOTHESIS", "cycle": 1, "ts": "2026-12-18T10:00:05Z"},
        {"kind": "TRANSLATION", "attempt": 2, "cycle": 1, "ts": "2026-12-18T10:00:06Z"},
        {"kind": "TRANSLATION_FAILED", "step": "PROPOSE", "error": "SECRET_SENTINEL", "cycle": 1, "ts": "2026-12-18T10:00:07Z"},
        {"kind": "PROPOSAL_BLOCKED", "code": "INHERITED_REFUTATION", "detail": "RAW_DETAIL", "cycle": 1, "ts": "2026-12-18T10:00:08Z"},
        {"kind": "TARGET_FORM_PROJECTED", "attempt": 1, "cycle": 1, "ts": "2026-12-18T10:00:09Z"},
        {"kind": "MODE_B_FALLBACK_MODE_A", "target": "T1", "cycle": 1, "ts": "2026-12-18T10:00:10Z"},
        {"kind": "CONSISTENCY_AUDIT", "l1_passed": True, "l3_passed": True, "l4_passed": True, "diff_parity_max_rel_err": 1e-6, "cycle": 1, "ts": "2026-12-18T10:00:11Z"},
        {"kind": "INFEASIBILITY_CERTIFICATE", "digest": "abcdef1234567890", "cycle": 1, "ts": "2026-12-18T10:00:12Z"},
        {"kind": "AUTO_FRONTIER_ESCALATION", "reason": "infeasible", "cycle": 1, "ts": "2026-12-18T10:00:13Z"},
        {"kind": "WEB_RUN_ENDED", "exit": "finished", "verdict": "GOAL_ACHIEVED_CERTIFIED", "cycles": 1, "spent_usd": 0.05, "ts": "2026-12-18T10:00:14Z"},
    ]
    for ev in samples:
        frames = project_event(ev, ctx)
        assert frames, f"expected frames for {ev['kind']}"
        for fr in frames:
            assert fr.event_type in ALLOWED_SSE_TYPES
            if fr.event_type == "log":
                assert SAFE_LOG_RE.match(fr.data["text"])

    # Unknown kind -> dropped completely
    assert project_event({"kind": "UNKNOWN_INTERNAL_DUMP", "raw": "LEAK"}, ctx) == []


def test_sentinel_never_leaks_through_projector() -> None:
    sentinels = [
        "SENTINEL_BRIEF_TEXT",
        "SENTINEL_REASONING_PROSE",
        "SENTINEL_CARGO_STDERR",
        "sk-SentinelKeyValue12345678901234",
    ]
    ctx = ProjectorContext(project_id="leak-test-01", run_id="run_leak")
    events = [
        {"kind": "CYCLE_BRIEF", "tokens": 500, "brief": sentinels[0], "cycle": 1, "ts": utc_now()},
        {"kind": "REASONING_ARTIFACT", "text": sentinels[1], "cycle": 1, "ts": utc_now()},
        {"kind": "TRANSLATION_FAILED", "error": sentinels[2] + " " + sentinels[3], "cycle": 1, "ts": utc_now()},
        {"kind": "PROPOSAL_BLOCKED", "code": "REFUTED", "detail": sentinels[0], "cycle": 1, "ts": utc_now()},
        {"kind": "WEB_ERROR", "code": "ERR", "message": "failed with " + sentinels[3], "ts": utc_now()},
    ]
    for ev in events:
        for fr in project_event(ev, ctx):
            blob = json.dumps(fr.data)
            for s in sentinels:
                assert s not in blob, f"sentinel {s} leaked in {fr}"


def test_init_lock_crash_displays_one_error_and_settled_budget_before_terminal(tmp_path: Path) -> None:
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pid = "init-lock-crash-01"
    ws = seed_workspace(cfg.projects_dir / pid, verdict=None, fsm_state="INIT_LOCK")
    db = open_db(ws, read_only=False)
    try:
        row = latest_run(db)
        gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), row["run_id"],
                             BudgetLimits.model_validate_json(row["budget_limits_json"]), PRICING_FIXTURE)
        rid = gov.reserve(scope="OUTER_AGENT", cycle_id=0, model_id="fake-flash", prompt_tokens_est=200,
                          max_output_tokens=1000, role="fast")
        gov.reconcile(rid, actual_input_tokens=200, actual_output_tokens=800, status="COMMITTED")
    finally:
        db.close()
    message = ("TranslationFailed: INIT_LOCK: L1_UNIT_DIMENSION_MISMATCH: constraint section_size: "
               "rhs_expr evaluates to m^4 but declared unit is m^3")
    events = [
        {"kind": "WEB_PHASE", "phase": "init_lock_start"},
        {"kind": "INIT_LOCK_TRANSLATION_RETRY", "attempt": 2, "cycle": 0},
        {"kind": "WEB_ERROR", "code": "WORKER_ERROR", "message": message},
        {"kind": "WEB_RUN_ENDED", "exit": "crashed", "reason": message},
    ]
    (ws / ART / "events.jsonl").write_text(
        "".join(json.dumps({"ts": utc_now(), **event}) + "\n" for event in events), encoding="utf-8",
    )
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8000") as client:
        response = client.get(f"/api/v1/projects/{pid}/stream?once=true")
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert [f["data"].get("text", f["data"].get("message")) for f in frames
            if f["type"] in {"log", "error"}].count(message) == 1
    assert any(f["data"].get("text") == "Reformatting model output (attempt 2)" for f in frames)
    i = next(i for i, frame in enumerate(frames) if frame["type"] == "run_terminal")
    assert frames[i - 1]["type"] == "budget_update"
    assert frames[i - 1]["data"]["pending_reserved_usd"] == 0.0
    assert frames[i - 1]["data"]["reserved_usd"] == 0.0
    assert frames[i - 1]["data"]["spent_usd"] == 0.00102


def test_post_run_tech_spec_settles_orphan_reservations_before_the_last_sse_budget_update(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from artifax_agent.service.lifecycle import _recover_post_run_reservations

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pid = "post-run-settlement-01"
    ws = seed_workspace(cfg.projects_dir / pid, verdict="STALLED_CIRCUIT_BREAKER", fsm_state="STALLED_CIRCUIT_BREAKER")
    db = open_db(ws, read_only=False)
    try:
        row = latest_run(db)
        gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), row["run_id"],
                             BudgetLimits.model_validate_json(row["budget_limits_json"]), PRICING_FIXTURE)
        reservation = gov.reserve(scope="OUTER_AGENT", cycle_id=2, model_id="fake-flash", prompt_tokens_est=100,
                                  max_output_tokens=100)
        assert gov.usage().pending_count == 1
        recovered = []
        _recover_post_run_reservations(SimpleNamespace(gov=gov), recovered.append)
        assert recovered and "CRASH_CHARGED" in recovered[0]
        status = db.query_one("SELECT status FROM budget_reservations WHERE reservation_id=?", (reservation,))
        assert status["status"] == "CRASH_CHARGED"
        assert gov.usage().pending_count == 0
        pending = db.query_one(
            "SELECT COALESCE(SUM(reserved_cost_usd),0) AS reserved FROM budget_reservations "
            "WHERE run_id=? AND status='PENDING'", (row["run_id"],))
        assert pending["reserved"] == 0.0
    finally:
        db.close()

    (ws / ART / "events.jsonl").write_text(
        json.dumps({"ts": utc_now(), "kind": "WEB_RUN_ENDED", "exit": "finished",
                    "verdict": "STALLED_CIRCUIT_BREAKER", "cycles": 2, "spent_usd": 0.0}) + "\n"
        + json.dumps({"ts": utc_now(), "kind": "TECH_SPEC_PROGRESS", "phase": "ready",
                      "text": "Technology specification ready"}) + "\n",
        encoding="utf-8",
    )
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8000") as client:
        response = client.get(f"/api/v1/projects/{pid}/stream?once=true")
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    spec_index = next(i for i, frame in enumerate(frames)
                      if frame["type"] == "log" and frame["data"].get("tag") == "tech_spec")
    budget_updates = [(i, frame) for i, frame in enumerate(frames) if frame["type"] == "budget_update"]
    assert budget_updates and budget_updates[-1][0] > spec_index
    settled = budget_updates[-1][1]["data"]
    assert settled["pending_reservations"] == 0
    assert settled["pending_reserved_usd"] == 0.0 and settled["reserved_usd"] == 0.0


def test_sse_durable_replay_and_last_event_id(tmp_path: Path) -> None:
    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
    )
    pid = "sse-replay-01"
    ws = seed_workspace(cfg.projects_dir / pid)
    ev_path = ws / ART / "events.jsonl"
    lines = [
        json.dumps({"ts": utc_now(), "kind": "WEB_RUN_STARTED", "intent": "start"}),
        json.dumps({"ts": utc_now(), "kind": "STATE", "state": "INIT", "cycle": 1}),
        json.dumps({"ts": utc_now(), "kind": "CYCLE_BRIEF", "tokens": 900, "cycle": 1}),
        json.dumps({"ts": utc_now(), "kind": "WEB_RUN_ENDED", "exit": "finished", "verdict": "GOAL_ACHIEVED_CERTIFIED", "cycles": 1, "spent_usd": 0.02}),
    ]
    ev_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # First app instance: full replay
    app1 = create_app(cfg)
    app1.state.rate_limits_enabled = False
    with TestClient(app1, base_url="http://127.0.0.1:8000") as c1:
        r1 = c1.get(f"/api/v1/projects/{pid}/stream?once=true")
        assert r1.status_code == 200
        assert "text/event-stream" in r1.headers["content-type"]
        assert r1.headers["x-accel-buffering"] == "no"
        frames1 = [json.loads(ln[6:]) for ln in r1.text.splitlines() if ln.startswith("data: ")]
        assert all(f["event_version"] == "2.0" and f["type"] in ALLOWED_SSE_TYPES for f in frames1)
        assert any(f["type"] == "run_terminal" for f in frames1)
        assert any(f["type"] == "budget_update" and f["eid"] is None for f in frames1)

    # Second app instance (simulated server restart) with Last-Event-ID: 2 -> replays only lines 3..4
    app2 = create_app(cfg)
    app2.state.rate_limits_enabled = False
    with TestClient(app2, base_url="http://127.0.0.1:8000") as c2:
        r2 = c2.get(f"/api/v1/projects/{pid}/stream?once=true", headers={"Last-Event-ID": "2"})
        assert r2.status_code == 200
        durable = [
            json.loads(ln[6:])
            for ln in r2.text.splitlines()
            if ln.startswith("data: ") and json.loads(ln[6:])["eid"] is not None
            and not json.loads(ln[6:])["eid"].startswith("cycle:")   # closed-cycle frames carry a per-(run, cycle) identity
        ]
        assert durable
        assert all(int(f["eid"].split(":")[0]) > 2 for f in durable)


def test_budget_projection_splits_substantive_cycles_from_untranslatable_retries(tmp_path: Path) -> None:
    from artifax_agent.web.event_bridge import _read_budget_and_cycles

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pid = "cycle-split-01"
    ws = seed_workspace(cfg.projects_dir / pid)
    db = open_db(ws, read_only=False)
    try:
        row = latest_run(db)
        ctx = json.loads(row["fsm_context_json"] or "{}")
        ctx["untranslatable_cycles"] = 4
        with db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET current_cycle=?, fsm_context_json=? WHERE run_id=?",
                        (8, json.dumps(ctx), row["run_id"]))
    finally:
        db.close()
    budget, _cycles, _units = _read_budget_and_cycles(ws)
    assert budget["cycles_used"] == 8
    assert budget["substantive_cycles_used"] == 4
    assert budget["retry_cycles_used"] == 4
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.get(f"/api/v1/projects/{pid}/stream?once=true")
    assert response.status_code == 200, response.text
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    cycle_frames = [f for f in frames if f["type"] == "cycle_update" and f["data"].get("closed")]
    assert cycle_frames
    assert all(f["data"]["substantive_cycles_used"] == 4 for f in cycle_frames)
    assert all(f["data"]["retry_cycles_used"] == 4 for f in cycle_frames)
    assert all(f["data"]["cycles_cap"] == 10 for f in cycle_frames)
