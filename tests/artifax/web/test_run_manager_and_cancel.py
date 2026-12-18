"""RunManager, RunLock stale-pid reclaim, cooperative pause/stop, WAL concurrent reads, and G3 INIT_LOCK re-entry."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.docs_writer.reporter import DocsReporter
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
from artifax_agent.schemas.task_spec import TaskSpec
from artifax_agent.service import ART, DB_NAME, LEDGER_NAME, LOCK_NAME
from artifax_agent.service.locking import CancelFlag, RunLock
from artifax_agent.service.readonly import audit_workspace, open_db
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import utc_now
from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, sample_task_draft, seed_workspace


def test_stale_run_lock_reclaim_vs_live_pid(tmp_path: Path) -> None:
    art = tmp_path / ART
    art.mkdir()
    lock_file = art / LOCK_NAME
    # Dead PID + old mtime -> reclaimed
    lock_file.write_text("99999999", encoding="utf-8")
    old = time.time() - 120.0
    os.utime(lock_file, (old, old))
    with RunLock(art, stale_age_s=30.0):
        assert lock_file.is_file()
    assert not lock_file.exists()

    # Live PID (current process) -> refused even if old
    lock_file.write_text(str(os.getpid()), encoding="utf-8")
    os.utime(lock_file, (old, old))
    try:
        with RunLock(art, stale_age_s=30.0):
            raise AssertionError("should not acquire lock held by live pid")
    except Exception as exc:
        assert "WORKSPACE_LOCKED" in str(exc)
    finally:
        lock_file.unlink(missing_ok=True)


def test_cooperative_pause_and_stop_and_wal_concurrent_reads(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class _SlowAgent:
        def __init__(self, gov: BudgetGovernor, cancel_check: Any) -> None:
            self.gov = gov
            self.cancel_check = cancel_check
            self.calls = 0

        def propose_hypothesis(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            entered.set()
            release.wait(timeout=5.0)
            if self.cancel_check and self.cancel_check() == "stop":
                raise BudgetExceededAbort("user_stop", 0.0, 0.0, "stopped by user (USER_STOP)")
            # Simulate clean reservation + reconciliation
            rid = self.gov.reserve(
                scope="OUTER_AGENT",
                cycle_id=1,
                model_id="fake-pro",
                prompt_tokens_est=100,
                max_output_tokens=50,
                role="reasoning",
            )
            self.gov.reconcile(rid, actual_input_tokens=80, actual_output_tokens=20, status="COMMITTED")
            from artifax_agent.control.llm_agent import TranslationFailed

            raise TranslationFailed("PROPOSE_HYPOTHESIS", "scripted step done")

    class _DummySeam:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("not called")

    def fake_assembler(ws: Path, db: Any, run_row: Any, **kw: Any):
        limits = BudgetLimits.model_validate_json(run_row["budget_limits_json"])
        gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), run_row["run_id"], limits, kw["pricing"])
        task = TaskSpec.model_validate_json(run_row["task_spec_json"])
        agent = _SlowAgent(gov, kw.get("cancel_check"))
        fsm = ArtifaxFSM(
            ws,
            db=db,
            governor=gov,
            task=task,
            run_id=run_row["run_id"],
            agent=agent,
            falsum=_DummySeam(),
            reporter=DocsReporter(ws, db, run_row["run_id"]),
            cancel_check=kw.get("cancel_check"),
        )
        return fsm, agent, gov

    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
        max_concurrent_runs=1,
    )
    app = create_app(cfg, assembler=fake_assembler)
    app.state.rate_limits_enabled = False

    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        p1 = c.post("/api/v1/projects", json={"display_name": "Pause Test"}).json()["project_id"]
        draft = sample_task_draft().model_dump(mode="json")
        r_start = c.post(
            f"/api/v1/projects/{p1}/run",
            json={"directive_mode": "task_spec_draft", "task_spec_draft": draft, "budget": {"preset": "quick"}},
        )
        assert r_start.status_code == 202
        assert entered.wait(timeout=5.0)

        # Concurrent run on same project -> 409 PROJECT_BUSY
        r_busy = c.post(
            f"/api/v1/projects/{p1}/run",
            json={"directive_mode": "task_spec_draft", "task_spec_draft": draft, "budget": {"preset": "quick"}},
        )
        assert r_busy.status_code == 409

        # WAL concurrent reads succeed while running
        for _ in range(15):
            rd = c.get(f"/api/v1/projects/{p1}")
            assert rd.status_code == 200
            assert rd.json()["status"] == "RUNNING"

        # Request cooperative pause
        rc = c.post(f"/api/v1/projects/{p1}/cancel", json={"mode": "pause"})
        assert rc.status_code == 202
        release.set()
        assert app.state.run_manager.wait_for(p1, timeout_s=10.0)

        # Zero PENDING reservations & audit passes
        ws = cfg.projects_dir / p1
        db = open_db(ws, read_only=True)
        try:
            pend = db.query_one("SELECT COUNT(*) AS n FROM budget_reservations WHERE status='PENDING'")["n"]
            assert pend == 0
        finally:
            db.close()
        assert audit_workspace(ws)["passed"] is True
        det = c.get(f"/api/v1/projects/{p1}").json()
        assert det["status"] == "PAUSED"

        # Cancel on idle -> 409 NOT_RUNNING
        rc_idle = c.post(f"/api/v1/projects/{p1}/cancel", json={"mode": "pause"})
        assert rc_idle.status_code == 409
        assert rc_idle.json()["detail"]["code"] == "NOT_RUNNING"

        # Now resume and test cooperative STOP -> BUDGET_EXHAUSTED_CHECKPOINTED with USER_STOP
        entered.clear()
        release.clear()
        r_res = c.post(f"/api/v1/projects/{p1}/resume", json={"intent": "resume"})
        assert r_res.status_code == 202
        assert entered.wait(timeout=5.0)
        assert c.post(f"/api/v1/projects/{p1}/cancel", json={"mode": "stop"}).status_code == 202
        release.set()
        assert app.state.run_manager.wait_for(p1, timeout_s=10.0)
        det2 = c.get(f"/api/v1/projects/{p1}").json()
        assert det2["status"] == "BUDGET_CAPPED"
        assert "USER_STOP" in (det2["run"]["reason"] or "")
        assert audit_workspace(ws)["passed"] is True


def test_init_interrupted_status_and_g3_reentry(web_cfg: WebConfig, client: TestClient) -> None:
    pid = "init-interrupted-1234"
    ws = web_cfg.projects_dir / pid
    art = ws / ART
    art.mkdir(parents=True)
    db = open_db(ws, read_only=False)
    try:
        with db.begin_immediate() as cur:
            cur.execute(
                "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                ("run_prov1", "0" * 64, "{}", BudgetLimits().model_dump_json(), "INIT_LOCK", utc_now(), utc_now()),
            )
    finally:
        db.close()
    det = client.get(f"/api/v1/projects/{pid}").json()
    assert det["status"] == "INIT_INTERRUPTED"
    assert det["allowed_intents"] == ["start"]
