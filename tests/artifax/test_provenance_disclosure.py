"""What the user did not state is recorded at lock time (CLI and Web share the path) and disclosed: constants, ranges,
laws, equalities, revision text, escalation reasons and the technology specification. Zero network, zero LLM."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
from artifax_agent.control.llm_agent import OuterLLMAgent
from artifax_agent.docs_writer.dossier import read_assumed_values
from artifax_agent.docs_writer.spec_context import SpecComponent, SpecEvidencePacket
from artifax_agent.docs_writer.tech_spec import _leak_findings, build_messages, render_fallback_body, verify_tech_spec
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft,
                                          TaskSpecDraft)
from artifax_agent.schemas.task_spec import (DesignVariableSpec, GoverningEquationSpec, ObjectiveSpec,
                                             SystemConstraintSpec)
from artifax_agent.service.assumptions import lock_provenance, unspecified_named_parts, write_lock_provenance
from artifax_agent.service.lifecycle import start_run
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.service.revision import refresh_revision
from tests.artifax.helpers import MOCK_PRICING
from tests.artifax.synth import q7
from tests.artifax.test_v16_widened_recertification_and_pinned_infeasibility import _NoCallAgent, _init_ws

SHUNT_GOAL = ("Optimize a MAR-312X thermal shunt configuration under the sealed SHBT pack to maximize heat-rejection "
              "margin.")


def _shunt_draft() -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="shunt", physical_regime="1D conduction", required_subsystems=("shunt",),
        design_variables=(DesignVariableDraft(name="A", unit_expr="m^2", lo=1e-4, hi=1e-2),),
        objectives=(ObjectiveDraft(objective_id="margin", metric_port="P_margin", direction="MAXIMIZE", unit_expr="W"),),
        constraints=(ConstraintDraft(constraint_id="t_cap", description="cap", metric_port="T_shunt", comparator="<=",
                                     threshold=300.0, unit_expr="K"),),
        global_constants=(ConstantDraft(name="k_MAR312X", value=401.0, unit_expr="W/(m*K)"),
                          ConstantDraft(name="g0", value=9.80665, unit_expr="m/s^2")))


def test_every_number_nobody_stated_is_marked_at_lock_time(tmp_path):
    task = draft_to_task_spec(_shunt_draft(), SHUNT_GOAL)
    record = lock_provenance(tmp_path, task, SHUNT_GOAL)
    assert {c["name"]: c["source"] for c in record["constants"]} == {"k_MAR312X": "assumed", "g0": "universal"}
    assert {(b["lo_source"], b["hi_source"]) for b in record["bounds"]} == {("assumed", "assumed")}
    assert record["constraints"][0]["source"] == "assumed"
    write_lock_provenance(tmp_path, record)
    shown = read_assumed_values(tmp_path)
    assert any("k_MAR312X = 401" in x for x in shown) and any(x.startswith("range A") for x in shown)
    assert not any("g0" in x for x in shown)
    assert lock_provenance(tmp_path, task, SHUNT_GOAL) is None          # a record already there is never overwritten


@pytest.mark.parametrize("goal,refused", [
    (SHUNT_GOAL, True),
    (SHUNT_GOAL + " Use typical representative values where none are given.", False),
    (SHUNT_GOAL + " Its thermal conductivity is 401 W/(m*K).", False),
    ("Design a thermal shunt.", False),
])
def test_a_named_part_is_never_given_invented_properties_silently(tmp_path, goal, refused):
    record = lock_provenance(tmp_path, draft_to_task_spec(_shunt_draft(), goal), goal)
    named, invented = unspecified_named_parts(record, goal, pack=True)
    assert bool(named) is refused
    if refused:
        assert named == ["MAR-312X"] and any("k_MAR312X" in x for x in invented)


class _LockedStop(Exception):
    pass


def _start(ws: Path, goal: str, monkeypatch) -> None:
    monkeypatch.setattr(OuterLLMAgent, "init_lock", lambda self, *a, **k: _shunt_draft())

    def assembler(*a, **k):
        raise _LockedStop

    start_run(ws, goal=goal, limits=BudgetLimits(max_cost_usd=1.0), pricing=MOCK_PRICING, provider="openai", reasoning_model="mock-pro",
              fast_model="mock-flash", assembler=assembler)


def test_a_cli_run_records_provenance_before_anything_runs(tmp_path, monkeypatch):
    with pytest.raises(_LockedStop):
        _start(tmp_path / "ws", "Design a thermal shunt.", monkeypatch)
    assert any("k_MAR312X" in x for x in read_assumed_values(tmp_path / "ws"))


def test_a_cli_run_naming_an_unknown_part_is_refused_before_the_seal(tmp_path, monkeypatch):
    with pytest.raises(ConfigError) as refused:
        _start(tmp_path / "ws", SHUNT_GOAL, monkeypatch)
    assert refused.value.code == "NAMED_PART_PROPERTIES_UNKNOWN" and "MAR-312X" in refused.value.message
    assert not (tmp_path / "ws" / ".artifax" / "web" / "provenance.json").exists()


@pytest.mark.parametrize("text,sides", [
    ("continuous propellant mass flow m_dot = 0 kg/s and thrust", {">=", "<="}),
    ("mass flow m_dot >= 0 kg/s", {">="}),
])
def test_a_stated_equality_is_locked_from_both_sides(text, sides):
    draft = _shunt_draft().model_copy(update={"constraints": (ConstraintDraft(
        constraint_id="no_propellant", description="no propellant", metric_port="m_dot", comparator=">=", threshold=0.0,
        unit_expr="kg/s"),)})
    task = draft_to_task_spec(draft, text)
    assert {k.comparator for k in task.constraints if k.metric_port == "m_dot"} == sides


def test_a_revision_does_not_keep_the_parents_stale_text_or_mirrored_limit():
    parent = TaskSpecDraft(
        task_id="rod", physical_regime="the rod is infeasible: mass is capped at 2.0 kg", required_subsystems=("rod",),
        design_variables=(DesignVariableDraft(name="r", unit_expr="m", lo=0.005, hi=0.015),),
        objectives=(ObjectiveDraft(objective_id="mass", metric_port="m", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(ConstraintDraft(constraint_id="m_cap", description="cap", metric_port="m", comparator="<=",
                                     threshold=2.0, unit_expr="kg"),),
        global_constants=(ConstantDraft(name="m_max", value=2.0, unit_expr="kg"),
                          ConstantDraft(name="L", value=2.0, unit_expr="m")))
    child = parent.model_copy(update={"constraints": (parent.constraints[0].model_copy(update={"threshold": 25.0}),)})
    fresh = refresh_revision(parent, child)
    assert "infeasible" not in fresh.physical_regime and "m <= 25 kg" in fresh.physical_regime
    assert [c.name for c in fresh.global_constants] == ["L"]        # same number, other unit: not a mirror
    assert refresh_revision(parent, parent) is parent


def _thrust_task():
    n7, w7 = q7("N"), q7("W")
    return lock_task_spec(
        task_id="hover", raw_goal_text="hover", physical_regime="0D", required_subsystems=("actuator",),
        global_constants={"c": (299792458.0, "m/s", q7("m/s"))}, physics_profile="AUTO_FRONTIER",
        design_variables=(DesignVariableSpec(name="P_in", unit_expr="W", si_dim_q7=w7, lo=100.0, hi=5000.0),),
        objectives=(ObjectiveSpec(objective_id="thrust", metric_port="F_thrust", direction="MAXIMIZE", unit_expr="N",
                                  hypervolume_ref=0.0),),
        constraints=(SystemConstraintSpec(constraint_id="hover", description="hover", metric_port="F_thrust",
                                          comparator=">=", threshold=100.0, unit_expr="N", si_dim_q7=n7),),
        governing_equations=(GoverningEquationSpec(equation_id="photon", lhs_expr="F_thrust", rhs_expr="P_in/c",
                                                   unit_expr="N", si_dim_q7=n7),))


@pytest.mark.parametrize("source,code", [("assumed", "LOCKED_ASSUMED_PREMISE"), ("user", "TASKSPEC_LOCK_CONTRADICTION")])
def test_escalation_skip_says_who_stated_the_conflicting_premise(tmp_path, sim_target_dir, source, code):
    task = _thrust_task()
    ws = tmp_path / "ws"
    db, _, gov = _init_ws(ws, task, "run_m2", BudgetLimits(max_cycles=6, max_cost_usd=1.0))
    (ws / ".artifax" / "web").mkdir(parents=True)
    (ws / ".artifax" / "web" / "provenance.json").write_text(
        json.dumps({"laws": [{"symbol": "F_thrust", "text": "F_thrust = P_in/c", "source": source}]}), encoding="utf-8")
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_m2", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    assert fsm._check_infeasibility(None, force=True)
    fsm.record = CycleRecord(cycle_id=1, started_utc="t")
    fsm.ctx["cycle_progress"] = False
    verdict = fsm._evaluate()
    assert fsm.ctx["terminal_reason"].startswith(code)
    expected = "CONDITIONAL_INFEASIBILITY_CERTIFIED" if source == "assumed" else "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    assert verdict == expected
    db.close()


def _packet(**kw) -> SpecEvidencePacket:
    base = dict(task_id="t", verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED", verdict_class="INFEASIBLE",
                governing_equations=[{"id": "photon", "equation": "F = P/c", "unit": "N"}])
    return SpecEvidencePacket(**{**base, **kw})


def _spec(sentence: str) -> str:
    return (f"## 1. Executive Summary\nThe specification is infeasible. {sentence}\n\n## 2. Locked Requirements\nNone.\n\n"
            "## 5. Verification Provenance\nSealed.\n")


@pytest.mark.parametrize("sentence,violation", [
    ("The deflection lever is roughly 120 % of the bound lever per unit.", "UNVERIFIED_RATIO"),
    ("The certified equation gives the thrust.", "without a vault receipt"),
    ("The relation photon was certified.", "without a vault receipt"),
    ("The relation photon is a locked input, not certified.", None),
])
def test_grounding_refuses_derived_ratios_and_uncertified_certification(sentence, violation):
    found = verify_tech_spec(_spec(sentence), _packet()).violations
    if violation is None:
        assert not any("receipt" in v or "UNVERIFIED_RATIO" in v for v in found)
    else:
        assert any(violation in v for v in found)


def test_a_receipted_component_may_be_called_certified():
    component = SpecComponent(id="c", subsystem="s", tier=1, kind="ALGEBRAIC_MAP", equations=["F = P/c"], inputs=[],
                              outputs=[{"name": "F", "unit": "N"}], vault_run_id="run", manifest_blake3_16="0" * 16)
    found = verify_tech_spec(_spec("The certified component gives the thrust."), _packet(components=[component]))
    assert not any("receipt" in v for v in found.violations)


def test_prompt_rules_apply_only_when_their_condition_holds():
    shbt = dict(is_conditional_shbt=True, epistemic_scope="CONDITIONAL_SHBT_MODEL")
    plain = build_messages(_packet(**shbt, termination_reason="sealed certificate"))[0]["content"]
    assert "minimal core" not in plain
    named = build_messages(_packet(**shbt, termination_reason="no SHBT pack law or pack constant appears"))[0]["content"]
    assert "minimal core" in named


def test_a_conditional_infeasibility_is_stated_as_conditional():
    packet = _packet(verdict="CONDITIONAL_INFEASIBILITY_CERTIFIED",
                     infeasibility={"assumed_premises": ["law F = P/c"], "method": "Z3"})
    assert any("conditional" in v for v in verify_tech_spec(_spec(""), packet).violations)
    body = render_fallback_body(packet)
    assert "only if" in body and "law F = P/c" in body
    assert not any("conditional" in v for v in verify_tech_spec(body, packet).violations)


def test_a_hyphenated_word_is_not_a_leaked_key_and_a_key_still_is():
    assert "SECRET_LEAK" not in _leak_findings("the proof is task-specification-only and risk-averse", None)
    assert "SECRET_LEAK" in _leak_findings("key sk-abcdefghij0123456789ABCDEF here", None)
    assert "SECRET_LEAK" in _leak_findings("keysk-abcdefghij0123456789ABCDEF here", None)
