"""v1.2 P0-3 regression: a Linked Revision locks the SAME engineering problem as its parent plus exactly the requested
change (audit v1: a refinement of a 400 W / 310 K cold plate re-locked a 100 W / 293 K problem). The parent's sealed
TaskSpec is the base; the LLM emits only a TaskSpecDelta; a deterministic merge applies it; every unmentioned constant,
variable, objective and constraint survives byte for byte; `changes_vs_parent` records the exact delta."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (
    ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDelta, TaskSpecDraft,
)
from artifax_agent.service import ART
from artifax_agent.service.lifecycle import start_run
from artifax_agent.service.lineage import InheritedContext, ParentHeader, lineage_header
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.revision import apply_delta, changes_vs_parent, task_to_draft
from tests.artifax.campaign import setup_campaign
from tests.artifax.helpers import MOCK_PRICING


def _parent_draft() -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="cold_plate_a1", physical_regime="Steady single-phase liquid cooling of a 400 W electronics cold plate.",
        required_subsystems=("thermal", "hydraulic"),
        design_variables=(DesignVariableDraft(name="w_ch", unit_expr="m", lo=0.0005, hi=0.003),
                          DesignVariableDraft(name="H_ch", unit_expr="m", lo=0.002, hi=0.012),
                          DesignVariableDraft(name="m_dot", unit_expr="kg/s", lo=0.005, hi=0.05)),
        objectives=(ObjectiveDraft(objective_id="min_dp", metric_port="DeltaP", direction="MINIMIZE", unit_expr="Pa",
                                   hypervolume_ref=60000.0),),
        constraints=(ConstraintDraft(constraint_id="t_base_cap", description="base temperature", metric_port="T_base",
                                     comparator="<=", threshold=360.0, unit_expr="K"),
                     ConstraintDraft(constraint_id="dp_cap", description="pressure drop", metric_port="DeltaP",
                                     comparator="<=", threshold=30000.0, unit_expr="Pa")),
        global_constants=(ConstantDraft(name="Q", value=400.0, unit_expr="W"),
                          ConstantDraft(name="T_in", value=310.0, unit_expr="K"),
                          ConstantDraft(name="A_foot", value=0.01, unit_expr="m^2"),
                          ConstantDraft(name="rho_f", value=997.0, unit_expr="kg/m^3"),
                          ConstantDraft(name="cp_f", value=4180.0, unit_expr="J/(kg*K)")))


DELTA = TaskSpecDelta(set_constraints=(
    ConstraintDraft(constraint_id="t_base_cap", description="base temperature", metric_port="T_base", comparator="<=",
                    threshold=355.0, unit_expr="K"),
    ConstraintDraft(constraint_id="dp_cap", description="pressure drop", metric_port="DeltaP", comparator="<=",
                    threshold=25000.0, unit_expr="Pa")))

DIRECTIVE = "Tighten the base temperature limit to 355 K and the pressure drop limit to 25000 Pa."


def test_apply_delta_preserves_every_unmentioned_entry_byte_for_byte():
    parent = _parent_draft()
    child = apply_delta(parent, DELTA)
    assert child.global_constants == parent.global_constants            # Q, T_in, footprint, fluid: untouched
    assert child.design_variables == parent.design_variables
    assert child.objectives == parent.objectives
    assert child.task_id == parent.task_id and child.physical_regime == parent.physical_regime
    by = {c.constraint_id: c for c in child.constraints}
    assert by["t_base_cap"].threshold == 355.0 and by["dp_cap"].threshold == 25000.0
    assert by["t_base_cap"].description == "base temperature"


def test_changes_vs_parent_records_exactly_the_delta():
    parent, child = _parent_draft(), apply_delta(_parent_draft(), DELTA)
    ch = changes_vs_parent(parent, child)
    assert {(c["change"], c["kind"], c["id"]) for c in ch} == {("modified", "constraint", "t_base_cap"),
                                                              ("modified", "constraint", "dp_cap")}
    t = next(c for c in ch if c["id"] == "t_base_cap")
    assert t["fields"] == ["threshold"] and t["before"] == {"threshold": 360.0} and t["after"] == {"threshold": 355.0}
    assert changes_vs_parent(parent, parent) == []


def test_delta_can_add_and_remove_but_never_remove_what_the_parent_lacks():
    parent = _parent_draft()
    extra = ConstantDraft(name="L_plate", value=0.1, unit_expr="m")
    child = apply_delta(parent, TaskSpecDelta(set_constants=(extra,), remove_constraints=("dp_cap",)))
    assert [c.name for c in child.global_constants][-1] == "L_plate" and len(child.constraints) == 1
    kinds = {(c["change"], c["kind"]) for c in changes_vs_parent(parent, child)}
    assert kinds == {("added", "constant"), ("removed", "constraint")}
    with pytest.raises(ConfigError) as ei:
        apply_delta(parent, TaskSpecDelta(remove_constants=("not_there",)))
    assert ei.value.code == "REVISION_DELTA_UNKNOWN_ID"


def test_sealed_parent_roundtrips_losslessly_through_the_draft():
    task = draft_to_task_spec(_parent_draft(), "goal")
    again = draft_to_task_spec(task_to_draft(task), "goal")
    assert again.task_lock_blake3 == task.task_lock_blake3          # same problem, same 0x10 seal


def test_child_with_a_case_colliding_new_symbol_is_refused_at_lock_time():
    child = apply_delta(_parent_draft(), TaskSpecDelta(set_constants=(ConstantDraft(name="q", value=1.0, unit_expr="W"),)))
    with pytest.raises(ConfigError) as ei:
        draft_to_task_spec(child, "goal")
    assert ei.value.code == "TASK_SYMBOL_CASE_COLLISION"


# ------------------------------------------------------------------ end to end through start_run (mock provider)
class _StubFSM:
    run_id = "run_stub"
    cycle_id = 0
    ctx = {"terminal_reason": "stub"}
    gov = SimpleNamespace(remaining=lambda cycles_used=0: SimpleNamespace(cost_usd=0.1))

    def run(self):
        return "BUDGET_EXHAUSTED_CHECKPOINTED"


def test_start_run_for_a_revision_locks_the_parent_problem_plus_the_delta(tmp_path, monkeypatch):
    parent = draft_to_task_spec(_parent_draft(), "Design a 400 W cold plate.")
    ctx = InheritedContext(
        parent_header=ParentHeader(project_id="cold-plate-a1b2", task_id=parent.task_id,
                                   task_lock_blake3=parent.task_lock_blake3, run_id="run_parent"),
        parent_task_spec=parent.model_dump(mode="json"))
    goal = lineage_header(ctx.parent_header, "d" * 64) + "\n\n" + DIRECTIVE

    ws, _llm, mock = setup_campaign(tmp_path, monkeypatch, [], {})
    deltas: list[int] = []

    def responder(body):
        if body["model"] == "mock-pro":
            return "Tighten T_base_cap to 355 K and dp_cap to 25000 Pa; nothing else changes."
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        assert "TaskSpecDelta" in user
        deltas.append(1)
        d = json.loads(DELTA.model_dump_json())
        if len(deltas) == 1:                         # first attempt drifts a number: the fidelity gate must bounce it
            d["set_constraints"][0]["threshold"] = 350.0
        return json.dumps(d)

    mock.responder = responder
    out = start_run(ws, goal=goal, limits=BudgetLimits(max_cost_usd=0.5, max_cycles=2), pricing=MOCK_PRICING,
                    inherited=ctx, assembler=lambda *a, **k: (_StubFSM(), None, None), log=lambda m: None)
    assert out.verdict == "BUDGET_EXHAUSTED_CHECKPOINTED"
    assert len(deltas) == 2, "the drifting first delta must be rejected and repaired exactly once"

    import sqlite3
    con = sqlite3.connect(str(ws / ART / "workspace_state.sqlite"))
    try:
        spec = json.loads(con.execute("SELECT task_spec_json FROM runs").fetchone()[0])
    finally:
        con.close()
    assert spec["global_constants"] == json.loads(parent.model_dump_json())["global_constants"]
    assert spec["task_id"] == parent.task_id
    assert [d["name"] for d in spec["design_variables"]] == ["w_ch", "H_ch", "m_dot"]
    thr = {c["constraint_id"]: c["threshold"] for c in spec["constraints"]}
    assert thr == {"t_base_cap": 355.0, "dp_cap": 25000.0}
    rec = json.loads((ws / ART / "web" / "changes_vs_parent.json").read_text(encoding="utf-8"))
    assert {c["id"] for c in rec["changes"]} == {"t_base_cap", "dp_cap"}
