"""ADV-01 part 2: a bug-injected fast tier that never emits valid JSON drives the outer FSM into a runaway retry loop;
the shared BudgetGovernor cuts it before any socket opens past the cap -> BUDGET_EXHAUSTED_CHECKPOINTED (exit 3), with
the dossier, progress log and run manifest still rendered and the ledger conserving every charged cent."""
from __future__ import annotations

import json

import pytest

from artifax_agent import cli
from artifax_agent.governance.budget_governor import ledger_spend
from tests.artifax.campaign import setup_campaign
from tests.artifax.test_e2e_ramjet import DRAFT

CAP = 0.05  # v1.2: Call 1 reserves 4096 output tokens, so the cap must cover one reservation


class Runaway:
    def __init__(self):
        self.requests = 0

    def __call__(self, body):
        self.requests += 1
        return "prose only" if body["model"] == "mock-pro" else "{\"target_subsystem\": [[[ not json"


def test_outer_fsm_runaway_is_checkpointed_at_the_cap(tmp_path, monkeypatch, capsys):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], DRAFT)
    runaway = Runaway()
    mock.responder = runaway
    spec = tmp_path / "draft.json"
    spec.write_text(json.dumps(DRAFT), encoding="utf-8")
    code = cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cost-usd", str(CAP), "--max-cycles", "40"])
    out = json.loads(capsys.readouterr().out)
    assert code == 3 and out["verdict"] == "BUDGET_EXHAUSTED_CHECKPOINTED"
    spent = ledger_spend(ws / ".artifax" / "billing_ledger.jsonl")
    assert 0 < spent["usd"] <= CAP
    assert runaway.requests >= 3
    log = (ws / "PROGRESS_LOG.md").read_text(encoding="utf-8")
    assert "BUDGET_EXHAUSTED_CHECKPOINTED" in log or "budget cap reached" in log
    assert "NOT CERTIFIED: BUDGET_EXHAUSTED_CHECKPOINTED" in (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert cli.main(["audit", "-w", str(ws)]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["ledger_spend_usd"] == pytest.approx(audit["sqlite_spend_usd"])

    # the absorbing checkpoint is final: resume opens no socket and keeps exit 3
    before = runaway.requests
    # (`--no-tech-spec`: the optional post-run TECH_SPEC.md writer is separate, metered Flash spend on the new sealed state)
    assert cli.main(["resume", "-w", str(ws), "--no-tech-spec"]) == 3
    assert runaway.requests == before


def test_budget_abort_during_init_lock_exits_3(tmp_path, monkeypatch, capsys):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", "design a ramjet", "--max-cost-usd", "0.001"])
    assert code == 3
    assert mock.requests == []  # refused before any socket opened
    err = json.loads(capsys.readouterr().out)  # v1.2 CLI contract: a structured JSON error on stdout, never silence
    assert err["ok"] is False and err["exit_code"] == 3 and err["error_code"] == "BUDGET_EXHAUSTED_BEFORE_LOCK"
