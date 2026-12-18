"""v1.1 Workstream B: `SystemConstraintSpec.rhs_expr` (symbolic right-hand sides), end to end.

Exactly one of `threshold` / `rhs_expr`; Q7 SI dimension enforced fail-closed at INIT_LOCK and in Gate L1; lowered
through the SystemModelIR, the Rust runtime (32-point differential parity against the Python oracle) and the C++20
export, using the MIL-E-5008B inlet recovery bound pi_d >= 1 - 0.075*(M_0 - 1)^1.35 (fractional exponent).
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys

import pytest
from pydantic import ValidationError

from artifax_agent.composition.rhs_expr import RhsError, parse_rhs, rhs_symbols, validate_rhs_for_task
from artifax_agent.composition.system_ir import build_system_ir, lock_task_spec
from artifax_agent.consistency.gate_l1_static import check_l1
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from artifax_agent.sim.cpp20_exporter import emit_cpp20
from artifax_agent.sim.differential import differential_check
from artifax_agent.sim.py_oracle import run_oracle, write_oracle
from tests.artifax import synth
from tests.artifax.synth import Z7, comp, wire

K7 = synth.q7("K")
MIL = "1 - 0.075*(M0 - 1)^1.35"  # MIL-E-5008B recovery with the design variable spelled M0


def _k(**over):
    base = dict(constraint_id="mil", description="mil spec", metric_port="pid", comparator=">=", unit_expr="1", si_dim_q7=Z7)
    base.update(over)
    return SystemConstraintSpec(**base)


# ------------------------------------------------------------------------------------------------------ the schema
def test_exactly_one_of_threshold_or_rhs_expr():
    assert _k(threshold=0.6).rhs_expr is None and _k(rhs_expr=MIL).threshold is None
    for bad in (dict(), dict(threshold=0.6, rhs_expr=MIL), dict(rhs_expr="   "), dict(threshold=float("nan"))):
        with pytest.raises(ValidationError):
            _k(**bad)


def test_legacy_threshold_dump_and_digest_are_unchanged():
    legacy = _k(threshold=0.6)
    assert "rhs_expr" not in legacy.model_dump() and "rhs_expr" in _k(rhs_expr=MIL).model_dump()
    assert legacy.rhs_label() == "0.6" and _k(rhs_expr=MIL).rhs_label() == MIL


def test_parser_is_the_native_expr_parser_with_a_closed_function_set():
    assert rhs_symbols("1 - 0.075*(M_0 - 1)^1.35") == {"M_0"}
    for bad in ("__import__('os')", "foo(M0)", "M0.attr", "M0 +"):
        with pytest.raises(RhsError):
            parse_rhs(bad)


# ----------------------------------------------------------------------------------------------- unit enforcement
def _task(constraint, dvs=(("M0", Z7, "1", 2.5, 4.0),), consts=None):
    return lock_task_spec(
        task_id="rhs_t", raw_goal_text="t", physical_regime="0D", required_subsystems=("inlet",),
        global_constants=dict(consts or {}),
        design_variables=tuple(DesignVariableSpec(name=n, unit_expr=u, si_dim_q7=q, lo=lo, hi=hi) for n, q, u, lo, hi in dvs),
        objectives=(ObjectiveSpec(objective_id="rec", metric_port="pid", direction="MAXIMIZE", unit_expr="1",
                                  hypervolume_ref=0.0),),
        constraints=(constraint,))


def test_dimension_mismatch_fails_closed_at_task_lock_and_in_gate_l1():
    # a temperature constraint whose rhs is a bare Mach polynomial: dimension 1 vs K
    wrong = _k(metric_port="pid", unit_expr="K", si_dim_q7=K7, rhs_expr=MIL)
    with pytest.raises(RhsError) as exc:
        validate_rhs_for_task(_task(wrong))
    assert exc.value.code == "L1_UNIT_DIMENSION_MISMATCH"
    comps = [comp("inlet", inputs={"M0": (2.5, 4.0)}, outputs={"pid": MIL})]
    ir = build_system_ir(_task(_k(rhs_expr=MIL)), comps,
                         [wire(DESIGN_VAR, "M0", "inlet", "M0"), wire("inlet", "pid", OBJECTIVE, "rec"),
                          wire("inlet", "pid", CONSTRAINT, "mil")], snapshot_seq=0, parent_digest=None)
    assert check_l1(ir, "inlet").passed
    bad_ir = build_system_ir(_task(wrong), comps,
                             [wire(DESIGN_VAR, "M0", "inlet", "M0"), wire("inlet", "pid", OBJECTIVE, "rec"),
                              wire("inlet", "pid", CONSTRAINT, "mil")], snapshot_seq=0, parent_digest=None)
    res = check_l1(bad_ir, "inlet")
    assert not res.passed and "L1_UNIT_DIMENSION_MISMATCH" in str(res.code)


def test_unit_checked_task_rejects_a_mismatch_at_init_lock_when_symbols_resolve():
    k = _k(metric_port="T_wall", unit_expr="K", si_dim_q7=K7, rhs_expr="T_c + a*L")
    t = _task(k, dvs=(("L", synth.q7("m"), "m", 0.1, 1.0), ("T_c", K7, "K", 200.0, 400.0)), consts={"a": (2.0, "K", Z7)})
    with pytest.raises(RhsError) as exc:
        validate_rhs_for_task(t)
    assert exc.value.code in ("L1_UNIT_DIMENSION_MISMATCH", "L1_UNIT_SCALE_MISMATCH")
    ok = _k(metric_port="T_wall", unit_expr="K", si_dim_q7=K7, rhs_expr="T_c + a")
    assert validate_rhs_for_task(_task(ok, dvs=(("T_c", K7, "K", 200.0, 400.0),), consts={"a": (2.0, "K", K7)})) == []
    # an unknown symbol with no component yet is deferred (an open B1 metric), never silently accepted
    assert validate_rhs_for_task(_task(_k(rhs_expr="mystery + 1"))) == ["mil"]


# ------------------------------------------------------------------------------- end-to-end lowering + parity
def _mil_system(sign: str = ">="):
    """pid_actual = 0.97 - 0.03*(M0 - 1)^1.35 must stay at or above the MIL-E-5008B recovery (a symbolic rhs)."""
    comps = [comp("inlet", inputs={"M0": (2.5, 4.0)}, outputs={"pid": "0.97 - 0.03*(M0 - 1)^1.35"})]
    t = _task(_k(rhs_expr=MIL, comparator=sign))
    wires = [wire(DESIGN_VAR, "M0", "inlet", "M0"), wire("inlet", "pid", OBJECTIVE, "rec"),
             wire("inlet", "pid", CONSTRAINT, "mil")]
    return build_system_ir(t, comps, wires, snapshot_seq=0, parent_digest=None)


@pytest.mark.cargo
def test_rust_probe_matches_closed_form_and_oracle_over_32_points(sim_target_dir, tmp_path):
    ir = _mil_system()
    b = build_simulator(ir, tmp_path / "sim", target_dir=sim_target_dir)
    for m0 in (2.5, 3.0, 4.0):
        r = run_simulator(b.binary, {"cmd": "probe", "points": [{"M0": m0}]})["results"][0]
        rhs = 1 - 0.075 * math.pow(m0 - 1, 1.35)
        val = 0.97 - 0.03 * math.pow(m0 - 1, 1.35)
        assert r["status"] == "CertifiedInDomain"
        assert r["constraints"]["mil"] == pytest.approx(val, rel=1e-13)
        assert r["thresholds"]["mil"] == pytest.approx(rhs, rel=1e-13)
        assert r["slacks"]["mil"] == pytest.approx(val - rhs, abs=1e-13)  # >=: lhs - rhs
    rep = differential_check(ir, b.binary, write_oracle(ir, tmp_path / "oracle"))
    assert rep.passed and rep.status_parity == 32
    assert rep.max_err_algebraic <= 1e-11


@pytest.mark.cargo
def test_less_equal_slack_is_rhs_minus_lhs_with_32_point_parity(sim_target_dir, tmp_path):
    ir = _mil_system("<=")
    b = build_simulator(ir, tmp_path / "sim", target_dir=sim_target_dir)
    r = run_simulator(b.binary, {"cmd": "probe", "points": [{"M0": 3.0}]})["results"][0]
    val, rhs = 0.97 - 0.03 * math.pow(2.0, 1.35), 1 - 0.075 * math.pow(2.0, 1.35)
    assert r["slacks"]["mil"] == pytest.approx(rhs - val, abs=1e-13)
    assert differential_check(ir, b.binary, write_oracle(ir, tmp_path / "oracle")).passed


def test_python_oracle_alone_agrees_with_math_pow(tmp_path):
    ir = _mil_system()
    out = run_oracle(write_oracle(ir, tmp_path / "oracle"), {"cmd": "probe", "points": [[3.5]]})["results"][0]
    assert out["thresholds"]["mil"] == pytest.approx(1 - 0.075 * math.pow(2.5, 1.35), rel=1e-14)
    assert out["slacks"]["mil"] == pytest.approx(0.97 - 0.03 * math.pow(2.5, 1.35) - (1 - 0.075 * math.pow(2.5, 1.35)),
                                                  abs=1e-14)


@pytest.mark.skipif(shutil.which("c++") is None, reason="no C++ compiler on this runner")
def test_cpp20_export_carries_the_symbolic_rhs_ports(tmp_path):
    ir = _mil_system()
    out = tmp_path / "cpp"
    out.mkdir()
    for rel, text in emit_cpp20(ir).items():
        (out / rel).write_text(text, encoding="utf-8")
    exe = out / ("simulator.exe" if sys.platform == "win32" else "simulator")
    subprocess.run(["c++", "-std=c++20", "-O2", "-o", str(exe), str(out / "simulator.cpp")], check=True,
                   capture_output=True, timeout=300)
    res = subprocess.run([str(exe)], input=b"3.0\n", capture_output=True, check=True, timeout=60)
    line = json.loads(res.stdout.decode().splitlines()[0])
    rhs_ports = {k: v for k, v in line["ports"].items() if "rhs" in k}
    assert rhs_ports and any(v == pytest.approx(1 - 0.075 * math.pow(2.0, 1.35), rel=1e-12) for v in rhs_ports.values())


def test_unresolved_symbol_is_an_open_metric_not_a_crash():
    from artifax_agent.composition.system_ir import rhs_gaps
    comps = [comp("inlet", inputs={"M0": (2.5, 4.0)}, outputs={"pid": MIL})]
    t = _task(_k(rhs_expr="mystery_port + 1"))
    ir = build_system_ir(t, comps, [wire(DESIGN_VAR, "M0", "inlet", "M0"), wire("inlet", "pid", OBJECTIVE, "rec"),
                                    wire("inlet", "pid", CONSTRAINT, "mil")], snapshot_seq=0, parent_digest=None)
    assert rhs_gaps(ir, t) and "mystery_port" in str(rhs_gaps(ir, t))


def test_metric_port_must_be_a_name_not_an_expression():
    """Live L2 finding: INIT_LOCK drafted metric_port='d_1+d_2', which no component port can ever match, so the model stayed
    open forever. The draft schema now rejects it inside Call 2's validation loop, which feeds the error back to Flash."""
    from artifax_agent.schemas.llm_io import ConstraintDraft, ObjectiveDraft
    ok = dict(constraint_id="lim", description="d", metric_port="d_tot", comparator="<=", threshold=0.085, unit_expr="m")
    assert ConstraintDraft(**ok).metric_port == "d_tot"
    assert ConstraintDraft(**{**ok, "metric_port": "wall.d_tot"}).metric_port == "wall.d_tot"
    for bad in ("d_1+d_2", "d1 + d2", "2*d", "d_tot<=1"):
        with pytest.raises(ValidationError):
            ConstraintDraft(**{**ok, "metric_port": bad})
        with pytest.raises(ValidationError):
            ObjectiveDraft(objective_id="o", metric_port=bad, direction="MINIMIZE", unit_expr="W", hypervolume_ref=1.0)
