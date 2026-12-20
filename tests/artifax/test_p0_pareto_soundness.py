"""Offline P0 soundness regressions: direction-aware hypervolume and complete multi-objective Pareto polishing."""
from __future__ import annotations

import math

import pytest

from artifax_agent.composition.system_ir import build_system_ir
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.schemas.llm_io import DesignVariableDraft, ObjectiveDraft, TaskSpecDraft
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from tests.artifax import synth


def _tank_ir():
    comp = synth.comp(
        "tank",
        inputs={"r": (0.3, 0.8), "L": (0.5, 3.0), "t": (0.005, 0.02)},
        outputs={
            "m_prop": "1140*3.141592653589793*r*r*L",
            "m_struct": "2780*(2*3.141592653589793*r*L + 2*3.141592653589793*r*r)*t",
            "stress": "2500000*r/t",
            # Thickness-dependent analytic regression fixture: at t=0.02 it reduces to 0.9*A/t, and both
            # independently documented extrema are exactly constraint-consistent under this law.
            "q_leak": "0.9*(2*3.141592653589793*r*L + 2*3.141592653589793*r*r)*(t**-0.4)*(0.02**-0.6)",
            "aspect": "L/(2*r)",
        },
    )
    wires = [
        synth.wire("$DESIGN_VAR", "r", "tank", "r"),
        synth.wire("$DESIGN_VAR", "L", "tank", "L"),
        synth.wire("$DESIGN_VAR", "t", "tank", "t"),
        synth.wire("tank", "m_prop", "$OBJECTIVE", "max_propellant"),
        synth.wire("tank", "m_struct", "$OBJECTIVE", "min_structural_mass"),
        synth.wire("tank", "stress", "$CONSTRAINT", "stress_limit"),
        synth.wire("tank", "q_leak", "$CONSTRAINT", "heat_leak_limit"),
        synth.wire("tank", "m_prop", "$CONSTRAINT", "propellant_floor"),
        synth.wire("tank", "aspect", "$CONSTRAINT", "aspect_min"),
        synth.wire("tank", "aspect", "$CONSTRAINT", "aspect_max"),
    ]
    task = synth.task(
        {"r": (0.3, 0.8), "L": (0.5, 3.0), "t": (0.005, 0.02)},
        {"max_propellant": ("tank.m_prop", "MAXIMIZE", 0.0), "min_structural_mass": ("tank.m_struct", "MINIMIZE", 0.0)},
        {
            "stress_limit": ("tank.stress", "<=", 120.0e6),
            "heat_leak_limit": ("tank.q_leak", "<=", 500.0),
            "propellant_floor": ("tank.m_prop", ">=", 1200.0),
            "aspect_min": ("tank.aspect", ">=", 1.0),
            "aspect_max": ("tank.aspect", "<=", 3.0),
        },
        task_id="p0_tank_soundness",
    )
    # Keep the serialized legacy zero references: the positive structural-mass objective must not be filtered out.
    return build_system_ir(task, [comp], wires, snapshot_seq=0, parent_digest=None)


def _heater_ir():
    comp = synth.comp(
        "heater",
        inputs={"T2": (700.0, 1800.0), "A_h": (0.2, 3.0)},
        outputs={
            "t_out": "T2",
            "a_out": "A_h",
            "dh": "1040*(T2-300) + 0.09*(T2-300)*(T2-300)",
            "q_flux": "(1040*(T2-300) + 0.09*(T2-300)*(T2-300))/A_h",
        },
    )
    wires = [
        synth.wire("$DESIGN_VAR", "T2", "heater", "T2"),
        synth.wire("$DESIGN_VAR", "A_h", "heater", "A_h"),
        synth.wire("heater", "t_out", "$OBJECTIVE", "max_outlet_temp"),
        synth.wire("heater", "a_out", "$OBJECTIVE", "min_heater_area"),
        synth.wire("heater", "q_flux", "$CONSTRAINT", "heat_flux_limit"),
        synth.wire("heater", "dh", "$CONSTRAINT", "enthalpy_floor"),
    ]
    task = synth.task(
        {"T2": (700.0, 1800.0), "A_h": (0.2, 3.0)},
        {"max_outlet_temp": ("heater.t_out", "MAXIMIZE", 0.0), "min_heater_area": ("heater.a_out", "MINIMIZE", 0.0)},
        {"heat_flux_limit": ("heater.q_flux", "<=", 900000.0), "enthalpy_floor": ("heater.dh", ">=", 500000.0)},
        task_id="p0_heater_soundness",
    )
    task = task.model_copy(update={"objectives": tuple(o.model_copy(update={"hypervolume_ref": None}) for o in task.objectives)})
    return build_system_ir(task, [comp], wires, snapshot_seq=0, parent_digest=None)


def _run_opt(ir, sim_target_dir, tmp_path, name: str):
    built = build_simulator(ir, tmp_path / name, target_dir=sim_target_dir)
    return run_simulator(built.binary, {"cmd": "optimize", "seed": 20260101, "population": 32, "generations": 25})


def _best(front, oid: str, direction: str):
    vals = [float(p["objectives"][oid]) for p in front]
    return max(vals) if direction == "MAXIMIZE" else min(vals)


def test_l2a_tank_anchor_polishing_reaches_both_analytic_endpoints(sim_target_dir, tmp_path):
    out = _run_opt(_tank_ir(), sim_target_dir, tmp_path, "sim_tank")
    front = out["pareto"]
    assert front, out
    assert out["hypervolume"] > 0.0 and out["hv_ref_valid"] is True and out["pareto_hv_valid"] is True
    assert out["anchors_polished"] is True and out["endpoint_verified"] is True
    assert len(out["hypervolume_ref"]) == 2 and all(math.isfinite(float(v)) for v in out["hypervolume_ref"])
    assert len(out["anchor_values"]) == 2 and all(math.isfinite(float(v)) for v in out["anchor_values"])
    assert float(out["hypervolume_ref"][1]) > max(float(p["objectives"]["min_structural_mass"]) for p in front)
    assert _best(front, "max_propellant", "MAXIMIZE") == pytest.approx(3241.437, rel=1e-3)
    assert _best(front, "min_structural_mass", "MINIMIZE") == pytest.approx(142.252, rel=1e-3)
    for point in front:
        assert all(float(v) >= -1e-7 for v in (point.get("slacks") or {}).values())


def test_l6_heater_continuation_traces_constraint_active_low_temperature_end(sim_target_dir, tmp_path):
    out = _run_opt(_heater_ir(), sim_target_dir, tmp_path, "sim_heater")
    front = out["pareto"]
    assert front, out
    assert out["hypervolume"] > 0.0 and out["hv_ref_valid"] is True and out["pareto_hv_valid"] is True
    assert out["anchors_polished"] is True and out["endpoint_verified"] is True
    high_t = _best(front, "max_outlet_temp", "MAXIMIZE")
    high = max(front, key=lambda p: float(p["objectives"]["max_outlet_temp"]))
    low_t = min(float(p["objectives"]["max_outlet_temp"]) for p in front)
    low = min(front, key=lambda p: float(p["objectives"]["max_outlet_temp"]))
    assert high_t == pytest.approx(1800.0, rel=2e-3)
    assert float(high["objectives"]["min_heater_area"]) == pytest.approx(1.958333, rel=5e-3)
    assert low_t == pytest.approx(762.276, rel=5e-3)
    assert float(low["objectives"]["min_heater_area"]) == pytest.approx(0.555556, rel=5e-3)
    for point in front:
        assert all(float(v) >= -1e-7 for v in (point.get("slacks") or {}).values())


def _termination_task():
    return draft_to_task_spec(TaskSpecDraft(
        task_id="p0_term",
        physical_regime="probe",
        required_subsystems=("core",),
        design_variables=(DesignVariableDraft(name="x", unit_expr="m", lo=1.0, hi=2.0),),
        objectives=(
            ObjectiveDraft(objective_id="omin", metric_port="a", direction="MINIMIZE", unit_expr="m"),
            ObjectiveDraft(objective_id="omax", metric_port="b", direction="MAXIMIZE", unit_expr="m"),
        ),
    ), "probe")


def test_unsound_multiobjective_termination_is_rejected_fail_closed():
    task = _termination_task()
    front = [{"objectives": {"omin": 1.0, "omax": 2.0}}]
    base = dict(task=task, closure_complete=True, front=front, coverage_ok=True, open_bottlenecks=0,
                hv_history=[1.0, 1.0, 1.0], hv_ref_valid=True, anchors_polished=True, endpoint_verified=True)
    assert evaluate_termination(TerminationState(**base))[0] == "PARETO_CONVERGED_CERTIFIED"
    for key, value in (
        ("hv_ref_valid", False),
        ("anchors_polished", False),
        ("endpoint_verified", False),
        ("open_bottlenecks", 1),
    ):
        st = TerminationState(**{**base, key: value})
        assert evaluate_termination(st)[0] is None, key
    st = TerminationState(**{**base, "hv_history": [0.0, 0.0, 0.0]})
    assert evaluate_termination(st)[0] is None
    st = TerminationState(**{**base, "hv_ref_valid": None})
    assert evaluate_termination(st)[0] is None
