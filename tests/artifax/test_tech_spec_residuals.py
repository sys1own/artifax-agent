"""R4-R6: evaluated constraint values in the packet, revision statements, and advice limited to what can help (zero tokens)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from artifax_agent.control.form_projection import preflight_form
from artifax_agent.control.implicit_binding import build_implicit_balance_form
from artifax_agent.consistency.infeasibility import bounds_that_cannot_help, prove_infeasibility
from artifax_agent.docs_writer.dossier import _certified_edge_notes
from artifax_agent.docs_writer.spec_context import (SpecComponent, SpecConstraint, SpecEvidencePacket, SpecVariable, _analyse_baseline,
                                                    _relaxation_partition)
from artifax_agent.docs_writer.tech_spec import (_idle_bound_advice, _uncertified_called_certified, _unverified_directions, _unverified_numbers,
                                                 render_fallback_body)
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service.draft_lint import prose_number_conflicts
from artifax_agent.service.lock import draft_to_task_spec, q7, quotient_unit

_CONSTANTS = SimpleNamespace(global_constants=[SimpleNamespace(name=n, value=v, unit_expr=u) for n, v, u in (
    ("L", 1.0, "m"), ("h_out", 10.0, "W/(m^2*K)"), ("P", 2e6, "Pa"))])


class _IR:
    def __init__(self, design_variables):
        self.design_variables = design_variables


def _task(dv, cons, consts, goal, metric):
    return draft_to_task_spec(TaskSpecDraft(
        task_id="core_case", physical_regime="static", required_subsystems=("core",),
        design_variables=(DesignVariableDraft(name=dv[0], unit_expr=dv[3], lo=dv[1], hi=dv[2]),),
        objectives=(ObjectiveDraft(objective_id="o", metric_port=metric[0], direction="MAXIMIZE", unit_expr=metric[1],
                                   definition_expr=metric[2]),),
        constraints=tuple(ConstraintDraft(constraint_id=i, description=i, metric_port=m, comparator=c, threshold=v,
                                          unit_expr=u, definition_expr=e) for i, m, c, v, u, e in cons),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in consts)), goal)


def _source_task():
    power = "V_oc^2 * R_L / (R_int + R_L)^2"
    return _task(("R_L", 0.05, 5.0, "ohm"),
                 [("load_power", "P_L", ">=", 1200.0, "W", power),
                  ("efficiency", "eta", ">=", 0.8, "1", "R_L / (R_int + R_L)")],
                 [("V_oc", 48.0, "V"), ("R_int", 0.4, "ohm")],
                 "V_oc = 48 V, R_int = 0.4 ohm, R_L in [0.05, 5] ohm, P_L = V_oc^2 * R_L / (R_int + R_L)^2 >= 1200 W, "
                 "eta = R_L / (R_int + R_L) >= 0.8. Maximize P_L.", ("P_L", "W", power))


def _packet(**over):
    base = dict(task_id="t", verdict="PARETO_CONVERGED_CERTIFIED", verdict_class="CERTIFIED",
                design_variables=[SpecVariable(name="R", unit="m", lo=0.5, hi=1.2),
                                  SpecVariable(name="t", unit="m", lo=0.015, hi=0.06)],
                constraints=[SpecConstraint(id="stiff", metric="ratio", comparator=">=", threshold=0.025, unit="1")])
    base.update(over)
    return SpecEvidencePacket(**base)


def test_packet_carries_each_constraint_evaluated_by_the_simulator() -> None:
    task = _source_task()
    ir = _IR(task.design_variables)
    point = {"status": "CertifiedInDomain", "objectives": {"o": 921.6}, "ports": {"def_load.P_L": 921.6},
             "constraints": {"load_power": 921.6, "efficiency": 0.8}, "thresholds": {"load_power": 1200.0, "efficiency": 0.8},
             "slacks": {"load_power": -278.4, "efficiency": 0.0}}
    base, _ = _analyse_baseline(task, ir, lambda pts: [dict(point) for _ in pts], {"R_L": 1.6}, {"o": 921.6},
                                {}, [])
    row = next(r for r in base["constraints"] if r["id"] == "load_power")
    assert (row["value"], row["limit"], row["margin"]) == (921.6, 1200.0, -278.4)
    assert row["value_over_limit"] == pytest.approx(921.6 / 1200.0)
    assert base["certified_outputs"] == {"def_load.P_L": 921.6}


def test_a_figure_copied_as_printed_in_the_packet_is_not_an_invented_one() -> None:
    packet = _packet(baseline={"constraints": [{"id": "buckling", "value": 180517913.71, "limit": 60331500.0}]})
    assert "180518000.0" in packet.prompt_json()                        # what the writer reads
    assert _unverified_numbers("The buckling pressure is 180518000.0 Pa.", packet) == []
    assert _unverified_numbers("The buckling pressure is 180.518 MPa.", packet) == []
    assert _unverified_numbers("The buckling pressure is 181518000.0 Pa.", packet) == ["181518000.0"]


@pytest.mark.parametrize("sentence", [
    "The revision widened H from 0.40 to 0.60 m.",
    "This run relaxed P_L from 1200 to 800 W and lowered nothing else.",
    "The design task widened the height range to $R \\in [0.1, 0.6]$ m and tightened peak temperature to $T_s \\le 365$ K.",
])
def test_saying_what_a_revision_changed_is_not_a_direction_claim(sentence) -> None:
    assert _unverified_directions(sentence, _packet()) == []


@pytest.mark.parametrize("sentence", [
    "Raising R relaxes the stiff limit on t/R.",
    "Raising R from 0.5 to 0.6 relaxes the stiff constraint.",
    "We increased R from 0.5 to 0.6, which relaxes stiffness.",
    "The revision raised R to 0.6 m and so relaxed the stiff constraint.",
])
def test_an_unsupported_effect_claim_is_still_refused(sentence) -> None:
    packet = _packet(baseline={"constraints": [{"id": "stiff", "binding": True}], "bound_status": {}},
                     sensitivities={"constraint_gradient_dg_dx": {"stiff": {"R": -0.06, "t": 1.4}}})
    assert _unverified_directions(sentence, packet) == [sentence]


def test_a_bound_that_cannot_restore_feasibility_is_partitioned_out() -> None:
    task = _source_task()
    cert = prove_infeasibility(None, task)
    assert cert is not None and {"constraint:load_power", "constraint:efficiency"} <= set(cert.mus)
    assert bounds_that_cannot_help(None, task) == ("R_L",)
    part = _relaxation_partition(None, task, cert.mus)
    assert part == {"relaxation_candidates": [x for x in cert.mus if x.startswith("constraint:")],
                    "bounds_not_a_cause": ["R_L"]}


def test_a_bound_that_does_cause_the_conflict_is_not_listed() -> None:
    task = _task(("P_in", 100.0, 5000.0, "W"), [("thrust", "F", ">=", 100.0, "N", "P_in / c_light")],
                 [("c_light", 299792458.0, "m/s")],
                 "c_light = 299792458 m/s, P_in in [100, 5000] W, F = P_in / c_light >= 100 N. Maximize F.",
                 ("F", "N", "P_in / c_light"))
    assert prove_infeasibility(None, task) is not None
    assert bounds_that_cannot_help(None, task) == ()


def test_advice_to_change_an_idle_bound_is_refused() -> None:
    packet = _packet(verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", verdict_class="INFEASIBLE",
                     design_variables=[SpecVariable(name="R_L", unit="ohm", lo=0.05, hi=5.0)],
                     infeasibility={"bounds_not_a_cause": ["R_L"], "mus": ["box:R_L", "constraint:load_power"],
                                    "relaxation_candidates": ["constraint:load_power"]})
    for advice in ("**Revisit `box:R_L`.**", "Renegotiate the $R_L$ variable bounds with the task owner.",
                   "The bound limits themselves become a free parameter and must be renegotiated.",
                   "Widening the range of R_L is the first option."):
        assert _idle_bound_advice(advice, packet), advice
    for fine in ("Lower the P_L floor in `constraint:load_power`.", "Widening the R_L bounds would not help.",
                 "Relax the efficiency floor so that R_L may sit lower."):
        assert _idle_bound_advice(fine, packet) == [], fine


def test_the_template_names_only_what_can_help() -> None:
    packet = _packet(verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", verdict_class="INFEASIBLE",
                     infeasibility={"bounds_not_a_cause": ["R_L"], "mus": ["box:R_L", "constraint:load_power"],
                                    "mus_expressions": ["0.05 <= R_L <= 5.0", "P_L >= 1200"],
                                    "relaxation_candidates": ["constraint:load_power"]})
    text = render_fallback_body(packet)
    assert "relax at least one of `constraint:load_power`" in text
    assert "The bounds on `R_L` are not a cause" in text
    assert _idle_bound_advice(text, packet) == []


@pytest.mark.parametrize("prose", ["L = 100 cm", "P of 2 MPa", "h_out is 3 times the inner one", "h_out is 25% higher",
                                   "a gain in h_out of 2x"])
def test_a_factor_share_or_converted_unit_is_not_a_prose_conflict(prose) -> None:
    assert prose_number_conflicts(_CONSTANTS, [prose]) == []


@pytest.mark.parametrize("prose", ["h_out = 25 W/(m^2*K)", "L of 2 m", "P = 3e6 Pa"])
def test_a_figure_that_contradicts_the_draft_is_still_flagged(prose) -> None:
    assert len(prose_number_conflicts(_CONSTANTS, [prose])) == 1


def test_a_design_on_a_certified_edge_short_of_the_declared_bound_is_said_so() -> None:
    port = SimpleNamespace(name="beta", domain_lo=1.0, domain_hi=54.0)
    ir = SimpleNamespace(design_variables=[SimpleNamespace(name="beta", lo=1.0, hi=100.0)],
                         components=[SimpleNamespace(component_id="c", ports=[port])],
                         wires=[SimpleNamespace(src_component="$DESIGN_VAR", src_port="beta", dst_component="c",
                                                dst_port="beta", unit_scale=1.0, unit_offset=0.0)])
    notes = _certified_edge_notes(ir, [{"design": {"beta": 53.99}}])
    assert len(notes) == 1 and "beta = 54" in notes[0] and "upper bound 100" in notes[0]
    assert _certified_edge_notes(ir, [{"design": {"beta": 20.0}}]) == []
    assert _certified_edge_notes(ir, [{"design": {"beta": 1.0}}]) == []        # the declared bound, not an inner edge


@pytest.mark.parametrize("written,spelled", [("W m^-2 K^(-5/4)", "W/(m^2*K^(5/4))"), ("W m^-2 K^-4", "W/(m^2*K^4)"),
                                             ("kg m^-3", "kg/m^3"), ("s^-1", "1/s"), ("W/(m^2*K)", "W/(m^2*K)"),
                                             ("J/kg K^-1", "J/kg K^-1")])
def test_units_are_locked_without_a_minus_sign_only_when_the_dimension_is_kept(written, spelled) -> None:
    assert quotient_unit(written) == spelled and q7(spelled) == q7(written)


def test_an_implicit_balance_binds_when_the_units_were_drafted_with_negative_exponents() -> None:
    """Found live: `-2` inside a quoted unit read as a user figure the form had lost, so nothing could bind the balance."""
    task = draft_to_task_spec(TaskSpecDraft(
        task_id="plate_balance", physical_regime="static", required_subsystems=("core",),
        design_variables=(DesignVariableDraft(name="A", unit_expr="m^2", lo=0.1, hi=0.5),),
        objectives=(ObjectiveDraft(objective_id="o", metric_port="T_s", direction="MINIMIZE", unit_expr="K"),),
        constraints=(ConstraintDraft(constraint_id="hot", description="hot", metric_port="T_s", comparator="<=",
                                     threshold=600.0, unit_expr="K"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in (
            ("Q_in", 120.0, "W"), ("T_a", 300.0, "K"), ("h_c", 10.0, "W m^-2 K^(-5/4)"))),
        governing_equations=(GoverningEquationDraft(equation_id="balance", description="balance", lhs_expr="Q_in",
                                                    rhs_expr="h_c * A * (T_s - T_a)^(5/4)", unit_expr="W"),)),
        "Q_in = 120 W, T_a = 300 K, h_c = 10 W/(m^2*K^(5/4)), Q_in = h_c * A * (T_s - T_a)^(5/4), A in [0.1, 0.5] m^2.")
    assert task.global_constants["h_c"][1] == "W/(m^2*K^(5/4))"
    built = build_implicit_balance_form(task, "T_s", "K")
    assert built is not None and preflight_form(built[0], target_id="FIXED_POINT_STABILITY", deep=True) is None


def test_an_implicit_balance_counts_as_receipted_only_through_its_own_component() -> None:
    """Found live: the balance's component was certified, but no output is named like its left-hand side."""
    component = SpecComponent(id="implicit_t_s", subsystem="core", tier=1, kind="FIXED_POINT", vault_run_id="nl_1",
                              manifest_blake3_16="ab", outputs=[{"name": "T_s", "unit": "K"}])
    text = "The certified components include the heat balance (`steady_heat_balance`)."

    def packet(**equation):
        return SpecEvidencePacket(task_id="t_case", components=[component], governing_equations=[
            {"id": "steady_heat_balance", "equation": "Q_in = h * (T_s - T_a)", "unit": "W", **equation}])

    assert _uncertified_called_certified(text, packet(certified_by="implicit_t_s")) is None
    assert _uncertified_called_certified(text, packet()) is not None
    assert _uncertified_called_certified(text, packet(certified_by="some_other_component")) is not None
