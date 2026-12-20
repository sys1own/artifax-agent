from __future__ import annotations

from artifax_agent.composition.system_ir import auto_wire, build_system_ir, extend_wiring
from artifax_agent.composition.vault_admission import admit_bundle
from artifax_agent.control.bottleneck import Bottleneck
from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
from artifax_agent.control.loop_recovery import LoopController
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.llm_io import (
    ConstraintDraft, DesignVariableDraft, GoverningEquationDraft, HypothesisProposal, ObjectiveDraft, TaskSpecDraft,
)
from artifax_agent.schemas.system_ir import FidelityTier
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.storage.state_db import utc_now
from tests.artifax.helpers import make_governor
from tests.artifax.test_live_qa_regressions import _init_run_row

BN = Bottleneck("B1:liner_limit", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "open sigma_liner")
REASON = "UNIQUENESS_FAILED:UNRESOLVED_PRIOR_RELATION"
PRESSURE = ("p_fill", "Pa", "2", "3")
RADIUS = ("R_in", "m", "2", "3")
SHELL = ("shell_width", "m", "1", "2")
LINER = ("liner_width", "m", "3", "4")


def _form(output, inputs, unit, expr, bound):
    ranges = ", ".join(f"{n} in [{lo}, {hi}] {u}" for n, u, lo, hi in inputs)
    return {
        "schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"Verify {output}", "quantifier": "forall_domain", "parameters": [],
        "searched": [{"name": n, "unit": u, "low": lo, "high": hi} for n, u, lo, hi in inputs],
        "formulas": [{"name": output, "unit": unit, "expr": expr}], "extrema": [],
        "conditions": [{"lhs": output, "op": "<=", "rhs": bound}], "claim_unit": unit,
        "source_quote": f"For every {ranges}, {output} <= {bound} {unit}",
    }


def _task():
    draft = TaskSpecDraft(
        task_id="test_decomposition", physical_regime="thin wall models", required_subsystems=("shell", "liner"),
        design_variables=tuple(DesignVariableDraft(name=n, unit_expr=u, lo=float(lo), hi=float(hi))
                               for n, u, lo, hi in (PRESSURE, RADIUS, SHELL, LINER)),
        objectives=(ObjectiveDraft(objective_id="shell_stress", metric_port="sigma_shell", direction="MINIMIZE",
                                   unit_expr="Pa", hypervolume_ref=15),),
        constraints=(ConstraintDraft(constraint_id="liner_limit", description="liner stress limit", metric_port="sigma_liner",
                                     comparator="<=", threshold=8, unit_expr="Pa"),),
        governing_equations=(
            GoverningEquationDraft(equation_id="membrane_force", lhs_expr="N_liner", rhs_expr="p_fill*R_in", unit_expr="N/m"),
            GoverningEquationDraft(equation_id="liner_stress", lhs_expr="sigma_liner", rhs_expr="N_liner/liner_width",
                                    unit_expr="Pa"),
        ),
    )
    return draft_to_task_spec(draft, "thin wall models")


def _admit(seam, form, cid, cycle):
    env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=form, cycle_id=cycle)
    assert env.llm_telemetry.call_count == 0
    admitted = admit_bundle(seam.workspace_root, env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3,
                            component_id=cid, subsystem_tag="shell", fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
                            cycle_id=cycle)
    assert len(admitted.gates) == 8 and all(admitted.gates.values())
    return admitted.component


def _record(controller, cycle, outcome, **kwargs):
    return controller.record(cycle=cycle, bottleneck_id=BN.bottleneck_id, action=BN.intent, mode="MODE_B_STRUCTURED",
                             outcome=outcome, detail="", progress=bool(kwargs.get("progress_delta")), graph_key=(),
                             open_bottlenecks=[BN.bottleneck_id], **kwargs)


def test_cycle7_certified_intermediate_gets_a_cycle8_wiring_handoff(tmp_path):
    task = _task()
    gov = make_governor(tmp_path, run_id="r_decompose")
    _init_run_row(gov, "r_decompose")
    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_decompose", agent=None, falsum=None)
    seam = FalsumSeam(tmp_path / "vault")
    intermediate = _admit(seam, _form("N_liner", [PRESSURE, RADIUS], "N/m", "p_fill*R_in", "12"), "membrane_force", 7)
    wires, unresolved = extend_wiring(task, (), (), intermediate)
    assert not unresolved
    ir = build_system_ir(task, [intermediate], wires, snapshot_seq=1, parent_digest=None)

    _record(fsm.loop, 2, "FALSUM_INCONCLUSIVE_UNVERIFIED")
    _record(fsm.loop, 5, "FALSUM_INCONCLUSIVE_UNVERIFIED")
    _record(fsm.loop, 6, "FALSUM_INCONCLUSIVE_UNVERIFIED")
    assert fsm.loop.plan.pivot == "DECOMPOSE"
    fsm.ctx.update(cycle_id=7, committed_component_id=intermediate.component_id, progress_before=fsm._progress_snapshot(None))
    fsm.record = CycleRecord(cycle_id=7, started_utc=utc_now(), outcome="COMMITTED", top_bottleneck=BN.bottleneck_id)
    fsm._track_loop(ir, [BN], fsm._progress_snapshot(ir))
    assert fsm.loop.history[-1]["model_progress_delta"] == {}
    assert fsm.loop.history[-1]["intermediate_progress"]
    assert fsm.loop.plan is None and fsm.loop.halt is None
    assert fsm.ctx["cycle_progress"]

    fsm.ctx["cycle_id"] = 8
    brief = fsm._brief(ir, [BN], "EXPLORE_SUBSYSTEM", "compose")
    assert "membrane_force: N_liner (N/m, certified domain [4, 9])" in brief.text
    assert "in Layer +1; do NOT re-derive it." in brief.text
    assert BN.bottleneck_id in brief.text


def test_auxiliary_spam_and_non_closing_cycles_do_not_reset_credit():
    loop = LoopController()
    for cycle in (1, 2):
        assert _record(loop, cycle, "COMMITTED", intermediate=True) == (None, None)
    _record(loop, 3, "UPPER_BOUND_CERTIFIED", progress_delta={"objectives": ["unchanged_coverage"]})
    loop = LoopController(loop.state)
    assert loop.state["consecutive_intermediate_commits"] == 2
    for cycle in range(4, 8):
        _record(loop, cycle, "COMMITTED", intermediate=True)
        assert not loop.history[-1]["intermediate_progress"]
        if loop.halt:
            break
    assert loop.plan.pivot == "HALT" and loop.halt
    _record(loop, 8, "COMMITTED", progress_delta={"closed": ["liner_limit"]}, intermediate=True)
    assert loop.state["consecutive_intermediate_commits"] == 0


def test_inlined_prior_relation_rejects_but_real_upstream_composition_certifies(tmp_path):
    task = _task()
    seam = FalsumSeam(tmp_path / "vault")
    shell = _admit(seam, _form("sigma_shell", [PRESSURE, RADIUS, SHELL], "Pa", "p_fill*R_in/shell_width", "12"),
                   "outer_shell", 1)
    gov = make_governor(tmp_path, run_id="r_uniqueness")
    _init_run_row(gov, "r_uniqueness")
    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_uniqueness", agent=None, falsum=seam)
    fsm.ctx.update(cycle_id=2, bottlenecks=[BN.to_dict()])
    fsm.record = CycleRecord(cycle_id=2, started_utc=utc_now(), top_bottleneck=BN.bottleneck_id)
    inlined = _form("sigma_liner", [PRESSURE, RADIUS, LINER], "Pa", "p_fill*R_in/liner_width", "5")
    proposal = HypothesisProposal(target_subsystem="liner", candidate_component_id="liner_direct",
                                  hypothesis_intent=BN.intent, falsum_mode="MODE_B_STRUCTURED",
                                  falsum_target_id="PARAM_SWEEP_UNIVERSAL", fidelity_tier=2, structured_target_form=inlined,
                                  addresses_bottleneck_id=BN.bottleneck_id, engineering_rationale="Validate the locked liner stress.")
    fsm.ctx["proposal"] = proposal.model_dump(mode="json")
    assert fsm._run_falsum() == "EVALUATE_TERMINATION"
    assert fsm.record.outcome == "FALSUM_INCONCLUSIVE_UNVERIFIED"
    assert fsm.ctx["last_failure"]["code"] == REASON
    fsm._track_loop(None, [BN])
    assert fsm.loop.plan.failure_class == REASON
    fsm.ctx["cycle_id"] = 3
    brief = fsm._brief(None, [BN], "EXPLORE_SUBSYSTEM", "compose")
    assert REASON in brief.text and "Do not rename or re-bound the same law" in brief.text

    force = _admit(seam, _form("N_liner", [PRESSURE, RADIUS], "N/m", "p_fill*R_in", "12"), "membrane_force", 3)
    wires, unresolved = extend_wiring(task, (), (), shell)
    assert not unresolved
    wires, unresolved = extend_wiring(task, [shell], wires, force)
    assert not unresolved
    ir = build_system_ir(task, [shell, force], wires, snapshot_seq=1, parent_digest=None)
    composed = fsm._try_deterministic_proposal(ir, [BN])
    assert composed is not None and composed.structured_target_form is not None
    assert composed.structured_target_form["formulas"][0]["expr"] == "N_liner/liner_width"
    liner = _admit(seam, composed.structured_target_form, composed.candidate_component_id, 4)
    wires = auto_wire(task, [shell, force, liner])
    assert any(w.src_component == force.component_id and w.src_port == "N_liner" and w.dst_component == liner.component_id
               for w in wires)
