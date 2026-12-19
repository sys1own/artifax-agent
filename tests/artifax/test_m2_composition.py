"""M2 exit gate: multi-artifact admission, falsification isolation, Tarjan/Kahn layering, tearing and rollback."""
from __future__ import annotations

import pytest

from artifax_agent.composition.graph_solver import kahn_layers, resolve_execution_plan, tarjan_scc
from artifax_agent.composition.system_ir import (
    WiringAmbiguity, auto_wire, build_system_ir, lift_component, lock_task_spec, seal_component, verify_system_ir_seal,
    verify_task_lock,
)
from artifax_agent.composition.tx_store import SnapshotRejected, TxStore
from artifax_agent.composition.vault_admission import (
    AdmittedComponent, AdmittedRefutation, admit_bundle, override_status,
)
from artifax_agent.consistency.gate_l1_static import check_l1
from artifax_agent.schemas.errors import ConsistencyGateError, IntegrityError, VaultAdmissionError
from artifax_agent.schemas.system_ir import (
    CertifiedComponent, ComponentProvenance, FidelityTier, PortSpec, PortWire, ProgramKind, SlotRole,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec
from artifax_agent.storage.state_db import StateDB, utc_now

Z7 = (0, 0, 0, 0, 0, 0, 0)
K7 = (0, 0, 0, 0, 1, 0, 0)


def _admit(ws, env, cid, tag, tier=FidelityTier.CONSTANT_PROPERTY_0D, cycle=1):
    return admit_bundle(ws, env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3, component_id=cid,
                        subsystem_tag=tag, fidelity_tier=tier, cycle_id=cycle)


# ------------------------------------------------------------------------------------------- admission
def test_positive_bundles_lift_into_sealed_components(vault_bundles):
    ws, envs = vault_bundles
    inlet = _admit(ws, envs["inlet"], "inlet", "inlet")
    assert isinstance(inlet, AdmittedComponent) and inlet.route == "SYSTEM_MODEL_CANDIDATE" and all(inlet.gates.values())
    c = inlet.component
    assert c.program_kind == ProgramKind.ALGEBRAIC_MAP
    roles = {p.name: (p.role, p.domain_lo, p.domain_hi) for p in c.ports}
    assert roles["M0"] == (SlotRole.INPUT_PORT, 2.5, 4.0)
    assert roles["a"][0] == SlotRole.READ_ONLY_PARAMETER and c.constants["a"][0] == 0.05
    assert roles["pid"][0] == SlotRole.OUTPUT_PORT
    assert [e["kind"] for e in c.equations] == ["assign"]
    assert c.provenance.vault_manifest_blake3 == envs["inlet"].vault_manifest_blake3
    assert c.provenance.sciir_digest == envs["inlet"].sciir_digest

    comb = _admit(ws, envs["combustor"], "combustor", "combustor").component
    assert comb.port("T2").si_dim_q7 == K7 and comb.port("T4").si_dim_q7 == K7
    assert comb.port("q_f").si_dim_q7 == (0, 2, -2, 0, 0, 0, 0) and comb.port("T2").unit_expr == "K"

    clo = _admit(ws, envs["closure"], "closure", "nozzle").component
    assert clo.program_kind == ProgramKind.IMPLICIT_RESIDUAL
    assert clo.port("u").role == SlotRole.OUTPUT_PORT and (clo.port("u").domain_lo, clo.port("u").domain_hi) == (0.0, 1.0)
    assert [e["kind"] for e in clo.equations] == ["residual"]
    assert len({inlet.component.iface_blake3, comb.iface_blake3, clo.iface_blake3}) == 3


def test_falsification_is_isolated_as_negative_constraint_only(vault_bundles):
    ws, envs = vault_bundles
    neg = _admit(ws, envs["inlet_false"], "inlet_bad", "inlet")
    assert isinstance(neg, AdmittedRefutation) and neg.route == "NEGATIVE_CONSTRAINT_ONLY"
    assert not hasattr(neg, "component")  # never lifted into executable physics
    assert neg.witness is not None and neg.witness["M0"] == pytest.approx(4.0)
    assert neg.manifest_digest == envs["inlet_false"].vault_manifest_blake3


def test_lowered_dimensional_offset_is_lifted_but_must_still_be_licensed():
    offset = "_dim_offset_0"
    kelvin = {"unit_label": "K", "exponents": [[n, 1] for n in K7]}
    sciir = {
        "symbols": [
            {"name": offset, "role": "CONSTANT", "dimension": kelvin, "initial_or_default": 50},
            {"name": "y", "role": "DERIVED_OBSERVABLE", "dimension": kelvin},
        ],
        "observables": [{"target": "y", "expr": {"kind": "sym", "name": offset}}],
    }
    provenance = ComponentProvenance(
        vault_run_id="test", vault_manifest_blake3="0" * 64, sciir_digest="1" * 64,
        verdict="VERIFIED_DISCOVERY", proof_mode="test", admitted_cycle=1,
    )
    c = lift_component(sciir, component_id="test_offset", subsystem_tag="inlet",
                       fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D, provenance=provenance)
    assert c.port(offset).role == SlotRole.READ_ONLY_PARAMETER
    assert c.constants[offset] == (50.0, "K")
    assert c.equations[0]["expr"]["name"] == offset
    assert CertifiedComponent.model_validate_json(c.model_dump_json()) == c
    ir = build_system_ir(_task(), [c], [], snapshot_seq=0, parent_digest=None)
    assert check_l1(ir, c.component_id).code == "L1_UNBOUND_PINNED_PARAMETER"


def test_envelope_binding_mismatch_fails_closed(vault_bundles):
    ws, envs = vault_bundles
    with pytest.raises(VaultAdmissionError) as err:
        admit_bundle(ws, envs["inlet"].vault_run_id, expected_manifest_digest="0" * 64, component_id="inlet",
                     subsystem_tag="inlet", fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D, cycle_id=1)
    assert err.value.code == "VAULT_DIGEST_MISMATCH"
    with pytest.raises(VaultAdmissionError):
        admit_bundle(ws, "no_such_run", expected_manifest_digest=None, component_id="x1", subsystem_tag="x",
                     fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D, cycle_id=1)


def test_override_outside_certified_box_downgrades(vault_bundles):
    ws, envs = vault_bundles
    c = _admit(ws, envs["inlet"], "inlet", "inlet").component
    assert override_status(c, {"M0": 3.0}) == "CERTIFIED"
    assert override_status(c, {"M0": 4.5}) == "USER_MODIFIED_UNVERIFIED"
    assert override_status(c, {"a": 0.06}) == "USER_MODIFIED_UNVERIFIED"


# ---------------------------------------------------------------------------------------- composition
def _task(**over):
    fields = dict(task_id="ramjet_demo", raw_goal_text="demo", physical_regime="0D",
                  required_subsystems=("inlet", "combustor"), global_constants={},
                  design_variables=(DesignVariableSpec(name="M0", unit_expr="1", si_dim_q7=Z7, lo=2.5, hi=4.0),
                                    DesignVariableSpec(name="T2", unit_expr="K", si_dim_q7=K7, lo=600, hi=1200)),
                  objectives=(ObjectiveSpec(objective_id="recovery", metric_port="pid", direction="MAXIMIZE",
                                            unit_expr="1", hypervolume_ref=0.0),),
                  constraints=(SystemConstraintSpec(constraint_id="t4_limit", description="liner", metric_port="T4",
                                                    comparator="<=", threshold=2400.0, unit_expr="K", si_dim_q7=K7),))
    fields.update(over)
    return lock_task_spec(**fields)


def test_multi_artifact_auto_wiring_and_sealed_snapshot(vault_bundles):
    ws, envs = vault_bundles
    task = _task()
    assert verify_task_lock(task) and not verify_task_lock(task.model_copy(update={"raw_goal_text": "x"}))
    comps = [_admit(ws, envs["inlet"], "inlet", "inlet").component,
             _admit(ws, envs["combustor"], "combustor", "combustor").component]
    wires = auto_wire(task, comps)
    edges = {(w.src_component, w.src_port, w.dst_component, w.dst_port) for w in wires}
    assert ("$DESIGN_VAR", "M0", "inlet", "M0") in edges and ("$DESIGN_VAR", "T2", "combustor", "T2") in edges
    assert ("inlet", "pid", "$OBJECTIVE", "recovery") in edges and ("combustor", "T4", "$CONSTRAINT", "t4_limit") in edges
    ir1 = build_system_ir(task, comps, wires, snapshot_seq=0, parent_digest=None)
    ir2 = build_system_ir(task, list(reversed(comps)), list(reversed(wires)), snapshot_seq=0, parent_digest=None)
    assert ir1.model_blake3 == ir2.model_blake3 and verify_system_ir_seal(ir1)
    assert all(b.solver_strategy == "SEQUENTIAL_EVAL" and b.kahn_layer == 0 for b in ir1.execution_plan)
    assert not verify_system_ir_seal(ir1.model_copy(update={"snapshot_seq": 5}))


def test_unresolvable_wiring_reports_every_ambiguous_port(vault_bundles):
    ws, envs = vault_bundles
    task = _task(design_variables=(DesignVariableSpec(name="M0", unit_expr="1", si_dim_q7=Z7, lo=2.5, hi=4.0),))
    comps = [_admit(ws, envs["inlet"], "inlet", "inlet").component,
             _admit(ws, envs["combustor"], "combustor", "combustor").component]
    with pytest.raises(WiringAmbiguity) as err:
        auto_wire(task, comps)
    assert "combustor.T2" in err.value.unresolved


# --------------------------------------------------------------------------------------- graph solver
def _synthetic(cid, inputs, outputs, kind=ProgramKind.ALGEBRAIC_MAP):
    ports = tuple(PortSpec(name=n, role=SlotRole.INPUT_PORT, unit_expr="1", si_dim_q7=Z7, domain_lo=-1e3, domain_hi=1e3)
                  for n in inputs) + tuple(PortSpec(name=n, role=SlotRole.OUTPUT_PORT, unit_expr="1", si_dim_q7=Z7)
                                           for n in outputs)
    eqs = tuple({"kind": "assign", "target": o, "expr": {"kind": "const", "num": "1", "den": "1"}} for o in outputs)
    prov = ComponentProvenance(vault_run_id="syn", vault_manifest_blake3="a" * 64, sciir_digest="b" * 64,
                               verdict="VERIFIED_DISCOVERY", proof_mode="NONE", admitted_cycle=0)
    return seal_component(component_id=cid, subsystem_tag=cid, program_kind=kind,
                          fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D, ports=ports, equations=eqs, observables=(),
                          constants={}, provenance=prov)


def _w(s, sp, d, dp):
    return PortWire(wire_id=f"{s}.{sp}->{d}.{dp}", src_component=s, src_port=sp, dst_component=d, dst_port=dp)


def test_tarjan_kahn_layering_and_deterministic_tearing():
    comps = [_synthetic("aa", ["x"], ["ya"]), _synthetic("bb", ["ya", "yc"], ["yb"]), _synthetic("cc", ["yb"], ["yc"]),
             _synthetic("dd", ["yc"], ["yd"]), _synthetic("ee", [], ["ye"]),
             _synthetic("ff", ["yf"], ["yf2"], ProgramKind.ODE_SYSTEM)]
    wires = [_w("$DESIGN_VAR", "x", "aa", "x"), _w("aa", "ya", "bb", "ya"), _w("bb", "yb", "cc", "yb"),
             _w("cc", "yc", "bb", "yc"), _w("cc", "yc", "dd", "yc"), _w("ff", "yf2", "ff", "yf")]
    plan, torn = resolve_execution_plan(comps, wires)
    shape = [(b.kahn_layer, b.component_ids, b.is_cyclic_scc, b.solver_strategy, b.tear_variables) for b in plan]
    assert shape == [
        (0, ("aa",), False, "SEQUENTIAL_EVAL", ()),
        (0, ("ee",), False, "SEQUENTIAL_EVAL", ()),
        (0, ("ff",), True, "COUPLED_ODE_DAE", ("ff.yf",)),
        (1, ("bb", "cc"), True, "DEUFLHARD_NEWTON_ANDERSON", ("bb.yc",)),
        (2, ("dd",), False, "SEQUENTIAL_EVAL", ()),
    ]
    assert torn == {"cc.yc->bb.yc", "ff.yf2->ff.yf"}
    assert resolve_execution_plan(list(reversed(comps)), list(reversed(wires))) == (plan, torn)


def test_tarjan_handles_long_chains_iteratively():
    n = 3000
    adj = {f"n{i:05d}": {f"n{i + 1:05d}"} for i in range(n)}
    adj[f"n{n:05d}"] = {"n00000"}  # one giant cycle; recursion would overflow
    sccs = tarjan_scc(adj)
    assert len(sccs) == 1 and len(sccs[0]) == n + 1
    assert kahn_layers(sccs, adj) == [(0, sccs[0])]


# ------------------------------------------------------------------------------------ transactions
def _store(tmp_path, task):
    db = StateDB(tmp_path / "state.sqlite3")
    with db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r1", task.task_lock_blake3, task.model_dump_json(), "{}", "INIT", utc_now(), utc_now()))
    return db, TxStore(db, "r1")


def test_transactional_commit_and_full_rollback(tmp_path, vault_bundles):
    ws, envs = vault_bundles
    task = _task()
    db, store = _store(tmp_path, task)
    inlet = _admit(ws, envs["inlet"], "inlet", "inlet").component
    comb = _admit(ws, envs["combustor"], "combustor", "combustor").component
    tiny = _task(constraints=(), required_subsystems=("inlet",),
                 design_variables=(DesignVariableSpec(name="M0", unit_expr="1", si_dim_q7=Z7, lo=2.5, hi=4.0),))
    s0 = build_system_ir(tiny, [inlet], auto_wire(tiny, [inlet]), snapshot_seq=0, parent_digest=None)
    seen = []
    assert store.commit_candidate(s0, cycle_id=1, gates=[seen.append]) == s0.model_blake3
    assert seen == [s0] and store.active().model_blake3 == s0.model_blake3

    s1 = build_system_ir(task, [inlet, comb], auto_wire(task, [inlet, comb]), snapshot_seq=1,
                         parent_digest=s0.model_blake3)

    def failing_gate(_ir):
        raise ConsistencyGateError("L3_PHYSICS_CONTRADICTION", "simulated gate failure")

    with pytest.raises(ConsistencyGateError):
        store.commit_candidate(s1, cycle_id=2, gates=[lambda ir: None, failing_gate])
    assert store.active_digest() == s0.model_blake3 and store.history() == [s0.model_blake3]  # zero partial rows

    with pytest.raises(SnapshotRejected):
        store.commit_candidate(s1.model_copy(update={"parent_digest": None}), cycle_id=2)  # broken seal
    stale = build_system_ir(task, [inlet, comb], s1.wires, snapshot_seq=1, parent_digest=None)
    with pytest.raises(SnapshotRejected) as err:
        store.commit_candidate(stale, cycle_id=2)
    assert err.value.code == "SNAPSHOT_STALE_PARENT"
    gap = build_system_ir(task, [inlet, comb], s1.wires, snapshot_seq=7, parent_digest=s0.model_blake3)
    with pytest.raises(SnapshotRejected):
        store.commit_candidate(gap, cycle_id=2)

    assert store.commit_candidate(s1, cycle_id=2) == s1.model_blake3
    assert store.history() == [s0.model_blake3, s1.model_blake3]

    with db.begin_immediate() as cur:  # tamper with the stored snapshot body
        cur.execute("UPDATE model_snapshots SET system_ir_json=replace(system_ir_json, '2400.0', '9400.0') "
                    "WHERE model_blake3=?", (s1.model_blake3,))
    with pytest.raises(IntegrityError) as err:
        store.active()
    assert err.value.code == "SNAPSHOT_TAMPERED"
