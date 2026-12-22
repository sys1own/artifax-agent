"""Offline zero-token regression tests for tagged-project follow-ups, sticky session continuity,
directional option hygiene, tagged Auto-fill & Run, and structured TaskSpecDraft handoff into /revisions."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from artifax_agent.service.readonly import audit_workspace
from artifax_agent.web.config import WebConfig
from artifax_agent.web.planner import build_context_digest
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace, stage_reply


class _SeqClient:
    def __init__(self, responses: list[str], seen: list[list[dict[str, str]]], *, model: str = "fake-flash", budget_hook: Any = None,
                 tier: Any = None) -> None:
        self.tier = tier
        self._responses = responses
        self._seen = seen
        self.model = model
        self.budget_hook = budget_hook
        self._last_response: Any = None

    def generate(self, messages: list[dict[str, str]], **_kw: Any) -> str:
        if (stub := stage_reply(self.tier, messages)) is not None:
            return stub
        self._seen.append(list(messages))
        rid = None
        if self.budget_hook is not None:
            rid = self.budget_hook.reserve(
                scope="OUTER_AGENT", cycle_id=0, model_id=self.model, prompt_tokens_est=200, max_output_tokens=200
            )
        text = self._responses.pop(0) if self._responses else "{}"
        if rid is not None and self.budget_hook is not None:
            self.budget_hook.reconcile(rid, actual_input_tokens=180, actual_output_tokens=120, status="COMMITTED")
        self._last_response = type(
            "R", (), {"input_tokens": 180, "output_tokens": 120, "content": text, "refusal": None, "finish_reason": "stop"}
        )()
        return text


def _hash_manifest(ws: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(ws.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ws).as_posix()
        if rel.endswith(("-wal", "-shm", "chat_history.jsonl")):
            continue
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _relaxed_directive_json(*, d2_lo: float = 0.005, assumptions: list[str] | None = None) -> str:
    return json.dumps({
        "kind": "directive",
        "message_md": f"Linked revision ready with d_2 lower bound relaxed to {d2_lo} m.",
        "questions": [],
        "directive": {
            "task_id": "cryo_wall_v2",
            "directive_text": (
                f"Linked revision of cryo_wall_v1: steady-state 1D two-layer cryogenic insulation wall "
                f"with d_1 in [0.01, 0.15] m and d_2 in [{d2_lo}, 0.15] m, k_1 = 0.03 W/(m*K), "
                f"k_2 = 0.08 W/(m*K), dT = 223 K. Minimize q_flux [W/m^2] := dT / (d_1 / k_1 + d_2 / k_2) "
                f"and d_tot [m] := d_1 + d_2 subject to q_flux <= 150 W/m^2."
            ),
            "regime": "Steady-state 1D two-layer cryogenic insulation wall.",
            "subsystems": ["thermal_conduction", "geometry"],
            "design_variables": [
                {"name": "d_1", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
                {"name": "d_2", "unit_expr": "m", "lo": d2_lo, "hi": 0.15},
            ],
            "objectives": [
                {"objective_id": "min_q", "metric_port": "q_flux", "direction": "MINIMIZE",
                 "unit_expr": "W/m^2", "definition_expr": "dT / (d_1 / k_1 + d_2 / k_2)"},
                {"objective_id": "min_d", "metric_port": "d_tot", "direction": "MINIMIZE",
                 "unit_expr": "m", "definition_expr": "d_1 + d_2"},
            ],
            "constraints": [
                {"constraint_id": "c_flux", "description": "Heat flux cap", "metric_port": "q_flux",
                 "comparator": "<=", "threshold": 150.0, "unit_expr": "W/m^2"},
            ],
            "constants": [
                {"name": "k_1", "value": 0.03, "unit_expr": "W/(m*K)"},
                {"name": "k_2", "value": 0.08, "unit_expr": "W/(m*K)"},
                {"name": "dT", "value": 223.0, "unit_expr": "K"},
            ],
            "governing_equations": [],
            "recommended_physics_profile": "standard",
            "profile_rationale": "Standard continuum conduction physics.",
            "assumptions": assumptions if assumptions is not None else [f"d_2 lower bound = {d2_lo} m (assumed)"],
            "changes_vs_parent": [f"Relaxed d_2 lower bound from 0.01 m to {d2_lo} m."],
        },
    })


def _gap_extension_directive_json() -> str:
    return json.dumps({
        "kind": "directive",
        "message_md": "Linked revision ready with areal mass density model and budget.",
        "questions": [],
        "directive": {
            "task_id": "cryo_wall_mass_v2",
            "directive_text": (
                "Linked revision of cryo_wall_v1 adding areal mass density: d_1 in [0.01, 0.15] m, "
                "d_2 in [0.01, 0.15] m, k_1 = 0.03 W/(m*K), k_2 = 0.08 W/(m*K), dT = 223 K, "
                "rho_1 = 120 kg/m^3, rho_2 = 180 kg/m^3. Minimize q_flux [W/m^2] := dT / (d_1 / k_1 + d_2 / k_2) "
                "and d_tot [m] := d_1 + d_2 subject to q_flux <= 150 W/m^2 and "
                "m_areal [kg/m^2] := rho_1 * d_1 + rho_2 * d_2 <= 25 kg/m^2."
            ),
            "regime": "Steady-state 1D two-layer cryogenic insulation wall with areal mass budget.",
            "subsystems": ["thermal_conduction", "geometry", "structural_mass"],
            "design_variables": [
                {"name": "d_1", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
                {"name": "d_2", "unit_expr": "m", "lo": 0.01, "hi": 0.15},
            ],
            "objectives": [
                {"objective_id": "min_q", "metric_port": "q_flux", "direction": "MINIMIZE",
                 "unit_expr": "W/m^2", "definition_expr": "dT / (d_1 / k_1 + d_2 / k_2)"},
                {"objective_id": "min_d", "metric_port": "d_tot", "direction": "MINIMIZE",
                 "unit_expr": "m", "definition_expr": "d_1 + d_2"},
            ],
            "constraints": [
                {"constraint_id": "c_flux", "description": "Heat flux cap", "metric_port": "q_flux",
                 "comparator": "<=", "threshold": 150.0, "unit_expr": "W/m^2"},
                {"constraint_id": "c_mass", "description": "Areal mass budget", "metric_port": "m_areal",
                 "comparator": "<=", "threshold": 25.0, "unit_expr": "kg/m^2",
                 "definition_expr": "rho_1 * d_1 + rho_2 * d_2"},
            ],
            "constants": [
                {"name": "k_1", "value": 0.03, "unit_expr": "W/(m*K)"},
                {"name": "k_2", "value": 0.08, "unit_expr": "W/(m*K)"},
                {"name": "dT", "value": 223.0, "unit_expr": "K"},
                {"name": "rho_1", "value": 120.0, "unit_expr": "kg/m^3"},
                {"name": "rho_2", "value": 180.0, "unit_expr": "kg/m^3"},
            ],
            "governing_equations": [],
            "recommended_physics_profile": "standard",
            "profile_rationale": "Standard continuum thermal-mass physics.",
            "assumptions": [
                "rho_1 = 120 kg/m^3 (assumed)",
                "rho_2 = 180 kg/m^3 (assumed)",
                "m_areal <= 25 kg/m^2 (assumed)",
            ],
            "changes_vs_parent": ["Added areal mass constraint m_areal <= 25 kg/m^2 with rho_1 and rho_2."],
        },
    })


def _make_app(tmp_path: Path, responses: list[str], seen: list[list[dict[str, str]]], *, assembler: Any = None):
    projects_dir = tmp_path / "projects"
    parent_ws = seed_workspace(projects_dir / "cryo-parent")
    (parent_ws / "TECH_SPEC.md").write_text(
        "# Tech Spec\n\n## Modeling Gaps & Next Steps\n- Structural areal mass density is not yet modeled.\n",
        encoding="utf-8",
    )
    cfg = WebConfig(
        projects_dir=projects_dir,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
    )
    app = create_app(
        cfg,
        assembler=assembler,
        planner_client_factory=lambda **kw: _SeqClient(
            responses, seen, model=kw.get("model", "fake-flash"), budget_hook=kw.get("budget_hook"), tier=kw.get("tier")
        ),
    )
    app.state.rate_limits_enabled = False
    return app, parent_ws


def test_exact_transcript_repro_turn2_never_hijacks_to_ask_and_sanitizes_chips(tmp_path: Path) -> None:
    """Turn 1 asks for thinner d_2 lower bound -> contradictory chips are stripped -> Turn 2 short reply stays in revision mode."""
    seen: list[list[dict[str, str]]] = []
    turn1_bad_chips = json.dumps({
        "kind": "clarify",
        "message_md": "What new lower bound should be used for layer-2 thickness d_2?",
        "questions": [{
            "id": "q1",
            "topic": "bounds_units",
            "question": "What new lower bound should be used for d_2?",
            "suggested_answers": ["0.01 m (keep current)", "0.02 m", "0.005 m"],
        }],
    })
    app, parent_ws = _make_app(tmp_path, [turn1_bad_chips, _relaxed_directive_json(d2_lo=0.005)], seen)
    client = TestClient(app, base_url="http://127.0.0.1")

    # Verify parent context digest carries constants, bounds, component domains, and TECH_SPEC notes
    digest = build_context_digest(parent_ws, "cryo-parent", status="CERTIFIED_GOAL")
    assert "k_1=0.03" in digest and "k_2=0.08" in digest and "d_2 [0.01, 0.15]" in digest
    assert "Structural areal mass density" in digest

    # Turn 1: tagged follow-up asking for a thinner d_2 lower bound
    r1 = client.post("/api/v1/planner/plan", json={
        "mode": "iterate",
        "tagged_project_id": "cryo-parent",
        "draft": "Continue this project as a linked revision and relax the lower bound on layer two thickness d_2 so it can be thinner.",
    })
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["kind"] == "clarify"
    assert b1["target_action"] == "revision"
    assert b1["tagged_project_id"] == "cryo-parent"
    opts = b1["questions"][0]["suggested_answers"]
    assert all("keep current" not in o.lower() for o in opts)
    assert "0.02 m" not in opts
    assert "0.01 m" not in opts
    assert "0.005 m" in opts
    assert len(opts) >= 2

    # Turn 2: short numeric reply even if a buggy caller passed mode="ask" alongside clarification history
    r2 = client.post("/api/v1/planner/plan", json={
        "mode": "ask",
        "tagged_project_id": "cryo-parent",
        "draft": "0.005 m",
        "messages": [
            {"role": "user", "text": "Relax the lower bound on d_2 so it can be thinner."},
            {"role": "assistant", "text": b1["message_md"]},
            {"role": "user", "text": "0.005 m"},
        ],
        "clarification_state": {
            "questions": b1["questions"],
            "answers": [{"question_id": "q1", "answer": "0.005 m"}],
        },
    })
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["kind"] == "directive"
    assert b2["target_action"] == "revision"
    assert "not in the project record" not in b2["message_md"].lower()
    assert b2["proposal"]["ready"] is True
    assert "MODE: draft" in seen[-1][0]["content"]
    dvs = {d["name"]: d for d in b2["proposal"]["task_spec_draft"]["design_variables"]}
    assert dvs["d_2"]["lo"] == pytest.approx(0.005)
    assert dvs["d_1"]["lo"] == pytest.approx(0.01)


def test_tagged_followup_auto_complete_bound_relaxation_and_design_gap(tmp_path: Path) -> None:
    """auto_complete=True works for both bound-relaxation and design-gap tagged follow-ups."""
    seen: list[list[dict[str, str]]] = []
    app, _ = _make_app(
        tmp_path,
        [
            _relaxed_directive_json(d2_lo=0.002, assumptions=["d_2 lower bound = 0.002 m (assumed)"]),
            _gap_extension_directive_json(),
        ],
        seen,
    )
    client = TestClient(app, base_url="http://127.0.0.1")

    # 1. Incomplete bound-relaxation follow-up with auto_complete=True (1 assumption allowed for revision)
    r1 = client.post("/api/v1/planner/plan", json={
        "mode": "iterate",
        "tagged_project_id": "cryo-parent",
        "draft": "Relax the lower bound on d_2 so the second stage can be thinner.",
        "auto_complete": True,
    })
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["kind"] == "directive"
    assert b1["auto_completed"] is True
    assert b1["questions"] == []
    assert b1["target_action"] == "revision"
    assert b1["tagged_project_id"] == "cryo-parent"
    assert b1["assumed_defaults"]
    assert b1["proposal"]["ready"] is True
    assert b1["proposal"]["task_spec_draft"] is not None

    # 2. Incomplete design-gap follow-up with auto_complete=True
    r2 = client.post("/api/v1/planner/plan", json={
        "mode": "iterate",
        "tagged_project_id": "cryo-parent",
        "draft": "Add areal mass density of the two insulation layers and enforce a realistic areal mass budget.",
        "auto_complete": True,
    })
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["kind"] == "directive"
    assert b2["auto_completed"] is True
    assert b2["questions"] == []
    assert b2["target_action"] == "revision"
    assert len(b2["assumed_defaults"]) >= 3
    assert b2["proposal"]["ready"] is True
    c_ids = {c["constraint_id"] for c in b2["proposal"]["task_spec_draft"]["constraints"]}
    assert "c_mass" in c_ids


def test_structured_handoff_into_revisions_keeps_parent_immutable_and_passes_audit(tmp_path: Path) -> None:
    """POST /api/v1/projects/{id}/revisions accepts task_spec_draft cleanly, leaves parent immutable, and seals lineage."""
    from artifax_agent.docs_writer.reporter import refresh_documents
    from artifax_agent.schemas.task_spec import TaskSpec
    from artifax_agent.storage.state_db import utc_now

    def _fake_assembler(ws: Path, db: Any, row: Any, **_kw: Any):
        task = TaskSpec.model_validate_json(row["task_spec_json"])
        run_id = row["run_id"]

        class _FakeGov:
            def remaining(self, cycles_used: int = 0):
                return type("Rem", (), {"cost_usd": 1.9})()

        class _FakeFSM:
            def __init__(self) -> None:
                self.run_id = run_id
                self.cycle_id = 1
                self.ctx = {"terminal_reason": "goal achieved"}
                self.gov = _FakeGov()

            def run(self) -> str:
                from artifax_agent.storage.billing_ledger import BillingLedger

                BillingLedger(ws / ".artifax" / "billing_ledger.jsonl")
                with db.begin_immediate() as cur:
                    cur.execute(
                        "UPDATE runs SET fsm_state=?, terminal_verdict=?, current_cycle=1, updated_at_utc=? WHERE run_id=?",
                        ("GOAL_ACHIEVED_CERTIFIED", "GOAL_ACHIEVED_CERTIFIED", utc_now(), run_id),
                    )
                refresh_documents(ws, db, run_id)
                return "GOAL_ACHIEVED_CERTIFIED"

        return _FakeFSM(), task, None

    seen: list[list[dict[str, str]]] = []
    app, parent_ws = _make_app(tmp_path, [], seen, assembler=_fake_assembler)
    before_hashes = _hash_manifest(parent_ws)
    client = TestClient(app, base_url="http://127.0.0.1")

    draft = json.loads(_relaxed_directive_json(d2_lo=0.005))["directive"]
    tsd = {
        "task_id": draft["task_id"],
        "physical_regime": draft["regime"],
        "required_subsystems": draft["subsystems"],
        "design_variables": draft["design_variables"],
        "objectives": draft["objectives"],
        "constraints": draft["constraints"],
        "global_constants": draft["constants"],
        "governing_equations": draft["governing_equations"],
    }
    res = client.post("/api/v1/projects/cryo-parent/revisions", json={
        "directive": draft["directive_text"],
        "directive_mode": "task_spec_draft",
        "task_spec_draft": tsd,
        "physics_profile": "standard",
        "budget": {"preset": "quick"},
        "intent": "iterate",
    })
    assert res.status_code == 202, res.text
    rev = res.json()
    child_id = rev["child_project_id"]

    # Wait briefly for thread worker to finish
    for _ in range(120):
        det = client.get(f"/api/v1/projects/{child_id}").json()
        if not app.state.run_manager.is_running(child_id) and det["status"] not in ("RUNNING", "DRAFT", "INIT_INTERRUPTED"):
            break
        time.sleep(0.05)

    # Parent SHA-256 manifest is 100% immutable
    assert _hash_manifest(parent_ws) == before_hashes
    assert audit_workspace(parent_ws)["passed"] is True

    # Child audit & lineage verification pass
    audit_resp = client.get(f"/api/v1/projects/{child_id}/audit")
    assert audit_resp.status_code == 200, audit_resp.text
    child_audit = audit_resp.json()
    assert child_audit["ok"] is True, child_audit
    assert child_audit["lineage"]["ok"] is True, child_audit

    # changes_vs_parent.json was recorded for structured-draft revision
    changes_path = tmp_path / "projects" / child_id / ".artifax" / "web" / "changes_vs_parent.json"
    assert changes_path.is_file()
    changes_doc = json.loads(changes_path.read_text(encoding="utf-8"))
    assert any(c["kind"] == "design_variable" and c["id"] == "d_2" for c in changes_doc["changes"])
