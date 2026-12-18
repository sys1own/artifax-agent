"""v1.2 P1 regressions: INIT_LOCK literal fidelity and case-uniqueness, fractional-dimension guidance, Call-1 truncation
handling, cross-cycle rejection memory in Block C, the directive actually reaching the reasoning tier, a reachable Mode A
fallback, objective coverage before plateau convergence, non-vacuous AUTO_FRONTIER escalation and the untranslatable-cycle
budget. Zero live tokens."""
from __future__ import annotations

import json

import pytest

from artifax_agent import cli
from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.control.cycle_brief import BLOCK_CAPS, build_brief
from artifax_agent.control.llm_agent import (
    REASONING_MAX_OUTPUT_TOKENS, OuterLLMAgent, TierConfig, TranslationFailed,
)
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
from artifax_agent.schemas.llm_io import (
    ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDraft,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec
from artifax_agent.service.lock import check_numeric_fidelity, draft_to_task_spec
from tests.artifax.campaign import setup_campaign
from tests.artifax.helpers import MOCK_PRICING, MockProvider, make_governor
from tests.artifax.synth import Z7


def _draft(**over) -> TaskSpecDraft:
    base = dict(
        task_id="lock_probe", physical_regime="0D", required_subsystems=("a",),
        design_variables=(DesignVariableDraft(name="x", unit_expr="1", lo=0.0, hi=1.0),),
        objectives=(ObjectiveDraft(objective_id="o", metric_port="y", direction="MAXIMIZE", unit_expr="1"),),
        constraints=(), global_constants=())
    base.update(over)
    return TaskSpecDraft(**base)


# ------------------------------------------------------------------------------------------- INIT_LOCK fidelity
def test_a_rational_literal_rewritten_as_a_different_number_is_rejected_with_a_diagnostic():
    goal = "Keep the shunt fraction S_shunt = 100/1089 for every design."
    drifted = _draft(global_constants=(ConstantDraft(name="S_shunt", value=6.38e-26, unit_expr="1"),))
    faithful = _draft(global_constants=(ConstantDraft(name="S_shunt", value=100.0 / 1089.0, unit_expr="1"),))
    lost = check_numeric_fidelity(drifted, goal)
    assert lost and "100/1089" in lost[0] and "0.0918" in lost[0]
    assert check_numeric_fidelity(faithful, goal) == []


def test_unit_scaled_and_decade_equivalent_numbers_are_preserved_not_flagged():
    d = _draft(global_constants=(ConstantDraft(name="P", value=25000.0, unit_expr="Pa"),
                                 ConstantDraft(name="t", value=7200.0, unit_expr="s")))
    assert check_numeric_fidelity(d, "Limit the pressure drop to 25 kPa over a 2 hour mission.") == []
    assert check_numeric_fidelity(d, "Limit the pressure drop to 30 kPa.") == ["30 kPa"]


def test_figures_kept_in_the_sealed_regime_text_count_as_stated():
    d = _draft(physical_regime="Cruise at 20 km altitude", global_constants=(ConstantDraft(name="T0", value=216.65, unit_expr="K"),))
    assert check_numeric_fidelity(d, "cruising at 20 km (T0 = 216.65 K)") == []


@pytest.mark.parametrize("a,b", [("W", "w"), ("H", "h"), ("T_w", "t_w")])
def test_case_only_identifier_collisions_are_rejected_at_lock_time(a, b):
    d = _draft(design_variables=(DesignVariableDraft(name=a, unit_expr="1", lo=0.0, hi=1.0),),
               global_constants=(ConstantDraft(name=b, value=2.0, unit_expr="1"),))
    with pytest.raises(ConfigError) as ei:
        draft_to_task_spec(d, "goal")
    assert ei.value.code == "TASK_SYMBOL_CASE_COLLISION" and a in ei.value.message and b in ei.value.message
    assert "W_base" in ei.value.message  # the diagnostic tells Call 2 how to disambiguate


def test_fractional_si_exponents_fail_with_a_guided_error_not_a_downstream_crash():
    d = _draft(global_constants=(ConstantDraft(name="c", value=1.0, unit_expr="kg^0.5*m^-1"),))
    with pytest.raises(ConfigError) as ei:
        draft_to_task_spec(d, "goal")
    assert ei.value.code == "TASK_UNIT_FRACTIONAL_DIMENSION" and "integer" in ei.value.message.lower()


def test_init_lock_failure_prints_structured_json_and_exits_5_not_silent_4(tmp_path, monkeypatch, capsys):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], {})

    def garbage(body):
        return "no json here" if body["model"] == "mock-flash" else "prose"

    mock.responder = garbage
    code = cli.main(["run", "-w", str(ws), "--goal", "Design something.", "--max-cycles", "1", "--max-cost-usd", "0.5"])
    out = json.loads(capsys.readouterr().out)
    assert code == 5 and out["ok"] is False and out["exit_code"] == 5
    assert out["error_code"] == "INIT_LOCK_TRANSLATION_FAILED" and out["message"]


# ----------------------------------------------------------------------------------------- Call-1 truncation (P1-2)
class _LengthOnFirstReasoningCall(MockProvider):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.pro_calls = 0

    def handler(self, request):
        import httpx

        body = json.loads(request.content.decode("utf-8"))
        self.requests.append(body)
        if body["model"] == "mock-pro":
            self.pro_calls += 1
            first = self.pro_calls == 1
            text = "Step 1: q = k*A*dT/L = " if first else "0.5 W; therefore the final law is q = k*A*dT/L."
            return httpx.Response(200, json={"id": "m", "model": body["model"], "choices": [{
                "index": 0, "finish_reason": "length" if first else "stop",
                "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200}})
        return super().handler(request)


def test_a_truncated_derivation_is_detected_continued_once_and_journaled(tmp_path, monkeypatch):
    for k in ("HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    mock = _LengthOnFirstReasoningCall(lambda b: "{}")
    mock.install(monkeypatch)
    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=2.0, max_cycles=5), pricing=MOCK_PRICING)
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES ('run_test', ?, '{}', '{}', 'INIT', 'x', 'x')", ("0" * 64,))
    events: list[tuple[str, dict]] = []
    agent = OuterLLMAgent(TierConfig(provider="openai", reasoning_model="mock-pro", fast_model="mock-flash",
                                     api_key="sk-test"), gov, diagnostics=lambda k, p: events.append((k, p)))
    art = agent.reason("PROPOSE_HYPOTHESIS", "Brief.", cycle_id=1)
    kinds = [k for k, _ in events]
    assert "REASONING_TRUNCATED" in kinds and "REASONING_CONTINUED" in kinds
    assert mock.pro_calls == 2 and REASONING_MAX_OUTPUT_TOKENS == 4096
    assert art.text.startswith("Step 1:") and art.text.rstrip().endswith("q = k*A*dT/L.") and art.truncated is False
    assert [r["max_tokens"] for r in mock.requests if r["model"] == "mock-pro"][0] == REASONING_MAX_OUTPUT_TOKENS


# ------------------------------------------------------- cross-cycle rejection memory and the directive (P1-1)
def _task():
    return lock_task_spec(
        task_id="brief_probe", raw_goal_text="x", physical_regime="0D", required_subsystems=("a",), global_constants={},
        design_variables=(DesignVariableSpec(name="x", unit_expr="1", si_dim_q7=Z7, lo=0.0, hi=1.0),),
        objectives=(ObjectiveSpec(objective_id="o", metric_port="y", direction="MAXIMIZE", unit_expr="1",
                                  hypervolume_ref=0.0),))


def test_rejection_memory_reaches_block_c_and_the_long_directive_survives_block_e():
    memory = ["c1 REJECTED_L1_UNBOUND_PINNED_PARAMETER [L1_UNBOUND_PINNED_PARAMETER]: cond.T_wall pinned",
              "c2 FALSUM_INPUT_REJECTED [TOO_MANY_SLOTS]: 33 > 32 slots in comp rad",
              "c3 PROPOSAL_UNTRANSLATABLE [E_DIMENSIONAL_MISMATCH]: Q is W but the formula yields W/K"]
    directive = "RULE-A " + ("engineering rule text " * 120) + "RULE-Z-LAST"          # ~2.5 kB: the v1 Block E cap dropped it
    from artifax_agent.control.bottleneck import Bottleneck

    bn = Bottleneck(bottleneck_id="B1:y", intent="NEW_SUBSYSTEM_MODEL", summary="model y", priority=1.0) \
        if "priority" in Bottleneck.__dataclass_fields__ else None
    brief = build_brief(_task(), None, front=[], bottlenecks=[bn] if bn else [], refutations=[], phase="DIAGNOSE",
                        directive=directive, rejections=memory)
    assert brief.tokens <= 6000
    c = brief.blocks["C"]
    for needle in ("L1_UNBOUND_PINNED_PARAMETER", "TOO_MANY_SLOTS", "E_DIMENSIONAL_MISMATCH"):
        assert needle in c
    assert "RULE-A" in brief.blocks["E"] and "RULE-Z-LAST" in brief.blocks["E"], "the directive must not be silently cut"
    assert BLOCK_CAPS["E"] >= 1000


# --------------------------------------------------------------------------- Mode A fallback is reachable (P1-1)
def test_mode_a_fallback_fires_after_two_projection_failures_for_the_same_target_and_subsystem(tmp_path, monkeypatch):
    for k in ("HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)

    def responder(body):
        if body["model"] == "mock-pro":
            return "q = k*A*dT/L with k = 1 W/(m*K); claim: q <= 5 W on the whole box."
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        if "TARGET SCHEMA HypothesisProposal" in user:
            return json.dumps({"target_subsystem": "thermal", "candidate_component_id": "cond_new",   # fresh id each cycle
                               "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "falsum_mode": "MODE_B_STRUCTURED",
                               "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "addresses_bottleneck_id": "B1",
                               "engineering_rationale": "r"})
        if "TARGET SCHEMA NlBriefOut" in user:
            return json.dumps({"nl_hypothesis_brief": "For every L in [0.1, 1] m the conductive heat rate q = k*A*dT/L "
                                                      "with k = 1 W/(m*K), A = 1 m^2 and dT = 1 K satisfies q <= 10 W."})
        return json.dumps({"schema_version": "invar.form.sweep.v1"})      # never dry-compiles

    MockProvider(responder).install(monkeypatch)
    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=5.0, max_cycles=9), pricing=MOCK_PRICING)
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES ('run_test', ?, '{}', '{}', 'INIT', 'x', 'x')", ("0" * 64,))
    events: list[str] = []
    agent = OuterLLMAgent(TierConfig(provider="openai", reasoning_model="mock-pro", fast_model="mock-flash",
                                     api_key="sk-test"), gov, diagnostics=lambda k, p: events.append(k))
    inv = {"bottleneck_ids": ["B1"], "design_variables": {}, "locked_constants": []}
    with pytest.raises(TranslationFailed):
        agent.propose_hypothesis("brief", inv, cycle_id=1)          # cycle 1: projection exhausted, cheap failure
    assert "MODE_B_FALLBACK_MODE_A" not in events
    out = agent.propose_hypothesis("brief", inv, cycle_id=2)        # cycle 2: same (target, subsystem), NEW component id
    assert out.falsum_mode == "MODE_A_NL" and out.structured_target_form is None
    assert out.nl_hypothesis_brief and "q <= 10 W" in out.nl_hypothesis_brief
    assert "MODE_B_FALLBACK_MODE_A" in events


# -------------------------------------------------------------------- convergence needs objective coverage (P1-5)
def _state(task, **kw):
    base = dict(task=task, closure_complete=True, front=[{"objectives": {"o": 1.0}}], dominating_alerts=0,
                unresolved_contradictions=0, tier4_pending=False, certified_bounds={"o": 1.01}, hv_history=[0.4, 0.4, 0.4],
                infeasibility_certificate=None, no_progress_streak=0, duplicate_cycles=[], current_cycle=5)
    base.update(kw)
    return TerminationState(**base)


def test_plateau_and_certified_bound_convergence_require_every_objective_to_be_covered():
    t = _task()
    assert evaluate_termination(_state(t))[0] == "PARETO_CONVERGED_CERTIFIED"
    empty = _state(t, front=[{"objectives": {}}])                   # a simulator with Objectives == {} covers nothing
    assert evaluate_termination(empty)[0] != "PARETO_CONVERGED_CERTIFIED"
    assert evaluate_termination(_state(t, front=[], certified_bounds={}))[0] != "PARETO_CONVERGED_CERTIFIED"


# ----------------------------------------------------------------- untranslatable cycles do not starve the budget
def test_untranslatable_cycles_are_free_but_bounded_and_dollar_caps_stay_fail_closed(tmp_path):
    gov = make_governor(tmp_path, BudgetLimits(max_cost_usd=1.0, max_cycles=4), pricing=MOCK_PRICING)
    gov.check_cycle_cap(4)                                          # inside the cap
    with pytest.raises(BudgetExceededAbort):
        gov.check_cycle_cap(5)                                      # over the cap with no free cycles: refused
    gov.check_cycle_cap(5, free_cycles=1)                           # one untranslatable cycle does not consume the budget
    gov.check_cycle_cap(8, free_cycles=4)
    with pytest.raises(BudgetExceededAbort):
        gov.check_cycle_cap(9, free_cycles=4)                       # never more than twice the cap
    assert isinstance(gov, BudgetGovernor)


# ----------------------------------------------------------- AUTO_FRONTIER is not vacuously escalated (P1-4)
def test_auto_frontier_does_not_escalate_a_pure_taskspec_contradiction(tmp_path, monkeypatch, capsys, sim_target_dir):
    from tests.artifax.test_partial_closure_infeasibility import CARNOT_DRAFT

    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], CARNOT_DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", "Reach 80 percent efficiency between 600 K and 300 K.",
                     "--physics-profile", "auto-frontier", "--max-cycles", "3", "--max-cost-usd", "0.5",
                     "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["verdict"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED", out
    assert "TASKSPEC_LOCK_CONTRADICTION" in out["reason"]            # transparent, with a clear reason code
    assert llm.steps == ["TaskSpecDraft"]                           # no SHBT branch was opened, nothing was re-proved
    import sqlite3

    con = sqlite3.connect(str(ws / ".artifax" / "workspace_state.sqlite"))
    try:
        kinds = [r[0] for r in con.execute("SELECT kind FROM diagnostics")]
        ctx = json.loads(con.execute("SELECT fsm_context_json FROM runs").fetchone()[0])
    finally:
        con.close()
    assert "AUTO_FRONTIER_ESCALATION_SKIPPED" in kinds
    assert not ctx.get("shbt_frontier_active") and ctx.get("infeasibility_scope") == "TASKSPEC_ONLY"
