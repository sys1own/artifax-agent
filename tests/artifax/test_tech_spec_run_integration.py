"""End-to-end (mock LLM, zero tokens): the post-run hook is non-blocking, honours --no-tech-spec and never alters the
verdict, exit code or `artifax audit`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent import cli
from artifax_agent.governance.budget_governor import ledger_spend
from tests.artifax.campaign import setup_campaign
from tests.artifax.test_e2e_ramjet import DRAFT
from tests.artifax.test_m5_fsm_budget_runaway import CAP, Runaway


def _run(tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *extra: str):
    tmp.mkdir(parents=True, exist_ok=True)
    ws, _llm, mock = setup_campaign(tmp, monkeypatch, [], DRAFT)
    mock.responder = Runaway()
    spec = tmp / "draft.json"
    spec.write_text(json.dumps(DRAFT), encoding="utf-8")
    code = cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cost-usd", str(CAP),
                     "--max-cycles", "40", *extra])
    return ws, code, json.loads(capsys.readouterr().out)


def test_post_run_spec_is_non_blocking_and_flag_disables_it(tmp_path, monkeypatch, capsys):
    ws_a, code_a, out_a = _run(tmp_path / "a", monkeypatch, capsys)
    ws_b, code_b, out_b = _run(tmp_path / "b", monkeypatch, capsys, "--no-tech-spec")
    assert code_a == code_b == 3
    assert out_a["verdict"] == out_b["verdict"] == "BUDGET_EXHAUSTED_CHECKPOINTED"
    assert out_a.get("tech_spec") == "TECH_SPEC.md" and "tech_spec" not in out_b
    assert (ws_a / "TECH_SPEC.md").is_file() and not (ws_b / "TECH_SPEC.md").exists()
    # a partial run is bannered; the spec never claims a certified design
    text = (ws_a / "TECH_SPEC.md").read_text(encoding="utf-8")
    assert "Preliminary / Unverified Partial Specification" in text and "DESIGN_DOSSIER.md" in text
    # spend (Flash included) never exceeds the run cap and the ledger stays conserved
    assert 0 < ledger_spend(ws_a / ".artifax" / "billing_ledger.jsonl")["usd"] <= CAP
    for ws in (ws_a, ws_b):
        assert cli.main(["audit", "-w", str(ws)]) == 0
        audit = json.loads(capsys.readouterr().out)
        assert audit["ledger_spend_usd"] == pytest.approx(audit["sqlite_spend_usd"])
    # the sealed records are identical in kind: dossier is zero-LLM in both
    assert "NOT CERTIFIED: BUDGET_EXHAUSTED_CHECKPOINTED" in (ws_a / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
