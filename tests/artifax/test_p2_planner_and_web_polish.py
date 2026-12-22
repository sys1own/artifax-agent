"""v1.2 P2 regressions: planner task_id sanitisation, bounded schema repair (never a raw pydantic 422), case-uniqueness and
hard-lint gating of `Run Directive`; monotonic committed-spend meter; in-order, de-duplicated cycle log; exported simulator
README usage and incomplete-model notice; CLI/serve ergonomics. Zero live tokens."""
from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hypo_verify.config import Tier

from artifax_agent import cli
from artifax_agent.service import ART
from artifax_agent.web.config import WebConfig
from artifax_agent.web.event_bridge import _read_budget_and_cycles
from artifax_agent.web.planner import PlannerDirectiveLLM, normalize_task_id
from artifax_agent.web.server import create_app
from tests.artifax.web.conftest import PRICING_FIXTURE, sample_task_draft, seed_workspace
from tests.artifax.web.test_planner_and_exports import _FakePlannerClient

STATIC = Path(__file__).resolve().parents[2] / "artifax_agent" / "static"


# --------------------------------------------------------------------------------------------- planner (P2-1, P2-2)
@pytest.mark.parametrize("raw,expected", [("cold-plate-v2", "cold_plate_v2"), ("Cold Plate", "cold_plate"),
                                          ("3d_wall", "task_3d_wall"), ("A", "a_x"), ("  Ramjet--JP7  ", "ramjet_jp7"),
                                          ("ok_id", "ok_id")])
def test_task_id_is_normalised_to_the_lock_pattern(raw, expected):
    import re

    assert normalize_task_id(raw) == expected
    assert re.fullmatch(r"[a-z][a-z0-9_]{1,47}", normalize_task_id(raw))
    assert normalize_task_id("x" * 90).__len__() <= 48


def _directive(draft, **over) -> dict[str, Any]:
    d = {"task_id": draft.task_id, "directive_text": "Design a two-layer cryogenic insulation wall.",
         "regime": draft.physical_regime, "subsystems": list(draft.required_subsystems),
         "objectives": [o.model_dump() for o in draft.objectives],
         "design_variables": [x.model_dump() for x in draft.design_variables],
         "constraints": [c.model_dump() for c in draft.constraints],
         "constants": [c.model_dump() for c in draft.global_constants],
         "recommended_physics_profile": "standard", "profile_rationale": "", "assumptions": [], "changes_vs_parent": []}
    d.update(over)
    return d


def _reply(directive: dict[str, Any]) -> str:
    return json.dumps({"kind": "directive", "message_md": "ready", "questions": [], "directive": directive})


def _app(tmp_path: Path, queue: list[str], seen: list[_FakePlannerClient]):
    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any):
        c = _FakePlannerClient(queue, tier=tier, model=model, budget_hook=budget_hook)
        seen.append(c)
        return c

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
                    pricing=PRICING_FIXTURE, runner="thread", planner_max_cost_usd=0.50)
    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    return app


def test_hyphenated_planner_task_id_is_repaired_deterministically_not_a_422(tmp_path):
    draft = sample_task_draft()
    queue = [_reply(_directive(draft, task_id="Cryo-Wall v2"))]
    with TestClient(_app(tmp_path, queue, []), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"})
    assert r.status_code == 200, r.text
    prop = r.json()["proposal"]
    assert prop["summary"]["task_id_hint"] == "cryo_wall_v2" and prop["task_spec_draft"]["task_id"] == "cryo_wall_v2"


def test_a_schema_invalid_planner_reply_gets_one_bounded_repair_reask(tmp_path):
    draft = sample_task_draft()
    bad = json.dumps({"kind": "directive", "message_md": "x" * 5000, "questions": [], "directive": None})   # over max_length
    good = _reply(_directive(draft))
    seen: list[_FakePlannerClient] = []
    with TestClient(_app(tmp_path, [bad, good], seen), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"})
    assert r.status_code == 200 and r.json()["kind"] == "directive"
    sent = [m for cl in seen for msgs in cl.seen_messages for m in msgs]
    assert any("failed schema validation" in m["content"] and "message_md" in m["content"] for m in sent)


def test_two_invalid_replies_end_in_a_clean_error_without_pydantic_stack_text(tmp_path):
    bad = json.dumps({"kind": "directive", "message_md": "x" * 5000, "questions": [], "directive": None})
    with TestClient(_app(tmp_path, [bad, bad], []), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"})
    assert r.status_code >= 400
    text = r.text
    assert "PLANNER_BAD_OUTPUT" in text and "validation error for" not in text and "pydantic" not in text.lower()


def test_case_colliding_planner_symbols_yield_no_executable_draft_and_hard_errors(tmp_path):
    draft = sample_task_draft()
    d = _directive(draft)
    d["constants"] = d["constants"] + [{"name": "D_1", "value": 1.0, "unit_expr": "m"}]       # D_1 vs design variable d_1
    with TestClient(_app(tmp_path, [_reply(d), _reply(d)], []), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"})
    assert r.status_code == 200
    body = r.json()
    # the unified engine preflight never hands over an executable-looking draft the lock would refuse: it asks instead
    assert body["kind"] == "clarify" and body["proposal"] is None
    question = body["questions"][0]["question"]
    assert "differ only by letter case" in question and "TASK_SYMBOL_CASE_COLLISION" not in question


def test_run_directive_is_disabled_in_the_ui_when_the_draft_is_null_with_hard_errors():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "draft_errors" in js
    start = js.index("var hardErrs")
    gate = js[start:js.index("runFromProposal(prop", start)]
    assert "!prop.task_spec_draft" in gate and "runBtn.disabled = true" in gate


def test_planner_prompt_teaches_dimensional_literals_and_case_distinct_identifiers():
    from artifax_agent.web import planner

    src = Path(planner.__file__).read_text(encoding="utf-8")
    assert "dimensional literal" in src and "differ by more than letter case" in src


# ------------------------------------------------------------------- spend meter, cycle log order, dedupe (P2-4/6/8)
def test_spend_meter_counts_committed_cost_only_and_shows_the_pending_hold_separately(tmp_path):
    ws = seed_workspace(tmp_path / "ws")
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    try:
        con.execute("INSERT INTO budget_reservations (reservation_id, run_id, cycle_id, scope, model_id, status, "
                    "reserved_in, reserved_out, reserved_cost_usd, actual_in, actual_out, actual_cost_usd, role, created_at_utc) "
                    "VALUES ('rp','run_test0000000001',2,'OUTER_AGENT','fake-pro','PENDING',9000,4096,0.04,NULL,NULL,NULL,"
                    "'reasoning','2026-12-18T10:00:00Z')")
        con.commit()
    finally:
        con.close()
    before, _, _ = _read_budget_and_cycles(ws)
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    con.execute("UPDATE budget_reservations SET status='COMMITTED', actual_in=1000, actual_out=300, actual_cost_usd=0.002 "
                "WHERE reservation_id='rp'")
    con.commit()
    con.close()
    after, _, _ = _read_budget_and_cycles(ws)
    assert before["pending_reserved_usd"] == pytest.approx(0.04) and before["pending_reservations"] == 1
    assert after["spent_usd"] >= before["spent_usd"]                         # the displayed spend never goes down
    assert before["spent_usd"] == pytest.approx(after["spent_usd"] - 0.002)  # the in-flight hold is NOT part of it
    assert after["pending_reserved_usd"] == 0.0


def test_cycle_done_precedes_the_next_cycles_events_and_repeated_log_lines_are_dropped(tmp_path):
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
                    pricing=PRICING_FIXTURE, runner="thread")
    pid = "cryo-wall-a1b2"
    ws = seed_workspace(cfg.projects_dir / pid)
    lines = [{"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 1, "ts": "2026-12-18T10:00:01Z"},
             {"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 1, "ts": "2026-12-18T10:00:02Z"},   # duplicate
             {"kind": "STATE", "state": "DIAGNOSE_SIM_BOTTLENECK", "cycle": 1, "ts": "2026-12-18T10:00:03Z"},
             {"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 2, "ts": "2026-12-18T10:00:04Z"}]
    (ws / ART / "events.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.get(f"/api/v1/projects/{pid}/stream?once=true")
    texts = [json.loads(ln[6:])["data"].get("text") for ln in r.text.splitlines()
             if ln.startswith("data: ") and json.loads(ln[6:])["type"] == "log"]
    texts = [t for t in texts if t]
    assert texts.count("Cycle 1 · checking stopping conditions") == 1
    i_done, i_next = (next(i for i, t in enumerate(texts) if t.startswith(p)) for p in ("Cycle 1 done", "Cycle 2 · diagnosing"))
    assert i_done < i_next, texts


def test_ui_label_sync_toast_dedupe_and_monotonic_meter_are_wired_in_the_client():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    refresh = js[js.index("async function refreshProjects"):js.index("function findProject")]
    assert "updateComposerState()" in refresh                                  # Auto -> Resume label follows the status
    toast = js[js.index("function showToast"):js.index("function showToast") + 600]
    assert "dupes" in toast                                                    # identical toasts are not stacked
    assert "rec.maxSpent" in js and "pending_reserved_usd" in js              # committed meter is monotonic


# ------------------------------------------------------------------ exported simulator README + CLI/serve ergonomics
def test_exported_simulator_readme_documents_the_stdin_json_protocol(tmp_path):
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
                    pricing=PRICING_FIXTURE, runner="thread")
    pid = "cryo-wall-a1b2"
    seed_workspace(cfg.projects_dir / pid)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.get(f"/api/v1/projects/{pid}/export/sim.zip?lang=python")
        assert r.status_code == 200
    z = tmp_path / "sim.zip"
    z.write_bytes(r.content)
    with zipfile.ZipFile(z) as zf:
        readme = zf.read("README.md").decode("utf-8")
    assert "## Usage" in readme and '"cmd": "probe"' in readme and '"points"' in readme and "run_oracle.py" in readme
    assert "d_1" in readme and "artifax.sim.v1" in readme
    assert "INCOMPLETE MODEL" not in readme                                   # the seeded model binds every objective


def test_serve_exposes_a_graceful_shutdown_timeout(monkeypatch):
    import artifax_agent.cli as cli_mod

    captured: dict[str, Any] = {}

    class _Fake:
        @staticmethod
        def run(app, **kw):
            captured.update(kw)

    monkeypatch.setitem(__import__("sys").modules, "uvicorn", _Fake)
    help_text = cli_mod.build_parser().format_help() if hasattr(cli_mod, "build_parser") else ""
    assert "graceful" in (help_text + Path(cli_mod.__file__).read_text(encoding="utf-8"))
    src = Path(cli_mod.__file__).read_text(encoding="utf-8")
    assert "timeout_graceful_shutdown" in src and "--graceful-shutdown-s" in src


def test_directive_llm_model_accepts_a_hyphenated_task_id_directly():
    draft = sample_task_draft()
    d = PlannerDirectiveLLM.model_validate(_directive(draft, task_id="my-task"))
    assert d.task_id == "my_task"
    assert cli is not None
