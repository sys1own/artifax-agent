"""W4 locks: constant-only laws, homogeneous implicit residuals, disjoint tasks and pack-law routing (zero tokens)."""
from __future__ import annotations

from pathlib import Path

import pytest

from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service.lock import derived_constant_names, draft_to_task_spec
from artifax_agent.service.revision import task_to_draft
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB

HULL_GOAL = ("Design a spherical hull. rho_w = 1025 kg/m^3, g = 9.81 m/s^2, h_dive = 3000 m. External pressure "
             "P_ext = rho_w * g * h_dive. Inner radius R in [0.5, 1.2] m and wall t in [0.015, 0.06] m. rho_ti = 4430 kg/m^3. "
             "Hull mass m = rho_ti * (4/3)*pi*((R+t)^3 - R^3). Minimize m. Stress sigma_m = P_ext * R / (2 * t) <= 420e6 Pa.")


def _var(n, lo, hi, u):
    return DesignVariableDraft(name=n, unit_expr=u, lo=lo, hi=hi)


def _const(n, v, u):
    return ConstantDraft(name=n, value=v, unit_expr=u)


def _law(i, lhs, rhs, u):
    return GoverningEquationDraft(equation_id=i, description=i, lhs_expr=lhs, rhs_expr=rhs, unit_expr=u)


def _hull(**over) -> TaskSpecDraft:
    base = dict(
        task_id="hull", physical_regime="spherical shell", required_subsystems=("shell",),
        design_variables=(_var("R", 0.5, 1.2, "m"), _var("t", 0.015, 0.06, "m")),
        objectives=(ObjectiveDraft(objective_id="min_m", metric_port="m", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(ConstraintDraft(constraint_id="stress", description="stress", metric_port="sigma_m",
                                     comparator="<=", threshold=420e6, unit_expr="Pa"),),
        global_constants=(_const("rho_w", 1025.0, "kg/m^3"), _const("g", 9.81, "m/s^2"),
                          _const("h_dive", 3000.0, "m"), _const("rho_ti", 4430.0, "kg/m^3")),
        governing_equations=(_law("pext", "P_ext", "rho_w * g * h_dive", "Pa"),
                             _law("twice", "P_req", "2 * P_ext", "Pa"),
                             _law("mass", "m", "rho_ti * (4/3)*pi*((R+t)^3 - R^3)", "kg"),
                             _law("stress", "sigma_m", "P_ext * R / (2 * t)", "Pa")))
    base.update(over)
    return TaskSpecDraft(**base)


def test_constant_only_laws_are_locked_as_constants() -> None:
    task = draft_to_task_spec(_hull(), HULL_GOAL)
    assert task.global_constants["P_ext"][:2] == (1025.0 * 9.81 * 3000.0, "Pa")
    assert task.global_constants["P_req"][0] == pytest.approx(2 * 1025.0 * 9.81 * 3000.0)
    assert {e.equation_id for e in task.governing_equations} >= {"pext", "twice"}    # expression and sources sealed
    assert derived_constant_names(task) == {"P_ext", "P_req"}
    assert "sigma_m" not in task.global_constants and "m" not in task.global_constants


def test_constant_only_law_binds_downstream_without_a_model() -> None:
    from artifax_agent.control.direct_definition import build_definition_sweep_form

    task = draft_to_task_spec(_hull(), HULL_GOAL)
    form, _source = build_definition_sweep_form(task, "sigma_m")
    assert {p["name"] for p in form["parameters"]} == {"P_ext"}
    assert {s["name"] for s in form["searched"]} == {"R", "t"}


def test_revision_recomputes_derived_constants() -> None:
    task = draft_to_task_spec(_hull(), HULL_GOAL)
    draft = task_to_draft(task)
    assert not {"P_ext", "P_req"} & {c.name for c in draft.global_constants}
    deeper = draft.model_copy(update={"global_constants": tuple(
        c.model_copy(update={"value": 6000.0}) if c.name == "h_dive" else c for c in draft.global_constants)})
    assert draft_to_task_spec(deeper, HULL_GOAL).global_constants["P_ext"][0] == pytest.approx(1025.0 * 9.81 * 6000.0)


def test_derived_constants_are_not_new_assumptions() -> None:
    from artifax_agent.service.assumptions import assumed_laws
    from artifax_agent.service.provenance import classify_provenance

    computed = _hull(global_constants=(*_hull().global_constants, _const("P_ext", 1025.0 * 9.81 * 3000.0, "Pa")))
    for draft in (task_to_draft(draft_to_task_spec(_hull(), HULL_GOAL)), computed):
        prov = classify_provenance(draft, HULL_GOAL)
        flagged = assumed_laws(draft, prov, HULL_GOAL)
        assert not [x for x in flagged if x.startswith(("P_ext", "sigma_m", "m "))], flagged
    assert "P_ext" in classify_provenance(computed, HULL_GOAL).constants


def test_constant_chain_certifies_without_a_model(tmp_path: Path) -> None:
    """`a = c1 * c2`, then a constraint and an objective using `a` and a design variable, is certified without a model call."""
    task = draft_to_task_spec(TaskSpecDraft(
        task_id="const_chain", physical_regime="linear load", required_subsystems=("core",),
        design_variables=(_var("R", 1.0, 2.0, "m"),),
        objectives=(ObjectiveDraft(objective_id="min_load", metric_port="load", direction="MINIMIZE", unit_expr="N",
                                   definition_expr="a * R"),),
        constraints=(ConstraintDraft(constraint_id="floor", description="floor", metric_port="load", comparator=">=",
                                     threshold=12.0, unit_expr="N", definition_expr="a * R"),),
        global_constants=(_const("c1", 5.0, "N/m"), _const("c2", 2.0, "1")),
        governing_equations=(_law("a_def", "a", "c1 * c2", "N/m"),)),
        "c1 = 5 N/m, c2 = 2, a = c1 * c2, load = a * R with R in [1, 2] m. Minimize load subject to load >= 12 N.")
    art = tmp_path / ".artifax"
    art.mkdir(parents=True)
    db = StateDB(art / "state.db")
    limits = BudgetLimits(max_cycles=6, max_cost_usd=1.0)
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
                    ("r", task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"))
    gov = BudgetGovernor(db, BillingLedger(art / "billing_ledger.jsonl"), "r", limits,
                         {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)})

    class _NoModel:
        def __getattr__(self, name: str):
            raise AssertionError(f"no model call is allowed, got {name}")

    fsm = ArtifaxFSM(tmp_path, db=db, governor=gov, task=task, run_id="r", agent=_NoModel(),
                     falsum=FalsumSeam(art / "falsum", budget_hook=gov))
    assert fsm._diagnose() == "RUN_FALSUM"              # bound deterministically: no proposal is asked for
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    assert fsm._post_falsum() == "EVALUATE_TERMINATION"
    ir = fsm.active_ir()
    assert ir is not None and [c.component_id for c in ir.components] == ["def_floor"]
    assert not [b for b in fsm._bottlenecks(ir) if b.bottleneck_id.startswith("B1:")]
    assert gov.usage().total_cost == 0.0
    db.close()


# ------------------------------------------------------------------------------------------------ implicit balances
def _enclosure_task():
    return draft_to_task_spec(TaskSpecDraft(
        task_id="enc", physical_regime="enclosure", required_subsystems=("thermal",),
        design_variables=(_var("R", 0.04, 0.15, "m"), _var("H", 0.1, 0.4, "m")),
        objectives=(ObjectiveDraft(objective_id="min_T", metric_port="T_s", direction="MINIMIZE", unit_expr="K"),),
        constraints=(ConstraintDraft(constraint_id="temp", description="temp", metric_port="T_s", comparator="<=",
                                     threshold=380.0, unit_expr="K"),),
        global_constants=(_const("Q_in", 120.0, "W"), _const("T_a", 300.0, "K"),
                          _const("C_nat", 1.42, "W/(m^2*K^(5/4))"), _const("eps", 0.85, "1"),
                          _const("sigma_sb", 5.670374419e-8, "W/(m^2*K^4)")),
        governing_equations=(_law("area", "A_ht", "2*pi*R*H + pi*R^2", "m^2"),
                             _law("bal", "Q_in",
                                  "A_ht * (C_nat * (T_s - T_a)^(5/4) + eps * sigma_sb * (T_s^4 - T_a^4))", "W"))),
        "Q_in = 120 W, T_a = 300 K, C_nat = 1.42, eps = 0.85, sigma_sb = 5.670374419e-8, R in [0.04, 0.15] m, "
        "H in [0.1, 0.4] m.")


def test_power_balance_with_pi_binds_and_certifies_first_time() -> None:
    from artifax_agent.control.form_projection import preflight_form
    from artifax_agent.control.implicit_binding import build_implicit_balance_form

    built = build_implicit_balance_form(_enclosure_task(), "T_s", "K")
    assert built is not None
    assert preflight_form(built[0], target_id="FIXED_POINT_STABILITY", deep=True) is None


def _power_form(expr: str) -> dict:
    p = lambda n, u, v: {"name": n, "unit": u, "value": v}  # noqa: E731
    return {"schema_version": "invar.form.fixed_point.v1", "scientific_domain": "PHYSICS_THERMO",
            "problem_summary": "plate", "parameters": [p("h_c", "W/(m^2*K)", "10")],
            "searched": [{"name": "A", "unit": "m^2", "low": "0.1", "high": "0.5"}],
            "unknowns": [{"name": "T_s", "unit": "K", "low": "300", "high": "500"}],
            "balances": [{"unknown": "T_s", "kind": "zero_balance", "expr": expr}], "formulas": [],
            "conditions": [{"lhs": "T_s", "op": "<=", "rhs": "450"}], "claim_unit": "K",
            "source_quote": "For every A in [0.1, 0.5] m^2 there is a stable equilibrium T_s in [300, 500] K with "
                            "T_s <= 450 K"}


def test_homogeneous_balance_is_scaled_to_the_unknown_and_mixed_units_are_not() -> None:
    from artifax_agent.control.form_projection import homogenise_zero_balances, preflight_form

    locked = {"Q_in": (120.0, "W"), "T_a": (300.0, "K"), "h_c": (10.0, "W/(m^2*K)")}
    written = _power_form("Q_in - h_c * A * (T_s - T_a)")
    written["parameters"] += [{"name": "Q_in", "unit": "W", "value": "120"}, {"name": "T_a", "unit": "K", "value": "300"}]
    assert "ORACLE_DIMENSION_MISMATCH" in str(preflight_form(written, target_id="FIXED_POINT_STABILITY", deep=True))
    scaled, notes = homogenise_zero_balances(written, locked)
    assert notes and scaled["balances"][0]["expr"].startswith("0.001 * (T_a / Q_in) * (")
    assert preflight_form(scaled, target_id="FIXED_POINT_STABILITY", deep=True) is None
    mixed = _power_form("Q_in - (T_s - T_a)")
    assert homogenise_zero_balances(mixed, locked) == (mixed, [])


# ------------------------------------------------------------------------------------------------ one task per run
def _obj(i, m, d, u, expr=None):
    return ObjectiveDraft(objective_id=i, metric_port=m, direction=d, unit_expr=u, definition_expr=expr)


def _lim(i, m, c, v, u, expr=None):
    return ConstraintDraft(constraint_id=i, description=i, metric_port=m, comparator=c, threshold=v, unit_expr=u,
                           definition_expr=expr)


def _merged() -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="solid_rod_and_heat_engine", physical_regime="rod and engine", required_subsystems=("core",),
        design_variables=(_var("r", 0.005, 0.02, "m"), _var("Q_in", 1e4, 1e5, "W")),
        objectives=(_obj("min_m", "m", "MINIMIZE", "kg", "rho*pi*r^2*L"),
                    _obj("max_w", "W_net", "MAXIMIZE", "W", "eta*Q_in")),
        constraints=(_lim("s", "sigma", "<=", 250e6, "Pa", "F/(pi*r^2)"), _lim("e", "eta", ">=", 0.4, "1")),
        global_constants=(_const("L", 1.0, "m"), _const("rho", 7850.0, "kg/m^3"), _const("F", 5e4, "N")))


def test_two_unrelated_problems_are_refused_at_lock_time() -> None:
    from artifax_agent.service.lock import independent_problems

    draft = _merged()
    assert independent_problems(draft) == [(["Q_in"], ["W_net", "eta"]), (["r"], ["m", "sigma"])]
    with pytest.raises(ConfigError) as err:
        draft_to_task_spec(draft, "rod and engine")
    assert err.value.code == "TASK_DISJOINT_PROBLEMS" and "one design task per run" in str(err.value)


def test_one_system_with_an_untyped_law_still_locks() -> None:
    from artifax_agent.service.lock import independent_problems

    draft = TaskSpecDraft(
        task_id="beam", physical_regime="beam", required_subsystems=("core",),
        design_variables=(_var("w", 0.01, 0.1, "m"), _var("h", 0.01, 0.2, "m")),
        objectives=(_obj("min_m", "m", "MINIMIZE", "kg", "rho*w*h*L"),),
        constraints=(_lim("s", "sigma_max", "<=", 2e8, "Pa"),),          # no equation typed: Pro has to find it
        global_constants=(_const("L", 1.0, "m"), _const("rho", 7850.0, "kg/m^3")))
    assert independent_problems(draft) == []
    assert draft_to_task_spec(draft, "rho = 7850 kg/m^3, L = 1 m").task_id == "beam"


# ------------------------------------------------------------------------------------------------ restated pack laws
def _warp(a_stab: float = 6857.5004, hi: float = 100.0):
    return draft_to_task_spec(TaskSpecDraft(
        task_id="warp", physical_regime="warp stability", required_subsystems=("warp",),
        design_variables=(_var("beta_s", 1.0, hi, "1"),),
        objectives=(_obj("max_beta", "beta_s", "MAXIMIZE", "1"),),
        constraints=(_lim("stab", "P_stab", "<=", 2e7, "W"),),
        global_constants=(_const("A_stab", a_stab, "W"),),
        governing_equations=(_law("p", "P_stab", "A_stab * beta_s^2", "W"),)),
        f"A_stab = {a_stab} W, beta_s in [1, {hi:g}], P_stab = A_stab*beta_s^2 <= 2.0e7 W. Maximize beta_s.",
        physics_profile="SHBT_EXTENDED", epistemic_scope="CONDITIONAL_SHBT_MODEL")


def test_restated_pack_law_is_recognised_only_when_it_is_the_same_law() -> None:
    from artifax_agent.control.direct_definition import matching_pack_law
    from artifax_agent.extensions.shbt.loader import load_shbt_pack

    laws = load_shbt_pack().laws.values()
    law, box = matching_pack_law(_warp(), "P_stab", laws)
    assert law.law_id == "shbt_kdv_warp_stability_power" and box == {"beta_s": (1.0, 100.0)}
    assert matching_pack_law(_warp(a_stab=7000.0), "P_stab", laws) is None      # a different law
    assert matching_pack_law(_warp(hi=200.0), "P_stab", laws) is None           # outside the law's own box


def test_restated_pack_law_is_admitted_through_the_pack(tmp_path: Path) -> None:
    task = _warp()
    art = tmp_path / ".artifax"
    art.mkdir(parents=True)
    db = StateDB(art / "state.db")
    limits = BudgetLimits(max_cycles=3, max_cost_usd=1.0)
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
                    ("r", task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"))
    gov = BudgetGovernor(db, BillingLedger(art / "billing_ledger.jsonl"), "r", limits,
                         {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)})

    class _NoModel:
        def __getattr__(self, name: str):
            raise AssertionError(f"no model call is allowed, got {name}")

    fsm = ArtifaxFSM(tmp_path, db=db, governor=gov, task=task, run_id="r", agent=_NoModel(),
                     falsum=FalsumSeam(art / "falsum", budget_hook=gov))
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm.ctx["proposal"]["shbt_law_id"] == "shbt_kdv_warp_stability_power"
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    assert fsm._post_falsum() == "EVALUATE_TERMINATION"
    assert fsm.ctx["pack_components"] == ["pack_shbt_kdv_warp_stability_power"]
    assert gov.usage().total_cost == 0.0
    db.close()
