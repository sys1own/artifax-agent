"""v1.3 regression tests for §5.1: machine-locked metric definitions & governing equations.

Proves:
1. Backward compatibility: TaskSpec without definition_expr / governing_equations omits those keys from
   canonical JCS payloads and preserves exact historical 0x10 BLAKE3 digests.
2. L3_METRIC_DEFINITION_MISMATCH rejects a Falsum-certified component computing `drag_proxy = M * R_n`
   when ObjectiveSpec.definition_expr == "M^2 * R_n" (reproducing L-A3d attempt 3), and admits the true
   `M^2 * R_n` component cleanly.
3. L3_GOVERNING_EQUATION_MISMATCH rejects a loose envelope violating a locked radiative-convective
   equality and admits a true IMPLICIT_RESIDUAL component solving the balance via Rust
   DEUFLHARD_NEWTON_ANDERSON with 32-pt differential parity.
4. Zero-LLM deterministic direct-formula binding certifies a locked definition_expr via Mode B -> Vault v2.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.composition.system_ir import auto_wire, build_system_ir, lock_task_spec
from artifax_agent.composition.vault_admission import AdmittedComponent, admit_bundle
from artifax_agent.consistency.pipeline import integrate
from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    GoverningEquationDraft,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.schemas.system_ir import FidelityTier
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.sealing import TAG_TASK_SPEC_LOCK, canonical_json, seal
from artifax_agent.storage.state_db import StateDB


def _admit_mode_b(ws: Path, form: dict, *, component_id: str, subsystem: str = "aero") -> AdmittedComponent:
    seam = FalsumSeam(ws)
    env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=form, target_id="PARAM_SWEEP_UNIVERSAL", cycle_id=1)
    assert env.verdict.value in ("VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"), (
        f"Mode B failed: {env.verdict} {env.reason_code}"
    )
    adm = admit_bundle(
        ws,
        env.vault_run_id,
        expected_manifest_digest=env.vault_manifest_blake3,
        component_id=component_id,
        subsystem_tag=subsystem,
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        cycle_id=1,
    )
    assert isinstance(adm, AdmittedComponent)
    return adm


def test_task_spec_digest_backward_compatible_when_new_fields_unset() -> None:
    """Omitting definition_expr and governing_equations keeps the exact legacy 0x10 JCS payload and digest."""
    draft = TaskSpecDraft(
        task_id="legacy_compat",
        physical_regime="steady conduction",
        required_subsystems=("thermal",),
        design_variables=(DesignVariableDraft(name="L", unit_expr="m", lo=0.01, hi=0.1),),
        objectives=(ObjectiveDraft(objective_id="obj_x", metric_port="L", direction="MINIMIZE", unit_expr="m"),),
        constraints=(ConstraintDraft(constraint_id="c_max", description="cap", metric_port="L", comparator="<=", threshold=0.08, unit_expr="m"),),
    )
    task = draft_to_task_spec(draft, "minimize L <= 0.08 m")
    dumped = task.model_dump(mode="json", exclude={"task_lock_blake3"})
    assert "governing_equations" not in dumped
    assert "definition_expr" not in dumped["objectives"][0]
    assert "definition_expr" not in dumped["constraints"][0]
    assert task.task_lock_blake3 == seal(TAG_TASK_SPEC_LOCK, dumped)
    assert '"governing_equations"' not in canonical_json(dumped)


def test_lock_time_rejects_dimensionally_invalid_definition_expr() -> None:
    draft = TaskSpecDraft(
        task_id="bad_def_dim",
        physical_regime="hypersonic",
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
                unit_expr="W",  # wrong unit for M^2 * R_n [m]
                definition_expr="M^2 * R_n",
            ),
        ),
    )
    with pytest.raises(ConfigError) as ei:
        draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n")
    assert ei.value.code == "L1_UNIT_DIMENSION_MISMATCH"


def test_l3_rejects_wrong_metric_definition_and_admits_true_definition(tmp_path: Path) -> None:
    """Reproduces L-A3d attempt 3: rejects `drag_proxy = M * R_n` and admits `drag_proxy = M^2 * R_n`."""
    draft = TaskSpecDraft(
        task_id="la3d_def_lock",
        physical_regime="hypersonic stagnation",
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
    )
    task = draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n for M in [5, 8], R_n in [0.01, 0.05] m")

    wrong_form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "wrong drag proxy M * R_n",
        "quantifier": "forall_domain",
        "parameters": [],
        "searched": [
            {"name": "M", "unit": "1", "low": "5.0", "high": "8.0"},
            {"name": "R_n", "unit": "m", "low": "0.01", "high": "0.05"},
        ],
        "formulas": [{"name": "drag_proxy", "unit": "m", "expr": "M * R_n"}],
        "extrema": [],
        "conditions": [{"lhs": "drag_proxy", "op": "<=", "rhs": "0.5"}],
        "claim_unit": "m",
        "source_quote": "For every M in [5.0, 8.0] and R_n in [0.01, 0.05] m, drag_proxy <= 0.5 m",
    }
    wrong_comp = _admit_mode_b(tmp_path / "vault_wrong", wrong_form, component_id="wrong_drag").component
    ir_wrong = build_system_ir(task, [wrong_comp], auto_wire(task, [wrong_comp]), snapshot_seq=0, parent_digest=None)
    out_wrong = integrate(ir_wrong, task, wrong_comp.component_id, workdir=tmp_path / "gate_wrong")
    assert not out_wrong.passed
    assert out_wrong.code == "L3_METRIC_DEFINITION_MISMATCH"
    assert "M^2 * R_n" in out_wrong.report.diagnostic_summary

    true_form = json.loads(json.dumps(wrong_form))
    true_form["problem_summary"] = "true drag proxy M^2 * R_n"
    true_form["formulas"] = [{"name": "drag_proxy", "unit": "m", "expr": "M^2 * R_n"}]
    true_form["conditions"] = [{"lhs": "drag_proxy", "op": "<=", "rhs": "3.5"}]
    true_form["source_quote"] = "For every M in [5.0, 8.0] and R_n in [0.01, 0.05] m, drag_proxy <= 3.5 m"
    true_comp = _admit_mode_b(tmp_path / "vault_true", true_form, component_id="true_drag").component
    ir_true = build_system_ir(task, [true_comp], auto_wire(task, [true_comp]), snapshot_seq=0, parent_digest=None)
    out_true = integrate(ir_true, task, true_comp.component_id, workdir=tmp_path / "gate_true")
    assert out_true.passed, out_true.report.diagnostic_summary


def test_l3_governing_equation_rejects_envelope_and_admits_implicit_newton(tmp_path: Path) -> None:
    """Rejects a loose T_wall envelope via L3_GOVERNING_EQUATION_MISMATCH and admits a true IMPLICIT_RESIDUAL balance."""
    draft = TaskSpecDraft(
        task_id="wall_eq_test",
        physical_regime="radiative-convective wall equilibrium",
        required_subsystems=("thermal",),
        design_variables=(
            DesignVariableDraft(name="thick_w", unit_expr="m", lo=0.005, hi=0.02),
            DesignVariableDraft(name="q_aero", unit_expr="W/m^2", lo=5e5, hi=1.5e6),
        ),
        objectives=(
            ObjectiveDraft(objective_id="wall_temp", metric_port="T_wall", direction="MINIMIZE", unit_expr="K", hypervolume_ref=2500.0),
        ),
        constraints=(
            ConstraintDraft(constraint_id="tw_cap", description="wall temp cap", metric_port="T_wall", comparator="<=", threshold=1800.0, unit_expr="K"),
        ),
        global_constants=(
            ConstantDraft(name="eps", value=0.85, unit_expr="1"),
            ConstantDraft(name="sigma", value=5.670374419e-8, unit_expr="W/(m^2*K^4)"),
            ConstantDraft(name="k_w", value=20.0, unit_expr="W/(m*K)"),
            ConstantDraft(name="T_c", value=400.0, unit_expr="K"),
        ),
        governing_equations=(
            GoverningEquationDraft(
                equation_id="wall_balance",
                description="steady radiative-conductive wall balance",
                lhs_expr="q_aero",
                rhs_expr="eps * sigma * T_wall^4 + (k_w / thick_w) * (T_wall - T_c)",
                unit_expr="W/m^2",
                rel_tolerance=1e-3,
            ),
        ),
    )
    task = draft_to_task_spec(draft, "steady radiative-conductive wall balance")

    # 1. Loose linear conduction-only envelope (ignores radiation -> violates governing equality!)
    env_form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "conduction-only wall temp upper bound",
        "quantifier": "forall_domain",
        "parameters": [
            {"name": "k_w", "unit": "W/(m*K)", "value": "20.0"},
            {"name": "T_c", "unit": "K", "value": "400.0"},
        ],
        "searched": [
            {"name": "thick_w", "unit": "m", "low": "0.005", "high": "0.02"},
            {"name": "q_aero", "unit": "W/m^2", "low": "500000", "high": "1500000"},
        ],
        "formulas": [{"name": "T_wall", "unit": "K", "expr": "T_c + q_aero * thick_w / k_w"}],
        "extrema": [],
        "conditions": [{"lhs": "T_wall", "op": "<=", "rhs": "2000"}],
        "claim_unit": "K",
        "source_quote": "For every thick_w in [0.005, 0.02] m and q_aero in [500000, 1500000] W/m^2, T_wall <= 2000 K",
    }
    env_comp = _admit_mode_b(tmp_path / "vault_env", env_form, component_id="tw_envelope", subsystem="thermal").component
    ir_env = build_system_ir(task, [env_comp], auto_wire(task, [env_comp]), snapshot_seq=0, parent_digest=None)
    out_env = integrate(ir_env, task, env_comp.component_id, workdir=tmp_path / "gate_env")
    assert not out_env.passed
    assert out_env.code == "L3_GOVERNING_EQUATION_MISMATCH"

    # 2. True implicit radiative-conductive wall balance (FIXED_POINT_STABILITY -> Rust DEUFLHARD_NEWTON_ANDERSON)
    imp_form = {
        "schema_version": "invar.form.fixed_point.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "radiative-conductive wall equilibrium",
        "parameters": [
            {"name": "eps", "unit": "1", "value": "0.85"},
            {"name": "sigma", "unit": "W/(m^2*K^4)", "value": "5.670374419e-8"},
            {"name": "k_w", "unit": "W/(m*K)", "value": "20.0"},
            {"name": "T_c", "unit": "K", "value": "400.0"},
        ],
        "searched": [
            {"name": "thick_w", "unit": "m", "low": "0.005", "high": "0.02"},
            {"name": "q_aero", "unit": "W/m^2", "low": "500000", "high": "1500000"},
        ],
        "unknowns": [{"name": "T_wall", "unit": "K", "low": "400.0", "high": "2500.0"}],
        "balances": [
            {"unknown": "T_wall", "kind": "zero_balance", "expr": "0.001 * ((q_aero - eps * sigma * T_wall^4) * thick_w / k_w - (T_wall - T_c))"}
        ],
        "formulas": [],
        "conditions": [{"lhs": "T_wall", "op": "<=", "rhs": "2000.0"}],
        "claim_unit": "K",
        "source_quote": "For every thick_w in [0.005, 0.02] m and q_aero in [500000, 1500000] W/m^2 there is a stable equilibrium T_wall in [400.0, 2500.0] K with T_wall <= 2000.0 K",
    }
    seam = FalsumSeam(tmp_path / "vault_imp")
    env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=imp_form, target_id="FIXED_POINT_STABILITY", cycle_id=1)
    assert env.verdict.value == "VERIFIED_DISCOVERY", f"Implicit Mode B failed: {env.verdict} {env.reason_code}"
    adm = admit_bundle(
        tmp_path / "vault_imp",
        env.vault_run_id,
        expected_manifest_digest=env.vault_manifest_blake3,
        component_id="tw_implicit",
        subsystem_tag="thermal",
        fidelity_tier=FidelityTier.VARIABLE_PROPERTY_THERMO,
        cycle_id=1,
    )
    assert isinstance(adm, AdmittedComponent)
    imp_comp = adm.component
    ir_imp = build_system_ir(task, [imp_comp], auto_wire(task, [imp_comp]), snapshot_seq=0, parent_digest=None)
    assert any(b.solver_strategy == "DEUFLHARD_NEWTON_ANDERSON" for b in ir_imp.execution_plan)
    out_imp = integrate(ir_imp, task, imp_comp.component_id, workdir=tmp_path / "gate_imp")
    assert out_imp.passed, out_imp.report.diagnostic_summary
    assert out_imp.l3 is not None and out_imp.l3.diff is not None and out_imp.l3.diff.passed


def test_zero_llm_direct_definition_binding_certifies_objective(tmp_path: Path) -> None:
    """ArtifaxFSM deterministically binds and certifies a locked definition_expr at 0 LLM tokens."""
    draft = TaskSpecDraft(
        task_id="direct_def_zero_llm",
        physical_regime="hypersonic proxy",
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
                target_value=0.30,
                definition_expr="M^2 * R_n",
            ),
        ),
    )
    task = draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n")
    art = tmp_path / ".artifax"
    art.mkdir(parents=True)
    db = StateDB(art / "state.db")
    ledger = BillingLedger(art / "billing_ledger.jsonl")
    run_id = "run_direct_def"
    limits = BudgetLimits(max_cycles=2, max_cost_usd=1.0)
    with db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"),
        )
    gov = BudgetGovernor(db, ledger, run_id, limits, {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)})

    class _FailIfCalledAgent:
        def propose_hypothesis(self, *a, **kw):
            raise AssertionError("LLM must not be called when direct definition binding applies")

    fsm = ArtifaxFSM(
        tmp_path, db=db, governor=gov, task=task, run_id=run_id,
        agent=_FailIfCalledAgent(), falsum=FalsumSeam(art / "falsum", budget_hook=gov),
    )
    # Run Cycle 1 only by stepping through _diagnose -> _run_falsum -> _post_falsum
    nxt = fsm._diagnose()
    assert nxt == "RUN_FALSUM"
    nxt = fsm._run_falsum()
    assert nxt == "PROPOSE_WIRING"
    nxt = fsm._post_falsum()
    assert nxt == "EVALUATE_TERMINATION"
    ir = fsm.active_ir()
    assert ir is not None and len(ir.components) == 1
    assert ir.components[0].component_id == "def_drag_proxy"
    assert gov.usage().total_cost == 0.0
    db.close()
