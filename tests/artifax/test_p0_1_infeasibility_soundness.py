"""v1.2 P0-1 regression (audit v1 scenario A3d): a certified component that pins an UNLOCKED physical quantity
(`T_wall = 1900 K`) must never let the prover seal a false 0x17 certificate for a feasible task.

Defence in depth, each locked here: (1) Level 1 rejects the pinned-unlocked-parameter component at admission;
(2) the prover omits such a component from its proof (a law it cannot trust can only weaken a proof); (3) a deterministic
feasibility-witness search backstops every certificate; (4) genuinely infeasible models (Carnot, Stefan-Boltzmann) still
certify, so soundness did not cost completeness."""
from __future__ import annotations

import pytest

from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.consistency.gate_l1_static import check_l1
from artifax_agent.consistency.infeasibility import find_feasibility_witness, prove_infeasibility, verify_certificate
from artifax_agent.consistency.pinned_params import components_with_unlicensed_pins, is_universal_constant
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec
from tests.artifax import synth
from tests.artifax.synth import Z7, q7

K7, M7, W7 = q7("K"), q7("m"), q7("W")
FLUX7 = q7("W/m^2")
COND7 = q7("W/(m*K)")


def _wall_task(free_wall_temperature: bool = False):
    """Heat flux through a wall: Th in [1500, 2500] K, L in [0.01, 0.1] m, k = 20 W/(m*K) locked.
    Constraints: q <= 20 kW/m^2 and Th >= 2300 K. Feasible when the cold-side temperature is free (Tc close to Th)."""
    return lock_task_spec(
        task_id="wall_flux", raw_goal_text="limit wall heat flux", physical_regime="1D steady conduction",
        required_subsystems=("wall",), global_constants={"k": (20.0, "W/(m*K)", COND7)},
        design_variables=(DesignVariableSpec(name="Th", unit_expr="K", si_dim_q7=K7, lo=1500.0, hi=2500.0),
                          DesignVariableSpec(name="L", unit_expr="m", si_dim_q7=M7, lo=0.01, hi=0.1))
        + ((DesignVariableSpec(name="T_wall", unit_expr="K", si_dim_q7=K7, lo=300.0, hi=2500.0),)
           if free_wall_temperature else ()),
        objectives=(ObjectiveSpec(objective_id="flux", metric_port="q", direction="MINIMIZE", unit_expr="W/m^2",
                                  hypervolume_ref=1.0e6),),
        constraints=(SystemConstraintSpec(constraint_id="q_cap", description="flux cap", metric_port="q", comparator="<=",
                                          threshold=20000.0, unit_expr="W/m^2", si_dim_q7=FLUX7),
                     SystemConstraintSpec(constraint_id="th_floor", description="hot side floor", metric_port="th",
                                          comparator=">=", threshold=2300.0, unit_expr="K", si_dim_q7=K7)))


def _wall_ir(task, *, pin_wall_temperature: bool):
    consts = {"k": 20.0}
    units = {"Th": ("K", K7), "L": ("m", M7), "k": ("W/(m*K)", COND7), "q": ("W/m^2", FLUX7), "th": ("K", K7)}
    inputs = {"Th": (1500.0, 2500.0), "L": (0.01, 0.1)}
    if pin_wall_temperature:  # the A3d defect: a state variable another law should determine, frozen by the proposal
        consts["T_wall"] = 1900.0
        units["T_wall"] = ("K", K7)
        expr = "k*(Th - T_wall)/L"
    else:
        inputs["T_wall"] = (300.0, 2500.0)
        units["T_wall"] = ("K", K7)
        expr = "k*(Th - T_wall)/L"
    c = synth.comp("cond", inputs=inputs, outputs={"q": expr, "th": "Th"}, consts=consts, units=units)
    wires = [synth.wire(DESIGN_VAR, "Th", "cond", "Th"), synth.wire(DESIGN_VAR, "L", "cond", "L"),
             synth.wire("cond", "q", OBJECTIVE, "flux"), synth.wire("cond", "q", CONSTRAINT, "q_cap"),
             synth.wire("cond", "th", CONSTRAINT, "th_floor")]
    if not pin_wall_temperature:
        wires.append(synth.wire(DESIGN_VAR, "T_wall", "cond", "T_wall"))
    return synth.system(task, [c], wires)


def test_level1_rejects_a_pinned_unlocked_physical_parameter():
    task = _wall_task()
    ir = _wall_ir(task, pin_wall_temperature=True)
    r = check_l1(ir, "cond")
    assert not r.passed and r.code == "L1_UNBOUND_PINNED_PARAMETER"
    assert "cond.T_wall" in r.summary and "locked" in r.summary
    assert components_with_unlicensed_pins(ir)["cond"][0].name == "T_wall"


def test_a3d_shape_never_yields_a_false_0x17_certificate():
    """With T_wall frozen at 1900 K the constraints look contradictory (q >= 80 kW/m^2 > 20 kW/m^2); with T_wall free
    they are satisfiable. The v1 prover sealed a certificate; v1.2 must not."""
    task = _wall_task()
    notes: list[str] = []
    pinned_ir = _wall_ir(task, pin_wall_temperature=True)
    assert prove_infeasibility(pinned_ir, task, notes=notes) is None
    assert any(n.startswith("INFEASIBILITY_LAW_EXCLUDED cond") for n in notes)


def test_a_witness_over_the_locked_box_blocks_sealing_and_fail_closes():
    task = _wall_task(free_wall_temperature=True)
    free_ir = _wall_ir(task, pin_wall_temperature=False)
    w = find_feasibility_witness(free_ir, task, ("q_cap", "th_floor"))
    assert w is not None, "the free model is feasible: a deterministic witness must exist"
    assert prove_infeasibility(free_ir, task) is None


def test_witness_search_finds_nothing_on_a_genuinely_infeasible_model():
    task = _wall_task()
    pinned_ir = _wall_ir(task, pin_wall_temperature=True)
    # with the invented pin taken as a fact the system really has no solution: the witness search must agree
    assert find_feasibility_witness(pinned_ir, task, ("q_cap", "th_floor")) is None


def test_true_infeasibility_with_a_full_law_still_certifies_carnot():
    from tests.artifax.test_partial_closure_infeasibility import _carnot_task

    cert = prove_infeasibility(None, _carnot_task(0.80))
    assert cert is not None and verify_certificate(cert) and cert.scope == "TASKSPEC_ONLY"
    assert prove_infeasibility(None, _carnot_task(0.30)) is None


def _radiator_task(q_min: float):
    return lock_task_spec(
        task_id="radiator", raw_goal_text="reject heat to deep space", physical_regime="0D radiative balance",
        required_subsystems=("radiator",), global_constants={"A": (0.5, "m^2", q7("m^2"))},
        design_variables=(DesignVariableSpec(name="T", unit_expr="K", si_dim_q7=K7, lo=200.0, hi=400.0),
                          DesignVariableSpec(name="eps", unit_expr="1", si_dim_q7=Z7, lo=0.1, hi=1.0)),
        objectives=(ObjectiveSpec(objective_id="rej", metric_port="Q", direction="MAXIMIZE", unit_expr="W",
                                  hypervolume_ref=0.0),),
        constraints=(SystemConstraintSpec(constraint_id="q_req", description="required rejection", metric_port="Q",
                                          comparator=">=", threshold=q_min, unit_expr="W", si_dim_q7=W7),))


def _radiator_ir(task):
    units = {"T": ("K", K7), "eps": ("1", Z7), "A": ("m^2", q7("m^2")), "Q": ("W", W7),
             "sg": ("W/(m^2*K^4)", q7("W/(m^2*K^4)"))}
    c = synth.comp("rad", inputs={"T": (200.0, 400.0), "eps": (0.1, 1.0)}, outputs={"Q": "eps*sg*A*T^4"},
                   consts={"sg": 5.670374419e-8, "A": 0.5}, units=units)
    wires = [synth.wire(DESIGN_VAR, "T", "rad", "T"), synth.wire(DESIGN_VAR, "eps", "rad", "eps"),
             synth.wire("rad", "Q", OBJECTIVE, "rej"), synth.wire("rad", "Q", CONSTRAINT, "q_req")]
    return synth.system(task, [c], wires)


def test_stefan_boltzmann_radiator_with_universal_and_locked_constants_certifies_when_truly_infeasible():
    """Max rejection = 1 * 5.67e-8 * 0.5 * 400^4 = 726 W: demanding 1200 W is infeasible; 600 W is feasible. The pinned
    Stefan-Boltzmann constant is a universal constant and A is locked, so the law is licensed and fully used."""
    task = _radiator_task(1200.0)
    ir = _radiator_ir(task)
    assert check_l1(ir, "rad").passed
    assert not components_with_unlicensed_pins(ir)
    cert = prove_infeasibility(ir, task)
    assert cert is not None and verify_certificate(cert)
    assert prove_infeasibility(_radiator_ir(_radiator_task(600.0)), _radiator_task(600.0)) is None


def test_universal_constants_are_matched_by_value_and_dimension_never_by_name():
    sg = q7("W/(m^2*K^4)")
    assert is_universal_constant(5.670374419e-8, sg) == "stefan_boltzmann"
    assert is_universal_constant(5.670374419e-8, K7) is None           # right number, wrong dimension
    assert is_universal_constant(1900.0, K7) is None                   # a wall temperature is never a constant of nature
    assert is_universal_constant(0.7 * 5.670374419e-8, sg) is None


@pytest.mark.parametrize("dimensionless", [True])
def test_dimensionless_empirical_coefficients_stay_licensed(dimensionless):
    task = synth.task({"x": (0.0, 1.0)}, {"o": ("y", "MAXIMIZE", 0.0)})
    c = synth.comp("emp", inputs={"x": (0.0, 1.0)}, outputs={"y": "a*x^b"}, consts={"a": 0.075, "b": 1.35})
    ir = synth.system(task, [c], [synth.wire(DESIGN_VAR, "x", "emp", "x"), synth.wire("emp", "y", OBJECTIVE, "o")])
    assert not components_with_unlicensed_pins(ir)
