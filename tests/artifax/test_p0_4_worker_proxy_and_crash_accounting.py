"""v1.2 P0-4 / P2-5 / P2-7 regression: the worker keeps the network/TLS environment it needs (proxy variables) and strips
everything else; a request that never left the host is billed 0 and retried with bounded backoff; a crashed worker is
FAILED (resumable), never 'Paused', and `WEB_RUN_ENDED.spent_usd` equals the reconciled ledger; an active run answers
409 PROJECT_BUSY before any intent check."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from artifax_agent.governance import provider_errors as pe
from artifax_agent.governance.budget_governor import ledger_spend
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.service import ART, LEDGER_NAME
from artifax_agent.service.readonly import audit_workspace, open_db
from artifax_agent.web.config import WebConfig
from artifax_agent.web.run_manager import _sanitized_worker_env
from artifax_agent.web.server import create_app
from tests.artifax.helpers import MOCK_PRICING, make_governor
from tests.artifax.web.conftest import PRICING_FIXTURE, sample_task_draft


def test_worker_env_preserves_proxy_and_ca_variables_and_strips_unrelated_secrets(monkeypatch):
    keep = {"HTTPS_PROXY": "http://proxy.invalid:3128", "HTTP_PROXY": "http://proxy.invalid:3128",
            "NO_PROXY": "localhost,127.0.0.1", "ALL_PROXY": "socks5://proxy.invalid:1080",
            "https_proxy": "http://proxy.invalid:3128", "http_proxy": "http://proxy.invalid:3128",
            "no_proxy": "localhost,127.0.0.1", "all_proxy": "socks5://proxy.invalid:1080",
            "SSL_CERT_FILE": "/etc/ssl/ca.pem", "REQUESTS_CA_BUNDLE": "/etc/ssl/ca.pem", "CURL_CA_BUNDLE": "/etc/ssl/ca.pem"}
    drop = {"GITHUB_TOKEN": "ghp_" + "x" * 30, "AWS_SECRET_ACCESS_KEY": "y" * 20, "SLACK_BOT_TOKEN": "z" * 20}
    for k, v in {**keep, **drop}.items():
        monkeypatch.setenv(k, v)
    env = _sanitized_worker_env()
    folded = {k.upper(): v for k, v in env.items()}  # Windows environment names are case-insensitive (stored upper-case)
    for k, v in keep.items():
        assert (folded.get(k.upper()) if sys.platform == "win32" else env.get(k)) == v, k
    for k in drop:
        assert k not in env, k


def test_unsent_connection_errors_are_classified_apart_from_ambiguous_ones():
    assert pe.is_unsent_connection_error(httpx.ConnectError("[Errno 111] Connection refused"))
    assert pe.is_unsent_connection_text("APIConnectionError: Connection error.")
    assert pe.is_unsent_connection_text("ProxyError: tunnel connection failed")
    assert not pe.is_unsent_connection_error(httpx.ReadTimeout("read timed out"))      # bytes may have been received
    assert not pe.is_unsent_connection_text("HTTP 503 Service Unavailable")             # the provider answered: billable
    assert not pe.is_unsent_connection_text("RemoteProtocolError: peer closed connection")
    assert not pe.is_unsent_connection_text("model returned invalid JSON")


def test_retry_unsent_backs_off_exponentially_refunds_each_failure_and_is_bounded(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(pe, "sleep", slept.append)
    calls = {"n": 0}
    refunds: list[str] = []

    def always_refused():
        calls["n"] += 1
        raise httpx.ConnectError("Connection refused")

    with pytest.raises(httpx.ConnectError):
        pe.retry_unsent(always_refused, on_failure=lambda e: refunds.append(str(e)))
    assert calls["n"] == pe.MAX_CONNECTION_RETRIES + 1 and len(refunds) == calls["n"]
    assert slept == [pe.backoff_seconds(i) for i in range(pe.MAX_CONNECTION_RETRIES)]
    assert slept == sorted(slept) and slept[0] < slept[-1]

    flaky = iter([httpx.ConnectError("Connection refused"), "ok"])

    def second_time_lucky():
        v = next(flaky)
        if isinstance(v, Exception):
            raise v
        return v

    assert pe.retry_unsent(second_time_lucky, on_failure=lambda e: None) == "ok"

    def ambiguous():
        raise httpx.ReadTimeout("read timed out")

    with pytest.raises(httpx.ReadTimeout):   # never retried (and never refunded): the request may have been processed
        pe.retry_unsent(ambiguous, on_failure=lambda e: pytest.fail("ambiguous errors are not refunded"))


def test_unsent_provider_error_reconciles_to_zero_dollars_and_the_ledger_stays_conserved(tmp_path):
    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=1.0, max_cycles=3), pricing=MOCK_PRICING)
    rid = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-pro", prompt_tokens_est=2000, max_output_tokens=500,
                      role="reasoning")
    # the embedded client reconciles every failed wire request as PROVIDER_ERROR at the prompt estimate
    gov.reconcile(rid, actual_input_tokens=2000, actual_output_tokens=0, status="PROVIDER_ERROR")
    assert gov.refund_unsent([rid]) == 1
    row = gov.db.query_one("SELECT status, actual_in, actual_out, actual_cost_usd FROM budget_reservations "
                           "WHERE reservation_id=?", (rid,))
    assert row["status"] == "PROVIDER_ERROR" and row["actual_in"] == 0 and row["actual_cost_usd"] == 0.0
    spent = ledger_spend(tmp_path / ART / LEDGER_NAME)
    assert spent["usd"] == 0.0
    assert gov.refund_unsent([rid]) == 0                       # idempotent
    # a real committed call is untouched by the refund machinery
    r2 = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-pro", prompt_tokens_est=1000, max_output_tokens=200,
                     role="reasoning")
    gov.reconcile(r2, actual_input_tokens=900, actual_output_tokens=100, status="COMMITTED")
    assert gov.refund_unsent([r2]) == 0
    assert ledger_spend(tmp_path / ART / LEDGER_NAME)["usd"] > 0.0


# --------------------------------------------------------------------------------- web: FAILED and PROJECT_BUSY
def _cfg(tmp_path: Path) -> WebConfig:
    return WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                     fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread", max_concurrent_runs=2)


def _start(c: TestClient) -> tuple[str, dict[str, Any]]:
    pid = c.post("/api/v1/projects", json={"display_name": "crash test"}).json()["project_id"]
    draft = sample_task_draft().model_dump(mode="json")
    r = c.post(f"/api/v1/projects/{pid}/run",
               json={"directive_mode": "task_spec_draft", "task_spec_draft": draft, "budget": {"preset": "quick"}})
    assert r.status_code == 202, r.text
    return pid, draft


def test_a_crashed_worker_is_failed_not_paused_and_its_spend_is_reconciled(tmp_path):
    def exploding_assembler(ws, db, run_row, **kw):
        limits = BudgetLimits.model_validate_json(run_row["budget_limits_json"])
        from artifax_agent.governance.budget_governor import BudgetGovernor
        from artifax_agent.storage.billing_ledger import BillingLedger

        gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), run_row["run_id"], limits, kw["pricing"])
        rid = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="fake-pro", prompt_tokens_est=100,
                          max_output_tokens=50, role="reasoning")
        gov.reconcile(rid, actual_input_tokens=80, actual_output_tokens=20, status="COMMITTED")
        raise RuntimeError("worker died after one billed call")

    cfg = _cfg(tmp_path)
    app = create_app(cfg, assembler=exploding_assembler)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        pid, _ = _start(c)
        assert app.state.run_manager.wait_for(pid, timeout_s=15.0)
        det = c.get(f"/api/v1/projects/{pid}").json()
        assert det["status"] == "FAILED" and "resume" in det["allowed_intents"]
        assert det["status"] != "PAUSED"
        ws = cfg.projects_dir / pid
        ended = [json.loads(ln) for ln in (ws / ART / "events.jsonl").read_text(encoding="utf-8").splitlines()
                 if '"WEB_RUN_ENDED"' in ln]
        assert ended and ended[-1]["exit"] == "crashed"
        spent = ledger_spend(ws / ART / LEDGER_NAME)["usd"]
        assert spent > 0 and ended[-1]["spent_usd"] == pytest.approx(spent, abs=1e-6)   # P2-5: not a hardcoded 0.0
        assert audit_workspace(ws)["checks"]["billing_ledger_matches_sqlite"] is True
        db = open_db(ws, read_only=True)
        try:
            assert db.query_one("SELECT COUNT(*) AS n FROM budget_reservations WHERE status='PENDING'")["n"] == 0
        finally:
            db.close()


def test_active_run_answers_project_busy_on_run_resume_and_revisions_before_any_intent_check(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def blocking_assembler(ws, db, run_row, **kw):
        entered.set()
        release.wait(timeout=10.0)
        raise RuntimeError("released")

    cfg = _cfg(tmp_path)
    app = create_app(cfg, assembler=blocking_assembler)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        pid, draft = _start(c)
        assert entered.wait(timeout=10.0)
        body = {"directive_mode": "task_spec_draft", "task_spec_draft": draft, "budget": {"preset": "quick"}}
        for url, payload in ((f"/api/v1/projects/{pid}/run", body),
                             (f"/api/v1/projects/{pid}/resume", {"intent": "resume"}),
                             (f"/api/v1/projects/{pid}/revisions", {**body, "directive": "tighten", "intent": "iterate"})):
            r = c.post(url, json=payload)
            assert r.status_code == 409, (url, r.text)
            assert r.json()["detail"]["code"] == "PROJECT_BUSY", (url, r.json())
        release.set()
        assert app.state.run_manager.wait_for(pid, timeout_s=15.0)
