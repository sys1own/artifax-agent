"""Addendum 1.1: Call 1 (reasoning tier) is raw natural language with zero schema enforcement; Call 2 (fast tier)
projects it into a strict Pydantic v2 model; both are separately reserved and reconciled in the billing ledger."""
from __future__ import annotations

import json
import re

import pytest

from artifax_agent.control.llm_agent import OuterLLMAgent, TranslationFailed, resolve_tier_config
from artifax_agent.governance.budget_governor import ledger_spend
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import AssumptionReconciliation, HypothesisProposal
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import utc_now
from tests.artifax.campaign import sweep
from tests.artifax.helpers import MockProvider, make_governor

PROSE = ("The combustor is the dominant loss. A variable-specific-heat Rayleigh model, T4 = T2 + phi*dT*(1 - 0.12*phi), "
         "should supersede the constant-cp law because dissociation lowers the effective temperature rise.")

FORM = sweep("variable cp combustor exit temperature", [("T0", "K", "216.65"), ("dT", "K", "2776")],
             [("phi", "1", "0.35", "0.8")], [("T4", "K", "T0 + phi*dT*(1 - 0.12*phi)")], [("T4", "<=", "3000")], "K")

PROPOSAL = {"target_subsystem": "combustor", "candidate_component_id": "combustor_vcp",
            "hypothesis_intent": "UPGRADE_MODEL_FIDELITY", "falsum_mode": "MODE_B_STRUCTURED",
            "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 3, "structured_target_form": FORM,
            "nl_hypothesis_brief": None, "addresses_bottleneck_id": "B4:combustor",
            "engineering_rationale": "variable cp lowers T4"}


def _user(body):
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


def _responder(flash_queue):
    def respond(body):
        if body["model"] == "mock-pro":
            return PROSE
        return json.dumps(flash_queue.pop(0))
    return respond


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k in ("ARTIFAX_LLM_TIER_REASONING", "ARTIFAX_LLM_TIER_FAST", "HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "mock-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "mock-flash")
    gov = make_governor(tmp_path, run_id="r_two_stage")
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r_two_stage", "0" * 64, "{}", "{}", "INIT", utc_now(), utc_now()))
    return tmp_path, gov


def test_reasoning_is_raw_nl_and_translation_is_strict_json(env, monkeypatch):
    root, gov = env
    mock = MockProvider(_responder([PROPOSAL]), prompt_tokens=1200, completion_tokens=400)
    mock.install(monkeypatch)
    diags = []
    agent = OuterLLMAgent(resolve_tier_config(), gov, diagnostics=lambda k, p: diags.append((k, p)))
    inventory = {"bottleneck_ids": ["B4:combustor"], "subsystems": ["combustor"]}
    out = agent.propose_hypothesis("## Block A\nlocked spine\n## Block E\naddress B4:combustor", inventory, cycle_id=3)

    assert isinstance(out, HypothesisProposal) and out.candidate_component_id == "combustor_vcp"
    assert [r["model"] for r in mock.requests] == ["mock-pro", "mock-flash"]
    pro, flash = mock.requests
    # Call 1: unconstrained natural language: no JSON mode, no schema, no tool calling, no schema text in the prompt
    for key in ("response_format", "tools", "tool_choice", "functions"):
        assert key not in pro
    pro_text = " ".join(m["content"] for m in pro["messages"])
    assert '"properties"' not in pro_text and '"$defs"' not in pro_text and "HypothesisProposal" not in pro_text
    assert "do not write json" in pro_text.lower()  # the reasoning tier is explicitly told to stay in prose
    assert pro["max_tokens"] <= 4096
    # Call 2: the fast tier receives only the reasoning artifact + inventory + the single target schema
    assert flash["response_format"]["type"] == "json_schema"
    assert flash["response_format"]["json_schema"]["name"] == "HypothesisProposal"
    assert flash["response_format"]["json_schema"]["schema"] == HypothesisProposal.model_json_schema()
    user = _user(flash)
    assert PROSE in user and "B4:combustor" in user and "locked spine" not in user  # never the raw brief
    # the reasoning artifact is persisted to diagnostics, verbatim
    arts = [p for k, p in diags if k == "REASONING_ARTIFACT"]
    assert len(arts) == 1 and arts[0]["text"] == PROSE and arts[0]["model_id"] == "mock-pro"
    assert [(c.role, c.model_id) for c in agent.calls] == [("reasoning", "mock-pro"), ("fast", "mock-flash")]

    # two separate, separately reconciled ledger entries with their own tier pricing
    recs = list(BillingLedger(root / ".artifax" / "billing_ledger.jsonl").records())
    reserves = [r for r in recs if r["op"] == "RESERVE"]
    commits = {r["id"]: r for r in recs if r["op"] == "COMMIT"}
    assert [(r["scope"], r["role"], r["model"]) for r in reserves] == [("OUTER_AGENT", "reasoning", "mock-pro"),
                                                                       ("OUTER_AGENT", "fast", "mock-flash")]
    assert all(commits[r["id"]]["status"] == "COMMITTED" for r in reserves)
    pro_usd = (1200 * 2.0 + 400 * 8.0) / 1e6
    flash_usd = (1200 * 0.3 + 400 * 1.2) / 1e6
    assert commits[reserves[0]["id"]]["usd"] == pytest.approx(pro_usd)
    assert commits[reserves[1]["id"]]["usd"] == pytest.approx(flash_usd)
    assert ledger_spend(root / ".artifax" / "billing_ledger.jsonl")["usd"] == pytest.approx(pro_usd + flash_usd)
    rows = gov.db.query("SELECT role, model_id, status FROM budget_reservations ORDER BY created_at_utc, rowid")
    assert [(r["role"], r["model_id"], r["status"]) for r in rows] == [("reasoning", "mock-pro", "COMMITTED"),
                                                                       ("fast", "mock-flash", "COMMITTED")]


def test_translation_retry_is_fast_tier_only_and_validation_errors_are_fed_back(env, monkeypatch):
    root, gov = env
    bad = dict(PROPOSAL, addresses_bottleneck_id="B9:nope")
    mock = MockProvider(_responder([bad, PROPOSAL]))
    mock.install(monkeypatch)
    agent = OuterLLMAgent(resolve_tier_config(), gov)
    out = agent.propose_hypothesis("brief", {"bottleneck_ids": ["B4:combustor"]}, cycle_id=1,
                                   validate=lambda p: None if p.addresses_bottleneck_id == "B4:combustor" else "bad id")
    assert out.addresses_bottleneck_id == "B4:combustor"
    assert [r["model"] for r in mock.requests] == ["mock-pro", "mock-flash", "mock-flash"]
    assert "PREVIOUS ATTEMPT WAS REJECTED: bad id" in _user(mock.requests[2])


def test_untranslatable_reasoning_fails_closed(env, monkeypatch):
    _, gov = env
    mock = MockProvider(_responder([{"action": "SUPERSEDE_OLD"}, {"nonsense": 1}]))
    mock.install(monkeypatch)
    agent = OuterLLMAgent(resolve_tier_config(), gov)
    with pytest.raises(TranslationFailed):
        agent.reconcile_contradiction("brief", {"conflicting_old_component_ids": ["combustor"]}, cycle_id=1)
    assert all(re.fullmatch(r"mock-(pro|flash)", r["model"]) for r in mock.requests)
    assert AssumptionReconciliation.__name__ in json.dumps(mock.requests[1]["response_format"])


def test_tier_resolution_precedence_and_no_hardcoded_slugs(monkeypatch):
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "env-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "env-flash")
    t = resolve_tier_config(reasoning_model="cli-pro")
    assert (t.reasoning_model, t.fast_model) == ("cli-pro", "env-flash")
    monkeypatch.delenv("ARTIFAX_LLM_TIER_REASONING")
    monkeypatch.setenv("HYPO_LLM_TIER_REASONING", "hypo-pro")
    assert resolve_tier_config().reasoning_model == "hypo-pro"
    monkeypatch.delenv("ARTIFAX_LLM_PROVIDER")
    monkeypatch.delenv("HYPO_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    with pytest.raises(ConfigError):
        resolve_tier_config()
