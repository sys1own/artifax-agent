"""The brief rules that used to be planner prose are enforced by `nl/brief_lint.py`. Zero LLM calls.

Live findings behind them: a numeral in a retrieval query raised E_NUMERIC_LITERAL_LOST for a number that was only a search
term, and a brief that restated the event in the Objective and Governing sections failed to bind its claim (four runs).
"""
from __future__ import annotations

import asyncio
import json

from hypo_verify.nl.brief_lint import is_brief, lint_brief
from hypo_verify.research.expert_prompt import EXPERT_PROMPT_PLANNER_PROMPT, generate_expert_research_prompt

BRIEF = """Target: FIXED_VALUE_CLAIM_CHECK

## Objective & Quantitative Targets
The tail probability P_tail of Z. The event is that Z exceeds 3.0 V.

## Governing Formulation
P_tail = 1 - normal_cdf((3.0 - 0) / 1.5) with sigma = 1.5 V.

## Literature Retrieval Directives
- Gaussian tail tables for z = 2.0
- normal distribution reference values at 2.0 for cross-checking

## Verification Protocol
Use 100000 Monte Carlo samples. Claim: P_tail is below 0.03. The claim fails if the computed value contradicts it.
"""


def _lines(text: str, head: str) -> str:
    return text.split(head, 1)[1].split("##", 1)[0]


def test_retrieval_queries_lose_their_numerals_and_nothing_else_does():
    out = lint_brief(BRIEF)
    queries = _lines(out.text, "## Literature Retrieval Directives")
    assert not any(ch.isdigit() for ch in queries) and "Gaussian tail tables" in queries and "reference values" in queries
    assert "sigma = 1.5 V" in out.text and "P_tail is below 0.03" in out.text
    assert any(f.startswith("retrieval_numerals_removed") for f in out.findings)


def test_advisory_briefs_lose_replicate_directives_but_keep_the_model_trials():
    out = lint_brief(BRIEF)
    assert "Monte Carlo samples" not in out.text and "run_directive_removed" in out.findings
    model = BRIEF.replace("with sigma = 1.5 V.", "with sigma = 1.5 V. Each count is one Binomial draw with n = 16 trials.")
    assert "n = 16 trials" in lint_brief(model).text


def test_a_restated_claim_outside_the_claim_slot_is_removed():
    restated = BRIEF.replace("The event is that Z exceeds 3.0 V.", "We test whether P_tail is below 0.03.")
    out = lint_brief(restated)
    assert "We test whether" not in out.text and out.text.count("below 0.03") == 1
    assert "restated_claim_removed" in out.findings and not out.conflicts


def test_a_second_different_claim_is_a_conflict_not_a_silent_edit():
    two = BRIEF.replace("Claim: P_tail is below 0.03.", "Claim: P_tail is below 0.03. Also P_tail is above 0.01.")
    out = lint_brief(two)
    assert out.conflicts and "above 0.01" in out.text


def test_a_users_own_prompt_is_never_touched():
    prompt = "A sensor reading Z is Gaussian. Claim: the probability that Z exceeds 3.0 V is below 0.03."
    assert not is_brief(prompt) and lint_brief(prompt).text == prompt and not lint_brief(prompt).findings


def test_a_conflict_gets_exactly_one_planner_reask():
    two = BRIEF.replace("Claim: P_tail is below 0.03.", "Claim: P_tail is below 0.03. Also P_tail is above 0.01.")
    calls: list[str] = []

    async def llm(prompt: str):
        calls.append(prompt)
        brief = two if len(calls) == 1 else BRIEF
        return json.dumps({"feasibility": {"verdict": "OPTIMAL_DIRECT", "rationale": "ok"}, "expert_prompt": brief})

    out = asyncio.run(generate_expert_research_prompt("the probability that Z exceeds 3.0 V is below 0.03", llm))
    assert len(calls) == 2 and "cannot be compiled" in calls[1]
    assert "above 0.01" not in out["expert_prompt"] and "planner_reasked" in out["brief_findings"]


def test_the_template_keeps_the_four_sections_and_one_claim_sentence():
    for head in ("## Objective & Quantitative Targets", "## Governing Formulation", "## Literature Retrieval Directives",
                 "## Verification Protocol"):
        assert head in EXPERT_PROMPT_PLANNER_PROMPT
    assert "once, in that claim sentence" in EXPERT_PROMPT_PLANNER_PROMPT
    assert "never number headings" in EXPERT_PROMPT_PLANNER_PROMPT and "never spelled out" in EXPERT_PROMPT_PLANNER_PROMPT
