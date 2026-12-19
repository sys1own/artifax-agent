"""Zero-token regression for the deterministic implicit-balance binding (V-T3 class: K^(5/4) + exp + T^4).

The reasoning model's own encodings of this balance were refused 3 of 4 times live (E_DIMENSIONAL_MISMATCH,
ORACLE_DIMENSION_MISMATCH, unbounded fractional base); the form built from the LOCKED equation must compile and certify
through the real zero-LLM Mode B fast path, and a claim that is false must still be falsified."""
from __future__ import annotations

import json

import pytest

from artifax_agent.control.form_projection import preflight_form
from artifax_agent.control.implicit_binding import build_implicit_balance_form, implicit_component_id
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service.lock import draft_to_task_spec

_CONSTS = (("L", 1.0, "m"), ("t_bus", 0.006, "m"), ("T_a", 300.0, "K"), ("T_ref", 293.0, "K"), ("alpha", 0.0039, "K^-1"),
           ("rho_ref", 1.68e-8, "ohm*m"), ("h_nat", 1.32, "W/(m^2*K^(5/4))"), ("eps", 0.8, "1"),
           ("sigma", 5.670374419e-8, "W/(m^2*K^4)"), ("rho_cu", 8960.0, "kg/m^3"))
_LHS = "I^2 * rho_ref * exp(alpha * (T_b - T_ref)) * L / (w * t_bus)"
_RHS = "h_nat * (T_b - T_a)^1.25 * A_s + eps * sigma * A_s * (T_b^4 - T_a^4)"


def _task(lhs: str = _LHS, rhs: str = _RHS, consts=_CONSTS, i_lo: float = 100.0, i_hi: float = 600.0,
          rename: dict[str, str] | None = None):
    import re

    ren = rename or {}

    def r(text: str) -> str:
        for a, b in ren.items():
            text = re.sub(rf"(?<![A-Za-z0-9_.]){re.escape(a)}(?![A-Za-z0-9_])", b, text)
        return text

    lhs, rhs = r(lhs), r(rhs)
    consts = tuple((ren.get(n, n), v, u) for n, v, u in consts)
    draft = TaskSpecDraft(
        task_id="busbar_implicit", physical_regime="steady DC busbar in still air", required_subsystems=("thermal",),
        design_variables=(DesignVariableDraft(name=ren.get("w", "w"), unit_expr="m", lo=0.02, hi=0.08),
                          DesignVariableDraft(name=ren.get("I", "I"), unit_expr="A", lo=i_lo, hi=i_hi)),
        objectives=(ObjectiveDraft(objective_id="mass", metric_port="mass", direction="MINIMIZE", unit_expr="kg",
                                   hypervolume_ref=1.0, definition_expr=r("rho_cu * L * w * t_bus")),
                    ObjectiveDraft(objective_id="current", metric_port=ren.get("I", "I"), direction="MAXIMIZE", unit_expr="A",
                                   hypervolume_ref=1.0),
                    ObjectiveDraft(objective_id="area", metric_port="A_s", direction="MINIMIZE", unit_expr="m^2",
                                   hypervolume_ref=1.0, definition_expr=r("2 * (w + t_bus) * L"))),
        constraints=(ConstraintDraft(constraint_id="t_b_limit", description="busbar temperature limit", metric_port=ren.get("T_b", "T_b"),
                                     comparator="<=", threshold=363.0, unit_expr="K"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in consts),
        governing_equations=(GoverningEquationDraft(equation_id="steady_heat_balance", lhs_expr=lhs, rhs_expr=rhs,
                                                    unit_expr="W"),))
    return draft_to_task_spec(draft, "busbar steady-state heat balance")


def test_form_is_built_from_the_locked_equation_and_certifies_through_the_real_fast_path() -> None:
    built = build_implicit_balance_form(_task(), "T_b", "K")
    assert built is not None
    form, eq_id = built
    assert eq_id == "steady_heat_balance"
    assert form["schema_version"] == "invar.form.fixed_point.v1"
    u = form["unknowns"][0]
    assert u["name"] == "T_b" and u["unit"] == "K" and float(u["low"]) > 300.0          # the fractional base stays positive
    assert float(form["conditions"][0]["rhs"]) < float(u["high"])                        # non-tautological bracket
    assert {s["name"] for s in form["searched"]} == {"w", "I"}
    # Level 1 licence: every pinned parameter is a locked constant of the task (nothing invented)
    assert {p["name"] for p in form["parameters"]} <= {n for n, _, _ in _CONSTS}
    assert preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True) is None   # VERIFIED_DISCOVERY, zero tokens


def test_balance_is_oriented_so_the_net_rate_decreases_through_the_root() -> None:
    swapped = _task(lhs=_RHS, rhs=_LHS)           # the same physics written the other way round
    form, _ = build_implicit_balance_form(swapped, "T_b", "K")
    assert preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True) is None


def test_the_certified_bound_covers_the_roots_so_a_false_bound_is_falsified_not_certified() -> None:
    form, _ = build_implicit_balance_form(_task(), "T_b", "K")
    bad = json.loads(json.dumps(form))
    bad["conditions"][0]["rhs"] = "301"           # a bound the hottest design violates
    bad["source_quote"] = bad["source_quote"].rsplit("with", 1)[0] + "with T_b <= 301 K"
    msg = preflight_form(bad, target_id="FIXED_POINT_STABILITY", deep=True)
    assert msg is not None                         # never certified


_JOULE = "I^2 * rho_ref * L / (w * t_bus)"


@pytest.mark.parametrize("lhs,rhs", [
    (_JOULE, "eps * sigma * A_s * T_a^4"),                         # the unknown does not appear in the balance
    (_JOULE, "1000000 * h_nat * (T_b - T_a)^1.25 * A_s"),          # the loss always exceeds the heating: no root
])
def test_equations_outside_the_class_return_none(lhs: str, rhs: str) -> None:
    assert build_implicit_balance_form(_task(lhs=lhs, rhs=rhs), "T_b", "K") is None


def test_missing_same_unit_reference_returns_none() -> None:
    # the lock gate (TASK_UNDEFINED_SYMBOL) no longer lets a balance name an undeclared reference, so the builder is probed with
    # a view of a sealed task whose same-unit constants are hidden
    from types import SimpleNamespace

    task = _task()
    view = SimpleNamespace(
        design_variables=task.design_variables, objectives=task.objectives, constraints=task.constraints,
        governing_equations=task.governing_equations,
        global_constants={n: v for n, v in task.global_constants.items() if n not in ("T_a", "T_ref")})
    assert build_implicit_balance_form(view, "T_b", "K") is None


def test_the_unknown_may_not_be_a_design_variable_or_constant() -> None:
    assert build_implicit_balance_form(_task(), "w", "m") is None
    assert build_implicit_balance_form(_task(), "T_a", "K") is None


def test_component_id_is_a_valid_slug() -> None:
    assert implicit_component_id("T_b") == "implicit_t_b"


def test_fsm_proposes_the_implicit_balance_for_the_constrained_state_with_zero_llm_and_only_once() -> None:
    from types import SimpleNamespace

    from artifax_agent.control.fsm import ArtifaxFSM

    events: list[tuple[str, dict]] = []
    fake = SimpleNamespace(task=_task(), ctx={}, inherited=None, diagnostic=lambda k, v: events.append((k, v)))
    bns = [SimpleNamespace(bottleneck_id="B1:t_b_limit")]
    prop = ArtifaxFSM._try_deterministic_proposal(fake, None, bns)
    assert prop is not None
    assert (prop.falsum_target_id, prop.candidate_component_id) == ("FIXED_POINT_STABILITY", "implicit_t_b")
    assert prop.falsum_mode == "MODE_B_STRUCTURED" and prop.addresses_bottleneck_id == "B1:t_b_limit"
    assert prop.target_subsystem == "steady_heat_balance"
    assert events and events[0][0] == "IMPLICIT_BALANCE_BINDING"
    assert ArtifaxFSM._try_deterministic_proposal(fake, None, bns) is None      # one attempt per bottleneck


def test_fsm_skips_bottlenecks_that_a_locked_definition_already_binds() -> None:
    from types import SimpleNamespace

    from artifax_agent.control.fsm import ArtifaxFSM

    fake = SimpleNamespace(task=_task(), ctx={}, inherited=None, diagnostic=lambda k, v: None)
    prop = ArtifaxFSM._try_deterministic_proposal(fake, None, [SimpleNamespace(bottleneck_id="B1:area")])
    assert prop is None or prop.candidate_component_id.startswith("def_")          # direct binding, never the implicit route


def test_real_lock_naming_with_a_same_unit_limit_constant_and_a_renamed_unknown_also_certifies() -> None:
    """The live lock named the symbols differently (T_bus, T_amb, T_el_ref ...) and kept the 363 K limit as a constant."""
    ren = {"T_b": "T_bus", "T_a": "T_amb", "T_ref": "T_el_ref", "alpha": "alpha_el", "eps": "eps_rad", "w": "w_bus",
           "I": "I_carried", "L": "L_bus", "t_bus": "t_thick"}
    consts = _CONSTS + (("T_limit", 363.0, "K"),)
    task = _task(consts=consts, rename=ren)
    built = build_implicit_balance_form(task, "T_bus", "K")
    assert built is not None
    form, _ = built
    assert form["unknowns"][0]["name"] == "T_bus" and float(form["unknowns"][0]["low"]) > 300.0
    assert preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True) is None


def _chained_task():
    """The shape a live lock took: the balance split over intermediate equations, with the 5/4 exponent as a named constant."""
    consts = (("L_busbar", 1.0, "m"), ("d_busbar_fixed", 0.006, "m"), ("T_amb", 300.0, "K"), ("T_rho_ref", 293.0, "K"),
              ("alpha_rho", 0.0039, "K^-1"), ("rho_cu_ref", 1.68e-8, "ohm*m"), ("h_nat", 1.32, "W/(m^2*K^(5/4))"),
              ("n_conv", 1.25, "1"), ("eps_rad", 0.8, "1"), ("sigma_sb", 5.670374419e-8, "W/(m^2*K^4)"),
              ("rho_cu_density", 8960.0, "kg/m^3"), ("T_busbar_max", 363.0, "K"))
    eq = lambda i, lhs, rhs, u: GoverningEquationDraft(equation_id=i, lhs_expr=lhs, rhs_expr=rhs, unit_expr=u)  # noqa: E731
    draft = TaskSpecDraft(
        task_id="busbar_chain", physical_regime="steady DC busbar", required_subsystems=("thermal",),
        design_variables=(DesignVariableDraft(name="w_busbar", unit_expr="m", lo=0.02, hi=0.08),
                          DesignVariableDraft(name="I_busbar", unit_expr="A", lo=100.0, hi=600.0)),
        objectives=(ObjectiveDraft(objective_id="max_current", metric_port="I_busbar", direction="MAXIMIZE",
                                   unit_expr="A", hypervolume_ref=1.0),
                    ObjectiveDraft(objective_id="m_copper", metric_port="m_copper", direction="MINIMIZE", unit_expr="kg",
                                   hypervolume_ref=1.0, definition_expr="rho_cu_density*L_busbar*w_busbar*d_busbar_fixed")),
        constraints=(ConstraintDraft(constraint_id="temp_limit", description="busbar temperature", metric_port="T_busbar",
                                     comparator="<=", threshold=363.0, unit_expr="K"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in consts),
        governing_equations=(
            eq("eq_area_cross", "A_cross", "w_busbar*d_busbar_fixed", "m^2"),
            eq("eq_rho_cu", "rho_cu", "rho_cu_ref*exp(alpha_rho*(T_busbar - T_rho_ref))", "ohm*m"),
            eq("eq_resistance", "R_busbar", "rho_cu*L_busbar/A_cross", "ohm"),
            eq("eq_area_surf", "A_surf", "2*(w_busbar + d_busbar_fixed)*L_busbar", "m^2"),
            eq("eq_joule", "Q_joule", "I_busbar^2*R_busbar", "W"),
            eq("eq_conv", "Q_conv", "h_nat*A_surf*(T_busbar - T_amb)^n_conv", "W"),
            eq("eq_rad", "Q_rad", "eps_rad*sigma_sb*A_surf*(T_busbar^4 - T_amb^4)", "W"),
            eq("eq_heat_balance", "Q_joule", "Q_conv + Q_rad", "W")))
    return draft_to_task_spec(draft, "busbar steady-state heat balance")


def test_balance_split_over_defining_equations_with_a_named_exponent_closes_and_certifies() -> None:
    built = build_implicit_balance_form(_chained_task(), "T_busbar", "K")
    assert built is not None
    form, _ = built
    assert "n_conv" not in json.dumps(form)                       # the exponent is the literal 1.25, not a named parameter
    assert {s["name"] for s in form["searched"]} == {"w_busbar", "I_busbar"}
    assert {p["name"] for p in form["parameters"]} <= {"L_busbar", "d_busbar_fixed", "T_amb", "T_rho_ref", "alpha_rho",
                                                       "rho_cu_ref", "h_nat", "eps_rad", "sigma_sb"}
    assert preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True) is None


def test_a_balance_whose_intermediates_are_undefined_is_not_bound() -> None:
    """A lock that leaves `rho_Tb` undefined (seen live) cannot be solved. v1.6: it is refused at the lock (TASK_UNDEFINED_SYMBOL)
    so the repair happens in INIT_LOCK instead of burning verification cycles."""
    from artifax_agent.schemas.errors import ConfigError

    with pytest.raises(ConfigError) as exc:
        _task(lhs="I^2 * rho_Tb * L / (w * t_bus)", rhs=_RHS)
    assert exc.value.code == "TASK_UNDEFINED_SYMBOL" and "rho_Tb" in exc.value.message


def test_a_locked_constant_named_like_a_verifier_time_symbol_is_renamed_inside_the_form_and_still_certifies() -> None:
    """Seen live: the lock named the busbar thickness `t`; the verifier reads `t` as time (ORACLE_DIMENSION_MISMATCH)."""
    task = _task(rename={"t_bus": "t"})
    built = build_implicit_balance_form(task, "T_b", "K")
    assert built is not None
    form, _ = built
    assert "t" not in {p["name"] for p in form["parameters"]} and "t_c" in {p["name"] for p in form["parameters"]}
    assert preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True) is None


def test_a_reserved_name_on_a_design_variable_is_not_bound() -> None:
    assert build_implicit_balance_form(_task(rename={"w": "t"}), "T_b", "K") is None
