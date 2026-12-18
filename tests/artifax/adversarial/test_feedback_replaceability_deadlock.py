"""ADV-08: a higher-fidelity replacement inside a coupled Tarjan SCC whose altered law destroys the real fixed point
passes Levels 1-3 in isolation yet is rejected by Level 4 Guard 5 (SCC receptiveness) with
L4_FEEDBACK_REPLACEABILITY_DEADLOCK; the prior verified snapshot is retained. A receptive upgrade is accepted."""
from __future__ import annotations

import pytest

from artifax_agent.composition.tx_store import TxStore
from artifax_agent.consistency.pipeline import as_gate, supersede, verify_audit_seal
from artifax_agent.schemas.errors import ConsistencyGateError
from artifax_agent.schemas.system_ir import DESIGN_VAR, OBJECTIVE, FidelityTier
from artifax_agent.storage.state_db import StateDB, utc_now
from tests.artifax import synth
from tests.artifax.synth import comp, wire


def _loop():
    t = synth.task({"x": (0.0, 2.0)}, {"ya": ("loop_a.ya", "MAXIMIZE", 0.0)}, task_id="loop_task")
    a = comp("loop_a", inputs={"x": (0.0, 2.0), "yb": (0.0, 5.0)}, outputs={"ya": "0.5*cos(yb) + x"})
    b = comp("loop_b", inputs={"ya": (0.0, 5.0)}, outputs={"yb": "sqrt(ya + 2)"})
    wires = [wire(DESIGN_VAR, "x", "loop_a", "x"), wire("loop_a", "ya", "loop_b", "ya"),
             wire("loop_b", "yb", "loop_a", "yb"), wire("loop_a", "ya", OBJECTIVE, "ya")]
    return t, synth.system(t, [a, b], wires)


def _store(tmp_path, task, active):
    db = StateDB(tmp_path / "state.sqlite3")
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r1", task.task_lock_blake3, task.model_dump_json(), "{}", "INIT", utc_now(), utc_now()))
    store = TxStore(db, "r1")
    store.commit_candidate(active, cycle_id=1)
    return store


def test_scc_replacement_without_fixed_point_is_rejected(sim_target_dir, tmp_path):
    task, active = _loop()
    assert any(b.is_cyclic_scc and b.solver_strategy == "DEUFLHARD_NEWTON_ANDERSON" for b in active.execution_plan)
    store = _store(tmp_path, task, active)
    # "higher fidelity" law: yb = sqrt(ya - 5); since ya <= 0.5 + 2 the loop has no real fixed point
    hifi = comp("loop_b_hifi", inputs={"ya": (0.0, 5.0)}, outputs={"yb": "sqrt(ya - 5)"},
                tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION)
    out = supersede(active, task, hifi, "loop_b", cycle_id=2, workdir=tmp_path / "w", target_dir=sim_target_dir)
    assert not out.passed and out.code == "L4_FEEDBACK_REPLACEABILITY_DEADLOCK"
    rep = out.report
    assert verify_audit_seal(rep) and rep.l1_passed and rep.l3_passed and rep.l4_passed is False
    assert rep.l4_scc_receptiveness_fraction == 0.0 and rep.diff_parity_max_rel_err is not None
    assert all(f["status"] in ("SccSolverDiverged", "NonFiniteNumeric") for f in out.details["failures"])
    with pytest.raises(ConsistencyGateError) as err:
        store.commit_candidate(out.candidate_ir, cycle_id=2, gates=[as_gate(out)])
    assert err.value.code == "L4_FEEDBACK_REPLACEABILITY_DEADLOCK"
    assert store.active_digest() == active.model_blake3 and store.history() == [active.model_blake3]


def test_receptive_scc_upgrade_is_accepted(sim_target_dir, tmp_path):
    task, active = _loop()
    store = _store(tmp_path, task, active)
    hifi = comp("loop_b_hifi", inputs={"ya": (0.0, 5.0)}, outputs={"yb": "sqrt(ya + 2) + 0.01*ya"},
                tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION)
    out = supersede(active, task, hifi, "loop_b", cycle_id=2, workdir=tmp_path / "w", target_dir=sim_target_dir)
    assert out.passed, out.report.diagnostic_summary
    assert out.report.l4_scc_receptiveness_fraction == 1.0 and "ya" in out.report.l4_bias_shifts
    assert store.commit_candidate(out.candidate_ir, cycle_id=2, gates=[as_gate(out)]) == out.candidate_ir.model_blake3
    assert store.active().superseded_lineage == (("loop_b", "loop_b_hifi", 2),)
