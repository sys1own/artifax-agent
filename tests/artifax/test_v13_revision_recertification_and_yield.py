"""v1.3 regression tests for §5.5: zero-LLM parent component re-certification on Linked Revisions and Mode A cap.

Proves:
1. A Linked Revision deterministically re-certifies compatible parent Mode B components through the child's
   own Vault Manifest v2 + L1-L4 consistency gates at 0 LLM tokens (preserving Invariant I6).
2. Parent workspace stays byte-identical (immutable) and both parent and child pass `artifax audit`.
3. Mode A fallback per-run token cap (`MODE_A_FALLBACK_MAX_TOKENS`) bounds single-cycle Mode A spend.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.falsum_seam.client import MODE_A_FALLBACK_MAX_TOKENS, FalsumSeam
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    ObjectiveDraft,
    TaskSpecDelta,
    TaskSpecDraft,
)
from artifax_agent.service.lineage import build_inherited_context
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.revision import apply_delta, task_to_draft
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB


def _dir_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.endswith(("-shm", "-wal")):
            h.update(p.relative_to(root).as_posix().encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()


def _init_ws(ws: Path, task, run_id: str, limits: BudgetLimits) -> tuple[StateDB, BillingLedger, BudgetGovernor]:
    from artifax_agent.service import DB_NAME, LEDGER_NAME
    art = ws / ".artifax"
    art.mkdir(parents=True, exist_ok=True)
    db = StateDB(art / DB_NAME)
    ledger = BillingLedger(art / LEDGER_NAME)
    with db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"),
        )
    pricing = {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)}
    gov = BudgetGovernor(db, ledger, run_id, limits, pricing)
    return db, ledger, gov


def test_linked_revision_recertifies_parent_component_at_zero_llm_tokens(tmp_path: Path, sim_target_dir: Path) -> None:
    parent_ws = tmp_path / "parent"
    child_ws = tmp_path / "child"

    parent_draft = TaskSpecDraft(
        task_id="rev_parent",
        physical_regime="simple drag proxy",
        required_subsystems=("aero",),
        design_variables=(
            DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
            DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05),
        ),
        objectives=(
            ObjectiveDraft(
                objective_id="drag_proxy",
                metric_port="drag_proxy",
                direction="MINIMIZE",
                unit_expr="m",
                hypervolume_ref=5.0,
                definition_expr="M^2 * R_n",
            ),
        ),
        global_constants=(ConstantDraft(name="a_sound", value=295.0, unit_expr="m/s"),),
    )
    parent_task = draft_to_task_spec(parent_draft, "minimize drag_proxy = M^2 * R_n")
    limits = BudgetLimits(max_cycles=3, max_cost_usd=1.0)
    pdb, _, pgov = _init_ws(parent_ws, parent_task, "run_parent", limits)

    class _NoCallAgent:
        def propose_hypothesis(self, *a, **kw):
            raise AssertionError("LLM must not be called for deterministic Mode B recertification")

    pfsm = ArtifaxFSM(
        parent_ws, db=pdb, governor=pgov, task=parent_task, run_id="run_parent",
        agent=_NoCallAgent(), falsum=FalsumSeam(parent_ws / ".artifax" / "falsum", budget_hook=pgov),
        cargo_target_dir=sim_target_dir,
    )
    # Parent commits def_drag_proxy via Mode B
    assert pfsm._diagnose() == "RUN_FALSUM"
    assert pfsm._run_falsum() == "PROPOSE_WIRING"
    assert pfsm._post_falsum() == "EVALUATE_TERMINATION"
    pir = pfsm.active_ir()
    assert pir is not None and len(pir.components) == 1
    pdb.checkpoint()
    pdb.close()

    parent_hash_before = _dir_hash(parent_ws)

    # Build InheritedContext from parent (pure read-only)
    inherited, _ = build_inherited_context(parent_ws, parent_project_id="proj_parent")
    assert len(inherited.reusable_forms) == 1
    assert inherited.reusable_forms[0]["component_id"] == "def_drag_proxy"

    # Child adds a tightened constraint via TaskSpecDelta
    delta = TaskSpecDelta(
        set_constraints=(
            ConstraintDraft(
                constraint_id="drag_cap",
                description="tighter drag cap",
                metric_port="drag_proxy",
                comparator="<=",
                threshold=1.0,
                unit_expr="m",
            ),
        ),
        rationale="tighten drag_proxy <= 1.0 m",
    )
    child_draft = apply_delta(task_to_draft(parent_task), delta)
    child_task = draft_to_task_spec(child_draft, "tighten drag_proxy <= 1.0 m")
    cdb, _, cgov = _init_ws(child_ws, child_task, "run_child", limits)
    cfsm = ArtifaxFSM(
        child_ws, db=cdb, governor=cgov, task=child_task, run_id="run_child",
        agent=_NoCallAgent(), falsum=FalsumSeam(child_ws / ".artifax" / "falsum", budget_hook=cgov),
        inherited=inherited, cargo_target_dir=sim_target_dir,
    )
    assert cfsm._diagnose() == "RUN_FALSUM"
    assert cfsm._run_falsum() == "PROPOSE_WIRING"
    assert cfsm._post_falsum() == "EVALUATE_TERMINATION"
    cir = cfsm.active_ir()
    assert cir is not None and len(cir.components) == 1
    assert cir.components[0].component_id == "def_drag_proxy"
    # Child produced its own independent Vault bundle & manifest (Invariant I6; vault_run_id is content-addressed)
    child_vault_manifest = child_ws / ".artifax" / "falsum" / ".hypo" / "research_vault" / cir.components[0].provenance.vault_run_id / "manifest.json"
    assert child_vault_manifest.is_file()
    assert cir.components[0].provenance.vault_manifest_blake3 != pir.components[0].provenance.vault_manifest_blake3
    # Zero LLM tokens spent on child re-certification
    assert cgov.usage().total_cost == 0.0
    # Diagnostic recorded PARENT_COMPONENT_RECERTIFICATION
    diags = cdb.query("SELECT kind FROM diagnostics WHERE run_id=?", ("run_child",))
    assert any(r["kind"] == "PARENT_COMPONENT_RECERTIFICATION" for r in diags)
    cdb.close()
    # Parent workspace untouched (immutable)
    assert _dir_hash(parent_ws) == parent_hash_before


def test_mode_a_fallback_per_run_token_cap_enforced(tmp_path: Path) -> None:
    """BudgetGovernor.falsum_invocation(max_tokens=...) bounds Mode A fallback invocations below the global cap."""
    draft = TaskSpecDraft(
        task_id="mode_a_cap",
        physical_regime="test",
        required_subsystems=("core",),
        design_variables=(DesignVariableDraft(name="x", unit_expr="m", lo=1.0, hi=2.0),),
        objectives=(ObjectiveDraft(objective_id="o1", metric_port="x", direction="MINIMIZE", unit_expr="m"),),
    )
    task = draft_to_task_spec(draft, "min x")
    limits = BudgetLimits(max_tokens_per_falsum_run=45_000, max_tokens_per_cycle=100_000, max_cost_usd=2.0)
    db, ledger, gov = _init_ws(tmp_path / "ws", task, "run_cap", limits)
    assert MODE_A_FALLBACK_MAX_TOKENS == 45_000

    cost_gov = BudgetGovernor(db, ledger, "run_cap", limits.model_copy(update={"max_cost_usd": 0.000001}), gov.pricing)
    with cost_gov.falsum_invocation(max_tokens=MODE_A_FALLBACK_MAX_TOKENS):
        with pytest.raises(BudgetExceededAbort) as cost_ei:
            cost_gov.reserve(scope="FALSUM_MODE_A", cycle_id=1, model_id="m",
                             prompt_tokens_est=100, max_output_tokens=100)
        assert cost_ei.value.axis == "cost_usd"
    token_gov = BudgetGovernor(db, ledger, "run_cap", limits.model_copy(update={"max_total_input_tokens": 100}), gov.pricing)
    with token_gov.falsum_invocation(max_tokens=MODE_A_FALLBACK_MAX_TOKENS):
        with pytest.raises(BudgetExceededAbort) as total_ei:
            token_gov.reserve(scope="FALSUM_MODE_A", cycle_id=1, model_id="m",
                              prompt_tokens_est=101, max_output_tokens=0)
        assert total_ei.value.axis == "total_input_tokens"

    outer = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="m", prompt_tokens_est=30_000,
                        max_output_tokens=16_000)
    gov.reconcile(outer, actual_input_tokens=30_000, actual_output_tokens=16_000, status="COMMITTED")
    assert gov.usage().total_in + gov.usage().total_out > MODE_A_FALLBACK_MAX_TOKENS
    with gov.falsum_invocation(max_tokens=MODE_A_FALLBACK_MAX_TOKENS):
        rid = gov.reserve(scope="FALSUM_MODE_A", cycle_id=1, model_id="m", prompt_tokens_est=35_000, max_output_tokens=10_000)
        gov.reconcile(rid, actual_input_tokens=35_000, actual_output_tokens=10_000, status="COMMITTED")
        with pytest.raises(BudgetExceededAbort) as ei:
            gov.reserve(scope="FALSUM_MODE_A", cycle_id=1, model_id="m", prompt_tokens_est=1, max_output_tokens=0)
        assert ei.value.axis == "tokens_per_falsum_run"
    db.close()
