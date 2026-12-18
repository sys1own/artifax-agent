"""M0 gate: frozen corpus validates; harness primitives are correct; replay is deterministic and costs zero tokens."""
from __future__ import annotations

import asyncio
import json

import pytest

from tests.audit import harness as h
from tests.audit.corpus import ARCHETYPES, CANARY, CORPUS, SEEDS, TRUTH, validate_corpus


def test_corpus_is_valid_stratified_and_frozen() -> None:
    assert validate_corpus() == []
    assert 30 <= len(CORPUS) <= 40
    assert {c.archetype for c in CORPUS} == set(ARCHETYPES)
    assert set(SEEDS) <= {c.id for c in CORPUS} and len(CANARY) == 7
    assert set(TRUTH) <= {c.id for c in CORPUS} and set(TRUTH.values()) == {"holds", "fails", "boundary", "no_claim"} and set(TRUTH) == {c.id for c in CORPUS}


def test_every_fixture_matches_its_prompt_and_declares_origin() -> None:
    fixtures = h.load_fixtures()
    assert fixtures, "no replay fixtures"
    by_id = h.corpus_by_id()
    for fx in fixtures:
        assert fx["origin"] in ("authored", "live")
        assert h.prompt_sha(by_id[fx["id"]].prompt) == fx["prompt_sha256"], f"{fx['id']}: corpus prompt drifted from fixture"


@pytest.mark.parametrize("fx", h.load_fixtures(), ids=lambda fx: f"{fx['id']}.{fx['draw']}")
def test_frontend_replay_reproduces_the_recorded_outcome_with_zero_llm_tokens(fx) -> None:
    rec = asyncio.run(h.replay_fixture(fx, downstream=False))
    assert rec.mode == "replay" and rec.outcome == fx["recorded"]["outcome"], rec.summary
    assert rec.claim_lock == fx["recorded"]["claim_lock"] and rec.blueprint_digest == fx["recorded"]["blueprint_digest"]
    assert rec.repairs == fx["recorded"]["repairs"] and not rec.false_verdict


@pytest.mark.serial
@pytest.mark.parametrize("fx", [f for f in h.load_fixtures() if f["recorded"]["downstream"]], ids=lambda fx: fx["id"])
def test_downstream_replay_seal_execute_verdict_is_reproduced(fx) -> None:
    rec = asyncio.run(h.replay_fixture(fx, downstream=True))
    assert rec.downstream == fx["recorded"]["downstream"], rec.summary
    assert rec.meets_expectation, (rec.id, rec.outcome, rec.downstream)
    assert not rec.false_verdict


def test_replay_caller_serves_in_order_and_exhaustion_is_a_failed_call() -> None:
    fx = {"calls": [{"stage": "a", "ok": True, "parsed": {"n": 1}}, {"stage": "a", "ok": True, "parsed": {"n": 2}}]}
    rc = h.ReplayCaller(fx)
    got = [asyncio.run(rc("a", [], None)) for _ in range(3)]
    assert [g.parsed for g in got[:2]] == [{"n": 1}, {"n": 2}] and not got[2].ok and "no further" in got[2].error


def test_call_budget_is_a_hard_cap_and_tokens_are_accounted() -> None:
    from hypo_verify.llm.structured import StructuredResult

    async def inner(stage, messages, schema):
        return StructuredResult(ok=True, parsed={}, input_tokens=7, output_tokens=3)

    rc = h.RecordingCaller(inner, max_calls=2)
    asyncio.run(rc("s", [], None))
    asyncio.run(rc("s", [], None))
    assert rc.tokens == (14, 6)
    with pytest.raises(h.CallBudgetExceeded):
        asyncio.run(rc("s", [], None))
    assert rc.n == 2 and len(rc.records) == 2


def test_expectation_and_false_verdict_tables() -> None:
    assert h.meets_expectation("VERDICT", "SEALED", "INCONCLUSIVE_UNVERIFIED")
    assert h.meets_expectation("VERDICT", "SEALED", "VERIFIED_FALSIFICATION")
    assert not h.meets_expectation("VERDICT", "UNRESOLVED", None)
    assert not h.meets_expectation("VERDICT", "SEALED", "PIPELINE_ERROR:ValueError")
    assert h.meets_expectation("REFUSE", "REFUSED", None) and h.meets_expectation("REFUSE", "SEALED", "COMPUTED_NO_CLAIM")
    assert not h.meets_expectation("REFUSE", "SEALED", "VERIFIED_DISCOVERY")
    assert h.meets_expectation("BOUNDARY", "SEALED", "VERIFIED_BOUNDARY_DISCOVERY")
    assert not h.meets_expectation("BOUNDARY", "SEALED", "VERIFIED_FALSIFICATION")
    assert h.false_verdict("holds", "VERIFIED_FALSIFICATION") and h.false_verdict("fails", "VERIFIED_DISCOVERY")
    assert not h.false_verdict("holds", "INCONCLUSIVE_UNVERIFIED") and not h.false_verdict("unknown", "VERIFIED_FALSIFICATION")


def test_live_mode_without_a_key_makes_no_call_and_leaks_nothing(monkeypatch, capsys) -> None:
    for var in ("DEEPSEEK_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HYPO_LLM_PROVIDER", "deepseek")
    assert h.main(["live", "--prompts", "D_monte_carlo", "--max-calls", "1"]) == 3
    assert "needs it (nothing was called)" in capsys.readouterr().out


def test_fixture_files_are_clean_json_without_secrets_or_host_paths() -> None:
    for p in h.FIXTURE_DIR.glob("*.json"):
        text = p.read_text(encoding="utf-8")
        json.loads(text)
        for needle in ("sk-", "api_key", "C:\\\\Users", "/home/", "/tmp/"):
            assert needle not in text, (p.name, needle)
