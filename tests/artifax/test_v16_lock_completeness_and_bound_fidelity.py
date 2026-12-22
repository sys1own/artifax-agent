"""v1.6 zero-token regression tests: R2 lock symbol-completeness + implicit-binding hardening, N1 binding-aware bound fidelity."""
from __future__ import annotations

import pytest

from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service.lock import (check_numeric_fidelity, check_variable_bound_fidelity, draft_to_task_spec,
                                        undefined_symbols)


def _draft(*, equations=(), consts=(("T_a", 300.0, "K"),), objective_def=None, l_lo=1.0, l_hi=3.0, l_unit="m",
           extra_consts=()):
    return TaskSpecDraft(
        task_id="lock_probe", physical_regime="steady state", required_subsystems=("thermal",),
        design_variables=(DesignVariableDraft(name="L", unit_expr=l_unit, lo=l_lo, hi=l_hi),
                          DesignVariableDraft(name="I", unit_expr="A", lo=10.0, hi=100.0)),
        objectives=(ObjectiveDraft(objective_id="mass", metric_port="mass", direction="MINIMIZE", unit_expr="kg",
                                   hypervolume_ref=10.0, definition_expr=objective_def),),
        constraints=(ConstraintDraft(constraint_id="t_cap", description="temperature cap", metric_port="T_b",
                                     comparator="<=", threshold=363.0, unit_expr="K"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in (*consts, *extra_consts)),
        governing_equations=tuple(GoverningEquationDraft(equation_id=f"eq_{i}", lhs_expr=lhs, rhs_expr=rhs, unit_expr=u)
                                  for i, (lhs, rhs, u) in enumerate(equations)))


# ------------------------------------------------------------------------------------------------ R2: undefined symbols
def test_lock_rejects_symbols_no_declaration_or_definition_supports() -> None:
    draft = _draft(equations=(("I^2 * rho_Tb * L / A_s", "h * (T_b - T_a)", "W"),),
                   extra_consts=(("h", 10.0, "W/K"),))
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(draft, "busbar heat balance")
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL"
    assert "rho_Tb" in exc.value.message and "A_s" in exc.value.message
    assert "T_b" not in exc.value.message.split("Declare each of")[1].split(" as ")[0]      # T_b is a constraint metric


def test_a_symbol_defined_by_its_own_equation_or_a_metric_definition_is_declared() -> None:
    draft = _draft(
        equations=(("R_s", "rho_ref * L / A_s", "ohm"), ("A_s", "2 * L * t_w", "m^2"),
                   ("I^2 * R_s", "h * (T_b - T_a)", "W")),
        extra_consts=(("rho_ref", 1.68e-8, "ohm*m"), ("h", 10.0, "W/K"), ("t_w", 0.01, "m")))
    task = draft_to_task_spec(draft, "busbar heat balance")
    assert undefined_symbols(task) == {}


def test_alias_requires_a_quantity_declared_somewhere_in_the_lock() -> None:
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(_draft(equations=(("P_a", "P_b", "K"),)), "open balance")
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL"
    assert "P_a, P_b" in exc.value.message
    assert not undefined_symbols(draft_to_task_spec(_draft(equations=(("P_a", "T_a", "K"),)), "closed alias"))


def test_an_undefined_symbol_in_a_definition_expr_is_rejected_and_builtin_constants_are_not() -> None:
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(_draft(objective_def="rho_cu * L"), "mass = rho_cu * L")
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL" and "rho_cu" in exc.value.message
    task = draft_to_task_spec(_draft(objective_def="2 * pi * L * m_line",
                                     consts=(("T_a", 300.0, "K"), ("m_line", 0.001, "kg/m"))), "mass = 2 pi L m_line")
    assert undefined_symbols(task) == {}


def test_undeclared_rhs_expr_symbols_are_lock_errors() -> None:
    draft = _draft()
    draft = draft.model_copy(update={"constraints": (*draft.constraints, ConstraintDraft(
        constraint_id="m_cap", description="mass cap", metric_port="mass", comparator="<=", rhs_expr="0.5 * M_ref",
        unit_expr="kg"))})
    assert undefined_symbols(draft_to_task_spec(draft.model_copy(update={"constraints": draft.constraints[:1]}), "g")) == {}
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(draft, "cap mass at half of M_ref")
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL"
    assert "constraint m_cap rhs_expr: M_ref" in exc.value.message


# ----------------------------------------------------------------------------------------- R2: implicit_binding hardening
def test_inline_resolves_an_arbitrarily_deep_chain_and_fails_closed_on_a_cycle() -> None:
    from artifax_agent.control.implicit_binding import _inline

    chain = {f"a{i}": f"a{i + 1} + 1" for i in range(12)}
    chain["a12"] = "x"
    out = _inline("a0 * 2", chain, {"x"})
    assert out is not None and "a1" not in out.replace("a12", "").replace("a10", "").replace("a11", "")
    assert _inline("a0 * 2", {"a0": "a1 + 1", "a1": "a0 * 3"}, {"x"}) is None          # cyclic definitions: no closed form
    assert _inline("a0", {"a0": "a0 + 1"}, set()) is None                              # self-reference


# ------------------------------------------------------------------------------------------------------ N1: bound fidelity
GOAL = "Size the busbar with L in [1.0, 3.0] m and I in [10, 100] A so that T_b <= 363 K; mass reference 10 kg."


def test_goal_interval_replaced_by_a_different_interval_is_rejected_even_when_the_endpoints_survive_elsewhere() -> None:
    # 1.0 and 3.0 survive as other constants/bounds, so the global numeric-fidelity check alone is satisfied
    draft = _draft(l_lo=0.6, l_hi=2.8, extra_consts=(("L_ref", 1.0, "m"), ("L_max", 3.0, "m")))
    problems = check_numeric_fidelity(draft, GOAL)
    assert any("L in [1, 3] m" in p and "0.6" in p for p in problems), problems
    assert check_variable_bound_fidelity(draft, GOAL)


def test_goal_interval_kept_by_the_lock_passes_including_unit_converted_forms() -> None:
    assert check_numeric_fidelity(_draft(), GOAL) == []
    assert check_numeric_fidelity(_draft(l_lo=1000.0, l_hi=3000.0, l_unit="mm"), GOAL) == []


@pytest.mark.parametrize("goal", [
    "L \\in [1.0, 3.0] m and I \\in [10, 100] A",
    "the length L between 1.0 and 3.0 m",
    "1.0 <= L <= 3.0 m",
    "$1.0 \\le L \\le 3.0\\,\\text{m}$",
    "L in [1000, 3000] mm",
])
def test_every_clause_form_is_recognised(goal: str) -> None:
    wrong = _draft(l_lo=0.6, l_hi=2.8)
    assert check_variable_bound_fidelity(wrong, goal), goal
    assert check_variable_bound_fidelity(_draft(), goal) == [], goal


def test_clauses_about_other_symbols_and_one_sided_limits_are_not_this_gates_business() -> None:
    draft = _draft()
    assert check_variable_bound_fidelity(draft, "T_b in [300, 400] K and the temperature stays below 363 K") == []
    assert check_variable_bound_fidelity(draft, "keep L >= 1.0 m") == []
    # an unambiguous canonical name match (case / underscore insensitive) binds the clause to the variable
    assert check_variable_bound_fidelity(_draft(l_lo=0.6, l_hi=2.8), "l in [1.0, 3.0] m")


# ------------------------------------------------------------------------- live finding: verifier symbol length limit
def test_lock_rejects_identifiers_the_verifier_envelope_cannot_carry() -> None:
    """Live V-T3 heater: a 34-character constant name locked fine, then every cycle died with FALSUM_INPUT_REJECTED."""
    long_name = "resistance_temperature_coefficient"
    assert len(long_name) > 32
    draft = _draft(extra_consts=((long_name, 0.012, "1/K"),))
    with pytest.raises(ConfigError) as exc:
        draft_to_task_spec(draft, "ptc heater")
    assert exc.value.code == "TASK_SYMBOL_TOO_LONG" and long_name in exc.value.message
    ok = _draft(extra_consts=(("beta_R", 0.012, "1/K"),))
    assert draft_to_task_spec(ok, "ptc heater") is not None
