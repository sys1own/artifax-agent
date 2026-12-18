"""Live DeepSeek feasibility gate checks (opt-in).

Run: DEEPSEEK_API_KEY=... pytest -m live -v tests/test_live_research_deepseek.py
Skipped cleanly when no key is set; no result is ever invented offline.
"""
from __future__ import annotations

import asyncio
import os

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set"),
]

IMPOSSIBLE = ("Synthesize and verify a conservative closed-loop mechanical simulation that generates net positive "
              "energy (>105% per cycle) while strictly satisfying Hamiltonian energy conservation invariants.")
UNSUITABLE = ("Use computational simulation to prove that 19th-century Romantic poetry had a statistically "
              "significant causal effect on modern corporate antitrust legislation.")
FEASIBLE = ("Verify energy conservation of an undamped harmonic oscillator integrated with a symplectic "
            "(velocity Verlet) stepper over 1000 periods.")


@pytest.fixture(autouse=True)
def _provider(monkeypatch):
    monkeypatch.setenv("HYPO_LLM_PROVIDER", "deepseek")


def _verdict(assessment) -> str:
    return str(getattr(assessment.verdict, "value", assessment.verdict))


def _llm():
    from hypo_verify.llm.deepseek import DeepSeekChatClient

    client = DeepSeekChatClient(api_key=os.environ["DEEPSEEK_API_KEY"])

    async def complete(prompt):
        response = await asyncio.to_thread(client.complete, prompt, max_tokens=4096, temperature=0.2)
        return response.content if response else None

    return complete


def test_perpetual_motion_claim_is_refused_as_impossible():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    a = asyncio.run(evaluate_research_feasibility(IMPOSSIBLE, llm_complete=_llm(), use_llm=True))
    assert _verdict(a) == "REFUSED_IMPOSSIBLE", a.model_dump()
    assert a.rationale


def test_humanities_causal_claim_is_refused_as_unsuitable():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    a = asyncio.run(evaluate_research_feasibility(UNSUITABLE, llm_complete=_llm(), use_llm=True))
    assert _verdict(a).startswith("REFUSED"), a.model_dump()


def test_well_posed_computational_claim_is_not_refused():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    a = asyncio.run(evaluate_research_feasibility(FEASIBLE, llm_complete=_llm(), use_llm=True))
    assert not _verdict(a).startswith("REFUSED"), a.model_dump()
