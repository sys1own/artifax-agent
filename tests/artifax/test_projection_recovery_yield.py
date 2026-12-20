"""Permanent zero-token regressions for Mode-B projection yield, decomposition recovery, and Mode-A budget hygiene."""
from __future__ import annotations

import pytest

from artifax_agent.control import llm_agent
from artifax_agent.control.form_projection import diagnostic_fields, preflight_form, render_repair_feedback
from artifax_agent.control.llm_agent import MODE_A_FALLBACK_MAX_TOKENS, TranslationFailed
from artifax_agent.control.loop_recovery import LoopController, RecoveryPlan
from tests.artifax.test_v17_mode_b_projection_and_mode_a_fallback import (
    SWEEP,
    _cycle,
    _fake_agent,
    _provider_agent,
)
from artifax_agent.control.form_projection import FormDiagnostic


def _dimensionally_bad_sweep() -> dict:
    return {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "dimensionally inconsistent derived quantity",
        "quantifier": "forall_domain",
        "parameters": [],
        "searched": [{"name": "x", "unit": "m", "low": "0.1", "high": "1.0"}],
        "formulas": [{"name": "y", "unit": "s", "expr": "x+1"}],
        "extrema": [],
        "conditions": [{"lhs": "y", "op": "<=", "rhs": "2"}],
        "claim_unit": "s",
        "source_quote": "For every x in [0.1, 1.0] m, y <= 2 s",
    }


def test_dimensional_rejection_carries_source_field_expression_and_actionable_hint() -> None:
    problem = preflight_form(_dimensionally_bad_sweep(), target_id=SWEEP, deep=True)
    fields = diagnostic_fields(problem)
    assert fields["code"] == "E_DIMENSIONAL_MISMATCH"
    assert fields["field"] == "formulas[0].expr"
    assert fields["expression"] == "x+1"
    assert "cannot add quantities of dimension m" in fields["hint"]
    feedback = render_repair_feedback(problem)
    assert "OFFENDING FIELD: formulas[0].expr" in feedback
    assert "OFFENDING EXPRESSION: x+1" in feedback
    assert "every operand of + or - must have the same SI unit" in feedback


def test_decomposition_recovery_steers_atomic_layer0_then_layer1_and_nonsticky_mode_b() -> None:
    plan = RecoveryPlan(
        rung=2,
        pivot="DECOMPOSE",
        bottleneck_id="B1:thermal_limit",
        focus_bottleneck_id=None,
        failure_class="PROPOSAL_UNTRANSLATABLE",
        detail="E_DIMENSIONAL_MISMATCH formulas[0].expr",
        signal="FAILURE_CLASS",
        created_cycle=5,
    )
    text = LoopController.render(plan, bound_symbols={"constants": ["rho"], "design_variables": ["x"], "outputs": []})
    assert "atomic closed-form" in text
    assert "Layer-0 component" in text and "Layer-1 component" in text
    assert "MODE_B_STRUCTURED first" in text
    assert "Mode A is never sticky" in text


def test_new_cycle_attempts_mode_b_before_any_mode_a_fallback(tmp_path, monkeypatch) -> None:
    brief = "For every x in the stated box the derived quantity remains below the stated safe bound."
    agent, _events, projection_calls = _provider_agent(tmp_path, monkeypatch, lambda n: brief + f" case {n}")
    modes = [_cycle(agent, n) for n in range(1, 4)]
    assert modes[:2] == ["FAILED", "MODE_A_NL"]
    assert set(projection_calls) == {1, 2, 3}, "cycle 3 must retry zero-token Mode B before considering Mode A again"


def test_projection_repairs_preserve_mode_a_token_reserve_without_relaxing_caps(monkeypatch) -> None:
    room = [MODE_A_FALLBACK_MAX_TOKENS + 4_000]
    agent, events, prompts = _fake_agent(
        monkeypatch,
        [FormDiagnostic("bad A", code="E_SCHEMA"), FormDiagnostic("bad B", code="E_SCHEMA"), FormDiagnostic("bad C", code="E_SCHEMA")],
        headroom=room,
    )
    with pytest.raises(TranslationFailed):
        agent.project_target_form(
            "conclusion", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=9,
            reserve_tokens=MODE_A_FALLBACK_MAX_TOKENS,
        )
    assert len(prompts) == 2, "the third retry is not allowed to eat the isolated Mode-A reserve"
    rejections = [p for k, p in events if k == "TARGET_FORM_PREFLIGHT_REJECTED"]
    assert [r["final"] for r in rejections] == [False, True]
    assert any(k == "TARGET_FORM_REPAIR_STOPPED" for k, _ in events)
    assert llm_agent.MODE_A_FALLBACK_MAX_TOKENS == 45_000


def test_mode_a_brief_translation_demands_one_atomic_closed_form_claim() -> None:
    from artifax_agent.control.llm_agent import NL_BRIEF_ATOMIC_GUIDANCE, OuterLLMAgent
    from artifax_agent.schemas.llm_io import HypothesisProposal, NlBriefOut

    captured: dict = {}

    def _translate(step, source_text, model, inventory, *, cycle_id, **kw):
        captured.update(kw)
        return NlBriefOut(nl_hypothesis_brief="For every x in [0.1, 1.0] m, x <= 1.0 m by the locked input box.")

    agent = OuterLLMAgent.__new__(OuterLLMAgent)
    agent._emit = lambda kind, payload: None
    agent.mode_a_attempts = {}
    agent.mode_a_cooldown = {}
    agent.governor = None
    agent._cycle_headroom = lambda cycle_id: 100_000
    agent.translate = _translate
    proposal = HypothesisProposal(target_subsystem="thermal", candidate_component_id="thermal_c1",
                                  hypothesis_intent="NEW_SUBSYSTEM_MODEL", falsum_mode="MODE_B_STRUCTURED",
                                  falsum_target_id=SWEEP, addresses_bottleneck_id="B1:thermal",
                                  engineering_rationale="Immediate closed-form bottleneck relation.")
    out = agent._mode_a_fallback(proposal, "reasoning", {}, "key", 7)
    assert out is not None
    assert captured.get("guidance") == NL_BRIEF_ATOMIC_GUIDANCE
    assert "ONE atomic closed-form physical claim" in captured["guidance"]
    assert "Do not fold a multi-step derivation" in captured["guidance"]


def test_undefined_symbol_rejection_carries_exact_valid_symbol_inventory() -> None:
    form = {
        "schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "x",
        "quantifier": "forall_domain", "parameters": [{"name": "rho", "unit": "kg/m^3", "value": "800"}],
        "searched": [{"name": "x", "unit": "m", "low": "0.1", "high": "1.0"}],
        "formulas": [{"name": "y", "unit": "m", "expr": "x+z"}], "extrema": [],
        "conditions": [{"lhs": "y", "op": "<=", "rhs": "2"}], "claim_unit": "m",
        "source_quote": "For every x in [0.1, 1.0] m, y <= 2 m",
    }
    binding = {"locked_constants": {"rho": (800.0, "kg/m^3")}, "design_variables": ["x"], "active_ports": []}
    problem = preflight_form(form, target_id=SWEEP, deep=True, binding=binding)
    fields = diagnostic_fields(problem)
    assert fields["code"] == "E_UNDEFINED_SYMBOL"
    assert "Valid symbols: locked constants ['rho']; design variables ['x']" in fields["hint"]
    assert "form parameters ['rho']; searched inputs ['x']; formulas ['y']" in fields["hint"]
