"""Outer LLM agent (Layer 4): two-stage Pro-NL reasoning -> Flash-JSON translation.

Reasoning models reason worse while forced to emit structured JSON, so every high-reasoning outer step
(INIT_LOCK from goal prose, PROPOSE_HYPOTHESIS, RECONCILE_CONTRADICTION, FEASIBILITY_ASSESSMENT) is two calls:

  Call 1  `reasoning` tier, free-form Markdown prose. Input: the fixed-token StatelessCycleBrief (<= 6,000 tokens,
          Block A pinned verbatim). NO response_format, NO JSON schema, NO tool calling. Output: a ReasoningArtifact
          (<= 1,600 output tokens) persisted to the cycle diagnostics.
  Call 2  `fast` tier, pure translation. Input: ONLY the ReasoningArtifact, the exact valid id/port/constant inventory
          and the single strict Pydantic v2 target schema, decoded through Falsum's 4-tier JSON ladder
          (hypo_verify/llm/structured.py). Zero new scientific content.

PROPOSE_WIRING never needs Call 1: it is bypassed entirely when the exact name + Q^7 match is unique, and otherwise
is a single `fast` translation call.

Both calls reserve on the shared BudgetGovernor (scope OUTER_AGENT, role "reasoning" / "fast") before any socket
opens and reconcile afterwards; models are never hardcoded: tiers resolve from CLI flags, ARTIFAX_LLM_TIER_*,
then Falsum's own resolution (HYPO_LLM_TIER_*, provider env, config file, provider defaults).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, TypeVar

from pydantic import BaseModel, ValidationError

from hypo_verify.config import Tier, env_get, resolve_tier_model
from hypo_verify.llm.budget import estimate_prompt_tokens
from hypo_verify.llm.clients import ChatLLMClient
from hypo_verify.llm.deepseek import DeepSeekChatClient
from hypo_verify.llm.structured import call_structured_llm
from hypo_verify.llm.telemetry import llm_call_context

from ..schemas.errors import ConfigError
from ..schemas.llm_io import (
    AssumptionReconciliation, FeasibilityAssessment, HypothesisProposal, ReasoningArtifact, TaskSpecDraft, WiringIntent,
)

__all__ = ["TierConfig", "resolve_tier_config", "OuterLLMAgent", "TranslationFailed", "MAX_BRIEF_TOKENS",
           "REASONING_MAX_OUTPUT_TOKENS", "TRANSLATION_STAGE"]

M = TypeVar("M", bound=BaseModel)
MAX_BRIEF_TOKENS = 6000
REASONING_MAX_OUTPUT_TOKENS = 1600
TRANSLATION_STAGE = "artifax_outer_translate"  # unknown to Falsum's NL routing -> FAST tier
MAX_TRANSLATION_ATTEMPTS = 2

REASONING_SYSTEM = (
    "You are the senior propulsion and thermal-systems engineer of a closed-loop design agent. Every physical law you "
    "suggest is independently certified or refuted by a formal verifier before it is used, so reason carefully and "
    "conservatively. Think in plain Markdown prose: analyze the physics, the ranked bottlenecks, the refuted dead "
    "ends, dimensional consistency and the single best next engineering move. Do NOT write JSON, code, or any "
    "machine-readable schema; a separate translator will encode your conclusion. Keep the pinned constraints exactly "
    "as stated.")
TRANSLATOR_SYSTEM = (
    "You translate an engineer's written conclusion into one JSON object that matches the given schema exactly. Copy "
    "decisions, identifiers, bounds and formulas from the conclusion; never invent new physics, numbers or "
    "identifiers. Every identifier must come from the VALID INVENTORY. Respect every schema maxLength and pattern "
    "strictly and keep prose rationale fields concise. Return only the JSON object.")


class TranslationFailed(Exception):
    def __init__(self, step: str, error: str) -> None:
        super().__init__(f"{step}: {error}")
        self.step, self.error = step, error


@dataclass(frozen=True)
class TierConfig:
    provider: str
    reasoning_model: str
    fast_model: str
    api_key: str | None = None
    transport: Any = None  # optional httpx transport (offline tests)
    base_url: str | None = None


def _first(*values: str | None) -> str | None:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def resolve_tier_config(*, provider: str | None = None, reasoning_model: str | None = None,
                        fast_model: str | None = None, api_key: str | None = None, transport: Any = None,
                        base_url: str | None = None) -> TierConfig:
    """CLI flag > ARTIFAX_LLM_TIER_<TIER> > Falsum resolution (HYPO_LLM_TIER_<TIER>, provider env, file, defaults)."""
    prov = _first(provider, os.environ.get("ARTIFAX_LLM_PROVIDER"), env_get("LLM_PROVIDER"))
    if prov is None:
        raise ConfigError("LLM_PROVIDER_UNCONFIGURED", "set --provider or ARTIFAX_LLM_PROVIDER")
    prov = prov.lower()
    reasoning = _first(reasoning_model, os.environ.get("ARTIFAX_LLM_TIER_REASONING"),
                       resolve_tier_model(prov, Tier.REASONING))
    fast = _first(fast_model, os.environ.get("ARTIFAX_LLM_TIER_FAST"), resolve_tier_model(prov, Tier.FAST))
    if not reasoning or not fast:
        raise ConfigError("LLM_TIER_UNCONFIGURED", f"no reasoning/fast model resolvable for provider {prov!r}")
    return TierConfig(prov, reasoning, fast, api_key, transport, base_url)


class _RoleHook:
    """Budget hook bound to one outer-agent role: every wire request reserves scope OUTER_AGENT with that role."""
    default_scope = "OUTER_AGENT"

    def __init__(self, governor: Any, role: str, cycle_id: int) -> None:
        self.governor, self.role, self.cycle_id = governor, role, cycle_id
        self.reservations: list[str] = []

    def reserve(self, *, scope: str, cycle_id: int, model_id: str, prompt_tokens_est: int,
                max_output_tokens: int) -> str:
        del scope, cycle_id
        rid = self.governor.reserve(scope="OUTER_AGENT", cycle_id=self.cycle_id, model_id=model_id,
                                    prompt_tokens_est=prompt_tokens_est, max_output_tokens=max_output_tokens,
                                    role=self.role)
        self.reservations.append(rid)
        return rid

    def reconcile(self, reservation_id: str, **kw: Any) -> None:
        self.governor.reconcile(reservation_id, **kw)


@dataclass
class CallRecord:
    step: str
    role: str
    model_id: str
    input_tokens: int
    output_tokens: int
    schema_name: str | None = None


@dataclass
class OuterLLMAgent:
    tiers: TierConfig
    governor: Any
    diagnostics: Callable[[str, dict[str, Any]], None] | None = None
    calls: list[CallRecord] = field(default_factory=list)

    # --------------------------------------------------------------------------------------------------- clients
    def _client(self, model: str, tier: Tier, role: str, cycle_id: int) -> Any:
        hook = _RoleHook(self.governor, role, cycle_id)
        if self.tiers.provider == "deepseek" and self.tiers.transport is None:
            return DeepSeekChatClient(tier=tier, api_key=self.tiers.api_key, model=model,
                                      base_url=self.tiers.base_url, budget_hook=hook)
        return ChatLLMClient(provider=self.tiers.provider, model=model, api_key=self.tiers.api_key,
                             base_url=self.tiers.base_url, tier=tier, transport=self.tiers.transport,
                             budget_hook=hook)

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.diagnostics is not None:
            self.diagnostics(kind, payload)

    # ------------------------------------------------------------------------------------------------- Call 1
    def reason(self, step: str, brief: str, *, cycle_id: int) -> ReasoningArtifact:
        messages = [{"role": "system", "content": REASONING_SYSTEM}, {"role": "user", "content": brief}]
        est = estimate_prompt_tokens(messages)
        if est > MAX_BRIEF_TOKENS:
            raise ConfigError("CYCLE_BRIEF_OVER_CAP", f"brief estimate {est} > {MAX_BRIEF_TOKENS} tokens")
        client = self._client(self.tiers.reasoning_model, Tier.REASONING, "reasoning", cycle_id)
        with llm_call_context(phase=f"artifax_{step.lower()}", tier="reasoning", attempt=1):
            if isinstance(client, DeepSeekChatClient):
                text = client.generate(messages, temperature=0.2, max_tokens=REASONING_MAX_OUTPUT_TOKENS,
                                       thinking=False)  # raw NL mode; disable hidden CoT burn on bounded budget
            else:
                text = client.generate(messages, temperature=0.2, max_tokens=REASONING_MAX_OUTPUT_TOKENS)  # raw NL mode
        resp = client._last_response
        tin, tout = (resp.input_tokens, resp.output_tokens) if resp is not None else (est, 0)
        res_id = client.budget_hook.reservations[-1] if client.budget_hook.reservations else ""
        art = ReasoningArtifact(step=step, cycle_id=cycle_id, model_id=self.tiers.reasoning_model,
                                text=(text or "").strip(), input_tokens=tin, output_tokens=tout, reservation_id=res_id)
        self.calls.append(CallRecord(step, "reasoning", self.tiers.reasoning_model, tin, tout))
        self._emit("REASONING_ARTIFACT", art.model_dump(mode="json"))
        return art

    # ------------------------------------------------------------------------------------------------- Call 2
    def translate(self, step: str, source_text: str, model: type[M], inventory: Mapping[str, Any], *, cycle_id: int,
                  validate: Callable[[M], str | None] | None = None) -> M:
        schema = model.model_json_schema()
        inv = json.dumps(inventory, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        error = ""
        for attempt in range(1, MAX_TRANSLATION_ATTEMPTS + 1):
            user = (f"ENGINEER CONCLUSION\n{source_text}\n\nVALID INVENTORY\n{inv}\n\nTARGET SCHEMA {model.__name__}"
                    + (f"\n\nPREVIOUS ATTEMPT WAS REJECTED: {error}" if error else ""))
            messages = [{"role": "system", "content": TRANSLATOR_SYSTEM}, {"role": "user", "content": user}]
            client = self._client(self.tiers.fast_model, Tier.FAST, "fast", cycle_id)
            res = call_structured_llm(stage=TRANSLATION_STAGE, messages=messages, schema=schema,
                                      schema_name=model.__name__, provider=self.tiers.provider,
                                      api_key=self.tiers.api_key or "", tier_overrides={"fast": self.tiers.fast_model},
                                      injected_client=client)
            self.calls.append(CallRecord(step, "fast", self.tiers.fast_model, res.input_tokens, res.output_tokens,
                                         model.__name__))
            if not res.ok or res.parsed is None:
                error = res.error or "no JSON object"
                continue
            try:
                obj = model.model_validate(res.parsed)
            except ValidationError as exc:
                error = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:6])
                continue
            problem = validate(obj) if validate else None
            if problem:
                error = problem
                continue
            self._emit("TRANSLATION", {"step": step, "schema": model.__name__, "attempt": attempt,
                                       "tier_used": res.tier_used, "parsed": obj.model_dump(mode="json")})
            return obj
        self._emit("TRANSLATION_FAILED", {"step": step, "schema": model.__name__, "error": error})
        raise TranslationFailed(step, error)

    def two_stage(self, step: str, brief: str, model: type[M], inventory: Mapping[str, Any], *, cycle_id: int,
                  validate: Callable[[M], str | None] | None = None) -> tuple[M, ReasoningArtifact]:
        art = self.reason(step, brief, cycle_id=cycle_id)
        if not art.text:
            raise TranslationFailed(step, "reasoning call returned no text")
        return self.translate(step, art.text, model, inventory, cycle_id=cycle_id, validate=validate), art

    # ------------------------------------------------------------------------------------------- the four steps
    def init_lock(self, goal_text: str, inventory: Mapping[str, Any], *, cycle_id: int = 0,
                  validate: Callable[[TaskSpecDraft], str | None] | None = None) -> TaskSpecDraft:
        brief = ("## Goal (verbatim)\n" + goal_text.strip() + "\n\n## Task\nState the design variables with SI units and "
                 "bounds, the objectives (direction, reference point), the hard constraints with thresholds, the "
                 "locked physical constants and the required subsystems. Use prose only.")
        return self.two_stage("INIT_LOCK", brief, TaskSpecDraft, inventory, cycle_id=cycle_id, validate=validate)[0]

    def propose_hypothesis(self, brief: str, inventory: Mapping[str, Any], *, cycle_id: int,
                           validate: Callable[[HypothesisProposal], str | None] | None = None) -> HypothesisProposal:
        return self.two_stage("PROPOSE_HYPOTHESIS", brief, HypothesisProposal, inventory, cycle_id=cycle_id,
                              validate=validate)[0]

    def reconcile_contradiction(self, brief: str, inventory: Mapping[str, Any], *, cycle_id: int,
                                validate=None) -> AssumptionReconciliation:
        return self.two_stage("RECONCILE_CONTRADICTION", brief, AssumptionReconciliation, inventory,
                              cycle_id=cycle_id, validate=validate)[0]

    def assess_feasibility(self, brief: str, inventory: Mapping[str, Any], *, cycle_id: int,
                           validate=None) -> FeasibilityAssessment:
        return self.two_stage("FEASIBILITY_ASSESSMENT", brief, FeasibilityAssessment, inventory, cycle_id=cycle_id,
                              validate=validate)[0]

    def propose_wiring(self, description: str, inventory: Mapping[str, Any], *, cycle_id: int,
                       validate=None) -> WiringIntent:
        """Mechanical step: single fast-tier translation (only reached when deterministic wiring is ambiguous)."""
        return self.translate("PROPOSE_WIRING", description, WiringIntent, inventory, cycle_id=cycle_id,
                              validate=validate)
