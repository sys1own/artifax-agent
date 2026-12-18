"""The compile attempt log carries the claims and quotes Stage 2 chose (live finding). Zero LLM calls.

A live failure said a claim "cannot be bound to its quote", but the stored diagnostics did not contain the quote, so the failure could
not be diagnosed after the fact.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from hypo_verify.nl.frontend import _claim_snapshot


def _claim(i, quote, role="HYPOTHESIS_CLAIM"):
    return SimpleNamespace(id=i, role=role, predicate_expr="P < 0.03", unit="", source_quote=quote)


def test_the_snapshot_lists_each_claim_with_its_quote():
    snap = _claim_snapshot(SimpleNamespace(intent_items=[_claim("claim_1", "The probability that Z exceeds 3.0 V is below 0.03")]))
    assert snap == [{"id": "claim_1", "role": "HYPOTHESIS_CLAIM", "predicate": "P < 0.03", "unit": "",
                     "source_quote": "The probability that Z exceeds 3.0 V is below 0.03"}]


def test_it_is_bounded():
    snap = _claim_snapshot(SimpleNamespace(intent_items=[_claim(f"c{i}", "q" * 5000) for i in range(40)]))
    assert len(snap) == 12 and all(len(c["source_quote"]) == 300 for c in snap)


def test_it_never_raises():
    assert _claim_snapshot(None) == [] and _claim_snapshot(SimpleNamespace(intent_items=[object()])) == []
    assert _claim_snapshot(SimpleNamespace()) == []


@pytest.mark.asyncio
async def test_a_failing_compile_stores_the_claims_in_its_attempt_log(monkeypatch):
    """End to end offline: the entry of a failing attempt keeps the claims and quotes of the blueprint that failed."""
    from tests.nl.test_frontend_repair_transaction import _broken, _caller
    from tests.fixtures.nl.golden_blueprints import TRACE2_PROMPT
    from hypo_verify.nl.frontend import run_frontend

    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")
    caller, _calls = _caller([None, None, None])
    res = await run_frontend(TRACE2_PROMPT, mode="research", llm_caller=caller)
    first = res.attempt_log[0]
    expected = [c["source_quote"] for c in _broken()["intent_items"]][:12]
    assert [c["source_quote"][:300] for c in first["claims"]] == [q[:300] for q in expected]
    assert all(set(c) == {"id", "role", "predicate", "unit", "source_quote"} for c in first["claims"])


@pytest.mark.asyncio
async def test_a_clarification_from_a_failed_compile_keeps_the_attempts_in_its_certificate(tmp_path, monkeypatch):
    """Live finding: the same unbound-claim failure surfaced as NEEDS_CLARIFICATION, which wrote no per-attempt diagnostics at all."""
    from hypo_verify.research.feasibility import FeasibilityAssessment
    from hypo_verify.research.pipeline import CompileStageResult, HypothesisPipeline

    attempts = [{"attempt": 1, "pass": "fidelity", "diagnostics": [{"code": "E_UNGROUNDED_CLAIM", "id": "claim_1", "message": "cannot be bound"}],
                 "claims": [{"id": "claim_1", "role": "HYPOTHESIS_CLAIM", "predicate": "P < 0.03", "unit": "", "source_quote": "the quote Stage 2 chose"}],
                 "outcome": ""}]
    feas = FeasibilityAssessment.model_validate({"verdict": "NEEDS_CLARIFICATION", "rationale": "unbound claim", "violated_boundary": None,
                                                 "reformulation": None, "questions": ["Provide the exact claim."]})

    async def fake_literature(self, question):
        return SimpleNamespace(items=[], digest="")

    async def fake_compile(self, question, literature):
        return CompileStageResult(feasibility=feas, blueprint=None, sealed_sciir=None, nl_report={"attempt_log": attempts}, analyses={})

    monkeypatch.setattr(HypothesisPipeline, "literature_stage", fake_literature)
    monkeypatch.setattr(HypothesisPipeline, "compile_stage", fake_compile)
    pipe = HypothesisPipeline(tmp_path, workspace_root=tmp_path)
    result = await pipe.plan_and_run("A question.")
    assert str(result.epistemic_verdict.value if hasattr(result.epistemic_verdict, "value") else result.epistemic_verdict) == "NEEDS_CLARIFICATION"
    diag = result.meaningfulness_certificate.diagnostics
    assert diag["compile_attempts"][0]["claims"][0]["source_quote"] == "the quote Stage 2 chose"
    assert diag["compile_attempts"][0]["diagnostics"][0]["code"] == "E_UNGROUNDED_CLAIM"

    async def fake_compile_no_attempts(self, question, literature):
        return CompileStageResult(feasibility=feas, blueprint=None, sealed_sciir=None, nl_report={}, analyses={})

    monkeypatch.setattr(HypothesisPipeline, "compile_stage", fake_compile_no_attempts)
    again = await pipe.plan_and_run("A question.")
    assert "compile_attempts" not in again.meaningfulness_certificate.diagnostics  # unchanged when there is nothing to add


def test_the_core_attempt_log_carries_the_claims_on_its_final_entry():
    """Live finding: the core (v2) path built its attempt entries separately and stored no claims, so the quote of an unbound claim was lost."""
    from hypo_verify.nl.frontend_core import _attempt_log

    bp = SimpleNamespace(intent_items=[_claim("claim_2", "The claim is: P_high - P_low >= 0.50.")])
    rep = SimpleNamespace(attempts=[SimpleNamespace(tier=1, description="nl_repair_1: DefineSymbol", outcome="rejected")], blueprint=bp)
    log = _attempt_log(rep, "fidelity", (), "MAX_REPAIRS_REACHED")
    assert [e["pass"] for e in log] == ["repair2-tier1", "fidelity"]
    assert "claims" not in log[0]
    assert log[-1]["claims"][0]["source_quote"] == "The claim is: P_high - P_low >= 0.50."
    assert _attempt_log(None, "", (), "")[-1]["claims"] == []
