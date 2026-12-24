"""What the user typed is theirs; what the model invented stays flagged; prose numbers must be sealed (zero LLM)."""
from __future__ import annotations

import pytest

from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service.assumptions import assumed_laws
from artifax_agent.service.provenance import classify_provenance

ENCLOSURE_GOAL = (
    "Design an outdoor electronics enclosure dissipating internal heat Q_in = 120 W to ambient air at T_a = 300 K via "
    "natural convection and radiation (active heat-transfer area A_ht = 2*pi*R*H + pi*R^2). Design variables: outer "
    "radius R in [0.04, 0.15] m, cylinder height H in [0.10, 0.40] m, wall thickness t in [0.002, 0.008] m. Constants: "
    "aluminum density rho = 2700 kg/m^3, C_nat = 1.42 W/(m^2*K^(5/4)), surface emissivity eps = 0.85, sigma_sb = "
    "5.670374419e-8 W/(m^2*K^4). Governing equations: enclosure mass m = rho * t * (2*pi*R*H + 2*pi*R^2), steady-state "
    "surface temperature T_s > T_a satisfies Q_in = A_ht * (C_nat * (T_s - T_a)^(5/4) + eps * sigma_sb * (T_s^4 - "
    "T_a^4)). Objectives: minimize enclosure mass m (kg) AND minimize surface temperature T_s (K). Constraints: "
    "T_s <= 380 K, m <= 6.0 kg, and stiffness ratio t / R >= 0.025.")

HULL_GOAL = (
    "Design a titanium spherical pressure hull for depth h = 3000 m in seawater (rho_w = 1025 kg/m^3, g = 9.81 m/s^2, "
    "external pressure P_ext = rho_w * g * h). Design variables: inner radius R in [0.50, 1.20] m, wall thickness t in "
    "[0.015, 0.060] m. Constants: rho_ti = 4430 kg/m^3, E = 114e9 Pa, nu = 0.34. Governing equations: internal volume "
    "V_int = (4/3)*pi*R^3, hull shell mass m_hull = rho_ti * (4/3)*pi*((R + t)^3 - R^3), membrane compressive stress "
    "sigma_m = P_ext * R / (2 * t), classical elastic buckling pressure P_cr = (2 * E / sqrt(3 * (1 - nu^2))) * "
    "(t / R)^2. Objective: minimize hull shell mass m_hull (kg). Constraints: V_int >= 3.5 m^3, sigma_m <= 420e6 Pa, "
    "P_cr >= 2.0 * P_ext, and m_hull <= 2500 kg.")


def _var(n, lo, hi, u="m"):
    return DesignVariableDraft(name=n, unit_expr=u, lo=lo, hi=hi)


def _const(n, v, u):
    return ConstantDraft(name=n, value=v, unit_expr=u)


def _law(i, lhs, rhs, unit):
    return GoverningEquationDraft(equation_id=i, lhs_expr=lhs, rhs_expr=rhs, unit_expr=unit)


def _con(i, m, c, u, v=None, expr=None, defined=None):
    return ConstraintDraft(constraint_id=i, description=i, metric_port=m, comparator=c, threshold=v, unit_expr=u,
                           rhs_expr=expr, definition_expr=defined)


def _enclosure(**over) -> TaskSpecDraft:
    area = "(2*pi*R*H + pi*R^2)"
    fields = dict(
        task_id="enclosure_v1", physical_regime="Outdoor enclosure.", required_subsystems=("thermal",),
        design_variables=(_var("R", 0.04, 0.15), _var("H", 0.10, 0.40), _var("t_var", 0.002, 0.008)),
        objectives=(ObjectiveDraft(objective_id="min_m", metric_port="m", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(_con("temp", "T_s", "<=", "K", 380.0), _con("mass", "m", "<=", "kg", 6.0),
                     _con("stiff", "stiffness_ratio", ">=", "1", 0.025, defined="t_var / R")),
        global_constants=(_const("Q_in", 120.0, "W"), _const("T_a", 300.0, "K"), _const("rho", 2700.0, "kg/m^3"),
                          _const("C_nat", 1.42, "W/(m^2*K^(5/4))"), _const("eps", 0.85, "1"),
                          _const("sigma_sb", 5.670374419e-8, "W/(m^2*K^4)")),
        governing_equations=(
            _law("e1", "m", "rho * t_var * (2*pi*R*H + 2*pi*R^2)", "kg"),
            _law("e2", "Q_in", f"{area} * (C_nat * (T_s - T_a)^(5/4) + eps * sigma_sb * (T_s^4 - T_a^4))", "W")))
    fields.update(over)
    return TaskSpecDraft(**fields)


def _flags(draft: TaskSpecDraft, goal: str) -> tuple[list[str], set, set]:
    prov = classify_provenance(draft, goal)
    bounds = {(v.name, e) for v in draft.design_variables for e in ("lo", "hi")} - set(prov.endpoints)
    limits = {c.constraint_id for c in draft.constraints} - set(prov.constraints)
    return assumed_laws(draft, prov, goal), bounds, limits


def test_typed_laws_bounds_and_limits_are_the_users_under_rename_and_inlining() -> None:
    assert _flags(_enclosure(), ENCLOSURE_GOAL) == ([], set(), set())


def test_invented_law_and_bound_stay_flagged() -> None:
    draft = _enclosure(
        design_variables=(_var("R", 0.04, 0.15), _var("H", 0.10, 0.40), _var("t_var", 0.001, 0.008)),
        governing_equations=(*_enclosure().governing_equations,
                             _law("e3", "drag", "0.5 * rho * R^2", "kg/m")))
    laws, bounds, _limits = _flags(draft, ENCLOSURE_GOAL)
    assert [x.split(" = ")[0] for x in laws] == ["drag"] and bounds == {("t_var", "lo")}
    altered = _enclosure(governing_equations=(_law("e1", "m", "rho * t_var * (2*pi*R*H)", "kg"),))
    assert [x.split(" = ")[0] for x in _flags(altered, ENCLOSURE_GOAL)[0]] == ["m"]


def test_literal_factor_locked_as_a_constant_is_the_users() -> None:
    draft = TaskSpecDraft(
        task_id="hull_v1", physical_regime="Pressure hull.", required_subsystems=("structure",),
        design_variables=(_var("R", 0.50, 1.20), _var("t_var", 0.015, 0.060)),
        objectives=(ObjectiveDraft(objective_id="min_m", metric_port="m_hull", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(_con("v", "V_int", ">=", "m^3", 3.5), _con("s", "sigma_m", "<=", "Pa", 420e6),
                     _con("b", "P_cr", ">=", "Pa", expr="k_b * P_ext"), _con("m", "m_hull", "<=", "kg", 2500.0)),
        global_constants=(_const("h", 3000.0, "m"), _const("rho_w", 1025.0, "kg/m^3"), _const("g", 9.81, "m/s^2"),
                          _const("rho_ti", 4430.0, "kg/m^3"), _const("E", 114e9, "Pa"), _const("nu", 0.34, "1"),
                          _const("k_b", 2.0, "1")),
        governing_equations=(
            _law("e0", "P_ext", "rho_w * g * h", "Pa"), _law("e1", "V_int", "(4/3)*pi*R^3", "m^3"),
            _law("e2", "m_hull", "rho_ti * (4/3)*pi*((R + t_var)^3 - R^3)", "kg"),
            _law("e3", "sigma_m", "P_ext * R / (2 * t_var)", "Pa"),
            _law("e4", "P_cr", "(2 * E / sqrt(3 * (1 - nu^2))) * (t_var / R)^2", "Pa")))
    assert _flags(draft, HULL_GOAL) == ([], set(), set())
    assert "k_b" in classify_provenance(draft, HULL_GOAL).constants
    invented = draft.model_copy(update={"global_constants": tuple(
        c if c.name != "k_b" else _const("k_b", 3.0, "1") for c in draft.global_constants)})
    assert "b" in _flags(invented, HULL_GOAL)[2] and "k_b" not in classify_provenance(invented, HULL_GOAL).constants


@pytest.mark.parametrize("rhs", ["beta_s", " beta_s "])
def test_identity_definition_is_not_a_law(rhs: str) -> None:
    draft = _enclosure(governing_equations=(_law("e", "beta_s", rhs, "1"),))
    flagged = assumed_laws(draft, classify_provenance(draft, "Maximize beta_s."), "Maximize beta_s.")
    assert not [x for x in flagged if x.startswith("beta_s")]


# ------------------------------------------------------------------------------------------------ grounding gate
def _packet(**over):
    from artifax_agent.docs_writer.spec_context import SpecConstraint, SpecEvidencePacket, SpecVariable

    base = dict(
        task_id="t", goal_text="Constraints: eta >= 0.8 and P_L >= 1200 W. V_oc = 48 V, R_int = 0.4 ohm.",
        physical_regime="DC source.", verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", verdict_class="INFEASIBLE",
        termination_reason="proven", physics_profile="STANDARD", epistemic_scope="STANDARD_PHYSICS",
        is_conditional_shbt=False, cycles=1, total_spend_usd=0.01, seals={},
        design_variables=[SpecVariable(name="R", unit="m", lo=0.04, hi=0.15)],
        constraints=[SpecConstraint(id="stiff", metric="ratio", comparator=">=", threshold=0.025, unit="1")],
        sensitivities={"constraint_gradient_dg_dx": {"stiff": {"R": -0.62}}},
        baseline={"bound_status": {"R": "INTERIOR"}, "constraints": [{"id": "stiff", "binding": True}]})
    base.update(over)
    return SpecEvidencePacket(**base)


@pytest.mark.parametrize("prose", [
    "The power requirement is met only for 0.2 <= R_L <= 0.8 ohm, where the efficiency reaches at most 0.6667.",
    "Relaxing the floor to about 0.57 would open a window near R_L = 0.952 ohm.",
])
def test_computed_figures_are_rejected(prose: str) -> None:
    from artifax_agent.docs_writer.tech_spec import _unverified_numbers

    assert _unverified_numbers(prose, _packet())


def test_sealed_values_and_their_conversions_pass() -> None:
    from artifax_agent.docs_writer.tech_spec import _unverified_numbers

    text = ("## 2. Locked Requirements\n1. The floor is 80 % with 1.2 kW at 48 V and 400 mOhm ($R_{int}^{2}$ = 0.40).\n"
            "Seal 261a6529b3e81a62, radius from 40 mm to 150 mm, three of 3 cycles.")
    assert _unverified_numbers(text, _packet()) == []


@pytest.mark.parametrize("prose", [
    "Raising the radius at fixed thickness relaxes the ratio.",
    "Increasing $R$ relaxes the ratio constraint.",
    "Widening the lower thickness bound would release the value.",
    "Lowering the lower bound of R would reduce the mass.",
])
def test_inverted_or_uncheckable_direction_claims_are_rejected(prose: str) -> None:
    from artifax_agent.docs_writer.tech_spec import _unverified_directions

    assert _unverified_directions(prose, _packet())


@pytest.mark.parametrize("prose", [
    "Increasing $R$ tightens the ratio constraint.",
    "Raising the ratio limit tightens it.",
    "Relaxing the ratio limit is a non-certified option.",
    "Lowering the lower bound of R would not improve the mass.",
    "- Shadow price of the `stiff` limit: -3 of `m` per unit loosening (lowering the limit).",
])
def test_confirmed_or_neutral_statements_pass(prose: str) -> None:
    from artifax_agent.docs_writer.tech_spec import _unverified_directions

    assert _unverified_directions(prose, _packet()) == []


# ------------------------------------------------------------------------------------------------ planner and lock
def test_one_stated_objective_is_not_padded_to_two() -> None:
    from artifax_agent.web.planner import added_objectives, stated_objectives

    tank = ("Minimize mass m subject to V >= 0.05 m^3 and sigma_h <= 150e6 Pa. Fill in reasonable bounds for radius R, "
            "length L, and thickness t.")
    assert stated_objectives(tank)[0] == 1
    assert stated_objectives("minimize mass and cost")[0] == 2
    assert stated_objectives(ENCLOSURE_GOAL)[0] == 2
    assert stated_objectives("Design a heater to maximize useful thermal power while minimizing panel mass.")[0] == 2
    assert stated_objectives("Design a compact heater for a cabin.")[0] == 0

    def cand(*names):
        return type("C", (), {"objectives": [ObjectiveDraft(objective_id=f"min_{n}", metric_port=n,
                                                            direction="MINIMIZE", unit_expr="1") for n in names]})()

    assert added_objectives(cand("m"), tank) == []
    assert added_objectives(cand("m", "sigma_h"), tank) == ["minimize sigma_h"]


def test_zero_valued_premise_must_be_locked_or_stated() -> None:
    from artifax_agent.service.lock import check_numeric_fidelity

    goal = "A propellantless thruster with m_dot = 0 kg/s and P_in in [100, 5000] W. F >= 100 N."
    draft = _enclosure(design_variables=(_var("P_in", 100.0, 5000.0, "W"),),
                       constraints=(_con("f", "F", ">=", "N", 100.0),), global_constants=(_const("c", 3e8, "m/s"),),
                       governing_equations=(_law("e", "F", "P_in / c", "N"),))
    assert any("m_dot = 0" in p for p in check_numeric_fidelity(draft, goal))
    locked = draft.model_copy(update={"global_constants": (*draft.global_constants, _const("m_dot", 0.0, "kg/s"))})
    stated = draft.model_copy(update={"physical_regime": "Propellantless: m_dot = 0 kg/s."})
    for kept in (locked, stated):
        assert not any("m_dot" in p for p in check_numeric_fidelity(kept, goal))
    assert not any("= 0" in p for p in check_numeric_fidelity(draft, "Set x = 0 and y = 0 then solve."))


# ------------------------------------------------------------------------------------- rewritten laws and exact inputs
def test_a_refactored_law_with_a_respelled_constant_is_still_the_users() -> None:
    from artifax_agent.service.provenance import user_stated_equation
    from types import SimpleNamespace

    text = ("Area A_ht = 2*pi*R*H + pi*R^2. Constants: eps = 0.85, h = 3 W/(m^2*K). Balance Q = A_ht * "
            "(h * (T - Ta) + eps * sigma * (T^4 - Ta^4)).")
    lock = SimpleNamespace(constants=[SimpleNamespace(name="epsilon", value=0.85)])
    law = "pi*(2*R*H+R^2)*(h*(T-Ta)+epsilon*sigma*(T^4-Ta^4))"
    assert user_stated_equation("Q", law, text, lock)
    for changed in (law.replace("2*R*H", "3*R*H"), law.replace("T^4", "T^3"), law + " + Q_extra",
                    law.replace("epsilon", "alpha")):
        assert not user_stated_equation("Q", changed, text, lock), changed


def test_locked_inputs_reach_the_writer_unrounded_and_a_rounded_one_is_refused() -> None:
    from artifax_agent.docs_writer.tech_spec import _restates

    universe = [299792458.0, 1731.1294]
    assert _restates("299792458", 299792458.0, universe)
    assert _restates("2.99792e8", 2.99792e8, universe)
    assert not _restates("299792000.0", 299792000.0, universe)      # claims ten digits and is wrong
    assert _restates("1731.13", 1731.13, universe)
    assert not _restates("1732.50", 1732.5, universe)               # 0.08 % off is not a restatement


def test_a_law_written_during_the_run_is_disclosed_and_a_bound_one_is_not() -> None:
    from types import SimpleNamespace

    from artifax_agent.docs_writer.dossier import proposed_laws

    def component(cid: str, target: str):
        return SimpleNamespace(component_id=cid, equations=({"kind": "assign", "target": target, "expr": None},))

    task = SimpleNamespace(governing_equations=(SimpleNamespace(lhs_expr="P"),),
                           objectives=(SimpleNamespace(metric_port="m", definition_expr="rho*V"),), constraints=())
    ir = SimpleNamespace(components=[component("def_t_over_r", "t_over_R"), component("power_model", "P"),
                                     component("mass_model", "m"), component("temperature_guess", "T_s")])
    assert [x["symbol"] for x in proposed_laws(task, ir, ["def_t_over_r"])] == ["T_s"]


def test_a_revision_keeps_the_users_unchanged_law_and_no_other() -> None:
    from artifax_agent.service.assumptions import _keep_inherited_laws

    parent = {"laws": [{"symbol": "Q_in", "text": "Q_in = A*(T_s - T_a)", "source": "user"},
                       {"symbol": "h", "text": "h = 5", "source": "assumed"}]}
    record = {"laws": [{"symbol": "Q_in", "text": "Q_in = A * (T_s - T_a)", "source": "assumed"},
                       {"symbol": "h", "text": "h = 5", "source": "assumed"},
                       {"symbol": "Q_in", "text": "Q_in = 2*A*(T_s - T_a)", "source": "assumed"}]}
    assert [x["source"] for x in _keep_inherited_laws(record, parent)["laws"]] == ["user", "assumed", "assumed"]


def test_a_probe_takes_the_users_reserved_symbol_and_names_the_variables_otherwise() -> None:
    from artifax_agent.schemas.errors import ConfigError
    from artifax_agent.service.readonly import design_variable_name

    known = ["R", "H", "t_var"]
    assert [design_variable_name(k, known) for k in ("t", "t_var", "R")] == ["t_var", "t_var", "R"]
    with pytest.raises(ConfigError, match="It has: R, H, t_var"):
        design_variable_name("thickness", known)


def test_a_true_statement_about_moving_a_limit_passes_without_naming_the_constraint() -> None:
    from types import SimpleNamespace

    from artifax_agent.docs_writer.tech_spec import _unverified_directions

    packet = SimpleNamespace(sensitivities={}, design_variables=[], baseline={"constraints": [{"id": "eff", "binding": True}]},
                             constraints=[SimpleNamespace(id="eff", metric="eta", comparator=">=")])
    assert not _unverified_directions("A unit of loosening is a lowering of the 0.8 limit.", packet)
    assert _unverified_directions("A unit of loosening is a raising of the 0.8 limit.", packet)
    assert _unverified_directions("Lowering the load resistance relaxes the efficiency floor.", packet)


def test_a_number_inside_a_formula_is_not_a_value_the_user_gave_a_name() -> None:
    from artifax_agent.service.provenance import _named_value

    text = "shell mass m = rho * (2 * pi * R * L + 2 * pi * R^2) * t, with rho = 2700 kg/m^3 and R in [0.05, 0.6] m"
    assert not _named_value(text, "L", 2.0) and not _named_value(text, "R", 2.0)
    assert _named_value(text, "rho", 2700.0) and _named_value(text, "R", 0.6) and _named_value(text, "R", 0.05)


def test_an_expression_the_user_bounded_is_theirs_and_a_different_limit_is_not() -> None:
    from types import SimpleNamespace

    from artifax_agent.docs_writer.dossier import _users_own_expression

    def task(threshold: float, comparator: str = ">="):
        return SimpleNamespace(raw_goal_text="T_s <= 380 K and stiffness ratio t / R >= 0.025.", constraints=(
            SimpleNamespace(metric_port="stiffness_ratio", comparator=comparator, threshold=threshold),))

    assert _users_own_expression("stiffness_ratio", "(t_var / R)", task(0.025))
    assert not _users_own_expression("stiffness_ratio", "(t_var / R)", task(0.03))
    assert not _users_own_expression("stiffness_ratio", "(t_var / R)", task(0.025, "<="))
    assert not _users_own_expression("stiffness_ratio", "(2 * t_var / R)", task(0.025))
    assert not _users_own_expression("stiffness_ratio", "R", task(0.025))


def test_a_zero_premise_the_translator_dropped_is_put_back() -> None:
    from artifax_agent.schemas.llm_io import TaskSpecDraft
    from artifax_agent.service.lock import check_numeric_fidelity, restore_zero_premises

    goal = "Thruster with m_dot = 0 kg/s. P_in in [100, 5000] W. Maximize F subject to F >= 100 N, c_light = 299792458 m/s."
    draft = TaskSpecDraft.model_validate({
        "task_id": "photon", "physical_regime": "photon thruster", "required_subsystems": ["thrust"],
        "design_variables": [{"name": "P_in", "unit_expr": "W", "lo": 100.0, "hi": 5000.0}],
        "objectives": [{"objective_id": "max_f", "metric_port": "F", "direction": "MAXIMIZE", "unit_expr": "N"}],
        "constraints": [{"constraint_id": "f_min", "description": "F >= 100 N", "metric_port": "F", "comparator": ">=",
                         "threshold": 100.0, "unit_expr": "N"}],
        "global_constants": [{"name": "c_light", "value": 299792458.0, "unit_expr": "m/s"}]})
    assert check_numeric_fidelity(draft, goal)
    fixed, restored = restore_zero_premises(draft, goal)
    assert restored == ["m_dot = 0 kg/s"] and not check_numeric_fidelity(fixed, goal)
    assert restore_zero_premises(fixed, goal) == (fixed, [])
