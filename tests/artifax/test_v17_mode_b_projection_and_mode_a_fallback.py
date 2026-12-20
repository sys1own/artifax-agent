"""v1.7 Fixes 2-4: Mode B projection feedback, deterministic Mode A fallback with budget headroom, composition steering,
clean stall telemetry and the final-attempt log text (zero tokens, zero network)."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from artifax_agent.control import llm_agent
from artifax_agent.control.cycle_brief import block_b
from artifax_agent.control.form_projection import FormDiagnostic, form_guidance, preflight_form, render_repair_feedback
from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
from artifax_agent.control.llm_agent import MODE_A_MAX_PER_BOTTLENECK, OuterLLMAgent, TierConfig, TranslationFailed
from artifax_agent.control.termination import TerminationState, evaluate_termination, stall_breakdown_text
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.web.log_projector import ProjectorContext, project_event, translation_failure_reason
from tests.artifax.helpers import MOCK_PRICING, MockProvider, make_governor

SWEEP = "PARAM_SWEEP_UNIVERSAL"


def _hollow_form(t_lo: str, t_hi: str, *, factored: bool, bound: str = "1e12") -> dict:
    """Bending stress of a hollow rectangular section: a 4-variable cubic rational expression."""
    formulas = ([{"name": "X", "unit": "1", "expr": "(1-2*tw)*(1-2*th)^3"},
                 {"name": "I", "unit": "m^4", "expr": "b*h^3*(1-X)/12"},
                 {"name": "sigma", "unit": "Pa", "expr": "(F*L*h/2)/I"}] if factored else
                [{"name": "b_in", "unit": "m", "expr": "b*(1-2*tw)"}, {"name": "h_in", "unit": "m", "expr": "h*(1-2*th)"},
                 {"name": "I", "unit": "m^4", "expr": "(b*h^3 - b_in*h_in^3)/12"},
                 {"name": "sigma", "unit": "Pa", "expr": "(F*L*h/2)/I"}])
    return {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "hollow section stress",
            "quantifier": "forall_domain",
            "parameters": [{"name": "F", "unit": "N", "value": "800"}, {"name": "L", "unit": "m", "value": "2.0"}],
            "searched": [{"name": "b", "unit": "m", "low": "0.03", "high": "0.1"}, {"name": "h", "unit": "m", "low": "0.04", "high": "0.14"},
                         {"name": "tw", "unit": "1", "low": t_lo, "high": t_hi}, {"name": "th", "unit": "1", "low": t_lo, "high": t_hi}],
            "formulas": formulas, "extrema": [], "conditions": [{"lhs": "sigma", "op": "<=", "rhs": bound}], "claim_unit": "Pa",
            "source_quote": f"For every b in [0.03, 0.1] m, h in [0.04, 0.14] m, tw in [{t_lo}, {t_hi}], th in [{t_lo}, {t_hi}], "
                            f"sigma <= {bound} Pa"}


# ------------------------------------------------------------- Fix 2: multi-variable rational projection + structured error
def test_unfactored_cubic_rational_denominator_is_diagnosed_with_the_offending_entry_and_a_factoring_repair() -> None:
    diag = preflight_form(_hollow_form("0.05", "0.4", factored=False), target_id=SWEEP, deep=True)
    assert isinstance(diag, FormDiagnostic) and diag.code == "DERIVED_DOMAIN_UNBOUNDED"
    assert diag.diagnosis == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"
    assert diag.field == "formulas[3].expr" and diag.expression == "(F*L*h/2)/I"
    assert "I = (b*h^3 - b_in*h_in^3)/12" in diag, "the denominator chain behind the quotient is named"
    assert "INTERVAL_DEPENDENCY_OVERAPPROXIMATION" in diag and "sampled min" in diag and "SUM of strictly positive terms" in diag
    fb = render_repair_feedback(diag)
    assert "ERROR CODE: DERIVED_DOMAIN_UNBOUNDED" in fb and "OFFENDING FIELD: formulas[3].expr" in fb
    assert "OFFENDING EXPRESSION: (F*L*h/2)/I" in fb and str(diag) in fb, "the verifier text is carried whole, not cut"


def test_the_factored_form_with_a_positive_wall_floor_compiles_and_a_closed_ratio_box_is_still_refused() -> None:
    assert preflight_form(_hollow_form("0.05", "0.4", factored=True), target_id=SWEEP, deep=True) is None
    closed = preflight_form(_hollow_form("0", "0.5", factored=True), target_id=SWEEP, deep=True)
    assert closed is not None and closed.code == "DERIVED_DOMAIN_UNBOUNDED", "a pole inside the box is never papered over"


def test_projection_guidance_teaches_factoring_and_one_quantity_per_formula() -> None:
    g = form_guidance(SWEEP)
    assert "INDEPENDENTLY" in g and "manifestly positive sums" in g and "One quantity per `formulas` entry" in g
    assert "Factor correlated denominator subtractions A(x) - B(x)" in llm_agent.hypothesis_guidance({})
    assert len(g) < 2900


def _fake_agent(monkeypatch, responses, *, headroom=None, tokens=(1000, 500)):
    events: list[tuple[str, dict]] = []
    prompts: list[str] = []

    class _Agent(OuterLLMAgent):
        def __init__(self) -> None:
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="f")
            self.governor = SimpleNamespace(cycle_headroom_tokens=lambda cid: headroom[0]) if headroom is not None else None
            self.projection_failures, self.mode_a_attempts, self.projection_memory = {}, {}, {}

        def _emit(self, kind, payload):
            events.append((kind, dict(payload)))

        def _structured(self, **kw):
            prompts.append(kw["messages"][-1]["content"])
            if headroom is not None:
                headroom[0] -= sum(tokens)
            return SimpleNamespace(ok=True, parsed={"schema_version": "x"}, error="", input_tokens=tokens[0],
                                   output_tokens=tokens[1], tier_used="fast")

    seq = iter(responses)
    monkeypatch.setattr(llm_agent, "preflight_form", lambda form, **kw: next(seq))
    return _Agent(), events, prompts


def test_local_retry_prompt_carries_the_exact_structured_error_not_a_truncated_string(monkeypatch) -> None:
    bad = preflight_form(_hollow_form("0.05", "0.4", factored=False), target_id=SWEEP, deep=True)
    agent, events, prompts = _fake_agent(monkeypatch, [bad, None])
    form = agent.project_target_form("conclusion", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=3)
    assert form["schema_version"] == "x" and len(prompts) == 2
    assert "IT FAILED THE VERIFIER DRY COMPILE" not in prompts[0]
    for needle in ("ERROR CODE: DERIVED_DOMAIN_UNBOUNDED", "OFFENDING FIELD: formulas[3].expr", "OFFENDING EXPRESSION: (F*L*h/2)/I",
                   "I = (b*h^3 - b_in*h_in^3)/12", "YOUR PREVIOUS ATTEMPT"):
        assert needle in prompts[1], needle
    rej = next(p for k, p in events if k == "TARGET_FORM_PREFLIGHT_REJECTED")
    assert rej["code"] == "DERIVED_DOMAIN_UNBOUNDED" and rej["field"] == "formulas[3].expr" and rej["final"] is False


def test_exhausted_projection_raises_a_bounded_fingerprint_and_the_next_cycle_is_told_not_to_repeat_it(monkeypatch) -> None:
    bad = preflight_form(_hollow_form("0.05", "0.4", factored=False), target_id=SWEEP, deep=True)
    # four different texts of the same defect: the repair loop spends all attempts
    agent, events, prompts = _fake_agent(monkeypatch, [FormDiagnostic(f"{bad} #{i}", code=bad.code, field=bad.field,
                                                                      expression=bad.expression, diagnosis=bad.diagnosis)
                                                        for i in range(4)])
    with pytest.raises(TranslationFailed) as ei:
        agent.project_target_form("conclusion", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=3)
    fp = ei.value.fingerprint
    assert fp == ("DERIVED_DOMAIN_UNBOUNDED INTERVAL_DEPENDENCY_OVERAPPROXIMATION "
                  "formulas[3].expr=(F*L*h/2)/I") and len(fp) <= 170
    assert ei.value.code == "DERIVED_DOMAIN_UNBOUNDED"
    failed = next(p for k, p in events if k == "TRANSLATION_FAILED")
    assert failed["error_code"] == "DERIVED_DOMAIN_UNBOUNDED" and failed["error_class"] == "VERIFIER_PREFLIGHT"
    agent2, _e2, prompts2 = _fake_agent(monkeypatch, [None])
    agent2.project_target_form("conclusion", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=4, avoid=(fp,))
    assert "INVALID PATTERNS ALREADY REJECTED IN EARLIER CYCLES" in prompts2[0] and fp in prompts2[0]


def test_projection_schema_failure_has_an_empty_diagnosis_payload(monkeypatch) -> None:
    agent, events, _prompts = _fake_agent(monkeypatch, [])
    agent._structured = lambda **_kwargs: SimpleNamespace(ok=False, parsed=None, error="invalid response",
                                                          input_tokens=10, output_tokens=1, tier_used="fast")
    with pytest.raises(TranslationFailed) as ei:
        agent.project_target_form("conclusion", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=4)
    assert ei.value.code == "E_SCHEMA"
    assert ei.value.diagnostic_payload["error_class"] == "SCHEMA"
    assert ei.value.diagnostic_payload["diagnosis"] == ""
    assert any(kind == "TRANSLATION_FAILED" for kind, _payload in events)


def test_fsm_stores_the_failure_fingerprint_in_the_rejection_memory_bounded_and_deduplicated() -> None:
    fsm = SimpleNamespace(cycle_id=7, ctx={}, _CODE_RE=ArtifaxFSM._CODE_RE)
    fp = "DERIVED_DOMAIN_UNBOUNDED INTERVAL_DEPENDENCY_OVERAPPROXIMATION formulas[3].expr=(F*L*h/2)/I"
    for _ in range(3):
        ArtifaxFSM._remember(fsm, "PROPOSAL_UNTRANSLATABLE", f"PROJECT_TARGET_FORM [{fp}]")
    mem = fsm.ctx["rejection_memory"]
    assert len(mem) == 1 and "DERIVED_DOMAIN_UNBOUNDED" in mem[0]
    assert "INTERVAL_DEPENDENCY_OVERAPPROXIMATION" in mem[0] and "formulas[3].expr" in mem[0]
    assert "DENOMINATOR_POLE" in ArtifaxFSM._CODE_RE.findall("DERIVED_DOMAIN_UNBOUNDED DENOMINATOR_POLE")
    assert len(mem[0].split(": ", 1)[1]) <= 260


# ------------------------------------------------------------ Fix 3: deterministic Mode A fallback + budget headroom
def _provider_agent(tmp_path, monkeypatch, briefs, *, limits=None):
    for k in ("HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    counter = {"cycle": 0}
    proj_calls: list[int] = []

    def responder(body):
        if body["model"] == "mock-pro":
            return "sigma = F*L*h/2/I with I = b*h^3*(1-X)/12; claim: sigma <= 1e9 Pa on the whole box."
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        if "TARGET SCHEMA HypothesisProposal" in user:
            counter["cycle"] += 1
            n = counter["cycle"]
            return json.dumps({"target_subsystem": f"section_{n}", "candidate_component_id": f"stress_map_{n}",   # renamed every cycle
                               "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "falsum_mode": "MODE_B_STRUCTURED",
                               "falsum_target_id": SWEEP, "addresses_bottleneck_id": "B1:stress_limit",
                               "engineering_rationale": "r"})
        if "TARGET SCHEMA NlBriefOut" in user:
            return json.dumps({"nl_hypothesis_brief": briefs(counter["cycle"])})
        proj_calls.append(counter["cycle"])
        return json.dumps({"schema_version": "invar.form.sweep.v1"})           # never dry-compiles

    MockProvider(responder).install(monkeypatch)
    gov = make_governor(tmp_path, limits or BudgetLimits(max_cost_usd=5.0, max_cycles=20), pricing=MOCK_PRICING)
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES ('run_test', ?, '{}', '{}', 'INIT', 'x', 'x')", ("0" * 64,))
    events: list[tuple[str, dict]] = []
    agent = OuterLLMAgent(TierConfig(provider="openai", reasoning_model="mock-pro", fast_model="mock-flash", api_key="sk-test"),
                          gov, diagnostics=lambda k, p: events.append((k, p)))
    return agent, events, proj_calls


INV = {"bottleneck_ids": ["B1:stress_limit"], "design_variables": {}, "locked_constants": []}


def _cycle(agent, n):
    try:
        return agent.propose_hypothesis("brief", INV, cycle_id=n).falsum_mode
    except TranslationFailed:
        return "FAILED"


def test_mode_a_fallback_is_per_cycle_after_projection_failures_when_subsystem_tag_changes(tmp_path, monkeypatch) -> None:
    long = "Claim {n}: for every b in [0.03, 0.1] m the hollow section stress sigma = F*L*h/2/I stays below 1e9 Pa."
    agent, events, proj_calls = _provider_agent(tmp_path, monkeypatch, lambda n: long.format(n=n))
    modes = [_cycle(agent, n) for n in range(1, 7)]
    assert modes[:2] == ["FAILED", "MODE_A_NL"]
    assert modes[1:1 + MODE_A_MAX_PER_BOTTLENECK] == ["MODE_A_NL"] * MODE_A_MAX_PER_BOTTLENECK
    assert modes[1 + MODE_A_MAX_PER_BOTTLENECK:] and set(modes[1 + MODE_A_MAX_PER_BOTTLENECK:]) == {"FAILED"}
    skipped = [p for k, p in events if k == "MODE_A_FALLBACK_SKIPPED"]
    assert skipped and skipped[0]["reason"] == "MAX_ATTEMPTS"
    assert set(proj_calls) == set(range(1, 7)), "every cycle retries Mode B projection before its fallback"


def test_an_identical_mode_a_brief_is_never_spent_twice_on_the_same_bottleneck(tmp_path, monkeypatch) -> None:
    same = "For every b in [0.03, 0.1] m the hollow section stress sigma = F*L*h/2/I stays below 1e9 Pa on the whole box."
    agent, events, _p = _provider_agent(tmp_path, monkeypatch, lambda n: same)
    modes = [_cycle(agent, n) for n in range(1, 5)]
    assert modes == ["FAILED", "MODE_A_NL", "FAILED", "FAILED"]
    assert [p["reason"] for k, p in events if k == "MODE_A_FALLBACK_SKIPPED"] == ["DUPLICATE_BRIEF", "DUPLICATE_BRIEF"]


def test_escalation_state_round_trips_projection_failures_and_mode_a_cooldown(tmp_path, monkeypatch) -> None:
    long = "Claim {n}: for every b in [0.03, 0.1] m the hollow section stress sigma = F*L*h/2/I stays below 1e9 Pa."
    agent, events, proj_calls = _provider_agent(tmp_path, monkeypatch, lambda n: long.format(n=n))
    assert _cycle(agent, 1) == "FAILED"
    assert _cycle(agent, 2) == "MODE_A_NL"
    proposal = SimpleNamespace(falsum_target_id=SWEEP, addresses_bottleneck_id="B1:stress_limit",
                               target_subsystem="section")
    agent.cool_down_mode_a(proposal, 2)
    state = json.loads(json.dumps(agent.export_mode_state()))                  # what the FSM persists in its context
    key = f"{SWEEP}:B1:stress_limit"
    assert state["projection_failures"] == {key: 2} and state["projection_memory"]
    assert state["mode_a_attempts"][key] and len(state["mode_a_attempts"][key]) == 1
    assert state["mode_a_cooldown"] == {key: 2 + llm_agent.MODE_A_COOLDOWN_CYCLES}
    fresh = OuterLLMAgent(agent.tiers, agent.governor)
    fresh.load_mode_state(state)
    fresh.diagnostics = lambda kind, payload: events.append((kind, payload))
    assert _cycle(fresh, 3) == "FAILED"
    assert fresh.mode_a_attempts == agent.mode_a_attempts
    assert fresh.mode_a_cooldown == state["mode_a_cooldown"]
    assert set(proj_calls) == {1, 2, 3}
    assert [p["reason"] for k, p in events if k == "MODE_A_FALLBACK_SKIPPED"] == ["COOLDOWN"]
    legacy = dict(state)
    legacy.pop("mode_a_cooldown")
    legacy_agent = OuterLLMAgent(agent.tiers, agent.governor)
    legacy_agent.load_mode_state(legacy)
    assert legacy_agent.mode_a_cooldown == {}


def test_mode_a_token_cap_cooldown_does_not_alternate_or_skip_mode_b_projection(tmp_path, monkeypatch) -> None:
    long = "Claim {n}: for every b in [0.03, 0.1] m the hollow section stress sigma = F*L*h/2/I stays below 1e9 Pa."
    agent, events, proj_calls = _provider_agent(tmp_path, monkeypatch, lambda n: long.format(n=n))
    assert _cycle(agent, 1) == "FAILED"
    assert _cycle(agent, 2) == "MODE_A_NL"
    proposal = SimpleNamespace(falsum_target_id=SWEEP, addresses_bottleneck_id="B1:stress_limit")
    agent.cool_down_mode_a(proposal, 2)
    assert _cycle(agent, 3) == "FAILED"
    assert set(proj_calls) == {1, 2, 3}
    assert [p["reason"] for k, p in events if k == "MODE_A_FALLBACK_SKIPPED"] == ["COOLDOWN"]
    assert sum(len(attempts) for attempts in agent.mode_a_attempts.values()) == 1


def test_successful_mode_b_projection_clears_the_bottleneck_cooldown(tmp_path, monkeypatch) -> None:
    agent, _events, _proj_calls = _provider_agent(tmp_path, monkeypatch, lambda _n: "unused")
    key = f"{SWEEP}:B1:stress_limit"
    agent.mode_a_cooldown[key] = 8
    proposal = SimpleNamespace(
        shbt_law_id=None,
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_B_STRUCTURED",
        falsum_target_id=SWEEP,
        addresses_bottleneck_id="B1:stress_limit",
        structured_target_form={"schema_version": "invar.form.sweep.v1"},
    )
    agent.two_stage = lambda *_args, **_kwargs: (proposal, SimpleNamespace(text="derived law"))
    monkeypatch.setattr(llm_agent, "preflight_form", lambda *_args, **_kwargs: None)
    assert agent.propose_hypothesis("brief", INV, cycle_id=3) is proposal
    assert key not in agent.mode_a_cooldown


def test_mode_a_proposal_without_a_brief_still_projects_its_structured_target_first(monkeypatch) -> None:
    from artifax_agent.schemas.llm_io import HypothesisProposal

    agent, _events, prompts = _fake_agent(monkeypatch, [None])
    proposal = HypothesisProposal(
        target_subsystem="section",
        candidate_component_id="section_model",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_A_NL",
        falsum_target_id=SWEEP,
        addresses_bottleneck_id="B1:stress_limit",
        engineering_rationale="r",
    )
    agent.two_stage = lambda *_args, **_kwargs: (proposal, SimpleNamespace(text="derive the law"))
    projected = agent.propose_hypothesis("brief", INV, cycle_id=1)
    assert prompts and projected.falsum_mode == "MODE_B_STRUCTURED"


def test_translation_failure_precedes_the_same_cycle_mode_a_fallback_event(tmp_path, monkeypatch) -> None:
    long = "Claim {n}: for every b in [0.03, 0.1] m the hollow section stress sigma = F*L*h/2/I stays below 1e9 Pa."
    agent, events, _p = _provider_agent(tmp_path, monkeypatch, lambda n: long.format(n=n))
    assert _cycle(agent, 1) == "FAILED"
    event_start = len(events)
    assert _cycle(agent, 2) == "MODE_A_NL"
    kinds = [kind for kind, _ in events[event_start:]]
    assert kinds.index("TRANSLATION_FAILED") < kinds.index("MODE_B_FALLBACK_MODE_A")


def test_projection_failure_diagnosis_survives_final_error_and_mode_a_fallback(tmp_path, monkeypatch) -> None:
    long = "Claim {n}: for every input in the stated box, the output stays below the stated limit."
    agent, _events, _proj_calls = _provider_agent(tmp_path, monkeypatch, lambda n: long.format(n=n))
    calls = {"count": 0}

    def preflight(_form, **_kwargs):
        index = calls["count"]
        calls["count"] += 1
        if index % 4 == 3:
            return FormDiagnostic(f"dimension failure {index}", code="E_DIMENSIONAL_MISMATCH",
                                  field="formulas[0].expr", expression="A(x)/B(x)")
        return FormDiagnostic(f"interval failure {index}", code="DERIVED_DOMAIN_UNBOUNDED",
                              field="formulas[0].expr", expression="A(x)-B(x)",
                              diagnosis="INTERVAL_DEPENDENCY_OVERAPPROXIMATION")

    monkeypatch.setattr(llm_agent, "preflight_form", preflight)
    assert _cycle(agent, 1) == "FAILED"
    assert agent.last_projection_failure is None
    assert _cycle(agent, 2) == "MODE_A_NL"
    failure = agent.last_projection_failure
    assert isinstance(failure, TranslationFailed)
    assert failure.diagnostic_payload["diagnosis"] == ""
    assert failure.diagnostic_payload["prior_diagnosis"] == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"


def test_fsm_remembers_suppressed_projection_failure_in_the_next_brief(tmp_path) -> None:
    from artifax_agent.control.bottleneck import Bottleneck
    from artifax_agent.schemas.llm_io import HypothesisProposal
    from tests.artifax.test_p3_plateau_and_state_events import _closed_fsm

    fsm = _closed_fsm(tmp_path)
    bottleneck = {"bottleneck_id": "B1:stress_limit", "tier": 1, "score": 100.0,
                  "intent": "NEW_SUBSYSTEM_MODEL", "summary": "open metric", "detail": {}}
    proposal = HypothesisProposal(
        target_subsystem="section_1", candidate_component_id="stress_map_1",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL", falsum_mode="MODE_A_NL", falsum_target_id=SWEEP,
        addresses_bottleneck_id="B1:stress_limit", engineering_rationale="r",
        nl_hypothesis_brief="For every input in the stated box, the output stays below the stated limit.",
    )
    failure = TranslationFailed(
        "PROJECT_TARGET_FORM", "E_DIMENSIONAL_MISMATCH", fingerprint="E_DIMENSIONAL_MISMATCH formulas[3].expr",
        diagnostic_payload={"diagnosis": "", "prior_diagnosis": "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"},
    )

    class FallbackAgent:
        shbt_laws = {}
        last_projection_failure = failure

        @staticmethod
        def propose_hypothesis(*_args, **_kwargs):
            return proposal

    fsm.agent = FallbackAgent()
    fsm.ctx.update(cycle_id=2, bottlenecks=[bottleneck], exclusion_cards=[], rejection_memory=[],
                   recent_inconclusive=[], fingerprints=[], dedup_hits=0)
    fsm.record = CycleRecord(cycle_id=2, started_utc="now", phase="MODELLING")
    fsm._infeasibility_gate = lambda *_args: (False, "")
    assert fsm._propose() == "RUN_FALSUM"
    brief = fsm._brief(fsm.active_ir(), [Bottleneck(**bottleneck)], fsm.record.phase, "")
    assert "MODE_B_PROJECTION_FAILED" in brief.text
    assert "INTERVAL_DEPENDENCY_OVERAPPROXIMATION" in brief.text
    assert "rewrite A(x)-B(x) as a sum of strictly positive terms" in brief.text


def test_mode_a_needs_cycle_headroom_and_projection_retries_stop_early_to_keep_it(monkeypatch) -> None:
    # Leave enough headroom for two repair attempts plus the Mode A reservation, but not a third attempt.
    room = [llm_agent.MODE_A_FALLBACK_MAX_TOKENS + 4_000]
    agent, events, prompts = _fake_agent(monkeypatch, [FormDiagnostic("bad A", code="E_SCHEMA"), FormDiagnostic("bad B", code="E_SCHEMA"),
                                                       FormDiagnostic("bad C", code="E_SCHEMA")], headroom=room)
    with pytest.raises(TranslationFailed):
        agent.project_target_form("c", SWEEP, {"design_variables": [], "locked_constants": []}, cycle_id=9,
                                  reserve_tokens=llm_agent.MODE_A_FALLBACK_MAX_TOKENS)
    assert len(prompts) == 2
    rej = [p for k, p in events if k == "TARGET_FORM_PREFLIGHT_REJECTED"]
    assert [r["final"] for r in rej] == [False, True], "the rejection that ends the loop never promises a retry"
    assert any(k == "TARGET_FORM_REPAIR_STOPPED" for k, _ in events) or rej[-1]["final"]


def test_mode_a_is_deferred_when_the_cycle_cannot_pay_for_it(tmp_path, monkeypatch) -> None:
    agent, events, _p = _provider_agent(tmp_path, monkeypatch, lambda n: "x" * 60,
                                        limits=BudgetLimits(max_cost_usd=5.0, max_cycles=20, max_tokens_per_cycle=25_000))
    assert agent._cycle_headroom(1) == 25_000
    assert _cycle(agent, 1) == "FAILED" and _cycle(agent, 2) == "FAILED"
    skipped = [p for k, p in events if k == "MODE_A_FALLBACK_SKIPPED"]
    assert skipped and skipped[-1]["reason"] == "CYCLE_HEADROOM" and skipped[-1]["needed_tokens"] > skipped[-1]["headroom_tokens"]


def test_mode_a_token_cap_sets_fsm_outcome_and_cools_down_the_bottleneck(tmp_path, monkeypatch) -> None:
    from artifax_agent.control import fsm as fsm_module
    from artifax_agent.schemas.falsum_envelope import FalsumVerdict
    from artifax_agent.schemas.llm_io import HypothesisProposal
    from tests.artifax.test_p3_plateau_and_state_events import _closed_fsm

    fsm = _closed_fsm(tmp_path)
    proposal = HypothesisProposal(
        target_subsystem="section_1",
        candidate_component_id="stress_map_1",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_A_NL",
        falsum_target_id=SWEEP,
        addresses_bottleneck_id="B1:stress_limit",
        engineering_rationale="r",
        nl_hypothesis_brief="For every input in the stated box, the stress stays below the stated limit.",
    )
    fsm.ctx.update(cycle_id=2, proposal=proposal.model_dump(mode="json"), vault_runs=[])
    fsm.record = CycleRecord(cycle_id=2, started_utc="now", outcome="")
    fsm.gov.denied_axis = "tokens_per_falsum_run"
    cooldowns = {}
    calls = []

    class Outcome:
        verdict = FalsumVerdict.INCONCLUSIVE_UNVERIFIED
        reason_code = "BUDGET_CAP_REACHED"
        vault_run_id = "test-vault"
        vault_manifest_blake3 = "a" * 64

        def model_dump(self, mode="python"):
            return {"vault_dir": str(tmp_path)}

    class Agent:
        def cool_down_mode_a(self, p, cycle_id):
            calls.append((p, cycle_id))
            cooldowns["mode_a_cooldown"] = {f"{SWEEP}:B1:stress_limit": cycle_id + llm_agent.MODE_A_COOLDOWN_CYCLES}

        def export_mode_state(self):
            return cooldowns

    fsm.agent = Agent()
    fsm.falsum = SimpleNamespace(invoke=lambda **_kwargs: Outcome())
    monkeypatch.setattr(fsm_module, "build_grounding", lambda *_args, **_kwargs: {})
    assert fsm._run_falsum() == "EVALUATE_TERMINATION"
    assert fsm.record.outcome == "FALSUM_CYCLE_TOKEN_CAP"
    assert calls == [(proposal, 2)]
    assert fsm.ctx["mode_state"] == cooldowns
    assert "on cooldown for this bottleneck" in fsm.ctx["rejection_memory"][-1]


def test_governor_headroom_is_advisory_and_every_cap_stays_enforced(tmp_path) -> None:
    from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort

    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=5.0, max_cycles=5, max_tokens_per_cycle=10_000), pricing=MOCK_PRICING)
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES ('run_test', ?, '{}', '{}', 'INIT', 'x', 'x')", ("0" * 64,))
    assert gov.cycle_headroom_tokens(1) == 10_000
    rid = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-pro", prompt_tokens_est=3000, max_output_tokens=1000)
    assert gov.cycle_headroom_tokens(1) == 6_000 and gov.cycle_headroom_tokens(2) == 10_000
    gov.reconcile(rid, actual_input_tokens=2000, actual_output_tokens=500, status="COMMITTED")
    assert gov.cycle_headroom_tokens(1) == 7_500
    with pytest.raises(BudgetExceededAbort) as ei:
        gov.reserve(scope="FALSUM_MODE_A", cycle_id=1, model_id="mock-flash", prompt_tokens_est=6_000, max_output_tokens=2_000)
    assert ei.value.axis == "tokens_per_cycle"


# ------------------------------------------------------------------------ Fix 4: composition steering, stall, log text
def _ir_with_certified_outputs():
    from artifax_agent.schemas.system_ir import SlotRole

    def port(name, role, lo=None, hi=None):
        return SimpleNamespace(name=name, role=role, unit_expr="m", domain_lo=lo, domain_hi=hi)

    comp = SimpleNamespace(component_id="hollow_cavity_inner_width_map_v2", subsystem_tag="section", fidelity_tier=1,
                           program_kind=SimpleNamespace(value="EXPRESSION"),
                           ports=[port("b_outer", SlotRole.INPUT_PORT, 0.03, 0.1), port("b_inner", SlotRole.OUTPUT_PORT, 0.0015, 0.095)])
    return SimpleNamespace(components=[comp], snapshot_seq=2, model_blake3="a" * 64, execution_plan=[])


def test_block_b_lists_certified_outputs_as_reusable_inputs_with_their_certified_boxes() -> None:
    text = block_b(_ir_with_certified_outputs(), [])
    assert "Reusable certified outputs" in text and "never re-derive" in text
    assert "b_inner m [0.0015, 0.095] (from hollow_cavity_inner_width_map_v2)" in text
    assert "b_outer" not in text.split("Reusable certified outputs")[1], "only OUTPUT ports are offered for reuse"


def test_stall_reason_separates_a_formulation_loop_from_a_physics_dead_end() -> None:
    from artifax_agent.schemas.task_spec import TaskSpec  # noqa: F401  (task only needs stopping_policy)

    task = SimpleNamespace(stopping_policy=SimpleNamespace(optimality_gap_tol=0.01, hv_plateau_window=3, hv_plateau_rel_eps=0.01),
                           objectives=())

    def st(causes):
        return TerminationState(task=task, closure_complete=False, no_progress_streak=5, stall_causes=causes, current_cycle=10)

    verdict, reason = evaluate_termination(st({"PROJECTION_FAILURE": 5}))
    assert verdict == "STALLED_CIRCUIT_BREAKER" and "formulation loop, not a physics dead end" in reason
    verdict, reason = evaluate_termination(st({"PROJECTION_FAILURE": 3, "INCONCLUSIVE_VERIFICATION": 1, "TOKEN_CAP": 1}))
    assert verdict == "STALLED_CIRCUIT_BREAKER" and "3 formulation/projection failure" in reason and "1 inconclusive verification" in reason
    assert "not a physics dead end" not in reason
    assert evaluate_termination(TerminationState(task=task, closure_complete=False, no_progress_streak=4))[0] is None  # hard cap unchanged
    assert stall_breakdown_text({}) == ""


def _texts(frames):
    return [f.data["text"] for f in frames if f.event_type == "log"]


def test_log_says_retrying_only_when_another_attempt_follows() -> None:
    ctx = ProjectorContext(project_id="p-0007", run_id="r")
    base = {"kind": "TARGET_FORM_PREFLIGHT_REJECTED", "cycle": 7, "ts": "2026-12-19T10:00:00Z", "target": "X", "error": "e",
            "max_attempts": 4}
    assert _texts(project_event({**base, "attempt": 2, "final": False}, ctx))[0].endswith("; retrying")
    assert _texts(project_event({**base, "attempt": 2, "final": True}, ctx))[0] == "Verification target rejected locally (no cost)"
    stopped = _texts(project_event({"kind": "TARGET_FORM_REPAIR_STOPPED", "cycle": 7, "ts": "2026-12-19T10:00:01Z"}, ctx))[0]
    assert "keep budget for the fallback" in stopped and "retrying" not in stopped


def test_verifier_rejections_are_not_reported_as_schema_failures() -> None:
    assert translation_failure_reason("ERROR CODE: DERIVED_DOMAIN_UNBOUNDED must be positive") == \
        "the verifier could not bound a formula (a denominator can cross zero)"
    assert translation_failure_reason("E_DIMENSIONAL_MISMATCH: must be Pa") == "a formula's units did not balance"
    assert translation_failure_reason("field required") == "the output did not match the expected schema"
    ctx = ProjectorContext(project_id="p-0008", run_id="r")
    line = _texts(project_event({"kind": "TRANSLATION_FAILED", "cycle": 6, "ts": "2026-12-19T10:00:00Z", "step": "PROJECT_TARGET_FORM",
                                 "error": "DERIVED_DOMAIN_UNBOUNDED"}, ctx))[0]
    assert line == ("Cycle 6 · could not use the verification target: the verifier could not bound a formula "
                    "(a denominator can cross zero); nothing was verified this cycle")
    fallback_line = _texts(project_event({"kind": "TRANSLATION_FAILED", "cycle": 6, "ts": "2026-12-19T10:00:00Z",
                                          "step": "PROJECT_TARGET_FORM", "error": "DERIVED_DOMAIN_UNBOUNDED",
                                          "mode_a_fallback": True}, ctx))[0]
    assert "nothing was verified this cycle" not in fallback_line
    skipped = _texts(project_event({"kind": "MODE_A_FALLBACK_SKIPPED", "cycle": 8, "ts": "2026-12-19T10:00:02Z",
                                    "reason": "DUPLICATE_BRIEF"}, ctx))[0]
    assert "already tried" in skipped
    cooldown = _texts(project_event({"kind": "MODE_A_FALLBACK_SKIPPED", "cycle": 9, "ts": "2026-12-19T10:00:03Z",
                                     "reason": "COOLDOWN"}, ctx))[0]
    assert "cooling down after reaching its token cap" in cooldown


def test_progress_log_wraps_math_tokens_and_clips_long_notes_at_a_word_boundary() -> None:
    from artifax_agent.docs_writer.progress_log import render_cycle

    formula = "The relation 6*F_tip*L_beam*h/denom. is verified."
    witness = "{'b_cav': 0.0285, 'b_spar': 0.03}"
    bare_math = "Bare a*b_c should also wrap."
    long_note = "word " * 250
    rendered = render_cycle({"cycle_id": 1, "started_utc": "now", "notes": [formula, witness, bare_math, long_note]},
                            spend={}, remaining={})
    assert "`6*F_tip*L_beam*h/denom`." in rendered
    assert witness in rendered and witness.count("'") % 2 == 0
    assert re.search(r"'[^']*`[^']*'", rendered) is None
    assert "Bare `a*b_c` should also wrap." in rendered
    clipped = next(line for line in rendered.splitlines() if line.startswith("- Note: word"))
    assert clipped.endswith("...") and len(clipped) <= 907
    assert clipped.endswith("word...")
