"""v1.7 Fix 1: INIT_LOCK pre-seal singularity / strict-boundary preflight (zero tokens, zero network).

A closed `[0, 0.5]` box for an auxiliary variable the goal never bounds put a pole (zero wall thickness => zero section
modulus) and a strict-constraint collision (`1 - 2*ratio > 0` at 0.5) inside the sealed TaskSpec. The preflight finds both
over corners + midpoints, repairs only endpoints the goal does not state, and never moves a stated bound."""
from __future__ import annotations

import json
import sqlite3

from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.llm_io import (
    ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDraft,
)
from artifax_agent.service import ART
from artifax_agent.service.lifecycle import start_run
from artifax_agent.service.lock_domain import (
    check_domain_wellposedness, domain_diagnostic, repair_auxiliary_bounds, stated_endpoints,
)
from tests.artifax.campaign import setup_campaign
from tests.artifax.helpers import MOCK_PRICING

BEAM_GOAL = ("Design a hollow rectangular beam spar of length L = 2.0 m carrying tip load F = 800 N with width b in "
             "[0.03, 0.10] m and height h in [0.04, 0.14] m, material density rho = 1600 kg/m^3, yield strength sigma_y = "
             "350e6 Pa. Minimize mass m_spar [kg] subject to peak bending stress sigma_max <= 175e6 Pa.")
VESSEL_GOAL = ("Design a thin-walled cylindrical pressure vessel of length L = 1.5 m and internal pressure P = 4.0e6 Pa with "
               "outer radius R in [0.15, 0.40] m, material density rho = 7850 kg/m^3, and allowable hoop stress "
               "sigma_allow = 180e6 Pa. Minimize shell mass m_shell [kg] subject to hoop stress sigma_hoop = P * R / t <= "
               "sigma_allow and positive inner radius R_in = R - t > 0.")


def _dv(name, unit, lo, hi):
    return DesignVariableDraft(name=name, unit_expr=unit, lo=lo, hi=hi)


def beam_draft(t_lo=0.0, t_hi=0.5) -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="hollow_spar", physical_regime="static bending of a hollow rectangular cantilever", required_subsystems=("section",),
        design_variables=(_dv("b_outer", "m", 0.03, 0.10), _dv("h_outer", "m", 0.04, 0.14),
                          _dv("t_w_ratio", "1", t_lo, t_hi), _dv("t_h_ratio", "1", t_lo, t_hi)),
        objectives=(ObjectiveDraft(objective_id="min_mass", metric_port="m_spar", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(
            ConstraintDraft(constraint_id="stress_limit", description="peak bending stress", metric_port="sigma_peak",
                            comparator="<=", threshold=1.75e8, unit_expr="Pa",
                            definition_expr="(F*L*h_outer/2)/((b_outer*h_outer^3 - b_inner*h_inner^3)/12)"),
            ConstraintDraft(constraint_id="b_inner_pos", description="positive cavity width", metric_port="b_inner",
                            comparator=">", threshold=0.0, unit_expr="m", definition_expr="b_outer*(1 - 2*t_w_ratio)"),
            ConstraintDraft(constraint_id="h_inner_pos", description="positive cavity height", metric_port="h_inner",
                            comparator=">", threshold=0.0, unit_expr="m", definition_expr="h_outer*(1 - 2*t_h_ratio)")),
        global_constants=(ConstantDraft(name="L", value=2.0, unit_expr="m"), ConstantDraft(name="F", value=800.0, unit_expr="N"),
                          ConstantDraft(name="rho", value=1600.0, unit_expr="kg/m^3"),
                          ConstantDraft(name="sigma_y", value=350e6, unit_expr="Pa")))


def vessel_draft(t_lo=0.0, t_hi=0.1) -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="pressure_vessel", physical_regime="thin-walled cylindrical shell under internal pressure",
        required_subsystems=("shell",),
        design_variables=(_dv("R", "m", 0.15, 0.40), _dv("t", "m", t_lo, t_hi)),
        objectives=(ObjectiveDraft(objective_id="min_mass", metric_port="m_shell", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(
            ConstraintDraft(constraint_id="hoop_limit", description="hoop stress", metric_port="sigma_hoop", comparator="<=",
                            threshold=180e6, unit_expr="Pa", definition_expr="P*R/t"),
            ConstraintDraft(constraint_id="inner_radius_pos", description="positive inner radius", metric_port="R_in",
                            comparator=">", threshold=0.0, unit_expr="m", definition_expr="R - t")),
        global_constants=(ConstantDraft(name="L", value=1.5, unit_expr="m"), ConstantDraft(name="P", value=4.0e6, unit_expr="Pa"),
                          ConstantDraft(name="rho", value=7850.0, unit_expr="kg/m^3"),
                          ConstantDraft(name="sigma_allow", value=180e6, unit_expr="Pa")))


def _bounds(d):
    return {v.name: (v.lo, v.hi) for v in d.design_variables}


# ----------------------------------------------------------------------------------------------------- detection
def test_goal_stated_bounds_are_recognised_and_synthesized_ones_are_not() -> None:
    st = stated_endpoints(beam_draft(), BEAM_GOAL)
    assert st["b_outer"] == (True, True) and st["h_outer"] == (True, True)
    assert st["t_w_ratio"] == (False, False) and st["t_h_ratio"] == (False, False)


def test_closed_ratio_box_pole_and_strict_collision_are_found_and_attributed_to_open_endpoints() -> None:
    rep = check_domain_wellposedness(beam_draft(), BEAM_GOAL)
    kinds = {i.kind for i in rep.issues}
    assert kinds == {"POLE", "STRICT_BOUNDARY"}
    pole = next(i for i in rep.issues if i.kind == "POLE")
    assert {n for n, _ in pole.endpoints} == {"t_w_ratio", "t_h_ratio"} and all(side == "lo" for _, side in pole.endpoints)
    strict = {i.where.split(":")[0]: i for i in rep.issues if i.kind == "STRICT_BOUNDARY"}
    assert strict["constraint b_inner_pos"].endpoints == (("t_w_ratio", "hi"),)
    assert strict["constraint h_inner_pos"].endpoints == (("t_h_ratio", "hi"),)
    assert not rep.residual


def test_a_well_posed_interior_box_is_clean() -> None:
    assert not check_domain_wellposedness(beam_draft(0.05, 0.4), BEAM_GOAL).issues


def test_diagnostic_names_the_defect_the_unstated_variables_and_a_concrete_interior_box() -> None:
    d = beam_draft()
    text = domain_diagnostic(d, BEAM_GOAL, check_domain_wellposedness(d, BEAM_GOAL))
    assert text.startswith("LOCK_DOMAIN_SINGULAR")
    assert "t_w_ratio" in text and "t_h_ratio" in text and "denominator is 0" in text
    assert "t_w_ratio in [0.025, 0.475]" in text


# --------------------------------------------------------------------------------------------------------- repair
def test_repair_trims_only_open_endpoints_and_leaves_stated_bounds_bit_identical() -> None:
    d = beam_draft()
    fixed, notes = repair_auxiliary_bounds(d, BEAM_GOAL)
    after = _bounds(fixed)
    assert after["b_outer"] == (0.03, 0.10) and after["h_outer"] == (0.04, 0.14)
    assert after["t_w_ratio"] == (0.025, 0.475) and after["t_h_ratio"] == (0.025, 0.475)
    assert len(notes) == 2 and all("does not state" in n for n in notes)
    assert not check_domain_wellposedness(fixed, BEAM_GOAL).issues
    assert _bounds(d)["t_w_ratio"] == (0.0, 0.5), "the input draft is immutable"


def test_a_bound_the_goal_states_is_never_moved_even_when_it_is_singular() -> None:
    goal = BEAM_GOAL + " The wall-thickness ratios t_w_ratio and t_h_ratio lie in [0, 0.5]."
    d = beam_draft()
    rep = check_domain_wellposedness(d, goal)
    assert not rep.issues and rep.residual, "the user's own singular box is reported as residual, not repairable"
    fixed, notes = repair_auxiliary_bounds(d, goal)
    assert fixed is d and notes == []


def test_pole_on_an_unbounded_denominator_variable_is_a_universal_finding_not_a_beam_special_case() -> None:
    d = vessel_draft()
    rep = check_domain_wellposedness(d, VESSEL_GOAL)
    assert any(i.kind == "POLE" and ("t", "lo") in i.endpoints for i in rep.issues)
    fixed, notes = repair_auxiliary_bounds(d, VESSEL_GOAL)
    after = _bounds(fixed)
    assert after["R"] == (0.15, 0.40) and after["t"][0] > 0.0 and after["t"][1] == 0.1
    assert notes and not check_domain_wellposedness(fixed, VESSEL_GOAL).issues


def test_open_metrics_without_a_locked_definition_never_cause_false_positives() -> None:
    d = beam_draft()
    d = d.model_copy(update={"constraints": tuple(
        c.model_copy(update={"definition_expr": None}) if c.constraint_id == "b_inner_pos" else c for c in d.constraints)})
    rep = check_domain_wellposedness(d, BEAM_GOAL)
    assert all("b_inner_pos" not in i.where for i in rep.issues)


# --------------------------------------------------------------------------------------- end to end through start_run
class _StubFSM:
    run_id = "run_stub"
    cycle_id = 0
    ctx = {"terminal_reason": "stub"}

    def __init__(self) -> None:
        from types import SimpleNamespace
        self.gov = SimpleNamespace(remaining=lambda cycles_used=0: SimpleNamespace(cost_usd=0.1))

    def run(self):
        return "BUDGET_EXHAUSTED_CHECKPOINTED"


def _locked_spec(ws):
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    try:
        return json.loads(con.execute("SELECT task_spec_json FROM runs").fetchone()[0])
    finally:
        con.close()


def _run_lock(tmp_path, monkeypatch, drafts, goal=BEAM_GOAL):
    ws, _llm, mock = setup_campaign(tmp_path, monkeypatch, [], {})
    prompts: list[str] = []
    seq = list(drafts)

    def responder(body):
        if body["model"] == "mock-pro":
            return "Declare the section variables, the wall-thickness ratios and the stress definition; copy every number."
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        assert "TaskSpecDraft" in user
        prompts.append(user)
        return seq.pop(0).model_dump_json() if len(seq) > 1 else seq[0].model_dump_json()

    mock.responder = responder
    out = start_run(ws, goal=goal, limits=BudgetLimits(max_cost_usd=0.5, max_cycles=2), pricing=MOCK_PRICING,
                    assembler=lambda *a, **k: (_StubFSM(), None, None), log=lambda m: None)
    assert out.verdict == "BUDGET_EXHAUSTED_CHECKPOINTED"
    return _locked_spec(ws), prompts, ws


def test_lock_repair_pass_receives_the_exact_singularity_diagnostic_and_its_fix_is_sealed(tmp_path, monkeypatch) -> None:
    spec, prompts, _ws = _run_lock(tmp_path, monkeypatch, [beam_draft(), beam_draft(0.05, 0.4)])
    assert len(prompts) == 2
    assert "PREVIOUS ATTEMPT WAS REJECTED: LOCK_DOMAIN_SINGULAR" in prompts[1]
    assert "denominator is 0 at" in prompts[1] and "t_w_ratio" in prompts[1]
    box = {d["name"]: (d["lo"], d["hi"]) for d in spec["design_variables"]}
    assert box["t_w_ratio"] == (0.05, 0.4) and box["b_outer"] == (0.03, 0.10) and box["h_outer"] == (0.04, 0.14)


def test_a_translator_that_keeps_the_singular_box_gets_a_deterministic_trim_with_telemetry(tmp_path, monkeypatch) -> None:
    spec, prompts, ws = _run_lock(tmp_path, monkeypatch, [beam_draft()])      # the translator repeats the closed box forever
    assert len(prompts) == 2, "one LLM repair pass, then the deterministic trim: no third translation"
    box = {d["name"]: (d["lo"], d["hi"]) for d in spec["design_variables"]}
    assert box["b_outer"] == (0.03, 0.10) and box["h_outer"] == (0.04, 0.14), "goal-stated bounds are exact"
    assert box["t_w_ratio"] == (0.025, 0.475) and box["t_h_ratio"] == (0.025, 0.475)
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    try:
        kinds = [r[0] for r in con.execute("SELECT kind FROM diagnostics WHERE cycle_id = 0")]
    finally:
        con.close()
    assert "LOCK_DOMAIN_PREFLIGHT" in kinds and "LOCK_DOMAIN_REPAIRED" in kinds


# ------------------------------------------------------- live-test finding: coincident numbers, reserved symbols
def test_a_number_shared_with_another_variables_stated_bound_does_not_protect_an_auxiliary_endpoint() -> None:
    """`t in [1e-5, 0.15]` shares 0.15 with the stated `R in [0.15, 0.40]`: the goal writes 0.15 ONCE, and R consumes it."""
    d = vessel_draft(1e-5, 0.15)
    st = stated_endpoints(d, VESSEL_GOAL)
    assert st["R"] == (True, True) and st["t"] == (False, False)
    rep = check_domain_wellposedness(d, VESSEL_GOAL)
    assert any(i.kind == "STRICT_BOUNDARY" for i in rep.issues)            # R - t > 0 collapses at R=0.15, t=0.15
    fixed, notes = repair_auxiliary_bounds(d, VESSEL_GOAL)
    assert _bounds(fixed)["R"] == (0.15, 0.40) and _bounds(fixed)["t"][1] < 0.15 and notes
    assert not check_domain_wellposedness(fixed, VESSEL_GOAL).issues


def test_reserved_verifier_symbols_are_renamed_everywhere_deterministically() -> None:
    from artifax_agent.service.lock_domain import rename_reserved_symbols

    d = vessel_draft(1e-5, 0.05)
    fixed, mapping = rename_reserved_symbols(d)
    assert mapping == {"t": "t_var"}
    assert [v.name for v in fixed.design_variables] == ["R", "t_var"]
    assert fixed.constraints[0].definition_expr == "P*R/t_var" and fixed.constraints[1].definition_expr == "R - t_var"
    assert fixed.constraints[0].threshold == 180e6 and _bounds(fixed)["t_var"] == (1e-5, 0.05)
    assert rename_reserved_symbols(fixed) == (fixed, {})                  # idempotent, nothing else is touched


def test_reserved_symbol_rename_avoids_collisions_and_leaves_clean_drafts_identical() -> None:
    from artifax_agent.service.lock_domain import rename_reserved_symbols

    d = beam_draft(0.05, 0.45)
    same, mapping = rename_reserved_symbols(d)
    assert same is d and mapping == {}


def test_reserved_symbol_form_diagnostic_names_the_symbol_and_the_rename() -> None:
    from artifax_agent.control.form_projection import preflight_form

    form = {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "hoop stress case",
            "quantifier": "forall_domain", "parameters": [{"name": "P", "unit": "Pa", "value": "4000000"}],
            "searched": [{"name": "R", "unit": "m", "low": "0.15", "high": "0.4"},
                         {"name": "t", "unit": "m", "low": "0.001", "high": "0.15"}],
            "formulas": [{"name": "s", "unit": "Pa", "expr": "P*R/t"}], "extrema": [],
            "conditions": [{"lhs": "s", "op": "<=", "rhs": "1600000000"}], "claim_unit": "Pa",
            "source_quote": "For every R in [0.15, 0.4] m, t in [0.001, 0.15] m, s <= 1600000000 Pa"}
    problem = preflight_form(form, deep=True)
    assert problem is not None and "SI_OR_SEMANTIC_MISMATCH" in str(problem) and "`t`" in str(problem) and "t_var" in str(problem)
    renamed = json.loads(json.dumps(form).replace('"t"', '"t_var"').replace("P*R/t", "P*R/t_var").replace(" t in", " t_var in"))
    assert preflight_form(renamed, deep=True) is None


def test_lock_pass_renames_a_reserved_goal_symbol_before_sealing(tmp_path, monkeypatch) -> None:
    spec, prompts, ws = _run_lock(tmp_path, monkeypatch, [vessel_draft(1e-5, 0.15)], goal=VESSEL_GOAL)
    box = {d["name"]: (d["lo"], d["hi"]) for d in spec["design_variables"]}
    assert "t" not in box and "t_var" in box, "the verifier-reserved `t` is never locked"
    assert box["R"] == (0.15, 0.40), "the goal's own bounds are exact"
    assert box["t_var"][1] < 0.15, "the coincidental 0.15 no longer shields the strict R - t > 0 collision"
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    try:
        kinds = [r[0] for r in con.execute("SELECT kind FROM diagnostics WHERE cycle_id = 0")]
    finally:
        con.close()
    assert "LOCK_RESERVED_SYMBOL_RENAMED" in kinds
