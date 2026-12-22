"""Zero-token regressions for the live audit's engine-side items: P0-1, P1-1, P2-4, P3-1, P3-2, P3-4, P3-5."""
from __future__ import annotations

from typing import Any

import pytest

from artifax_agent.docs_writer.dossier import _expr_to_latex
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import TaskSpecDraft
from artifax_agent.service.design_dependence import independent_constraints
from artifax_agent.service.engine_preflight import run_engine_preflight
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.revision import changes_vs_parent, keep_parent_wording
from artifax_agent.web.box_feasibility import degeneracy
from artifax_agent.web.log_projector import sanitize_log_text
from artifax_agent.web.provenance import lost_user_limits
from artifax_agent.web.revision_scope import _Draft, inherit_unchanged, unrequested_additions


def _draft(**overrides: Any) -> TaskSpecDraft:
    base: dict[str, Any] = {
        "task_id": "nozzle_case",
        "physical_regime": "0D steady sizing",
        "required_subsystems": ["combustor"],
        "design_variables": [{"name": "d_t", "unit_expr": "m", "lo": 0.02, "hi": 0.1}],
        "objectives": [
            {"objective_id": "min_area", "metric_port": "a_t", "direction": "MINIMIZE", "unit_expr": "m^2",
             "definition_expr": "pi*d_t^2/4"}],
        "constraints": [
            {"constraint_id": "temp_limit", "description": "Peak total temperature", "metric_port": "T_tot",
             "comparator": "<=", "threshold": 1600.0, "unit_expr": "K", "definition_expr": "T_set"}],
        "global_constants": [{"name": "T_set", "value": 1600.0, "unit_expr": "K"}],
        "governing_equations": [],
    }
    base.update(overrides)
    return TaskSpecDraft.model_validate(base)


GOAL = "Design a compact nozzle keeping peak total temperature <= 1600 K. d_t in [0.02, 0.1] m; T_set = 1600 K."
DEPENDENT = {"constraint_id": "temp_limit", "description": "Peak total temperature", "metric_port": "T_tot",
             "comparator": "<=", "threshold": 1600.0, "unit_expr": "K", "definition_expr": "T_set + dT_dd*d_t"}
SLOPE = [{"name": "T_set", "value": 1400.0, "unit_expr": "K"}, {"name": "dT_dd", "value": 1000.0, "unit_expr": "K/m"}]


# ------------------------------------------------------------------------------------------------------------ P0-1
def test_a_limit_on_a_constant_is_refused_and_does_not_satisfy_the_user_limit() -> None:
    vacuous = _draft()
    assert [c.constraint_id for c in independent_constraints(vacuous)] == ["temp_limit"]
    run = run_engine_preflight(vacuous, GOAL, profile="STANDARD")
    assert "CONSTRAINT_INDEPENDENT_OF_DESIGN" in [f.code for f in run.blocks]
    assert lost_user_limits(_cand(vacuous), GOAL), "a constraint that no design can move does not carry the user's limit"


def test_a_design_dependent_limit_and_a_direct_variable_bound_pass() -> None:
    dependent = _draft(constraints=[DEPENDENT], global_constants=SLOPE)
    assert independent_constraints(dependent) == []
    assert lost_user_limits(_cand(dependent), GOAL) == []
    run = run_engine_preflight(dependent, GOAL, profile="STANDARD", placeholders=False)
    assert "CONSTRAINT_INDEPENDENT_OF_DESIGN" not in [f.code for f in run.blocks]
    bounded = _draft(constraints=[], global_constants=[])
    assert lost_user_limits(_cand(bounded), "Design a throat with d_t <= 0.1 m.") == []


def test_dependence_follows_governing_and_implicit_relations() -> None:
    linked = _draft(
        constraints=[{**DEPENDENT, "metric_port": "T_w", "definition_expr": None}],
        governing_equations=[{"equation_id": "balance", "lhs_expr": "T_w", "rhs_expr": "T_set + dT_dd*d_t",
                              "unit_expr": "K"}],
        global_constants=SLOPE)
    assert independent_constraints(linked) == []


def _cand(draft: TaskSpecDraft) -> Any:
    from artifax_agent.web.planner import PlannerDirectiveLLM

    data = draft.model_dump(mode="json")
    return PlannerDirectiveLLM.model_validate({
        "task_id": data["task_id"], "directive_text": GOAL, "regime": data["physical_regime"],
        "subsystems": data["required_subsystems"], "design_variables": data["design_variables"],
        "objectives": data["objectives"], "constraints": data["constraints"], "constants": data["global_constants"],
        "governing_equations": data["governing_equations"], "recommended_physics_profile": "standard",
        "profile_rationale": "test", "assumptions": [], "changes_vs_parent": []})


# ------------------------------------------------------------------------------------------------------------ P1-1
def _channel(rhs: str) -> TaskSpecDraft:
    return TaskSpecDraft.model_validate({
        "task_id": "channel_case", "physical_regime": "Darcy channel pressure drop", "required_subsystems": ["cooling"],
        "design_variables": [{"name": n, "unit_expr": "m", "lo": 0.001, "hi": 0.01} for n in ("w_ch", "h_ch")],
        "objectives": [{"objective_id": "min_dp", "metric_port": "dP_cool", "direction": "MINIMIZE", "unit_expr": "Pa"}],
        "constraints": [{"constraint_id": "dp_cap", "description": "Pressure drop cap", "metric_port": "dP_cool",
                         "comparator": "<=", "threshold": 1e6, "unit_expr": "Pa"}],
        "global_constants": [
            {"name": "m_dot_c", "value": 1.0, "unit_expr": "kg/s"}, {"name": "L_ch", "value": 0.3, "unit_expr": "m"},
            {"name": "rho_c", "value": 800.0, "unit_expr": "kg/m^3"},
            {"name": "K_perm", "value": 1e-9, "unit_expr": "m^2"}, {"name": "mu_c", "value": 1e-3, "unit_expr": "Pa*s"}],
        "governing_equations": [
            {"equation_id": "area", "lhs_expr": "A_ch", "rhs_expr": "w_ch*h_ch", "unit_expr": "m^2"},
            {"equation_id": "darcy", "lhs_expr": "dP_cool", "rhs_expr": rhs, "unit_expr": "Pa"}],
    })


def test_a_law_using_a_derived_area_is_dimension_checked() -> None:
    wrong = _channel("m_dot_c*L_ch/(rho_c*K_perm*A_ch)")          # the observed case: the viscosity is missing
    with pytest.raises(ConfigError) as err:
        draft_to_task_spec(wrong, "channel")
    assert err.value.code == "L1_UNIT_DIMENSION_MISMATCH" and "darcy" in err.value.message
    assert [f.stage for f in run_engine_preflight(wrong, "channel").blocks][:1] == ["S2"], "planner preflight sees it"
    assert draft_to_task_spec(_channel("mu_c*m_dot_c*L_ch/(rho_c*K_perm*A_ch)"), "channel").task_lock_blake3


@pytest.mark.parametrize(("equations", "code", "symbol"), [
    ([("orphan", "A_ref", "mystery*d_t", "m^2")], "TASK_UNDEFINED_SYMBOL", "mystery"),
    # declared, but two equations give it different units: the dimension of anything using it cannot be computed
    ([("one", "A_ref", "d_t*d_t", "m^2"), ("two", "A_ref", "d_t", "m")], "L1_UNIT_UNVERIFIABLE", "A_ref"),
])
def test_a_symbol_with_no_known_unit_is_a_finding_not_a_silent_skip(equations, code: str, symbol: str) -> None:
    draft = _draft(
        constraints=[DEPENDENT], global_constants=SLOPE,
        governing_equations=[{"equation_id": i, "lhs_expr": lhs, "rhs_expr": rhs, "unit_expr": u}
                             for i, lhs, rhs, u in equations])
    with pytest.raises(ConfigError) as err:
        draft_to_task_spec(draft, GOAL)
    assert err.value.code == code and symbol in err.value.message


# ------------------------------------------------------------------------------------------------------------ P3-5
def test_a_revision_keeps_parent_wording_so_the_diff_is_one_field() -> None:
    parent = _draft(constraints=[DEPENDENT], global_constants=SLOPE)
    child = parent.model_copy(update={
        "constraints": (parent.constraints[0].model_copy(update={"description": "Total temperature ceiling"}),),
        "design_variables": (parent.design_variables[0].model_copy(update={"lo": 0.01}),)})
    kept = keep_parent_wording(parent, child)
    assert [(c["kind"], c["fields"]) for c in changes_vs_parent(parent, kept)] == [("design_variable", ["lo"])]


def test_a_formula_spaced_differently_is_not_a_change() -> None:
    law = {"equation_id": "balance", "lhs_expr": "T_tot", "rhs_expr": "T_set + dT_dd * d_t", "unit_expr": "K"}
    parent = _draft(constraints=[DEPENDENT], global_constants=SLOPE, governing_equations=[law])
    tight = parent.governing_equations[0].model_copy(update={"rhs_expr": "T_set+dT_dd*d_t"})
    child = parent.model_copy(update={"governing_equations": (tight,)})
    assert changes_vs_parent(parent, keep_parent_wording(parent, child)) == []


def test_a_revision_drops_unused_constants_and_asks_about_used_ones() -> None:
    parent = _draft(constraints=[DEPENDENT], global_constants=SLOPE, governing_equations=[
        {"equation_id": "balance", "lhs_expr": "T_tot", "rhs_expr": "T_set + dT_dd*d_t", "unit_expr": "K"}])
    extra = parent.global_constants[0].model_copy(update={"name": "a_ref", "value": 0.3333})
    child = parent.model_copy(update={"global_constants": (*parent.global_constants, extra)})
    cand = _Draft(child)
    assert [c.name for c in inherit_unchanged(parent, cand).constants] == [c.name for c in parent.global_constants]

    law = parent.governing_equations[0]
    used = law.model_copy(update={"rhs_expr": f"{law.rhs_expr} + a_ref"})
    child = child.model_copy(update={"governing_equations": (used, *parent.governing_equations[1:])})
    assert "a_ref" in [c.name for c in inherit_unchanged(parent, _Draft(child)).constants]
    assert any(line.startswith("added constant a_ref") for line in
               unrequested_additions(parent, child, ["relax the temperature limit constraint to 1700 K"]))
    assert unrequested_additions(parent, child, ["add a reference offset to the balance"]) == []


def test_a_unit_spelled_differently_is_not_a_change() -> None:
    parent = _draft(constraints=[DEPENDENT], global_constants=SLOPE + [{"name": "omega", "value": 1.25, "unit_expr": "rad/s"}])
    respelled = parent.global_constants[-1].model_copy(update={"unit_expr": "1/s"})
    child = parent.model_copy(update={"global_constants": (*parent.global_constants[:-1], respelled)})
    assert changes_vs_parent(parent, keep_parent_wording(parent, child)) == []


# ------------------------------------------------------------------------------------------------------ P2-4, P3-x
@pytest.mark.parametrize(("source", "wanted"), [
    ("(T_s - T_amb)^(5/4)", "^{5/4}"), ("x^(-1)", "x^{-1}"), ("x^-2", "x^{-2}"), ("v^1.35", "v^{1.35}"),
    ("e^(-(x^(2)))", "e^{-(x^{2})}"),
])
def test_exponents_are_braced_for_katex(source: str, wanted: str) -> None:
    assert wanted in _expr_to_latex(source)


def test_log_text_keeps_money_dollar_signs_and_still_strips_math_delimiters() -> None:
    assert sanitize_log_text("Cycle 1 done · model updated · $0.01 of $0.40") == \
        "Cycle 1 done · model updated · $0.01 of $0.40"
    assert sanitize_log_text("value $x_1$ and $5$") == "value x_1 and 5"


def test_dossier_labels_its_spend_as_engine_only(tmp_path) -> None:
    from artifax_agent.service import ART  # noqa: F401
    from .web.conftest import seed_workspace

    ws = seed_workspace(tmp_path / "ws", with_katex_dossier=False)
    from artifax_agent.docs_writer.reporter import refresh_documents
    from artifax_agent.service.readonly import open_db

    db = open_db(ws, read_only=False)
    try:
        refresh_documents(ws, db, "run_test0000000001")
    finally:
        db.close()
    text = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert "Engine spend, excluding technology specification: $" in text and "Total charged spend" not in text


class _Port:
    def __init__(self, name: str) -> None:
        self.name, self.role = name, "output_port"


def test_shbt_classical_core_is_told_apart_from_a_pack_law() -> None:
    from artifax_agent.control.fsm import ArtifaxFSM
    from artifax_agent.extensions.shbt.loader import load_shbt_pack
    from .synth import comp

    pack = load_shbt_pack()
    classical = comp("floor", inputs={"T_b": (0.01, 1.0)}, outputs={"E_reset": "0.693*1.380649e-23*T_b"})
    conditional = comp("floor", inputs={"T_b": (0.01, 1.0)}, outputs={"kappa_H_max": "T_b"})

    class _Store:
        def __init__(self, component):
            self.components = (component,)

        def active(self):
            return self

    fsm = object.__new__(ArtifaxFSM)
    fsm._shbt_pack = pack
    fsm.ctx = {"infeasibility_law_components": ["floor"]}
    fsm.store = _Store(classical)
    assert fsm._proof_uses_pack() is False
    fsm.store = _Store(conditional)
    assert fsm._proof_uses_pack() is True
    fsm.ctx = {"infeasibility_law_components": []}
    assert fsm._proof_uses_pack() is False, "a core without component laws names no pack law"


def test_a_limit_solved_implicitly_never_makes_objectives_look_non_conflicting() -> None:
    draft = _draft(
        design_variables=[{"name": "area", "unit_expr": "m^2", "lo": 0.05, "hi": 0.4},
                          {"name": "eps", "unit_expr": "1", "lo": 0.2, "hi": 0.95}],
        objectives=[{"objective_id": "min_area", "metric_port": "area", "direction": "MINIMIZE", "unit_expr": "m^2"},
                    {"objective_id": "min_eps", "metric_port": "eps", "direction": "MINIMIZE", "unit_expr": "1"}],
        constraints=[{"constraint_id": "surface", "description": "Surface temperature", "metric_port": "T_s",
                      "comparator": "<=", "threshold": 363.0, "unit_expr": "K"}],
        global_constants=[{"name": "q_in", "value": 240.0, "unit_expr": "W"}],
        governing_equations=[{"equation_id": "balance", "lhs_expr": "q_in",
                              "rhs_expr": "eps*area*T_s", "unit_expr": "W"}])
    assert degeneracy(draft)[1] is False
