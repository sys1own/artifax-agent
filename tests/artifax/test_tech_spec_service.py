"""Offline tests for the Layer-5 orchestration of TECH_SPEC.md: non-blocking post-run hook, tight budgets, CLI."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from hypo_verify.config import Tier

from artifax_agent import cli
from artifax_agent.docs_writer.spec_context import build_spec_evidence_packet
from artifax_agent.docs_writer.tech_spec import TECH_SPEC, TECH_SPEC_META, render_fallback_body
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.service import ART, DB_NAME
from artifax_agent.service.readonly import audit_workspace, latest_run
from artifax_agent.service.tech_spec_service import TechSpecOptions, run_post_run_tech_spec
from artifax_agent.storage.state_db import StateDB
from tests.artifax.test_tech_spec import CARGO_TARGET, seed_consistent
from tests.artifax.web.conftest import PRICING_FIXTURE


class FakeFlash:
    """Budget-hooked fake Flash transport (reserve before send, reconcile after) returning grounded Markdown."""

    instances: list["FakeFlash"] = []

    def __init__(self, ws: Path, *, tier: Tier, model: str, budget_hook: Any, fail: bool = False) -> None:
        self.ws, self.tier, self.model, self.hook, self.fail = ws, tier, model, budget_hook, fail
        self.api_key = "dummy"
        self.calls = 0
        FakeFlash.instances.append(self)

    def generate(self, messages: list[dict[str, str]], **_kw: Any) -> str:
        self.calls += 1
        rid = self.hook.reserve(scope="OUTER_AGENT", cycle_id=0, model_id=self.model, prompt_tokens_est=3000,
                                max_output_tokens=2000)
        if self.fail:
            self.hook.reconcile(rid, actual_input_tokens=0, actual_output_tokens=0, status="FAILED")
            raise RuntimeError("provider 503")
        text = render_fallback_body(build_spec_evidence_packet(self.ws, cargo_target_dir=CARGO_TARGET))
        self.hook.reconcile(rid, actual_input_tokens=2800, actual_output_tokens=1500, status="COMMITTED")
        return text


def factory_for(ws: Path, *, fail: bool = False):
    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any) -> FakeFlash:
        return FakeFlash(ws, tier=tier, model=model, budget_hook=budget_hook, fail=fail)

    return factory


def _opts(ws: Path, **kw: Any) -> TechSpecOptions:
    base: dict[str, Any] = dict(provider="test", fast_model="fake-flash", pricing=PRICING_FIXTURE,
                                cargo_target_dir=CARGO_TARGET, client_factory=factory_for(ws))
    base.update(kw)
    return TechSpecOptions(**base)


def _run_post(ws: Path, opts: TechSpecOptions, *, limits: BudgetLimits | None = None) -> Any:
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        if limits is not None:
            with db.begin_immediate() as cur:
                cur.execute("UPDATE runs SET budget_limits_json=?", (limits.model_dump_json(),))
        row = latest_run(db)
        return run_post_run_tech_spec(ws, db, row, opts)
    finally:
        db.close()


def _events(ws: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (ws / ART / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]


def _spent(ws: Path) -> float:
    db = StateDB(ws / ART / DB_NAME, read_only=True)
    try:
        return float(db.query_one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM billing_ledger")["c"])
    except Exception:  # noqa: BLE001
        return 0.0
    finally:
        db.close()


def test_post_run_generates_metered_spec_and_audit_stays_green(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    FakeFlash.instances.clear()
    meta = _run_post(ws, _opts(ws))
    assert meta is not None and meta["source"] == "flash_llm" and meta["grounding_ok"] is True
    assert meta["cost_usd"] > 0 and meta["input_tokens"] == 2800 and meta["output_tokens"] == 1500
    assert all(i.tier == Tier.FAST for i in FakeFlash.instances)
    phases = [e["phase"] for e in _events(ws) if e.get("kind") == "TECH_SPEC_PROGRESS"]
    assert phases == ["start", "ready"]
    assert (ws / TECH_SPEC).is_file() and (ws / ART / TECH_SPEC_META).is_file()
    rep = audit_workspace(ws)
    assert rep["passed"] is True, rep  # includes SQLite == JSONL billing parity after the Flash spend


def test_post_run_tight_budget_skips_cleanly_without_spend(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    FakeFlash.instances.clear()
    before = _spent(ws)
    meta = _run_post(ws, _opts(ws), limits=BudgetLimits(max_cost_usd=0.0001, max_cycles=10))
    assert meta is None
    assert not FakeFlash.instances or all(i.calls == 0 for i in FakeFlash.instances)
    assert not (ws / TECH_SPEC).exists() and not (ws / ART / TECH_SPEC_META).exists()
    skipped = [e for e in _events(ws) if e.get("kind") == "TECH_SPEC_PROGRESS" and e["phase"] == "skipped"]
    assert skipped and "budget" in skipped[0]["reason"]
    assert _spent(ws) == before
    assert audit_workspace(ws)["passed"] is True


def test_post_run_provider_error_is_non_fatal_and_writes_nothing(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    meta = _run_post(ws, _opts(ws, client_factory=factory_for(ws, fail=True)))
    assert meta is None
    assert not (ws / TECH_SPEC).exists()
    assert audit_workspace(ws)["passed"] is True


def test_post_run_disabled_and_unconfigured_do_nothing(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    assert _run_post(ws, _opts(ws, enabled=False)) is None
    assert _run_post(ws, _opts(ws, provider=None, fast_model=None)) is None
    assert _run_post(ws, _opts(ws, pricing={})) is None  # no pricing: fail-closed, quiet
    assert _run_post(ws, None) is None  # type: ignore[arg-type]
    assert not (ws / TECH_SPEC).exists()
    assert not any(e.get("kind") == "TECH_SPEC_PROGRESS" for e in _events(ws))


def test_post_run_skipped_after_user_stop(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        with db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET fsm_context_json=?", (json.dumps({"terminal_reason": "USER_STOP"}),))
        assert run_post_run_tech_spec(ws, db, latest_run(db), _opts(ws)) is None
    finally:
        db.close()
    assert not (ws / TECH_SPEC).exists()


# ------------------------------------------------------------------------------------------------------------ CLI
def _pricing_file(tmp_path: Path) -> Path:
    p = tmp_path / "pricing.json"
    p.write_text(json.dumps({m: {"input_usd_per_1m": r.input_usd_per_1m, "output_usd_per_1m": r.output_usd_per_1m}
                             for m, r in PRICING_FIXTURE.items()}), encoding="utf-8")
    return p


def test_cli_spec_generates_refreshes_and_reports_json(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    ws = seed_consistent(tmp_path / "w")
    monkeypatch.setattr(cli, "_TECH_SPEC_CLIENT_FACTORY", factory_for(ws))
    argv = ["spec", "--workspace", str(ws), "--provider", "test", "--fast-model", "fake-flash",
            "--pricing", str(_pricing_file(tmp_path)), "--cargo-target-dir", str(CARGO_TARGET), "--max-cost-usd", "0.05"]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "generated" and out["source"] == "flash_llm" and out["grounding_ok"] is True
    assert 0 < out["cost_usd"] <= 0.05
    assert (ws / TECH_SPEC).is_file()
    assert audit_workspace(ws)["passed"] is True

    assert cli.main(argv) == 0  # current -> unchanged, zero spend
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    assert cli.main([*argv, "--force"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "generated"
    assert audit_workspace(ws)["passed"] is True
    assert cli.main(["audit", "--workspace", str(ws)]) == 0


def test_cli_spec_without_provider_writes_deterministic_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("ARTIFAX_LLM_PROVIDER", "HYPO_LLM_PROVIDER", "ARTIFAX_PRICING_FILE"):
        monkeypatch.delenv(k, raising=False)
    ws = seed_consistent(tmp_path / "w")
    assert cli.main(["spec", "--workspace", str(ws), "--cargo-target-dir", str(CARGO_TARGET)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["source"] == "deterministic_fallback" and out["llm_calls"] == 0 and out["cost_usd"] == 0
    assert cli.main(["audit", "--workspace", str(ws)]) == 0


def test_cli_run_and_resume_accept_no_tech_spec_flag() -> None:
    p = cli.build_parser()
    assert p.parse_args(["run", "--no-tech-spec", "--goal", "x"]).no_tech_spec is True
    assert p.parse_args(["spec", "--force", "--max-cost-usd", "0.02"]).max_cost_usd == 0.02
    assert p.parse_args(["spec"]).max_cost_usd == 0.05
    assert p.parse_args(["resume", "--no-tech-spec"]).no_tech_spec is True
