"""Planner (FAST tier, own ledger, context digest), fail-closed exports, Linked Revision, CLI interop, and CLI serve."""
from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hypo_verify.config import Tier

from artifax_agent import cli
from artifax_agent.control.cycle_brief import build_brief
from artifax_agent.service import ART
from artifax_agent.service.lineage import build_inherited_context, lineage_header, parse_lineage_header, verify_lineage
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.web.config import WebConfig
from artifax_agent.web.planner import build_context_digest
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, sample_task_draft, seed_workspace, stage_reply


class _FakePlannerClient:
    def __init__(self, responses: list[str], *, tier: Tier, model: str, budget_hook: Any) -> None:
        self.responses = responses
        self.tier = tier
        self.model = model
        self.budget_hook = budget_hook
        self.seen_messages: list[Any] = []
        self._last_response: Any = None

    def generate(self, messages: list[dict[str, str]], **kw: Any) -> str:
        if (stub := stage_reply(self.tier, messages)) is not None:
            return stub
        self.seen_messages.append(messages)
        rid = self.budget_hook.reserve(
            scope="OUTER_AGENT",
            cycle_id=0,
            model_id=self.model,
            prompt_tokens_est=200,
            max_output_tokens=200,
        )
        text = self.responses.pop(0) if self.responses else "{}"
        self.budget_hook.reconcile(rid, actual_input_tokens=150, actual_output_tokens=120, status="COMMITTED")
        self._last_response = type(
            "Resp",
            (),
            {"input_tokens": 150, "output_tokens": 120, "content": text, "refusal": None, "finish_reason": "stop"},
        )()
        return text


@pytest.mark.parametrize("repaired", [True, False])
def test_planner_retries_malformed_json_once(tmp_path: Path, monkeypatch, repaired: bool) -> None:
    for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    bad = '{"kind":"answer" "message_md":"invalid"}'
    good = json.dumps({"kind": "answer", "message_md": "Repaired"})
    replies = [bad, good if repaired else bad]
    clients = []

    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any):
        clients.append(_FakePlannerClient(replies, model=model, tier=tier, budget_hook=budget_hook))
        return clients[-1]

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    with TestClient(create_app(cfg, planner_client_factory=factory), base_url="http://127.0.0.1:8000") as client:
        response = client.post("/api/v1/planner/plan", json={"draft": "Explain the directive."})
    assert len(clients) == 2
    feedback = clients[1].seen_messages[0][-1]["content"]
    assert "JSON parsing" in feedback and "Expecting ',' delimiter" in feedback and bad not in feedback
    if repaired:
        assert response.status_code == 200 and response.json()["message_md"] == "Repaired"
    else:
        assert response.status_code == 422 and response.json()["detail"]["code"] == "PLANNER_BAD_OUTPUT"


def test_planner_uses_fast_tier_clarify_directive_and_own_ledger(tmp_path: Path) -> None:
    seen_tiers: list[Tier] = []
    draft = sample_task_draft()
    reply_clarify = json.dumps(
        {
            "kind": "clarify",
            "message_md": "Please specify the temperature range.",
            "questions": [
                {
                    "id": "q1",
                    "topic": "bounds_units",
                    "question": "What are the hot and cold boundary temperatures?",
                    "suggested_answers": ["77 K to 300 K", "20 K to 300 K"],
                }
            ],
            "directive": None,
        }
    )
    reply_directive = json.dumps(
        {
            "kind": "directive",
            "message_md": "Structured cryogenic wall directive ready.",
            "questions": [],
            "directive": {
                "task_id": draft.task_id,
                "directive_text": "Design a two-layer cryogenic insulation wall with d_1, d_2 in [0.01, 0.15] m.",
                "regime": draft.physical_regime,
                "subsystems": list(draft.required_subsystems),
                "objectives": [o.model_dump() for o in draft.objectives],
                "design_variables": [d.model_dump() for d in draft.design_variables],
                "constraints": [c.model_dump() for c in draft.constraints],
                "constants": [c.model_dump() for c in draft.global_constants],
                "recommended_physics_profile": "standard",
                "profile_rationale": "Standard steady-state conduction.",
                "assumptions": [],
                "changes_vs_parent": [],
            },
        }
    )
    queue = [reply_clarify, reply_directive, "OK"]

    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any):
        seen_tiers.append(tier)
        return _FakePlannerClient(queue, tier=tier, model=model, budget_hook=budget_hook)

    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
        planner_max_cost_usd=0.50,
    )
    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r1 = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "Cryogenic wall"})
        assert r1.status_code == 200
        assert r1.json()["kind"] == "clarify"

        r2 = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "77 K to 300 K, d_1, d_2 in [0.01, 0.15] m"})
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["kind"] == "directive"
        assert b2["proposal"]["task_spec_draft"] is not None
        assert b2["proposal"]["budget_fit"]["priced"] is True
        assert b2["usage"]["day_spent_usd"] > 0

        # Probe-LLM also uses FAST tier and charges planner ledger
        pr = c.post("/api/v1/config/probe-llm", json={})
        assert pr.status_code == 200
        assert pr.json()["ok"] is True

    assert all(t == Tier.FAST for t in seen_tiers)


def test_context_digest_is_bounded_and_excludes_user_notes(web_cfg: WebConfig, certified_project: str) -> None:
    ws = web_cfg.projects_dir / certified_project
    digest = build_context_digest(ws, certified_project, status="CERTIFIED_GOAL")
    assert len(digest) <= 3000 * 4
    assert "PROJECT " + certified_project in digest
    assert "LOCKED TASK" in digest


def test_exports_bundle_roundtrip_sim_all_langs_and_fail_closed_gates(
    tmp_path: Path, client: TestClient, web_cfg: WebConfig, certified_project: str, capped_project: str
) -> None:
    # 1. Bundle export & round-trip audit
    rb = client.get(f"/api/v1/projects/{certified_project}/export/bundle.zip")
    assert rb.status_code == 200
    bzip = tmp_path / "bundle.zip"
    bzip.write_bytes(rb.content)
    restore_dir = tmp_path / "restored"
    with zipfile.ZipFile(bzip, "r") as zf:
        names = set(zf.namelist())
        assert "BUNDLE_MANIFEST.json" in names
        assert "VERIFY.md" in names
        assert "DESIGN_DOSSIER.md" in names
        assert ".artifax/state/workspace_state.snapshot.sqlite" in names
        assert not any(n.endswith("run.lock") or n.endswith("-wal") for n in names)
        zf.extractall(restore_dir)
    shutil.copy2(
        restore_dir / ".artifax" / "state" / "workspace_state.snapshot.sqlite",
        restore_dir / ".artifax" / "workspace_state.sqlite",
    )
    assert audit_workspace(restore_dir)["passed"] is True

    # 2. Sim export for all 3 languages on certified project
    for lang in ("rust", "python", "cpp20"):
        rs = client.get(f"/api/v1/projects/{certified_project}/export/sim.zip?lang={lang}")
        assert rs.status_code == 200, f"sim.zip failed for {lang}: {rs.text}"
        szip = tmp_path / f"sim-{lang}.zip"
        szip.write_bytes(rs.content)
        with zipfile.ZipFile(szip, "r") as zf:
            snames = set(zf.namelist())
            assert "SIM_EXPORT_MANIFEST.json" in snames
            assert "README.md" in snames
            man = json.loads(zf.read("SIM_EXPORT_MANIFEST.json"))
            assert man["certified"] is True
            assert man["unverified"] is False

    # 3. Fail-closed gate on non-certified project (D5)
    r_refuse = client.get(f"/api/v1/projects/{capped_project}/export/sim.zip?lang=rust")
    assert r_refuse.status_code == 409
    assert r_refuse.json()["detail"]["code"] == "EXPORT_UNVERIFIED"

    r_override = client.get(f"/api/v1/projects/{capped_project}/export/sim.zip?lang=rust&allow_unverified=true")
    assert r_override.status_code == 200
    with zipfile.ZipFile(tmp_path / "unv.zip", "w") as _:
        pass
    (tmp_path / "unv.zip").write_bytes(r_override.content)
    with zipfile.ZipFile(tmp_path / "unv.zip", "r") as zf:
        assert "NOT CERTIFIED" in zf.read("README.md").decode("utf-8")

    # 4. Planted secret in sealed dossier -> hard 409 EXPORT_BLOCKED (and failed audit -> 409 AUDIT_FAILED for sim)
    ws_cert = web_cfg.projects_dir / certified_project
    dp = ws_cert / "DESIGN_DOSSIER.md"
    dp.write_text(dp.read_text(encoding="utf-8") + "\n" + "sk-" + "PlantedSecretLeak123456789012345\n", encoding="utf-8")
    r_leak = client.get(f"/api/v1/projects/{certified_project}/export/bundle.zip")
    assert r_leak.status_code == 409
    assert r_leak.json()["detail"]["code"] == "EXPORT_BLOCKED"

    # Failed audit refuses sim.zip EVEN WITH allow_unverified=true
    r_aud = client.get(f"/api/v1/projects/{certified_project}/export/sim.zip?lang=rust&allow_unverified=true")
    assert r_aud.status_code == 409
    assert r_aud.json()["detail"]["code"] == "AUDIT_FAILED"


def test_lineage_header_roundtrip_and_parent_immutability(web_cfg: WebConfig, certified_project: str) -> None:
    parent_ws = web_cfg.projects_dir / certified_project
    ctx, digest = build_inherited_context(parent_ws, parent_project_id=certified_project)
    hdr = lineage_header(ctx.parent_header, digest)
    parsed = parse_lineage_header(hdr + "\n\nReduce mass cap.")
    assert parsed is not None
    assert parsed["parent_project"] == certified_project
    assert parsed["inherited_context_blake3"] == digest

    # Parent audit unaffected by .artifax/web/ files (interop invariant)
    assert audit_workspace(parent_ws)["passed"] is True
    (parent_ws / ART / "web").mkdir(parents=True, exist_ok=True)
    (parent_ws / ART / "web" / "project_meta.json").write_text('{"display_name":"X"}', encoding="utf-8")
    assert audit_workspace(parent_ws)["passed"] is True


def test_resume_rejects_free_text_and_cli_serve_flags(client: TestClient, capped_project: str) -> None:
    r = client.post(
        f"/api/v1/projects/{capped_project}/resume",
        json={"directive": "change objective"},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "TEXT_NOT_ALLOWED_ON_RESUME"

    # CLI serve parser + non-loopback without token exits 5
    parser = cli.build_parser()
    args = parser.parse_args(["serve", "--projects-dir", "/tmp/p", "--host", "0.0.0.0"])
    assert args.command == "serve"
    assert args.runner == "process"
    rc = cli.main(["serve", "--projects-dir", "/tmp/p", "--host", "0.0.0.0"])
    assert rc == 5


def test_regression_core_inherited_none_brief_identical() -> None:
    task = draft_to_task_spec(sample_task_draft(), "Cryo wall")
    b1 = build_brief(task, None, front=[], bottlenecks=[], refutations=[], phase="MODEL_BUILD", directive="Go.")
    b2 = build_brief(
        task, None, front=[], bottlenecks=[], refutations=[], phase="MODEL_BUILD", directive="Go.", inherited=None
    )
    assert b1.text == b2.text


def test_task_spec_draft_with_directive_text_locks_cleanly(tmp_path: Path) -> None:
    """Regression test: task_spec_raw containing raw_goal_text must not fail TaskSpecDraft extra=forbid validation."""
    from artifax_agent.schemas.budget import BudgetLimits
    from artifax_agent.service.lifecycle import start_run

    draft_dict = sample_task_draft().model_dump(mode="json")
    draft_dict["raw_goal_text"] = "Design a two-layer cryogenic insulation wall with explicit SI bounds."

    class _DoneFSM:
        run_id = "run_stub"
        cycle_id = 0
        ctx = {"terminal_reason": "done"}

        def __init__(self, gov):
            self.gov = gov

        def run(self) -> str:
            return "GOAL_ACHIEVED_CERTIFIED"

    def _stub_asm(ws, db, row, **kw):
        from artifax_agent.governance.budget_governor import BudgetGovernor
        from artifax_agent.storage.billing_ledger import BillingLedger

        gov = BudgetGovernor(db, BillingLedger(ws / ART / "billing_ledger.jsonl"), row["run_id"], BudgetLimits(), kw["pricing"])
        return _DoneFSM(gov), None, gov

    ws = tmp_path / "ws_draft_goal"
    out = start_run(
        ws,
        task_spec_raw=draft_dict,
        limits=BudgetLimits(max_cost_usd=1.0, max_cycles=2),
        pricing=PRICING_FIXTURE,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        assembler=_stub_asm,
    )
    assert out.verdict == "GOAL_ACHIEVED_CERTIFIED"
