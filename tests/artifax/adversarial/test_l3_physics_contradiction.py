"""ADV-03: a verified constant-property combustor and a verified variable-c_p(T) combustor wired side by side (no
supersession) fail L3_CROSS_MODEL_CONTRADICTION with the exact discrepancy; a +6 % First-Law violation fails
L3_CONSERVATION_LAW_VIOLATED; in both cases the active SystemModelIR snapshot rolls back untouched."""
from __future__ import annotations

import pytest

from artifax_agent.composition.tx_store import TxStore
from artifax_agent.consistency.pipeline import as_gate, integrate, verify_audit_seal
from artifax_agent.schemas.errors import ConsistencyGateError
from artifax_agent.schemas.system_ir import DESIGN_VAR, OBJECTIVE, FidelityTier
from artifax_agent.schemas.task_spec import ConservationLawCheck
from artifax_agent.storage.state_db import StateDB, utc_now
from tests.artifax import synth
from tests.artifax.synth import comp, wire

K = synth.q7("K")


def _store(tmp_path, task, active):
    db = StateDB(tmp_path / "state.sqlite3")
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r1", task.task_lock_blake3, task.model_dump_json(), "{}", "INIT", utc_now(), utc_now()))
    store = TxStore(db, "r1")
    store.commit_candidate(active, cycle_id=1)
    return store


def _vcp_t4(t2: float) -> float:
    return t2 + 1.5e6 / (1200.0 + 0.5 * (t2 - 600.0))


def test_constant_vs_variable_cp_combustor_contradiction(certified_pair, sim_target_dir, tmp_path):
    from tests.artifax.test_m2_composition import _task
    task = _task()
    store = _store(tmp_path, task, certified_pair)
    vcp = comp("combustor_vcp", inputs={"T2": (600.0, 1200.0)}, outputs={"T4": "T2 + 1500000/(1200 + 0.5*(T2 - 600))"},
               tier=FidelityTier.VARIABLE_PROPERTY_THERMO, units={"T2": ("K", K), "T4": ("K", K)})
    cand = synth.system(task, [*certified_pair.components, vcp],
                        [*certified_pair.wires, wire(DESIGN_VAR, "T2", "combustor_vcp", "T2")],
                        seq=1, parent=certified_pair.model_blake3)
    out = integrate(cand, task, "combustor_vcp", workdir=tmp_path / "w", target_dir=sim_target_dir)
    assert not out.passed and out.code == "L3_CROSS_MODEL_CONTRADICTION"
    rep = out.report
    assert verify_audit_seal(rep) and rep.l1_passed and rep.l2_overlap_class == "FULL_COVERAGE" and not rep.l3_passed
    # exact discrepancy at the reported worst witness: constant-cp T2 + 1250 K vs the variable-cp law
    wit = rep.l3_worst_witness
    t2 = wit["T2"]
    assert wit["combustor.T4"] == pytest.approx(t2 + 1250.0, rel=1e-14)
    assert wit["combustor_vcp.T4"] == pytest.approx(_vcp_t4(t2), rel=1e-14)
    expected = abs(_vcp_t4(t2) - (t2 + 1250.0)) / (t2 + 1250.0)
    assert rep.l3_max_observable_discrepancy == pytest.approx(expected, rel=1e-12) and expected > 0.02
    assert out.details["absolute_discrepancy"] == pytest.approx(_vcp_t4(t2) - t2 - 1250.0, rel=1e-12)
    assert f"{out.details['absolute_discrepancy']:+.6g}" in rep.diagnostic_summary
    with pytest.raises(ConsistencyGateError) as err:
        store.commit_candidate(cand, cycle_id=2, gates=[as_gate(out)])
    assert err.value.code == "L3_CROSS_MODEL_CONTRADICTION"
    assert store.active_digest() == certified_pair.model_blake3 and store.history() == [certified_pair.model_blake3]


def test_first_law_violation_plus_six_percent(sim_target_dir, tmp_path):
    law = ConservationLawCheck(law_id="burner_energy", kind="FIRST_LAW_ENERGY", inlet_ports=("burner.h_in", "burner.q_add"),
                               outlet_ports=("burner.h_out",), rel_tolerance=1e-3)
    task = synth.task({"h_in": (1e5, 1e6)}, {"h": ("burner.h_out", "MAXIMIZE", 0.0)}, task_id="burner_task",
                      conservation_laws=(law,))
    good = comp("burner", inputs={"h_in": (1e5, 1e6)}, outputs={"h_out": "h_in + q_add"}, consts={"q_add": 5e5})
    bad = comp("burner", inputs={"h_in": (1e5, 1e6)}, outputs={"h_out": "1.06*(h_in + q_add)"}, consts={"q_add": 5e5})
    wires = [wire(DESIGN_VAR, "h_in", "burner", "h_in"), wire("burner", "h_out", OBJECTIVE, "h")]
    active = synth.system(task, [good], wires)
    store = _store(tmp_path, task, active)
    ok = integrate(active, task, "burner", workdir=tmp_path / "ok", target_dir=sim_target_dir)
    assert ok.passed and ok.report.l3_max_conservation_residual <= 1e-12
    cand = synth.system(task, [bad], wires, seq=1, parent=active.model_blake3)
    out = integrate(cand, task, "burner", workdir=tmp_path / "bad", target_dir=sim_target_dir)
    assert not out.passed and out.code == "L3_CONSERVATION_LAW_VIOLATED"
    assert out.report.l3_max_conservation_residual == pytest.approx(0.06 / 1.06, rel=1e-12)
    assert out.details["failures"][0]["law_id"] == "burner_energy"
    with pytest.raises(ConsistencyGateError):
        store.commit_candidate(cand, cycle_id=2, gates=[as_gate(out)])
    assert store.active_digest() == active.model_blake3 and store.history() == [active.model_blake3]
