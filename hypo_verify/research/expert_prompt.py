"""Plan Mode: feasibility + an editable expert research prompt from one LLM call.

The brief is natural language for the user to review and edit before Direct-Mode planning; it never
carries raw blueprint JSON or code.
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Dict, Optional

from ..config import mc_statistical_certification
from ..ir.capabilities import get_manifest, render_manifest_for_prompt
from ..llm.telemetry import llm_call_context
from ..nl.brief_lint import lint_brief, render_reask
from .feasibility import (
    _active_nl_path,
    _assessment_from_llm,
    _extract_json,
    _heuristic_verdict,
    format_advisory_hint,
    is_computational_dynamical_benchmark,
    override_refusal_for_computational_benchmark,
    resolve_derived_extremum_inputs,
)

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_WHOLE_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*\n?(.*?)\n?```\s*$", re.S)

EXPERT_PROMPT_PLANNER_PROMPT = """You are the Expert Research Prompt Planner of a mathematically verified
computational research engine. Turn the user's request into an EXPERT RESEARCH PROMPT that a verifying
pipeline will execute verbatim, and classify feasibility in the same pass. The engine can verify ONLY what the
capability contract lists; a brief that falls outside it cannot compile and wastes the user's run.

{capabilities}

## Feasibility gate
Choose EXACTLY ONE verdict:
- OPTIMAL_DIRECT: the request maps onto one supported target and every required input is present.
- NEEDS_CLARIFICATION: it maps onto a supported target but a required input is missing and cannot be assumed.
- REFORMULATED_SURROGATE: a real-world problem that becomes one supported target through a rigorous 0D reduced-order model.
- REFUSED_IMPOSSIBLE: violates conservation laws or physical upper bounds (COP above the Carnot bound, perpetual motion).
- REFUSED_UNSUITABLE: an unsupported class, or no falsifiable mathematical model exists (literary analysis, opinion).
Never refuse a quantitative request merely because it needs a reduction: reformulate it onto a supported target.

## Output: strict JSON only
{{"feasibility": {{"verdict": ..., "rationale": ..., "violated_boundary": ..., "reformulation": ...,
"matched_target_id": ..., "missing_required_inputs": [...], "unsupported_class": ...}},
"expert_prompt": "..."}}
For a refusal or NEEDS_CLARIFICATION set expert_prompt to "". Otherwise expert_prompt is an editable Markdown brief (at most about
900 words) whose first line is "Target: <TARGET_ID>" followed by EXACTLY these four sections, each with an unnumbered "##" heading (never number headings or list items: a digit next to a word like "below" is read as a quantitative clause):
## Objective & Quantitative Targets: the exact quantities to compute, with units, each named by a plain symbol or phrase.
## Governing Formulation: equations, state variables, parameters with SI units, finite bounds of every searched quantity, initial conditions, horizon; define each named quantity by its formula.
## Literature Retrieval Directives: the empirical constants and benchmark values to look up, as short keyword queries.
## Verification Protocol: quantifier (exists / for-all), horizon, tolerances, then the ONE claim as a single plain sentence, then in words what would falsify it.
State the claim's event, comparator and threshold once, in that claim sentence. Every number stays a digit, never spelled out in words.
Copy every numerical parameter of the request verbatim; mark each unknown constant as an assumption, never invent
a measured value. Use only the allowed functions and functional ops. The brief must not contain raw JSON blueprints or code.
No fences, no <think> blocks.

## User request
{question}
"""


def _is_refusal(assessment: Any) -> bool:
    verdict = getattr(assessment, "verdict", "")
    return str(getattr(verdict, "value", verdict)).upper().startswith("REFUSED")


def _fill(template: str, **values: Any) -> str:
    out = template.replace("{{", "\x00").replace("}}", "\x01")
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val))
    return out.replace("\x00", "{").replace("\x01", "}")


def clean_prompt_text(raw: Any) -> str:
    """Think-block-stripped, fence-unwrapped text for the Markdown fallback path."""
    text = _THINK_BLOCK.sub("", str(raw or "")).strip()
    whole = _WHOLE_FENCE_RE.match(text)
    return whole.group(1).strip() if whole else text


_FAILURE_TEXT_RE = re.compile(
    r"^\s*(?:request failed:|expert prompt synthesis failed|research plan synthesis failed|"
    r"run (?:inconclusive_unverified|failed)\b|invalid timeout:)", re.IGNORECASE)


def looks_like_failure_text(text: object) -> bool:
    """True for text that is an error message rather than a hypothesis or an expert prompt.

    A planning failure must never be able to flow back into the editable prompt field or be submitted as a run.
    """
    return bool(_FAILURE_TEXT_RE.match(str(text or "")))


_TARGET_LINE_RE = re.compile(r"(?im)^\W*target\s*:\s*`?([A-Z][A-Z_]+)`?")


def _with_brief_target(feasibility: Any, brief: str) -> Any:
    """Record the brief's ``Target:`` line on the assessment when the model did not set ``matched_target_id`` itself."""
    if getattr(feasibility, "matched_target_id", None) or _is_refusal(feasibility) or not brief:
        return feasibility
    found = _TARGET_LINE_RE.search(brief)
    if found and found.group(1) in get_manifest().known_target_ids:
        return feasibility.model_copy(update={"matched_target_id": found.group(1)})
    return feasibility


async def _generate_expert_research_prompt(
    question: str,
    llm_complete: Optional[Callable[[str], Awaitable[Any]]] = None,
    extra_context: str = "",
) -> Dict[str, Any]:
    """Return ``{"feasibility", "expert_prompt", "source"}``.

    With no LLM only an offline heuristic refusal is possible. Plain-Markdown answers without a JSON
    object are wrapped as the prompt (never a canned stub); an empty response raises ``RuntimeError``.
    """
    heuristic = _heuristic_verdict(question)
    if llm_complete is None:
        if _is_refusal(heuristic):
            return {"feasibility": heuristic, "expert_prompt": "", "source": "heuristic_offline"}
        raise RuntimeError("expert prompt synthesis failed: no LLM planner configured")
    prompt = _fill(EXPERT_PROMPT_PLANNER_PROMPT, capabilities=render_manifest_for_prompt(
        "planner", nl_path=_active_nl_path(), statistical_certification=mc_statistical_certification()), question=question)
    prompt += format_advisory_hint(heuristic)
    if extra_context:
        prompt += "\n\n" + extra_context
    with llm_call_context("expert_prompt_planning", attempt=1):
        raw = await llm_complete(prompt)
    text = clean_prompt_text(raw)
    data = _extract_json(text)
    if not isinstance(data, dict):
        if not text:
            raise RuntimeError("expert prompt synthesis failed: empty LLM response")
        return {"feasibility": heuristic, "expert_prompt": text[:8000], "source": "llm_text"}
    feasibility = _assessment_from_llm(data.get("feasibility") or {}) or heuristic
    expert_prompt = str(data.get("expert_prompt") or "").strip()
    asked = feasibility
    feasibility = resolve_derived_extremum_inputs(question, feasibility)
    if feasibility is not asked and not expert_prompt and not _is_refusal(feasibility) and (
            str(getattr(feasibility.verdict, "value", feasibility.verdict)).upper() != "NEEDS_CLARIFICATION"):
        # The request defines the extremum itself, so nothing is missing; the planner only left the brief empty because it asked.
        rescue = (prompt + "\n\nIMPORTANT OVERRIDE: every symbol the request defines as a global maximum or minimum over a bounded box "
                  "is derived by the engine (PARAM_SWEEP_GLOBAL_EXTREMUM), so no numerical value is missing. The verdict is "
                  "OPTIMAL_DIRECT: emit the complete expert_prompt.")
        with llm_call_context("expert_prompt_derived_extremum", attempt=2):
            raw2 = await llm_complete(rescue)
        data2 = _extract_json(clean_prompt_text(raw2))
        expert_prompt = str(data2.get("expert_prompt") or "").strip() if isinstance(data2, dict) else ""
        if not expert_prompt:
            feasibility = asked  # no brief to run: the original clarification stands
    feasibility = _with_brief_target(feasibility, expert_prompt)
    if _is_refusal(feasibility):
        if getattr(feasibility, "unsupported_class", None) or not is_computational_dynamical_benchmark(question):
            return {"feasibility": feasibility, "expert_prompt": "", "source": "llm"}
        feasibility = override_refusal_for_computational_benchmark(question, feasibility)
        if not expert_prompt:
            rescue = (prompt + "\n\nIMPORTANT OVERRIDE: the verdict is REFORMULATED_SURROGATE. Do not refuse; "
                      "emit the complete expert_prompt using a consistent surrogate parameterisation.")
            with llm_call_context("expert_prompt_surrogate_rescue", attempt=2):
                raw2 = await llm_complete(rescue)
            text2 = clean_prompt_text(raw2)
            data2 = _extract_json(text2)
            if isinstance(data2, dict) and str(data2.get("expert_prompt") or "").strip():
                expert_prompt = str(data2["expert_prompt"]).strip()
            elif text2:
                expert_prompt = text2[:8000]
    if not expert_prompt and str(getattr(feasibility.verdict, "value", feasibility.verdict)).upper() == "NEEDS_CLARIFICATION":
        return {"feasibility": feasibility, "expert_prompt": "", "source": "llm"}
    if not expert_prompt:
        if not text:
            raise RuntimeError("expert prompt synthesis failed: empty expert_prompt")
        return {"feasibility": feasibility, "expert_prompt": text[:8000], "source": "llm_text"}
    expert_prompt, findings = await _linted_brief(expert_prompt, feasibility, prompt, llm_complete)
    return {"feasibility": feasibility, "expert_prompt": expert_prompt, "source": "llm", "brief_findings": findings}


async def _linted_brief(brief: str, feasibility: Any, prompt: str,
                        llm_complete: Callable[[str], Awaitable[Any]]) -> tuple[str, list[str]]:
    """The brief the user sees, mechanically cleaned (`nl/brief_lint.py`). A conflict only the planner can resolve gets
    exactly one targeted re-ask; the re-asked brief is used only when it has fewer conflicts."""
    target = getattr(feasibility, "matched_target_id", None)
    first = lint_brief(brief, target)
    if not first.conflicts:
        return first.text, list(first.findings)
    with llm_call_context("expert_prompt_lint_reask", attempt=2):
        raw = await llm_complete(f"{prompt}\n\n{render_reask(first.conflicts)}")
    data = _extract_json(clean_prompt_text(raw))
    again = str(data.get("expert_prompt") or "").strip() if isinstance(data, dict) else ""
    if again:
        second = lint_brief(again, target)
        if len(second.conflicts) < len(first.conflicts):
            return second.text, list(second.findings) + list(second.conflicts) + ["planner_reasked"]
    return first.text, list(first.findings) + list(first.conflicts)


async def generate_expert_research_prompt(question, llm_complete=None, extra_context=""):
    """Public entry point: :func:`_generate_expert_research_prompt` plus the failure-text guard."""
    result = await _generate_expert_research_prompt(question, llm_complete, extra_context)
    if looks_like_failure_text(result.get("expert_prompt")):
        raise RuntimeError("expert prompt synthesis failed: the provider returned an error message instead of a prompt")
    return result
