"""ADV-04: probes outside a component's certified box are flagged UnverifiedExtrapolation with exact DomainViolation
margins, never enter the certified Pareto front, and surface as extrapolation alerts instead."""
from __future__ import annotations

import pytest

from artifax_agent.composition.system_ir import build_system_ir
from artifax_agent.schemas.task_spec import DesignVariableSpec
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from artifax_agent.sim.py_oracle import run_oracle, write_oracle


@pytest.fixture(scope="module")
def wide_box_sim(certified_pair, sim_target_dir, tmp_path_factory):
    """Same certified components, but the design box for M0 is widened to [2.0, 4.6] (certified box is [2.5, 4.0])."""
    ir = certified_pair
    dvs = (DesignVariableSpec(name="M0", unit_expr="1", si_dim_q7=(0,) * 7, lo=2.0, hi=4.6),
           ir.design_variables[1])
    task = __import__("tests.artifax.test_m2_composition", fromlist=["_task"])._task(design_variables=dvs)
    wide = build_system_ir(task, ir.components, ir.wires, snapshot_seq=0, parent_digest=None)
    out = tmp_path_factory.mktemp("wide")
    b = build_simulator(wide, out / "sim", target_dir=sim_target_dir)
    return wide, b.binary, write_oracle(wide, out / "oracle")


def test_exact_violation_margins(wide_box_sim):
    ir, binary, oracle = wide_box_sim
    pts = [{"M0": 4.5, "T2": 900.0}, {"M0": 2.0, "T2": 1300.0}, {"M0": 4.0, "T2": 600.0}]
    for results in (run_simulator(binary, {"cmd": "probe", "points": pts})["results"],
                    run_oracle(oracle, {"cmd": "probe", "points": pts})["results"]):
        hi, lo2, edge = results
        assert hi["status"] == "UnverifiedExtrapolation"
        (v,) = hi["violations"]
        assert (v["component_id"], v["port_name"], v["observed"], v["certified_lo"], v["certified_hi"]) == \
               ("inlet", "M0", 4.5, 2.5, 4.0)
        assert v["signed_margin"] == pytest.approx(-1 / 3, rel=1e-15)
        assert lo2["status"] == "UnverifiedExtrapolation"
        got = {(x["component_id"], x["port_name"]): x["signed_margin"] for x in lo2["violations"]}
        assert got[("inlet", "M0")] == pytest.approx(-0.5 / 1.5, rel=1e-15)
        assert got[("combustor", "T2")] == pytest.approx(-100 / 600, rel=1e-15)
        assert edge["status"] == "CertifiedInDomain" and edge["violations"] == [] and edge["min_margin"] == 0.0


def test_extrapolated_probes_never_enter_the_pareto_front(wide_box_sim):
    ir, binary, _ = wide_box_sim
    out = run_simulator(binary, {"cmd": "optimize", "seed": 11, "population": 24, "generations": 12})
    assert out["pareto"], out
    for p in out["pareto"]:
        assert p["min_margin"] >= 0.0
        assert 2.5 <= p["design"]["M0"] <= 4.0 and 600 <= p["design"]["T2"] <= 1200
    # recovery rises as M0 falls: the uncertified M0 < 2.5 region beats the certified front -> alerts
    assert out["extrapolation_alerts"]
    for a in out["extrapolation_alerts"]:
        assert a["violations"] and a["min_margin"] < 0
        assert a["objectives"]["recovery"] > max(p["objectives"]["recovery"] for p in out["pareto"])
    best = max(p["objectives"]["recovery"] for p in out["pareto"])
    assert best == pytest.approx(1 - 0.05 * 1.5 ** 1.35, rel=1e-6)  # certified optimum at the box edge M0 = 2.5
