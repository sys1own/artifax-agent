"""v1.5 live finding (V-T1, first web attempt): the planner/lock may name a required subsystem in free text
("composite hull shell"). The zero-LLM direct-definition binding used that name verbatim as the proposal's
`target_subsystem`, whose schema is a slug, so the run crashed with WORKER_ERROR in cycle 1. The control loop must
normalise the cosmetic subsystem name instead (zero tokens)."""
from __future__ import annotations

from pathlib import Path

import pytest

from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.llm_io import DesignVariableDraft, ObjectiveDraft, TaskSpecDraft
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB


@pytest.mark.parametrize("subsystem", ["composite hull shell", "Thermal / Busbar", "3-stage pump", "x"])
def test_direct_definition_binding_survives_a_free_text_required_subsystem(tmp_path: Path, subsystem: str) -> None:
    draft = TaskSpecDraft(
        task_id="free_text_subsystem", physical_regime="hypersonic proxy", required_subsystems=(subsystem,),
        design_variables=(DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
                          DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05)),
        objectives=(ObjectiveDraft(objective_id="drag_proxy", metric_port="drag_proxy", direction="MINIMIZE",
                                   unit_expr="m", hypervolume_ref=5.0, target_value=0.30, definition_expr="M^2 * R_n"),))
    task = draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n")
    art = tmp_path / ".artifax"
    art.mkdir(parents=True)
    db = StateDB(art / "state.db")
    ledger = BillingLedger(art / "billing_ledger.jsonl")
    run_id = "run_free_text_subsystem"
    limits = BudgetLimits(max_cycles=2, max_cost_usd=1.0)
    with db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"))
    gov = BudgetGovernor(db, ledger, run_id, limits,
                         {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)})

    class _NoLLM:
        def propose_hypothesis(self, *a, **kw):
            raise AssertionError("the deterministic binding must not call the LLM")

    fsm = ArtifaxFSM(tmp_path, db=db, governor=gov, task=task, run_id=run_id, agent=_NoLLM(),
                     falsum=FalsumSeam(art / "falsum", budget_hook=gov))
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm._run_falsum() == "PROPOSE_WIRING"  # v1.4/1.5-pre: pydantic ValidationError on target_subsystem
    assert fsm._post_falsum() == "EVALUATE_TERMINATION"
    ir = fsm.active_ir()
    assert ir is not None and [c.component_id for c in ir.components] == ["def_drag_proxy"]
    db.close()
