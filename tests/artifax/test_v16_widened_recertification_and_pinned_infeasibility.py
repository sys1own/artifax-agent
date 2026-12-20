"""v1.6 zero-token regression tests: N3 widened parent re-certification and L1 sound pinned-constant infeasibility.

N3: a Linked Revision that widens a design-variable bound first re-certifies the parent's own Mode B form over the CHILD's wider
box at 0 LLM tokens (100 % certified coverage in cycle 1); when Falsum falsifies the claim on the wider box the same component
is certified on the parent box (the old PARTIAL_OVERLAP + B2 path), never silently widened.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from artifax_agent.control import fsm as fsm_module
from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.control.widened_recert import widen_form_to_child_box
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft,
                                          TaskSpecDelta, TaskSpecDraft)
from artifax_agent.service.lineage import build_inherited_context
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.revision import apply_delta, task_to_draft
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB


def _init_ws(ws: Path, task, run_id: str, limits: BudgetLimits):
    from artifax_agent.service import DB_NAME, LEDGER_NAME
    art = ws / ".artifax"
    art.mkdir(parents=True, exist_ok=True)
    db = StateDB(art / DB_NAME)
    ledger = BillingLedger(art / LEDGER_NAME)
    with db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "fsm_context_json, current_cycle, started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT", "{}", 0, "t", "t"))
    pricing = {"m": ModelPricingRate(model_id="m", input_usd_per_1m=1.0, output_usd_per_1m=1.0)}
    return db, ledger, BudgetGovernor(db, ledger, run_id, limits, pricing)


class _NoCallAgent:
    def propose_hypothesis(self, *a, **kw):
        raise AssertionError("LLM must not be called for deterministic Mode B recertification")


def _parent_task():
    draft = TaskSpecDraft(
        task_id="rev_parent", physical_regime="simple drag proxy", required_subsystems=("aero",),
        design_variables=(DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
                          DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05)),
        objectives=(ObjectiveDraft(objective_id="drag_proxy", metric_port="drag_proxy", direction="MINIMIZE", unit_expr="m",
                                   hypervolume_ref=5.0, definition_expr="M^2 * R_n"),),
        global_constants=(ConstantDraft(name="a_sound", value=295.0, unit_expr="m/s"),))
    return draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n for M in [5, 8]")


def _certified_parent(tmp_path: Path, sim_target_dir: Path):
    parent_ws = tmp_path / "parent"
    task = _parent_task()
    limits = BudgetLimits(max_cycles=4, max_cost_usd=1.0)
    pdb, _, pgov = _init_ws(parent_ws, task, "run_parent", limits)
    pfsm = ArtifaxFSM(parent_ws, db=pdb, governor=pgov, task=task, run_id="run_parent", agent=_NoCallAgent(),
                      falsum=FalsumSeam(parent_ws / ".artifax" / "falsum", budget_hook=pgov), cargo_target_dir=sim_target_dir)
    assert pfsm._diagnose() == "RUN_FALSUM"
    assert pfsm._run_falsum() == "PROPOSE_WIRING"
    assert pfsm._post_falsum() == "EVALUATE_TERMINATION"
    pdb.checkpoint()
    pdb.close()
    inherited, _ = build_inherited_context(parent_ws, parent_project_id="proj_parent")
    return task, inherited


def _child(tmp_path: Path, parent_task, inherited, sim_target_dir: Path):
    delta = TaskSpecDelta(
        set_design_variables=(DesignVariableDraft(name="M", unit_expr="1", lo=3.0, hi=10.0),),
        rationale="widen M to [3, 10]")
    child_task = draft_to_task_spec(apply_delta(task_to_draft(parent_task), delta), "widen M to [3, 10]")
    child_ws = tmp_path / "child"
    limits = BudgetLimits(max_cycles=4, max_cost_usd=1.0)
    cdb, _, cgov = _init_ws(child_ws, child_task, "run_child", limits)
    cfsm = ArtifaxFSM(child_ws, db=cdb, governor=cgov, task=child_task, run_id="run_child", agent=_NoCallAgent(),
                      falsum=FalsumSeam(child_ws / ".artifax" / "falsum", budget_hook=cgov), inherited=inherited,
                      cargo_target_dir=sim_target_dir)
    return cfsm, cdb, cgov


def test_widen_form_to_child_box_rederives_the_envelope_bound_and_the_quote() -> None:
    class _Dv:
        lo, hi = 3.0, 10.0

    form = {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "quantifier": "forall_domain",
            "parameters": [], "searched": [{"name": "M", "unit": "1", "low": "5", "high": "8"}],
            "formulas": [{"name": "d", "unit": "1", "expr": "M^2"}], "extrema": [],
            "conditions": [{"lhs": "d", "op": "<=", "rhs": "81"}], "claim_unit": "1",
            "source_quote": "For every M in [5, 8] 1, d <= 81 1"}
    wide = widen_form_to_child_box(form, {"M": _Dv()})
    assert wide is not None
    assert (wide["searched"][0]["low"], wide["searched"][0]["high"]) == ("3", "10")
    assert float(wide["conditions"][0]["rhs"]) >= 100.0                         # M^2 at the new corner
    assert "[3, 10]" in wide["source_quote"] and "[5, 8]" not in wide["source_quote"]
    assert form["searched"][0]["high"] == "8"                                    # the parent's form is not mutated

    class _Same:
        lo, hi = 6.0, 7.0

    assert widen_form_to_child_box(form, {"M": _Same()}) is None                 # a narrower child needs no widening


def test_widened_box_recertification_is_zero_llm_and_covers_the_child_box(tmp_path: Path, sim_target_dir: Path) -> None:
    parent_task, inherited = _certified_parent(tmp_path, sim_target_dir)
    cfsm, cdb, cgov = _child(tmp_path, parent_task, inherited, sim_target_dir)
    assert cfsm._diagnose() == "RUN_FALSUM"
    assert cfsm._run_falsum() == "PROPOSE_WIRING"
    assert cfsm._post_falsum() == "EVALUATE_TERMINATION"
    comp = cfsm.active_ir().components[0]
    port = next(p for p in comp.ports if p.name == "M")
    assert (port.domain_lo, port.domain_hi) == (3.0, 10.0)                       # certified over the CHILD box, cycle 1
    assert cgov.usage().total_cost == 0.0
    box = [r for r in cdb.query("SELECT kind, payload_json FROM diagnostics WHERE run_id=?", ("run_child",))
           if r["kind"] == "PARENT_COMPONENT_RECERTIFICATION"]
    assert box and '"box": "CHILD_WIDENED"' in box[0]["payload_json"]
    cdb.close()


def _too_tight(monkeypatch: pytest.MonkeyPatch) -> None:
    real = fsm_module.widen_form_to_child_box

    def too_tight(form, dvs):
        wide = real(form, dvs)
        wide["conditions"][0]["rhs"] = form["conditions"][0]["rhs"]              # the parent's bound: false at M = 10
        wide["source_quote"] = form["source_quote"].replace("[5, 8]", "[3, 10]")
        return wide

    monkeypatch.setattr(fsm_module, "widen_form_to_child_box", too_tight)


def test_a_claim_the_dry_compile_refuses_on_the_widened_box_falls_back_in_the_same_cycle(
        tmp_path: Path, sim_target_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent_task, inherited = _certified_parent(tmp_path, sim_target_dir)
    _too_tight(monkeypatch)
    cfsm, cdb, cgov = _child(tmp_path, parent_task, inherited, sim_target_dir)
    assert cfsm._diagnose() == "RUN_FALSUM"
    assert cfsm._run_falsum() == "PROPOSE_WIRING"
    assert cfsm._post_falsum() == "EVALUATE_TERMINATION"
    port = next(p for p in cfsm.active_ir().components[0].ports if p.name == "M")
    assert (port.domain_lo, port.domain_hi) == (5.0, 8.0)                        # parent box (B2 extends it later)
    kinds = [r["kind"] for r in cdb.query("SELECT kind FROM diagnostics WHERE run_id=? ORDER BY seq", ("run_child",))]
    assert "PARENT_WIDENED_RECERTIFICATION_REFUSED" in kinds and cgov.usage().total_cost == 0.0
    cdb.close()


def test_a_widened_attempt_that_did_not_commit_is_followed_by_exactly_one_parent_box_attempt(
        tmp_path: Path, sim_target_dir: Path) -> None:
    """A widened attempt that leaves no component behind (a gate refusal, a budget cap, an inconclusive run) is retried ONCE on
    the parent box; a second miss is final (the reasoning route takes over), so the loop can never spin on one parent form."""
    parent_task, inherited = _certified_parent(tmp_path, sim_target_dir)
    cfsm, cdb, cgov = _child(tmp_path, parent_task, inherited, sim_target_dir)
    bns = cfsm._bottlenecks(None)
    first = cfsm._try_deterministic_proposal(None, bns)
    assert first is not None and first.structured_target_form["searched"][0]["high"] == "10"       # widened
    second = cfsm._try_deterministic_proposal(None, bns)                                           # nothing committed
    assert second is not None and second.structured_target_form["searched"][0]["high"] == "8"      # parent box
    for _ in range(2):          # never a third parent attempt: only the other deterministic routes (or nothing) follow
        later = cfsm._try_deterministic_proposal(None, bns)
        assert later is None or "re-certification of compatible parent" not in later.engineering_rationale
    cdb.close()


# ------------------------------------------------------------------------------------------------------------- L1
_LN2 = "0.693147180559945"


def _pinned_landauer_task(*, cap: float = 5e-26, t_b: float = 0.010, profile: str = "STANDARD", ln_call: bool = False):
    """V-T5b shape: T_b is a pinned locked constant, f_bit is swept, E_reset = P_vis / f_bit is a locked definition."""
    from artifax_agent.schemas.llm_io import GoverningEquationDraft

    draft = TaskSpecDraft(
        task_id="landauer_pinned", physical_regime="irreversible bit erasure at a pinned bath temperature",
        required_subsystems=("erasure",),
        design_variables=(DesignVariableDraft(name="f_bit", unit_expr="1/s", lo=1e9, hi=1e11),),
        objectives=(ObjectiveDraft(objective_id="e_reset", metric_port="E_reset", direction="MINIMIZE", unit_expr="J",
                                   hypervolume_ref=1e-24, definition_expr="P_vis / f_bit"),),
        constraints=(ConstraintDraft(constraint_id="reset_energy_cap", description="reset energy cap",
                                     metric_port="E_reset", comparator="<=", threshold=cap, unit_expr="J"),),
        global_constants=(ConstantDraft(name="k_B", value=1.380649e-23, unit_expr="J/K"),
                          ConstantDraft(name="T_b", value=t_b, unit_expr="K")),
        governing_equations=(GoverningEquationDraft(equation_id="landauer_power", lhs_expr="P_vis",
                                                    rhs_expr="f_bit * k_B * T_b * ln(2)" if ln_call else f"f_bit * k_B * T_b * {_LN2}",
                                                    unit_expr="W"),))
    return draft_to_task_spec(draft, "pinned T_b = 0.010 K; f_bit in [1e9, 1e11] 1/s; E_reset = P_vis / f_bit <= 5e-26 J",
                              physics_profile=profile)


def test_bottleneck_ranks_the_swept_dependency_before_the_pinned_ratio() -> None:
    from artifax_agent.control.bottleneck import rank_bottlenecks

    task = _pinned_landauer_task()
    bns = rank_bottlenecks(task, None)
    assert bns and all(b.detail.get("definition_dependency") == "P_vis" for b in bns if b.bottleneck_id.startswith("B1:"))
    assert all(b.detail["metric_port"] == "P_vis" for b in bns if b.bottleneck_id.startswith("B1:"))
    assert "certify the physical law of P_vis" in bns[0].summary


def test_definition_dependency_form_is_built_from_the_locked_equation_only() -> None:
    from artifax_agent.control.direct_definition import build_definition_sweep_form
    from artifax_agent.control.form_projection import preflight_form

    task = _pinned_landauer_task()
    built = build_definition_sweep_form(task, "P_vis")
    assert built is not None
    form, src = built
    assert src == "landauer_power" and [s["name"] for s in form["searched"]] == ["f_bit"]
    assert {p["name"] for p in form["parameters"]} == {"k_B", "T_b"}                 # pinned LOCKED constants only
    assert build_definition_sweep_form(_pinned_landauer_task(), "no_such_symbol") is None
    assert preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


def test_pinned_constant_composes_into_a_certified_laws_infeasibility_certificate(tmp_path: Path, sim_target_dir: Path) -> None:
    task = _pinned_landauer_task()
    ws = tmp_path / "ws"
    limits = BudgetLimits(max_cycles=4, max_cost_usd=1.0)
    db, _, gov = _init_ws(ws, task, "run_l1", limits)
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_l1", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._diagnose() == "RUN_FALSUM"                                       # zero LLM: the swept law of P_vis
    nxt = fsm._run_falsum()
    assert nxt == "PROPOSE_WIRING", (fsm.record.outcome, fsm.record.notes, fsm.record.falsum_verdict)
    fsm._post_falsum()
    from artifax_agent.consistency.infeasibility import prove_infeasibility, verify_certificate

    cert = prove_infeasibility(fsm.active_ir(), task)
    assert cert is not None and verify_certificate(cert)
    assert cert.method == "Z3_QF_NRA_MUS" and cert.scope == "CERTIFIED_LAWS"
    assert cert.law_vault_runs, "the certificate must be backed by a Falsum-certified law"
    assert any(lb.startswith("law:def_p_vis") for lb in cert.mus) and "definition:E_reset" in cert.mus
    assert "constraint:reset_energy_cap" in cert.mus
    assert task.global_constants["T_b"][0] == 0.010                              # the pinned constant is never mutated
    assert gov.usage().total_cost == 0.0
    db.close()


def test_a_feasible_cap_is_never_certified_infeasible(tmp_path: Path, sim_target_dir: Path) -> None:
    """k_B T ln2 at 10 mK = 9.57e-26 J: a 1e-25 J cap is satisfiable, so no certificate may exist (no false 0x17)."""
    task = _pinned_landauer_task(cap=1e-25)
    ws = tmp_path / "ws"
    db, _, gov = _init_ws(ws, task, "run_l1b", BudgetLimits(max_cycles=4, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_l1b", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    fsm._post_falsum()
    from artifax_agent.consistency.infeasibility import prove_infeasibility

    assert prove_infeasibility(fsm.active_ir(), task) is None
    db.close()


def test_a_definition_with_a_literal_the_verifier_cannot_canonicalise_is_left_to_the_reasoning_route() -> None:
    from artifax_agent.control.direct_definition import _has_unrepresentable_literal

    assert _has_unrepresentable_literal("f_bit * 0.6931471805599453")             # 16 digits: > 2^53 denominator in RFC 8785
    assert not _has_unrepresentable_literal("f_bit * 0.693147180559945 * 1e-23 * 100000000000")


def test_pinned_infeasibility_triggers_auto_frontier_escalation_without_touching_the_constant(
        tmp_path: Path, sim_target_dir: Path) -> None:
    task = _pinned_landauer_task(profile="AUTO_FRONTIER")
    ws = tmp_path / "ws"
    db, _, gov = _init_ws(ws, task, "run_l1c", BudgetLimits(max_cycles=4, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_l1c", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    assert fsm._post_falsum() == "EVALUATE_TERMINATION"
    assert fsm._evaluate() == "DIAGNOSE_SIM_BOTTLENECK"          # the STANDARD 0x17 is archived, the SHBT branch opens
    assert fsm.ctx["shbt_frontier_active"] is True and fsm.ctx["standard_infeasibility_cert"]
    kinds = [r["kind"] for r in db.query("SELECT kind FROM diagnostics WHERE run_id=?", ("run_l1c",))]
    assert "AUTO_FRONTIER_ESCALATION" in kinds
    assert fsm.task.global_constants["T_b"][0] == 0.010 and gov.usage().total_cost == 0.0
    db.close()


def test_a_law_written_with_ln_of_a_constant_still_proves_infeasibility(tmp_path: Path, sim_target_dir: Path) -> None:
    """`ln(2)` has no exact QF_NRA encoding: it is over-approximated by a 1e-12 interval (sound), so the proof still goes through."""
    task = _pinned_landauer_task(ln_call=True)
    ws = tmp_path / "ws"
    db, _, gov = _init_ws(ws, task, "run_l1d", BudgetLimits(max_cycles=4, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_l1d", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._diagnose() == "RUN_FALSUM"
    nxt = fsm._run_falsum()
    assert nxt == "PROPOSE_WIRING", (fsm.record.outcome, fsm.record.notes)
    fsm._post_falsum()
    from artifax_agent.consistency.infeasibility import prove_infeasibility

    cert = prove_infeasibility(fsm.active_ir(), task)
    assert cert is not None and cert.scope == "CERTIFIED_LAWS" and cert.law_vault_runs
    assert prove_infeasibility(fsm.active_ir(), _pinned_landauer_task(cap=1e-25, ln_call=True)) is None   # 9.57e-26 <= 1e-25
    db.close()


def test_a_formula_using_the_builtin_pi_still_gets_a_rederived_envelope_bound() -> None:
    """Live C2 finding: `A_f = pi*D^2/4` made the grid evaluation fail (pi unbound), the parent's bound 300 W was kept on the
    wider box and Falsum falsified it; the builtin constants are now part of the evaluation environment."""
    class _Dv:
        lo, hi = 1.2, 4.5

    class _Dd:
        lo, hi = 0.15, 0.35

    form = {"schema_version": "invar.form.sweep.v1", "target_id": "PARAM_SWEEP_UNIVERSAL",
            "parameters": [{"name": "rho_w", "unit": "kg/m^3", "value": "1000", "sign": "positive", "origin": "user_explicit"},
                           {"name": "C_d", "unit": "1", "value": "0.3", "sign": "positive", "origin": "user_explicit"},
                           {"name": "eta_p", "unit": "1", "value": "0.5", "sign": "positive", "origin": "user_explicit"},
                           {"name": "P_hotel", "unit": "W", "value": "15", "sign": "positive", "origin": "user_explicit"}],
            "searched": [{"name": "D", "unit": "m", "low": "0.15", "high": "0.35", "sign": "positive"},
                         {"name": "v", "unit": "m/s", "low": "1.2", "high": "2.0", "sign": "positive"}],
            "formulas": [{"name": "A_f", "unit": "m^2", "expr": "pi*D^2/4", "origin": "derived"},
                         {"name": "P_tot", "unit": "W", "expr": "0.5*rho_w*C_d*A_f*v^3/eta_p+P_hotel", "origin": "derived"}],
            "conditions": [{"lhs": "P_tot", "op": "<=", "rhs": "300"}], "extrema": [],
            "source_quote": "For every D in [0.15, 0.35] m and every v in [1.2, 2.0] m/s, P_tot <= 300 W."}
    wide = widen_form_to_child_box(form, {"D": _Dd(), "v": _Dv()})
    assert wide is not None
    peak = 0.5 * 1000 * 0.3 * (3.141592653589793 * 0.35 ** 2 / 4) * 4.5 ** 3 / 0.5 + 15
    assert float(wide["conditions"][0]["rhs"]) >= peak > 300.0
    assert "[1.2, 4.5]" in wide["source_quote"]


# ------------------------------------------------------------------------- live finding: chained definitions and builtin pi
def _hull_task():
    from artifax_agent.schemas.llm_io import GoverningEquationDraft
    consts = (("t_wall", 0.004, "m"), ("rho_hull", 2700.0, "kg/m^3"), ("rho_w", 1000.0, "kg/m^3"), ("C_d", 0.3, "1"),
              ("eta_p", 0.5, "1"), ("P_hotel", 15.0, "W"), ("e_batt", 5e8, "J/m^3"), ("f_batt", 0.5, "1"), ("M_max", 30.0, "kg"))
    eqs = (("A_f", "pi * D^2 / 4", "m^2"), ("P_tot", "0.5 * rho_w * C_d * A_f * v^3 / eta_p + P_hotel", "W"),
           ("E_batt", "e_batt * f_batt * A_f * L", "J"), ("R", "E_batt / P_tot * v", "m"))
    draft = TaskSpecDraft(
        task_id="hull", physical_regime="cruising hull", required_subsystems=("hull",),
        design_variables=(DesignVariableDraft(name="L", unit_expr="m", lo=1.0, hi=3.0),
                          DesignVariableDraft(name="D", unit_expr="m", lo=0.15, hi=0.35),
                          DesignVariableDraft(name="v", unit_expr="m/s", lo=1.2, hi=2.0)),
        objectives=(ObjectiveDraft(objective_id="min_mass", metric_port="M_hull", direction="MINIMIZE", unit_expr="kg",
                                   hypervolume_ref=40.0, definition_expr="rho_hull * pi * D * L * t_wall"),
                    ObjectiveDraft(objective_id="max_range", metric_port="R", direction="MAXIMIZE", unit_expr="m",
                                   hypervolume_ref=1.0, definition_expr="E_batt / P_tot * v")),
        constraints=(ConstraintDraft(constraint_id="mass_cap", description="hull mass cap", metric_port="M_hull",
                                     comparator="<=", threshold=30.0, unit_expr="kg"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in consts),
        governing_equations=tuple(GoverningEquationDraft(equation_id=f"eq_{s.lower()}", lhs_expr=s, rhs_expr=e, unit_expr=u)
                                  for s, e, u in eqs))
    return draft_to_task_spec(draft, "hull range and mass")


def test_small_scale_direct_definition_bound_is_scale_aware(tmp_path: Path, sim_target_dir: Path) -> None:
    """A picoscale envelope must not become a vacuous 1e-3-unit claim: the deterministic margin is relative, not absolute."""
    from artifax_agent.schemas.llm_io import GoverningEquationDraft

    draft = TaskSpecDraft(
        task_id="landauer_direct_small_scale", physical_regime="cryogenic memory reset", required_subsystems=("reset",),
        design_variables=(DesignVariableDraft(name="f_bit", unit_expr="1/s", lo=1e9, hi=1e11),),
        objectives=(ObjectiveDraft(objective_id="minimize_visible_dissipation_power", metric_port="P_vis",
                                   direction="MINIMIZE", unit_expr="W",
                                   definition_expr=f"f_bit * k_B * T * {_LN2}"),),
        constraints=(ConstraintDraft(constraint_id="reset_energy_limit", description="reset energy cap",
                                     metric_port="E_reset", comparator="<=", threshold=5e-26, unit_expr="J"),),
        global_constants=(ConstantDraft(name="k_B", value=1.380649e-23, unit_expr="J/K"),
                          ConstantDraft(name="T", value=0.010, unit_expr="K")),
        governing_equations=(GoverningEquationDraft(equation_id="landauer_power", lhs_expr="P_vis",
                                                    rhs_expr=f"f_bit * k_B * T * {_LN2}", unit_expr="W"),
                             GoverningEquationDraft(equation_id="reset_energy", lhs_expr="E_reset",
                                                    rhs_expr="P_vis / f_bit", unit_expr="J")))
    task = draft_to_task_spec(draft, "Landauer reset with tiny visible power")
    ws = tmp_path / "small_scale"
    db, _, gov = _init_ws(ws, task, "run_small_scale", BudgetLimits(max_cycles=2, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_small_scale", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    prop = fsm._try_deterministic_proposal(None, fsm._bottlenecks(None))
    assert prop is not None and prop.structured_target_form["formulas"][0]["name"] == "P_vis"
    assert 9.5e-15 < float(prop.structured_target_form["conditions"][0]["rhs"]) < 2e-14

    fsm.ctx["direct_def_attempted"] = []  # the inspection above must not consume the one-shot deterministic route
    assert fsm._diagnose() == "RUN_FALSUM"
    assert fsm._run_falsum() == "PROPOSE_WIRING"
    fsm._post_falsum()
    from artifax_agent.consistency.infeasibility import prove_infeasibility

    cert = prove_infeasibility(fsm.active_ir(), task)
    assert cert is not None and "definition:E_reset" in cert.mus
    assert any(label.startswith("law:def_minimize_visible_dissipation_power.P_vis") for label in cert.mus)
    db.close()


def test_chained_definitions_and_the_builtin_pi_are_certified_by_the_deterministic_route(tmp_path: Path, sim_target_dir: Path) -> None:
    """Live C2: `M_hull = rho_hull * pi * D * L * t_wall` (builtin pi) and `R = E_batt / P_tot * v` (a chain over three locked
    equations) were never bound deterministically, so every run spent reasoning cycles on them (and one stalled)."""
    from artifax_agent.control.direct_definition import build_definition_sweep_form
    task = _hull_task()
    for sym, needle in (("M_hull", "pi"), ("R", "P_hotel")):
        built = build_definition_sweep_form(task, sym)
        assert built is not None and needle in built[0]["formulas"][0]["expr"]
    ws = tmp_path / "hull"
    limits = BudgetLimits(max_cycles=6, max_cost_usd=1.0)
    db, _, gov = _init_ws(ws, task, "run_hull", limits)
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_hull", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    bns = fsm._bottlenecks(None)
    prop = fsm._try_deterministic_proposal(None, bns)
    assert prop is not None and prop.candidate_component_id.startswith("def_")
    assert prop.structured_target_form["formulas"][0]["name"] in ("M_hull", "R")
    assert gov.usage().total_cost == 0.0
    db.close()
