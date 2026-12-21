"""Zero-token FSM & revision execution robustness tests (bound widening, gap extension, infeasible-parent relaxation)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from artifax_agent.control.bottleneck import Bottleneck
from artifax_agent.control.cycle_brief import build_brief
from artifax_agent.control.widened_recert import widen_form_to_child_box
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.service.lineage import InheritedContext, ParentHeader, build_inherited_context
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.readonly import audit_workspace
from tests.artifax.synth import comp, q7, system, wire


def _cryo_task(*, d2_lo: float = 0.01, q_def: str = "dT / (d_1 / k_1 + d_2 / k_2)",
               extra_dvs: tuple[DesignVariableDraft, ...] = (),
               extra_consts: tuple[ConstantDraft, ...] = (),
               extra_constraints: tuple[ConstraintDraft, ...] = ()):
    draft = TaskSpecDraft(
        task_id="cryo_stack",
        physical_regime="Steady-state layered cryogenic thermal protection stack.",
        required_subsystems=("thermal_conduction", "geometry"),
        design_variables=(
            DesignVariableDraft(name="d_1", unit_expr="m", lo=0.01, hi=0.15),
            DesignVariableDraft(name="d_2", unit_expr="m", lo=d2_lo, hi=0.15),
            *extra_dvs,
        ),
        objectives=(
            ObjectiveDraft(objective_id="min_q", metric_port="q_flux", direction="MINIMIZE",
                           unit_expr="W/m^2", definition_expr=q_def),
            ObjectiveDraft(objective_id="min_d", metric_port="d_tot", direction="MINIMIZE",
                           unit_expr="m", definition_expr="d_1 + d_2"),
        ),
        constraints=(
            ConstraintDraft(constraint_id="c_flux", description="Heat flux cap", metric_port="q_flux",
                            comparator="<=", threshold=150.0, unit_expr="W/m^2"),
            *extra_constraints,
        ),
        global_constants=(
            ConstantDraft(name="k_1", value=0.03, unit_expr="W/(m*K)"),
            ConstantDraft(name="k_2", value=0.08, unit_expr="W/(m*K)"),
            ConstantDraft(name="dT", value=223.0, unit_expr="K"),
            *extra_consts,
        ),
    )
    return draft_to_task_spec(draft, "Cryogenic thermal protection stack.")


def test_widen_form_rederives_multi_condition_envelope_bounds() -> None:
    """widen_form_to_child_box re-derives BOTH upper and lower envelope bounds on multi-condition sweep forms."""
    parent_form = {
        "schema_version": "invar.form.sweep.v1",
        "source_quote": "For d_1 in [0.01, 0.15] and d_2 in [0.01, 0.15], q_flux <= 500.",
        "parameters": [
            {"name": "k_1", "value": "0.03", "unit": "W/(m*K)"},
            {"name": "k_2", "value": "0.08", "unit": "W/(m*K)"},
            {"name": "dT", "value": "223", "unit": "K"},
        ],
        "searched": [
            {"name": "d_1", "low": "0.01", "high": "0.15", "unit": "m"},
            {"name": "d_2", "low": "0.01", "high": "0.15", "unit": "m"},
        ],
        "formulas": [
            {"name": "q_flux", "expr": "dT / (d_1 / k_1 + d_2 / k_2)", "unit": "W/m^2"},
        ],
        "conditions": [
            {"lhs": "q_flux", "op": ">=", "rhs": "10", "unit": "W/m^2"},
            {"lhs": "q_flux", "op": "<=", "rhs": "500", "unit": "W/m^2"},
        ],
    }
    child_task = _cryo_task(d2_lo=0.002)
    child_dvs = {d.name: d for d in child_task.design_variables}
    widened = widen_form_to_child_box(parent_form, child_dvs)
    assert widened is not None
    d2_entry = next(s for s in widened["searched"] if s["name"] == "d_2")
    assert float(d2_entry["low"]) == pytest.approx(0.002)
    # At (d_1=0.01, d_2=0.002), q_flux = 223 / (0.01/0.03 + 0.002/0.08) ~= 622.3 > 500; upper bound must widen above 622.3
    ub = next(c for c in widened["conditions"] if c["op"] == "<=")
    assert float(ub["rhs"]) > 622.3


def test_cycle_brief_separates_already_recertified_parent_components() -> None:
    """StatelessCycleBrief marks already-recertified parent components as active so Pro focuses on open bottlenecks."""
    from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE

    task = _cryo_task(
        extra_consts=(
            ConstantDraft(name="rho_1", value=120.0, unit_expr="kg/m^3"),
            ConstantDraft(name="rho_2", value=180.0, unit_expr="kg/m^3"),
        ),
        extra_constraints=(
            ConstraintDraft(
                constraint_id="c_mass", description="Areal mass cap", metric_port="m_areal",
                comparator="<=", threshold=25.0, unit_expr="kg/m^2",
                definition_expr="rho_1 * d_1 + rho_2 * d_2",
            ),
        ),
    )
    c1 = comp(
        "thermal_conduction",
        inputs={"d_1": (0.01, 0.15), "d_2": (0.01, 0.15)},
        outputs={"q_flux": "dT / (d_1 / k_1 + d_2 / k_2)", "d_tot": "d_1 + d_2"},
        consts={"k_1": 0.03, "k_2": 0.08, "dT": 223.0},
        units={
            "d_1": ("m", q7("m")), "d_2": ("m", q7("m")),
            "d_tot": ("m", q7("m")), "q_flux": ("W/m^2", q7("W/m^2")),
            "k_1": ("W/(m*K)", q7("W/(m*K)")), "k_2": ("W/(m*K)", q7("W/(m*K)")), "dT": ("K", q7("K")),
        },
    )
    ir = system(
        task,
        [c1],
        [
            wire(DESIGN_VAR, "d_1", "thermal_conduction", "d_1"),
            wire(DESIGN_VAR, "d_2", "thermal_conduction", "d_2"),
            wire("thermal_conduction", "q_flux", OBJECTIVE, "min_q"),
            wire("thermal_conduction", "d_tot", OBJECTIVE, "min_d"),
            wire("thermal_conduction", "q_flux", CONSTRAINT, "c_flux"),
        ],
        seq=0,
    )
    inherited = InheritedContext(
        parent_header=ParentHeader(
            project_id="cryo-parent", task_id="cryo_stack", task_lock_blake3="a" * 64,
            run_id="run_parent", terminal_verdict="PARETO_CONVERGED_CERTIFIED",
        ),
        vault_receipts=[
            {"component_id": "thermal_conduction", "vault_run_id": "vrun_1234567890", "manifest_blake3": "b" * 64},
            {"component_id": "unrecertified_aux", "vault_run_id": "vrun_0987654321", "manifest_blake3": "c" * 64},
        ],
    )
    bns = [Bottleneck(bottleneck_id="B1:c_mass", tier=1, score=100.0, intent="NEW_SUBSYSTEM_MODEL",
                      summary="Constraint c_mass (m_areal) is unbound.")]
    brief = build_brief(task, ir, front=[], bottlenecks=bns, refutations=[], phase="MODEL_BUILD",
                        directive="Close open bottlenecks.", inherited=inherited)
    b_block = brief.blocks["B"]
    assert "ALREADY certified & active" in b_block
    assert "thermal_conduction" in b_block
    assert "unrecertified_aux" in b_block


def test_parent_recertification_skips_stale_component_when_child_changes_formula(tmp_path: Path) -> None:
    """If a revision modifies q_flux's locked formula (e.g. adds a 3rd layer d_3), stale 2-layer parent form is skipped."""
    from artifax_agent.control.fsm import ArtifaxFSM
    from artifax_agent.governance.budget_governor import BudgetGovernor
    from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
    from artifax_agent.storage.billing_ledger import BillingLedger
    from artifax_agent.storage.state_db import StateDB, utc_now

    parent_task = _cryo_task(d2_lo=0.01)
    child_task = _cryo_task(
        d2_lo=0.01,
        q_def="dT / (d_1 / k_1 + d_2 / k_2 + d_3 / k_3)",
        extra_dvs=(DesignVariableDraft(name="d_3", unit_expr="m", lo=0.01, hi=0.10),),
        extra_consts=(ConstantDraft(name="k_3", value=0.05, unit_expr="W/(m*K)"),),
    )
    parent_form = {
        "schema_version": "invar.form.sweep.v1",
        "source_quote": "2-layer conduction q_flux = dT / (d_1/k_1 + d_2/k_2) <= 500.",
        "parameters": [
            {"name": "k_1", "value": "0.03", "unit": "W/(m*K)"},
            {"name": "k_2", "value": "0.08", "unit": "W/(m*K)"},
            {"name": "dT", "value": "223", "unit": "K"},
        ],
        "searched": [
            {"name": "d_1", "low": "0.01", "high": "0.15", "unit": "m"},
            {"name": "d_2", "low": "0.01", "high": "0.15", "unit": "m"},
        ],
        "formulas": [
            {"name": "q_flux", "expr": "dT / (d_1 / k_1 + d_2 / k_2)", "unit": "W/m^2"},
        ],
        "conditions": [
            {"lhs": "q_flux", "op": "<=", "rhs": "500", "unit": "W/m^2"},
        ],
    }
    inherited = InheritedContext(
        parent_header=ParentHeader(
            project_id="cryo-parent", task_id="cryo_stack", task_lock_blake3=parent_task.task_lock_blake3,
            run_id="run_parent", terminal_verdict="PARETO_CONVERGED_CERTIFIED",
        ),
        parent_task_spec=parent_task.model_dump(mode="json"),
        reusable_forms=[{
            "component_id": "thermal_conduction",
            "subsystem_tag": "thermal_conduction",
            "fidelity_tier": 2,
            "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
            "structured_target_form": parent_form,
        }],
    )

    ws = tmp_path / "child"
    (ws / ".artifax").mkdir(parents=True)
    db = StateDB(ws / ".artifax" / "workspace_state.sqlite", read_only=False)
    limits = BudgetLimits(max_cost_usd=1.0, max_cycles=4)
    run_id = "run_child_test"
    with db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
            (run_id, child_task.task_lock_blake3, child_task.model_dump_json(), limits.model_dump_json(),
             "INIT", utc_now(), utc_now()),
        )
    gov = BudgetGovernor(
        db, BillingLedger(ws / ".artifax" / "billing_ledger.jsonl"), run_id, limits,
        {"fake-pro": ModelPricingRate(model_id="fake-pro", input_usd_per_1m=1.0, output_usd_per_1m=3.0)},
    )
    fsm = ArtifaxFSM(ws, db=db, run_id=run_id, task=child_task, governor=gov, agent=None, falsum=None, inherited=inherited)  # type: ignore[arg-type]
    bns = [Bottleneck(bottleneck_id="B1:min_q", tier=1, score=100.0, intent="NEW_SUBSYSTEM_MODEL",
                      summary="Objective min_q (q_flux) is unbound.")]
    prop = fsm._try_deterministic_proposal(None, bns)
    # Must NOT return the stale 2-layer parent component 'thermal_conduction'
    assert prop is None or prop.candidate_component_id != "thermal_conduction"
    if prop is not None:
        # If direct-definition binding fired instead, it must bind the NEW 3-layer formula with d_3!
        searched_names = {s["name"] for s in (prop.structured_target_form or {}).get("searched", [])}
        assert "d_3" in searched_names
    db.close()


def test_infeasible_parent_relaxation_revision_allowed_and_audits_clean(tmp_path: Path) -> None:
    """A DEFINITIVE_INFEASIBILITY_CERTIFIED parent that passes audit_workspace can fork a relaxation revision."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from artifax_agent.web.config import WebConfig
    from artifax_agent.web.server import create_app
    from tests.artifax.web.conftest import PRICING_FIXTURE, seed_workspace

    projects_dir = tmp_path / "projects"
    parent_ws = seed_workspace(
        projects_dir / "infeas-parent",
        verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED",
        fsm_state="DEFINITIVE_INFEASIBILITY_CERTIFIED",
        with_ir=False,
    )
    assert audit_workspace(parent_ws)["passed"] is True

    ctx, _ = build_inherited_context(parent_ws, parent_project_id="infeas-parent")
    assert ctx.parent_header.terminal_verdict == "DEFINITIVE_INFEASIBILITY_CERTIFIED"

    cfg = WebConfig(
        projects_dir=projects_dir,
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
    )
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    client = TestClient(app, base_url="http://127.0.0.1")

    det = client.get("/api/v1/projects/infeas-parent").json()
    assert det["status"] == "CERTIFIED_INFEASIBLE"
    assert "iterate" in det["allowed_intents"]
