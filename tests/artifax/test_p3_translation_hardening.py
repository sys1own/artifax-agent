"""Two-stage Call-2 hardening: cosmetic slug normalization, active component id collisions and retry feedback.
Only non-physical identifiers (`target_subsystem`, `candidate_component_id`, `task_id`) are ever rewritten."""
from __future__ import annotations

import json
import re

import pytest

from artifax_agent.control.bottleneck import Bottleneck
from artifax_agent.control.llm_agent import (
    HYPOTHESIS_TRANSLATION_ATTEMPTS, OuterLLMAgent, TranslationFailed, disambiguate_candidate_id, resolve_tier_config,
)
from artifax_agent.governance.refutation_ledger import RefutationLedger, proposal_fingerprint
from artifax_agent.schemas.llm_io import (
    SLUG_PATTERN, HypothesisProposal, normalize_cosmetic_slugs, normalize_slug,
)
from artifax_agent.storage.state_db import utc_now
from artifax_agent.control.sound_bounds import with_canonical_quote
from tests.artifax.campaign import sweep
from tests.artifax.helpers import MockProvider, make_governor
from tests.artifax.test_p3_plateau_and_state_events import _closed_fsm

PROSE = "A lower bound on the plate area follows from the radiative-convective balance A >= Q/(h dT + eps sigma T^4)."
FORM = sweep("variable cp combustor exit temperature", [("T0", "K", "216.65"), ("dT", "K", "2776")],
             [("phi", "1", "0.35", "0.8")], [("T4", "K", "T0 + phi*dT*(1 - 0.12*phi)")], [("T4", "<=", "3000")], "K")
GOOD = {"target_subsystem": "plate_surface", "candidate_component_id": "area_lower_bound",
        "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "falsum_mode": "MODE_B_STRUCTURED",
        "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 2, "structured_target_form": FORM,
        "nl_hypothesis_brief": None, "addresses_bottleneck_id": "B1:settle", "engineering_rationale": "bound A"}
MATCH = re.compile(SLUG_PATTERN)


@pytest.mark.parametrize("raw", [
    "Plate-Surface  Radiation", "RadConv/Plate Surface (TS)!", "9 lives", "A", "", "   ", "x" * 120, "ünï-cödé", "_a_",
    "T_s.surface", "trailing___", "__lead", "a" * 47 + "-" + "b" * 10])
def test_normalize_slug_always_lands_on_the_slug_pattern(raw):
    out = normalize_slug(raw)
    assert MATCH.fullmatch(out), (raw, out)
    assert normalize_slug(out) == out  # idempotent


def test_normalize_slug_exact_values_and_valid_ids_are_never_rewritten():
    assert normalize_slug("Plate-Surface  Radiation") == "plate_surface_radiation"
    assert normalize_slug("9 lives") == "sub_9_lives"
    assert normalize_slug("A", fallback_prefix="comp") == "comp_a"
    assert normalize_slug("") == "sub"
    assert len(normalize_slug("x" * 120)) == 48 and not normalize_slug("a" * 47 + "-" + "b" * 10).endswith("_")
    for ok in ("inlet", "radconv_plate_surface_ts", "a__b", "x1_"):
        assert normalize_slug(ok) == ok


def test_only_cosmetic_identifier_fields_are_normalized():
    raw = dict(GOOD, target_subsystem="Plate Surface", candidate_component_id="Area-LB", supersedes_component_id="Old-ID",
               shbt_law_id="Some Law", engineering_rationale="Keep THIS As-Is", nl_hypothesis_brief="A >= 0.05 m^2")
    out, changed = normalize_cosmetic_slugs("HypothesisProposal", raw)
    assert sorted(changed) == ["candidate_component_id", "target_subsystem"]
    assert out["target_subsystem"] == "plate_surface" and out["candidate_component_id"] == "area_lb"
    for k in ("supersedes_component_id", "shbt_law_id", "engineering_rationale", "nl_hypothesis_brief",
              "structured_target_form", "addresses_bottleneck_id"):
        assert out[k] == raw[k]
    draft, c2 = normalize_cosmetic_slugs("TaskSpecDraft", {"task_id": "Flat Plate-1", "physical_regime": "Keep Me"})
    assert draft == {"task_id": "flat_plate_1", "physical_regime": "Keep Me"} and c2 == ["task_id"]
    assert normalize_cosmetic_slugs("AssumptionReconciliation", {"conflicting_old_component_id": "Old-ID"})[1] == []


# ------------------------------------------------------------------------------------------------ agent level
@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k in ("ARTIFAX_LLM_TIER_REASONING", "ARTIFAX_LLM_TIER_FAST", "HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "mock-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "mock-flash")
    gov = make_governor(tmp_path, run_id="r_hard")
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r_hard", "0" * 64, "{}", "{}", "INIT", utc_now(), utc_now()))
    return tmp_path, gov


def _agent(env_, monkeypatch, flash_queue):
    _, gov = env_
    queue = list(flash_queue)
    mock = MockProvider(lambda body: PROSE if body["model"] == "mock-pro" else json.dumps(queue.pop(0)))
    mock.install(monkeypatch)
    return OuterLLMAgent(resolve_tier_config(), gov), mock


def _user(body):
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


def _fsm_validation(tmp_path):
    fsm = _closed_fsm(tmp_path)
    ir = fsm.active_ir()
    bns = [Bottleneck("B1:settle", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "x", {})]
    inv = fsm._inventory(ir, bns)
    # FORM pins T0 and dT: they must be locked constants for the zero-cost L1 binding preflight to license them
    inv["locked_constant_values"].update({"T0": [216.65, "K"], "dT": [2776.0, "K"]})
    return fsm, ir, bns, inv, fsm._validate_proposal(ir, bns)


def test_invalid_slug_from_flash_is_repaired_without_a_retry(env, monkeypatch):
    agent, mock = _agent(env, monkeypatch, [dict(GOOD, target_subsystem="Plate-Surface (radiation)!",
                                                 candidate_component_id="Area Lower-Bound")])
    diags = []
    agent.diagnostics = lambda k, p: diags.append((k, p))
    out = agent.propose_hypothesis("brief", {"bottleneck_ids": ["B1:settle"], "active_component_ids": []}, cycle_id=3)
    assert (out.target_subsystem, out.candidate_component_id) == ("plate_surface_radiation", "area_lower_bound")
    assert [r["model"] for r in mock.requests] == ["mock-pro", "mock-flash"]  # no second Call 2, no extra spend
    tr = next(p for k, p in diags if k == "TRANSLATION")
    assert tr["attempt"] == 1 and tr["normalized_fields"] == ["candidate_component_id", "target_subsystem"]


def test_active_candidate_id_gets_a_deterministic_unique_suffix_and_the_model_is_untouched(env, monkeypatch):
    fsm, ir, bns, inv, validate = _fsm_validation(env[0])
    taken = inv["active_component_ids"]
    assert "plant" in taken and "plant_c2" not in taken
    agent, mock = _agent(env, monkeypatch, [dict(GOOD, candidate_component_id="plant")])
    out = agent.propose_hypothesis("brief", inv, cycle_id=2, validate=validate)
    assert out.candidate_component_id == "plant_c2" and out.supersedes_component_id is None
    assert out.structured_target_form == with_canonical_quote(FORM)  # only the prompt sentence is re-rendered from the form
    assert out.target_subsystem == GOOD["target_subsystem"]
    assert len(mock.requests) == 2  # resolved deterministically: no failed cycle, no extra Flash call


def test_suffix_is_bounded_and_skips_taken_suffixed_ids():
    p = HypothesisProposal(**dict(GOOD, candidate_component_id="a" * 48))
    out = disambiguate_candidate_id(p, {"a" * 48}, 12)
    assert out.candidate_component_id == "a" * 44 + "_c12" and MATCH.fullmatch(out.candidate_component_id)
    q = HypothesisProposal(**dict(GOOD, candidate_component_id="plant"))
    assert disambiguate_candidate_id(q, {"plant", "plant_c2"}, 2).candidate_component_id == "plant_c2_2"
    assert disambiguate_candidate_id(q, {"other"}, 2) is q  # not taken: untouched


def test_superseding_the_active_component_keeps_its_id_verbatim(env, monkeypatch):
    fsm, ir, bns, inv, validate = _fsm_validation(env[0])
    agent, _ = _agent(env, monkeypatch, [dict(GOOD, candidate_component_id="plant", supersedes_component_id="plant",
                                             hypothesis_intent="UPGRADE_MODEL_FIDELITY")])
    out = agent.propose_hypothesis("brief", inv, cycle_id=2, validate=validate)
    assert (out.candidate_component_id, out.supersedes_component_id) == ("plant", "plant")


def test_colliding_with_another_active_id_while_superseding_is_fed_back_verbatim(env, monkeypatch):
    fsm, ir, bns, inv, validate = _fsm_validation(env[0])
    # superseding one component while reusing ANOTHER active id is not renamed: validate() rejects it and the
    # rejection reaches the next Flash prompt verbatim; supersedes_component_id is never normalized either
    bad = dict(GOOD, candidate_component_id="loop_a", supersedes_component_id="Plant", hypothesis_intent="UPGRADE_MODEL_FIDELITY")
    ok = dict(GOOD, candidate_component_id="plant_v2", supersedes_component_id="plant", hypothesis_intent="UPGRADE_MODEL_FIDELITY")
    agent, mock = _agent(env, monkeypatch, [bad, ok])
    out = agent.propose_hypothesis("brief", inv, cycle_id=2, validate=validate)
    assert out.candidate_component_id == "plant_v2"
    retry = _user(mock.requests[2])
    assert "PREVIOUS ATTEMPT WAS REJECTED: supersedes_component_id must be an active component" in retry
    assert "attempt 1 of 3" in retry


def test_flash_prompt_labels_taken_ids_and_the_exact_slug_format_but_call_1_stays_schema_free(env, monkeypatch):
    fsm, ir, bns, inv, validate = _fsm_validation(env[0])
    agent, mock = _agent(env, monkeypatch, [GOOD])
    agent.propose_hypothesis("brief", inv, cycle_id=1, validate=validate)
    pro, flash = mock.requests
    user = _user(flash)
    assert "ALREADY TAKEN" in user and "DO NOT REUSE as candidate_component_id" in user
    assert SLUG_PATTERN in user and "supersedes_component_id" in user and '"plant"' in user
    pro_text = " ".join(m["content"] for m in pro["messages"])
    assert "IDENTIFIER RULES" not in pro_text and SLUG_PATTERN not in pro_text and "response_format" not in pro


def test_hypothesis_translation_gets_three_attempts_then_fails_closed(env, monkeypatch):
    assert HYPOTHESIS_TRANSLATION_ATTEMPTS == 3
    agent, mock = _agent(env, monkeypatch, [{"nonsense": 1}] * 5)
    with pytest.raises(TranslationFailed):
        agent.propose_hypothesis("brief", {"bottleneck_ids": ["B1:settle"]}, cycle_id=1)
    assert [r["model"] for r in mock.requests].count("mock-flash") == 3  # bounded; every attempt separately reserved


def test_a_renamed_duplicate_law_is_still_blocked_by_the_dedup_filter(tmp_path):
    gov = make_governor(tmp_path, run_id="r_dedup")
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r_dedup", "0" * 64, "{}", "{}", "INIT", utc_now(), utc_now()))
    first = HypothesisProposal(**dict(GOOD, candidate_component_id="plant"))
    renamed = disambiguate_candidate_id(first, {"plant"}, 2)
    assert renamed.candidate_component_id != first.candidate_component_id
    assert proposal_fingerprint(renamed) == proposal_fingerprint(first)  # identity is the physics, not the id
    blocked = RefutationLedger(gov.db, "r_dedup").screen(renamed, [proposal_fingerprint(first)])
    assert blocked is not None and blocked.code == "DUPLICATE_PROPOSAL_FINGERPRINT"
