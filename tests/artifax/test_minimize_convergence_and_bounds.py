"""v1.1 Workstream D: MINIMIZE/MAXIMIZE-symmetric optimality bounds and post-closure convergence (the L2 exit-4 stall).

Live v1 root cause: after both wall components were committed the B5 bound claim ignored the hard constraint (so Falsum
rightly falsified `J >= best - delta` over the whole box), the same B5 fingerprint was re-composed every cycle (three
duplicate hits inside the window tripped STALLED_CIRCUIT_BREAKER) and the hypervolume plateau never accumulated because
history was only recorded on committing cycles. The deterministic fixes are covered here, with real Falsum + real Rust.
"""
from __future__ import annotations

import json

import pytest

from artifax_agent import cli
from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.control.termination import TerminationState, evaluate_termination, optimality_gap
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec
from tests.artifax.campaign import setup_campaign, sweep
from tests.artifax.synth import Z7, q7

M7 = q7("m")


def _task(direction: str):
    return lock_task_spec(
        task_id="pol", raw_goal_text="x", physical_regime="0D", required_subsystems=("a",), global_constants={},
        design_variables=(DesignVariableSpec(name="x", unit_expr="1", si_dim_q7=Z7, lo=0.0, hi=1.0),),
        objectives=(ObjectiveSpec(objective_id="obj", metric_port="y", direction=direction, unit_expr="1",
                                  hypervolume_ref=0.0),))


def _state(task, **kw):
    base = dict(task=task, closure_complete=True, front=[{"objectives": {"obj": 100.0}}], dominating_alerts=0,
                unresolved_contradictions=0, tier4_pending=False, certified_bounds={}, hv_history=[],
                infeasibility_certificate=None, no_progress_streak=0, duplicate_cycles=[], current_cycle=5)
    base.update(kw)
    return TerminationState(**base)


# ------------------------------------------------------------------------------------------------ polarity
def test_gap_is_symmetric_and_rejects_inconsistent_bounds():
    assert optimality_gap(100.0, 101.0, "MAXIMIZE") == pytest.approx(1 / 101)   # best <= U
    assert optimality_gap(100.0, 99.0, "MINIMIZE") == pytest.approx(1 / 99)    # L <= best
    assert optimality_gap(100.0, 99.0, "MAXIMIZE") < 0 and optimality_gap(100.0, 101.0, "MINIMIZE") < 0
    assert optimality_gap(1e-12, 0.0, "MINIMIZE") == pytest.approx(1e-3)     # floor max(|L|, 1e-9)
    assert optimality_gap(-5.0, -5.1, "MINIMIZE") == pytest.approx(0.1 / 5.1)


@pytest.mark.parametrize("direction,good,bad", [("MINIMIZE", 99.0, 101.0), ("MAXIMIZE", 101.0, 99.0)])
def test_certified_bound_closes_the_gap_for_both_polarities(direction, good, bad):
    t = _task(direction)
    assert evaluate_termination(_state(t, certified_bounds={"obj": good}))[0] == "PARETO_CONVERGED_CERTIFIED"
    assert evaluate_termination(_state(t, certified_bounds={"obj": bad}))[0] is None  # a bound on the wrong side never certifies


def test_closed_model_with_a_steady_front_converges_by_plateau_before_the_duplicate_breaker():
    t = _task("MINIMIZE")
    steady = _state(t, hv_history=[0.40, 0.4001, 0.4001], duplicate_cycles=[3, 4, 4, 5, 5])
    assert evaluate_termination(steady)[0] == "PARETO_CONVERGED_CERTIFIED"


def test_genuine_stalls_still_fire():
    t = _task("MINIMIZE")
    assert evaluate_termination(_state(t, closure_complete=False, front=[], duplicate_cycles=[3, 4, 5]))[0] \
        == "STALLED_CIRCUIT_BREAKER"
    assert evaluate_termination(_state(t, closure_complete=False, front=[], no_progress_streak=5))[0] \
        == "STALLED_CIRCUIT_BREAKER"
    # closed but the plateau window is not full and nothing converged: duplicates are still a stall
    assert evaluate_termination(_state(t, hv_history=[0.4], duplicate_cycles=[3, 4, 5]))[0] == "STALLED_CIRCUIT_BREAKER"


# --------------------------------------------------- L2-shaped two-component closed loop (real Falsum + Rust)
PTOT = sweep("two-layer wall heat leak", [("A", "m^2", "0.5"), ("dT", "K", "223"), ("k1", "W/(m*K)", "0.04"),
                                          ("k2", "W/(m*K)", "0.005")],
             [("d1", "m", "0.005", "0.06"), ("d2", "m", "0.005", "0.06")],
             [("P_tot", "W", "A*dT/(d1/k1 + d2/k2)")], [("P_tot", "<=", "5000")], "W")
DTOT = sweep("total wall thickness", [], [("d1", "m", "0.005", "0.06"), ("d2", "m", "0.005", "0.06")],
             [("d_tot", "m", "d1 + d2")], [("d_tot", "<=", "0.2")], "m")

DRAFT = {"task_id": "cryo_wall", "physical_regime": "1D steady conduction through a two-layer wall, 300 K to 77 K",
         "required_subsystems": ["heat_leak", "thickness"],
         "global_constants": [{"name": "A", "value": 0.5, "unit_expr": "m^2"}, {"name": "dT", "value": 223.0, "unit_expr": "K"},
                              {"name": "k1", "value": 0.04, "unit_expr": "W/(m*K)"},
                              {"name": "k2", "value": 0.005, "unit_expr": "W/(m*K)"}],
         "design_variables": [{"name": "d1", "unit_expr": "m", "lo": 0.005, "hi": 0.06},
                              {"name": "d2", "unit_expr": "m", "lo": 0.005, "hi": 0.06}],
         "objectives": [{"objective_id": "p_tot", "metric_port": "P_tot", "direction": "MINIMIZE", "unit_expr": "W",
                         "hypervolume_ref": 5000.0}],
         "constraints": [{"constraint_id": "d_limit", "description": "envelope", "metric_port": "d_tot",
                          "comparator": "<=", "threshold": 0.085, "unit_expr": "m"}]}


def _p(sub, cid, form, intent="NEW_SUBSYSTEM_MODEL", prefer="B1:"):
    return {"_prefer": prefer, "target_subsystem": sub, "candidate_component_id": cid, "hypothesis_intent": intent,
            "falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 2,
            "structured_target_form": form, "addresses_bottleneck_id": "", "engineering_rationale": f"scripted {cid}"}


@pytest.mark.cargo
@pytest.mark.xdist_group(name="e2e_minimize")
def test_two_component_closed_loop_minimize_reaches_pareto_convergence_not_a_stall(tmp_path, monkeypatch, capsys,
                                                                                    sim_target_dir):
    script = [_p("heat_leak", "wall_p_tot", PTOT), _p("thickness", "wall_d_tot", DTOT),
              _p("heat_leak", "p_tot_floor", None, "CERTIFY_PHYSICAL_UPPER_BOUND", "B5:")]
    ws, llm, _ = setup_campaign(tmp_path, monkeypatch, script, DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", "Minimise the heat leak of a two-layer cryogenic wall within 85 mm.",
                     "--max-cycles", "6", "--max-cost-usd", "0.50", "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["verdict"] == "PARETO_CONVERGED_CERTIFIED", out
    assert out["cycles"] <= 4
    cli.main(["status", "-w", str(ws)])
    st = json.loads(capsys.readouterr().out)
    by = {c["cycle_id"]: c for c in st["cycles"]}
    assert by[1]["outcome"] == "COMMITTED" and by[2]["outcome"] == "COMMITTED"
    assert by[3]["outcome"] == "UPPER_BOUND_CERTIFIED"   # the polarity-neutral name for a certified floor (MINIMIZE)
    best = min(f["objectives"]["p_tot"] for f in st["pareto_front"]) if st.get("pareto_front") else None
    lower = st["certified_bounds"]["p_tot"]
    assert lower <= (best if best is not None else lower) + 1e-9   # L_cert never exceeds the best certified design
    assert cli.main(["audit", "-w", str(ws)]) == 0
    capsys.readouterr()


def test_bound_claim_with_a_decimal_physical_constant_never_leaks_an_unrepresentable_integer():
    """Live L1 crash: sigma = 5.670374419e-8 is the exact rational 5670374419/10^17 and the Falsum JCS canonicaliser
    rejects integers beyond 2^53-1, which aborted the whole run. The deterministic bound form now carries such constants
    as named parameters, and a payload the verifier cannot canonicalise is a rejected proposal, never a crash."""
    import re

    from artifax_agent.control.bound_claim import build_bound_form
    from artifax_agent.control.form_projection import preflight_form
    from artifax_agent.schemas.system_ir import DESIGN_VAR, OBJECTIVE
    from artifax_agent.composition.system_ir import build_system_ir
    from tests.artifax.synth import comp, wire

    comps = [comp("rad", inputs={"x": (300.0, 400.0)}, consts={"sg": 5.670374419e-8},
                  outputs={"p": "sg*x^4"})]
    t = lock_task_spec(
        task_id="sig", raw_goal_text="x", physical_regime="0D", required_subsystems=("rad",), global_constants={},
        design_variables=(DesignVariableSpec(name="x", unit_expr="1", si_dim_q7=Z7, lo=300.0, hi=400.0),),
        objectives=(ObjectiveSpec(objective_id="power", metric_port="p", direction="MAXIMIZE", unit_expr="1",
                                  hypervolume_ref=0.0),))
    ir = build_system_ir(t, comps, [wire(DESIGN_VAR, "x", "rad", "x"), wire("rad", "p", OBJECTIVE, "power")],
                         snapshot_seq=0, parent_digest=None)
    best = 5.670374419e-8 * 400.0 ** 4
    form = build_bound_form(t, ir, t.objectives[0], best * 1.0005, "<=")
    text = json.dumps(form)
    assert form is not None and not [n for n in re.findall(r"\d{16,}", text)]
    assert any(p["name"].startswith("kc") for p in form["parameters"])
    assert preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None
