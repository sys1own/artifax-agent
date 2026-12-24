"""Follow-up lifecycle: targeted revisions parse, guard reverts cost no retries, lineage never reaches the writer (zero LLM)."""
from __future__ import annotations

from pathlib import Path

import pytest

from artifax_agent.control.llm_agent import TranslationFailed
from artifax_agent.docs_writer.spec_context import build_spec_evidence_packet
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft,
                                          TaskSpecDelta, TaskSpecDraft)
from artifax_agent.service import ART, DB_NAME
from artifax_agent.service.lifecycle import _revise_lock
from artifax_agent.service.lineage import ParentHeader, lineage_header
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.storage.state_db import StateDB
from artifax_agent.web.revision_scope import revision_guard, targeted_items
from artifax_agent.web.worker import _failure_report
from tests.artifax.web.conftest import sample_task_draft, seed_workspace

PARENT_GOAL = (
    "Design an outdoor electronics enclosure (active heat-transfer area A_ht = 2*pi*R*H + pi*R^2). Design variables: "
    "outer radius R in [0.04, 0.15] m, cylinder height H in [0.10, 0.40] m, wall thickness t in [0.002, 0.008] m. "
    "Constraints: T_s <= 380 K, m <= 6.0 kg, and stiffness ratio t / R >= 0.025.")


def _enclosure() -> TaskSpecDraft:
    var = lambda n, lo, hi: DesignVariableDraft(name=n, unit_expr="m", lo=lo, hi=hi)  # noqa: E731
    con = lambda i, m, c, v, u: ConstraintDraft(constraint_id=i, description=i, metric_port=m, comparator=c,  # noqa: E731
                                                threshold=v, unit_expr=u)
    return TaskSpecDraft(
        task_id="enclosure_v1", physical_regime="Outdoor enclosure.", required_subsystems=("thermal",),
        design_variables=(var("R", 0.04, 0.15), var("H", 0.10, 0.40), var("t", 0.002, 0.008)),
        objectives=(ObjectiveDraft(objective_id="min_m", metric_port="m", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(con("temp_cap", "T_s", "<=", 380.0, "K"), con("mass_cap", "m", "<=", 6.0, "kg"),
                     con("stiffness", "stiffness_ratio", ">=", 0.025, "1")),
        global_constants=(ConstantDraft(name="Q_in", value=120.0, unit_expr="W"),),
    )


@pytest.mark.parametrize("follow_up", [
    "Widen the cylinder height upper bound to H in [0.10, 0.60] m and tighten peak surface temperature to T_s <= 365 K.",
    "Raise the upper bound of H to 0.60 m and tighten peak surface temperature to T_s <= 365 K.",
    "Widen H in [0.10, 0.60] m and lower the peak temperature limit to T_s <= 365 K.",
])
def test_one_letter_variable_first_seen_in_a_formula_is_targeted(follow_up: str) -> None:
    out = targeted_items(_enclosure(), [follow_up], (), PARENT_GOAL)
    assert ("H", "hi") in out.bounds
    assert {name for name, _end in out.bounds} == {"H"}
    assert out.constraints == {"temp_cap"} and not out.constants and not out.objectives


def test_guard_revert_stops_without_retries(tmp_path: Path) -> None:
    parent = draft_to_task_spec(sample_task_draft(), "Design a two-layer cryogenic insulation wall.")
    calls: list[str | None] = []

    class Agent:
        def revise_lock(self, _spec, _directive, _inventory, *, validate):
            delta = TaskSpecDelta(set_design_variables=(
                DesignVariableDraft(name="d_2", unit_expr="m", lo=0.01, hi=0.25),))
            calls.append(validate(delta))
            return delta

    with pytest.raises(ConfigError) as err:
        _revise_lock(tmp_path, None, "run", Agent(), "Please stretch the second one out to 0.25.",
                     parent.model_dump(mode="json"), "STANDARD", "STANDARD_PHYSICS", None,
                     revision_guard("Design a two-layer cryogenic insulation wall."))
    assert err.value.code == "REVISION_CHANGE_UNCLEAR" and "d_2" in err.value.message
    assert calls == []          # raised from inside the first validation: the model is never asked to try again


def test_child_directive_reaches_the_writer_without_the_parent_verdict(tmp_path: Path) -> None:
    ws = seed_workspace(tmp_path / "child")
    header = ParentHeader(project_id="p-1", task_id="t", task_lock_blake3="a" * 64, run_id="run_x",
                          terminal_verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", epistemic_scope="STANDARD_PHYSICS",
                          run_manifest_blake3="b" * 64)
    goal = lineage_header(header, "c" * 64) + "\nRelax the minimum load power to P_L >= 800 W."
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        row = db.query_one("SELECT task_spec_json FROM runs")
        task = draft_to_task_spec(sample_task_draft(), goal)
        assert row is not None
        with db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET task_spec_json=?", (task.model_dump_json(),))
        db.checkpoint()
    finally:
        db.close()
    packet = build_spec_evidence_packet(ws)
    assert packet.goal_text == "Relax the minimum load power to P_L >= 800 W."


def test_lock_rejection_is_a_complete_plain_sentence() -> None:
    error = ("LOCK_NUMERIC_FIDELITY: the draft drops H in [0.1, 0.6] m. " + "The lock binds another range. " * 40)
    code, message, kind = _failure_report(TranslationFailed("INIT_LOCK", error), unlocked=True)
    assert kind == "rejected" and code == "INIT_LOCK_REJECTED"
    assert message.startswith("No design run was started") and message.endswith(".") and len(message) <= 600
    assert "TranslationFailed" not in message
    assert _failure_report(RuntimeError("boom"), unlocked=True)[2] == "crashed"
