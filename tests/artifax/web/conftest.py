"""Shared offline fixtures for Artifax Web Workspace tests (zero network, zero live tokens)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from artifax_agent.docs_writer.reporter import refresh_documents
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.service import ART, DB_NAME, LEDGER_NAME
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB, utc_now
from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

PRICING_FIXTURE = {
    "fake-pro": ModelPricingRate(model_id="fake-pro", input_usd_per_1m=2.0, output_usd_per_1m=8.0),
    "fake-flash": ModelPricingRate(model_id="fake-flash", input_usd_per_1m=0.3, output_usd_per_1m=1.2),
}


def stage_reply(tier: Any, messages: list[dict[str, str]]) -> str | None:
    """Default answers of the planner's two reasoning stages for fake clients that only script the drafting tier: the
    derivation adds nothing and the physics review accepts every law (None: not a stage call, use the script)."""
    head = str(messages[0].get("content") or "")
    if head.startswith("PHYSICS-REVIEW EXTRACTION"):
        return '{"passed": true, "findings": []}'
    if getattr(tier, "value", tier) != "reasoning":
        return None
    return "no physically invalid law found." if head.startswith("You are a skeptical engineering reviewer") else ""


def sample_task_draft() -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="cryo_wall_v1",
        physical_regime="Steady-state 1D two-layer cryogenic insulation wall.",
        required_subsystems=("thermal_conduction", "geometry"),
        design_variables=(
            DesignVariableDraft(name="d_1", unit_expr="m", lo=0.01, hi=0.15),
            DesignVariableDraft(name="d_2", unit_expr="m", lo=0.01, hi=0.15),
        ),
        objectives=(
            ObjectiveDraft(objective_id="min_q", metric_port="q_flux", direction="MINIMIZE", unit_expr="W/m^2"),
            ObjectiveDraft(objective_id="min_d", metric_port="d_tot", direction="MINIMIZE", unit_expr="m"),
        ),
        constraints=(
            ConstraintDraft(
                constraint_id="c_flux",
                description="Heat flux cap",
                metric_port="q_flux",
                comparator="<=",
                threshold=150.0,
                unit_expr="W/m^2",
            ),
        ),
        global_constants=(
            ConstantDraft(name="k_1", value=0.03, unit_expr="W/(m*K)"),
            ConstantDraft(name="k_2", value=0.08, unit_expr="W/(m*K)"),
            ConstantDraft(name="dT", value=223.0, unit_expr="K"),
        ),
    )


def seed_workspace(
    ws: Path,
    *,
    verdict: str | None = "GOAL_ACHIEVED_CERTIFIED",
    fsm_state: str = "GOAL_ACHIEVED_CERTIFIED",
    with_ir: bool = True,
    with_katex_dossier: bool = False,
    epistemic_scope: str = "STANDARD_PHYSICS",
    first: str = "d_1",
    goal: str = "Design a two-layer cryogenic insulation wall.",
) -> Path:
    """Create a real sealed Artifax workspace on disk that passes `audit_workspace` with zero LLM calls."""
    from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE
    from tests.artifax.synth import comp, q7, system, wire

    ws.mkdir(parents=True, exist_ok=True)
    art = ws / ART
    art.mkdir(parents=True, exist_ok=True)
    db = StateDB(art / DB_NAME, read_only=False)
    try:
        draft = sample_task_draft()
        if first != "d_1":                  # the name the lock gave the first design variable
            head, *rest = draft.design_variables
            draft = draft.model_copy(update={"design_variables": (head.model_copy(update={"name": first}), *rest)})
        task = draft_to_task_spec(
            draft,
            goal,
            physics_profile="SHBT_EXTENDED" if epistemic_scope == "CONDITIONAL_SHBT_MODEL" else "STANDARD",
            epistemic_scope=epistemic_scope,
        )
        run_id = "run_test0000000001"
        limits = BudgetLimits(max_cost_usd=2.0, max_cycles=10)
        with db.begin_immediate() as cur:
            cur.execute(
                "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                "current_cycle, terminal_verdict, fsm_context_json, started_at_utc, updated_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    task.task_lock_blake3,
                    task.model_dump_json(),
                    limits.model_dump_json(),
                    fsm_state,
                    2,
                    verdict,
                    json.dumps({"terminal_reason": "goal achieved", "epistemic_scope": epistemic_scope}),
                    utc_now(),
                    utc_now(),
                ),
            )
            cur.execute(
                "INSERT INTO cycles (run_id, cycle_id, phase, bottleneck_json, outcome, hypervolume, cost_usd) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, 1, "MODEL_BUILD", "[]", "COMMITTED", 0.5, 0.01),
            )
            cur.execute(
                "INSERT INTO cycles (run_id, cycle_id, phase, bottleneck_json, outcome, hypervolume, cost_usd) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, 2, "OPTIMIZE", "[]", "COMMITTED", 0.8, 0.01),
            )
        if with_ir:
            from artifax_agent.composition.tx_store import TxStore

            c1 = comp(
                "thermal_conduction",
                inputs={first: (0.01, 0.15), "d_2": (0.01, 0.15)},
                outputs={"q_flux": f"dT / ({first} / k_1 + d_2 / k_2)", "d_tot": f"{first} + d_2"},
                consts={"k_1": 0.03, "k_2": 0.08, "dT": 223.0},
                units={
                    first: ("m", q7("m")),
                    "d_2": ("m", q7("m")),
                    "d_tot": ("m", q7("m")),
                    "q_flux": ("W/m^2", q7("W/m^2")),
                    "k_1": ("W/(m*K)", q7("W/(m*K)")),
                    "k_2": ("W/(m*K)", q7("W/(m*K)")),
                    "dT": ("K", q7("K")),
                },
            )
            ir = system(
                task,
                [c1],
                [
                    wire(DESIGN_VAR, first, "thermal_conduction", first),
                    wire(DESIGN_VAR, "d_2", "thermal_conduction", "d_2"),
                    wire("thermal_conduction", "q_flux", OBJECTIVE, "min_q"),
                    wire("thermal_conduction", "d_tot", OBJECTIVE, "min_d"),
                    wire("thermal_conduction", "q_flux", CONSTRAINT, "c_flux"),
                ],
                seq=0,
            )
            TxStore(db, run_id).commit_candidate(ir, cycle_id=1)
            with db.begin_immediate() as cur:
                cur.execute(
                    "INSERT INTO pareto_frontier (run_id, model_blake3, point_idx, design_vars_json, objectives_json, "
                    "slacks_json, min_domain_margin) VALUES (?,?,?,?,?,?,?)",
                    (
                        run_id,
                        ir.model_blake3,
                        0,
                        json.dumps({first: 0.08, "d_2": 0.08}),
                        json.dumps({"min_q": 60.0, "min_d": 0.16}),
                        json.dumps({"c_flux": 90.0}),
                        0.25,
                    ),
                )
        BillingLedger(art / LEDGER_NAME)
        (art / "events.jsonl").write_text(
            json.dumps({"ts": utc_now(), "kind": "STATE", "state": "INIT", "cycle": 1}) + "\n"
            + json.dumps({"ts": utc_now(), "kind": "STATE", "state": fsm_state, "cycle": 2}) + "\n",
            encoding="utf-8",
        )
        (ws / "PROGRESS_LOG.md").write_text("# Progress Log\n\n## Cycle 1\nCompleted.\n", encoding="utf-8")
        refresh_documents(ws, db, run_id, verdict=verdict, reason="goal achieved")
        if with_katex_dossier:
            # Append math + adversarial XSS snippet and re-seal manifest
            from artifax_agent.docs_writer.reporter import DOSSIER, MANIFEST
            from artifax_agent.storage.run_manifest import build_manifest, file_digest, write_manifest

            dp = ws / DOSSIER
            dp.write_text(
                dp.read_text(encoding="utf-8")
                + "\n\n## Thermal Equation\n\n$$q = \\frac{\\Delta T}{d_1/k_1 + d_2/k_2}$$\n\n"
                + '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>\n',
                encoding="utf-8",
            )
            row = db.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
            man = build_manifest(
                run_id=run_id,
                task_lock_digest=row["task_lock_digest"],
                active_model_digest=row["active_model_digest"],
                vault_run_ids=[],
                billing_tail_hash=BillingLedger(art / LEDGER_NAME).tail_hash(),
                dossier_digest=file_digest(dp),
                fsm_state=row["fsm_state"],
                cycle_id=int(row["current_cycle"]),
                terminal_verdict=verdict,
                physics_profile=task.physics_profile,
                epistemic_scope=epistemic_scope,
            )
            write_manifest(art / MANIFEST, man)
    finally:
        db.close()
    return ws


@pytest.fixture()
def web_cfg(tmp_path: Path) -> WebConfig:
    return WebConfig(
        projects_dir=tmp_path / "projects",
        host="127.0.0.1",
        port=8000,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
        max_concurrent_runs=2,
        planner_max_cost_usd=0.50,
        token=None,
    )


@pytest.fixture()
def app(web_cfg: WebConfig):
    a = create_app(web_cfg)
    a.state.rate_limits_enabled = False
    return a


@pytest.fixture()
def client(app):
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


@pytest.fixture()
def certified_project(web_cfg: WebConfig) -> str:
    pid = "cryo-wall-a1b2"
    seed_workspace(web_cfg.projects_dir / pid)
    return pid


@pytest.fixture()
def capped_project(web_cfg: WebConfig) -> str:
    pid = "cryo-capped-c3d4"
    seed_workspace(
        web_cfg.projects_dir / pid,
        verdict="BUDGET_EXHAUSTED_CHECKPOINTED",
        fsm_state="BUDGET_EXHAUSTED_CHECKPOINTED",
    )
    return pid
