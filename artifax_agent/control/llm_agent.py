"""Outer LLM agent (Layer 4): two-stage Pro-NL reasoning -> Flash-JSON translation.

Reasoning models reason worse while forced to emit structured JSON, so every high-reasoning outer step
(INIT_LOCK from goal prose, PROPOSE_HYPOTHESIS, RECONCILE_CONTRADICTION, FEASIBILITY_ASSESSMENT) is two calls:

  Call 1  `reasoning` tier, free-form Markdown prose. Input: the fixed-token StatelessCycleBrief (<= 6,000 tokens,
          Block A pinned verbatim). NO response_format, NO JSON schema, NO tool calling. Output: a ReasoningArtifact
          (<= 4,096 output tokens, one bounded continuation if the provider reports finish_reason "length") persisted to
          the cycle diagnostics.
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

import hashlib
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
from hypo_verify.llm.nl_routing import resolve_nl_stage_route
from hypo_verify.llm.telemetry import llm_call_context

from ..governance import provider_errors as _pe
from ..governance.budget_governor import FAST_MIN_SAFE_OUTPUT_TOKENS, REASONING_MIN_SAFE_OUTPUT_TOKENS
from ..schemas.errors import ConfigError
from ..falsum_seam.client import MODE_A_FALLBACK_MAX_TOKENS
from .repair_guard import CALL1_EMPTY_REASONING, COMPACT_RETRY_DIRECTIVE, RepairGuard
from .form_projection import (
    MODE_B_TARGETS, binding_from_inventory, diagnostic_fields, disambiguate_case_collisions, expected_schema_version, form_guidance, preflight_form,
    homogenise_zero_balances, merge_repair_skeleton, prune_unknown_form_fields, canonicalize_scientific_literals, render_repair_feedback, target_schema,
)
from .sound_bounds import drop_unused_inputs, normalize_form, preflight_with_rewrite
from ..schemas.llm_io import (
    SLUG_PATTERN, AssumptionReconciliation, FeasibilityAssessment, HypothesisProposal, NlBriefOut, ReasoningArtifact,
    TaskSpecDelta, TaskSpecDraft, WiringIntent, normalize_cosmetic_slugs,
)

__all__ = ["TierConfig", "resolve_tier_config", "OuterLLMAgent", "TranslationFailed", "MAX_BRIEF_TOKENS",
           "REASONING_MAX_OUTPUT_TOKENS", "CONTINUATION_MAX_OUTPUT_TOKENS", "INIT_LOCK_TRANSLATION_ATTEMPTS",
           "TRANSLATION_STAGE", "PROJECTION_STAGE", "MAX_PROJECTION_ATTEMPTS", "HYPOTHESIS_TRANSLATION_ATTEMPTS",
           "disambiguate_candidate_id", "hypothesis_guidance", "MODE_A_FALLBACK_AFTER", "MODE_A_MAX_PER_BOTTLENECK",
           "MODE_A_COOLDOWN_CYCLES"]

M = TypeVar("M", bound=BaseModel)
FORM_SCHEMA_NAME = "TargetForm"
_FORMLESS_INTENTS = ("CERTIFY_PHYSICAL_UPPER_BOUND", "TEST_GLOBAL_INFEASIBILITY")
#: intents that ADMIT a law: only these may have their input boxes snapped or their box-wide claim re-derived
_CONSTRUCTIVE_INTENTS = ("NEW_SUBSYSTEM_MODEL", "EXTEND_VALIDITY_DOMAIN", "UPGRADE_MODEL_FIDELITY")
MAX_BRIEF_TOKENS = 6000
REASONING_MAX_OUTPUT_TOKENS = 4096
CONTINUATION_MAX_OUTPUT_TOKENS = 2048
TRANSLATION_STAGE = "artifax_outer_translate"  # unknown to Falsum's NL routing -> FAST tier
PROJECTION_STAGE = "artifax_outer_project"  # Mode B target-form projection, also FAST tier
MAX_TRANSLATION_ATTEMPTS = 2
HYPOTHESIS_TRANSLATION_ATTEMPTS = 3  # one more repair round: a rejected proposal costs a whole Pro call (Call 1)
INIT_LOCK_TRANSLATION_ATTEMPTS = 3  # the lock is the one step whose failure ends the whole run: one more repair round
_DIRECT_LOCK_CONSTRAINTS = (
    "Preserve each explicit hard constraint's original metric symbol and comparator. Against a fixed named constant, "
    "use its stated value and unit as the threshold (keep the constant locked); do not eliminate the physical output "
    "or replace it with a synthetic algebraic bound. Use rhs_expr only when the stated right-hand side depends on a "
    "variable or coupled expression. For every rhs_expr, check that the metric and expression both have the exact "
    "declared SI dimension and scale, with dimensional literals referenced by locked constant name. Objective and "
    "constraint ids preserve the goal's full physical noun phrases rather than abbreviating them."
)
MAX_PROJECTION_ATTEMPTS = 4
MODE_A_FALLBACK_AFTER = 2  # exhausted Mode B projections on one (target, bottleneck) before a per-cycle Mode A fallback
MODE_A_MAX_PER_BOTTLENECK = 3  # Mode A fallbacks spent on one (target, bottleneck); a repeated brief is never re-spent
MODE_A_COOLDOWN_CYCLES = 1
NL_BRIEF_TRANSLATION_TOKENS = 3000  # worst-case tokens of the Flash call that writes the Mode A brief when none exists
NL_BRIEF_ATOMIC_GUIDANCE = (
    "Write ONE atomic closed-form physical claim that can be verified independently. Do not fold a multi-step "
    "derivation or a chain of intermediate geometric/physical quantities into one monolithic brief. If the engineer's "
    "conclusion depends on intermediate quantities, state only the immediate bottleneck relation and name its certified "
    "inputs; decomposition into upstream/downstream components is the control loop's job. Keep the brief compact and "
    "dimensionally explicit."
)
DEFAULT_PROJECTION_ATTEMPT_TOKENS = 7000  # planning estimate of one Flash projection attempt before any was measured
PROJECTION_MEMORY_PER_KEY = 3  # failure fingerprints of earlier cycles shown to the next projection (bounded)

REASONING_SYSTEM = (
    "You are the senior systems engineer of a closed-loop design agent (any engineering domain). Every physical law you "
    "suggest is independently certified or refuted by a formal verifier before it is used, so reason carefully and "
    "conservatively. Think in plain Markdown prose: analyze the physics, the ranked bottlenecks, the refuted dead "
    "ends, dimensional consistency and the single best next engineering move. A law for a quantity must PREDICT its "
    "value: never substitute a one-sided bound or an ideal limit, which overstates a design that optimizes or limits "
    "it; solve a coupled or implicit relation in closed form instead. Do NOT write JSON, code, or any "
    "machine-readable schema; a separate translator will encode your conclusion. Keep the pinned constraints exactly "
    "as stated. Budget your reply: finish the derivation and END with the final explicit law and the single claim; a "
    "reply cut off mid-derivation is discarded.")
TRANSLATOR_SYSTEM = (
    "You translate an engineer's written conclusion into one JSON object that matches the given schema exactly. Copy "
    "decisions, identifiers, bounds and formulas from the conclusion; never invent new physics, numbers or "
    "identifiers. Every identifier must come from the VALID INVENTORY. Respect every schema maxLength and pattern "
    "strictly and keep prose rationale fields concise. Return only the JSON object.")


def hypothesis_guidance(inventory: Mapping[str, Any]) -> str:
    """Identifier rules appended to every HypothesisProposal translation prompt (Call 2 only; Call 1 stays free prose)."""
    taken = sorted(str(i) for i in (inventory.get("active_component_ids") or ()))
    conflicting = sorted(str(i) for i in (inventory.get("conflicting_classical_component_ids") or ()))
    shbt_rule = (f"- CONDITIONAL SHBT SUPERSESSION: conflicting classical component ids are {json.dumps(conflicting)}. "
                 "When translating a proposal that replaces one with a listed shbt_law_id, copy that exact id into "
                 "supersedes_component_id.\n" if conflicting else "")
    return (
        "IDENTIFIER RULES\n"
        f"- target_subsystem and candidate_component_id must each match {SLUG_PATTERN} "
        "(lowercase letters, digits and underscores only; start with a letter; 2 to 48 characters; no spaces or hyphens).\n"
        f"- ALREADY TAKEN component ids (DO NOT REUSE as candidate_component_id; mention one only in "
        f"supersedes_component_id when you intentionally supersede that component): {json.dumps(taken)}.\n"
        "- candidate_component_id must be a NEW id that is not in that list.\n"
        "- addresses_bottleneck_id must be copied verbatim from bottleneck_ids; leave structured_target_form null.\n"
        + shbt_rule +
        "- Factor correlated denominator subtractions A(x) - B(x) into sums/products of manifestly positive terms.")


def _brief_fingerprint(brief: str) -> str:
    return hashlib.sha256(" ".join(brief.lower().split()).encode("utf-8")).hexdigest()[:16]


def disambiguate_candidate_id(proposal: HypothesisProposal, taken: set[str] | frozenset[str], cycle_id: int,
                              ) -> HypothesisProposal:
    """A non-superseding proposal that reuses an active component id gets a deterministic unique suffixed id
    (`<base>_c<cycle>`, then `_2`, `_3`, ...; always <= 48 characters). Only the cosmetic id changes: the law, its units and
    the claim are untouched, and the duplicate-physics filter downstream still sees the unchanged form."""
    cid = proposal.candidate_component_id
    if proposal.supersedes_component_id is not None or cid not in taken:
        return proposal
    n = 0
    while True:
        suffix = f"_c{cycle_id}" + (f"_{n}" if n else "")
        cand = cid[: 48 - len(suffix)].rstrip("_") + suffix
        if cand not in taken:
            return proposal.model_copy(update={"candidate_component_id": cand})
        n = n + 1 if n else 2


class TranslationFailed(Exception):
    """`fingerprint`: compact, bounded structured memory of the failure (verifier code, offending entry/expression), never
    model prose; the control loop stores it in the next cycle's brief so the identical invalid form is not re-proposed."""

    def __init__(self, step: str, error: str, *, fingerprint: str = "", code: str = "",
                 diagnostic_payload: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{step}: {error}")
        self.step, self.error, self.fingerprint, self.code = step, error, fingerprint, code
        self.proposal: dict[str, Any] | None = None
        self.diagnostic_payload = dict(diagnostic_payload or {})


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

    def __init__(self, governor: Any, role: str, cycle_id: int,
                 cancel_check: Callable[[], str | None] | None = None) -> None:
        self.governor, self.role, self.cycle_id = governor, role, cycle_id
        self.cancel_check = cancel_check
        self.reservations: list[str] = []

    def reserve(self, *, scope: str, cycle_id: int, model_id: str, prompt_tokens_est: int,
                max_output_tokens: int) -> str:
        del scope, cycle_id
        if self.cancel_check is not None and self.cancel_check() == "stop":
            from ..schemas.falsum_envelope import BudgetExceededAbort
            raise BudgetExceededAbort("user_stop", 0.0, 0.0, "stopped by user (USER_STOP)")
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
    projection_failures: dict[str, int] = field(default_factory=dict)
    shbt_laws: dict[str, Any] = field(default_factory=dict)  # routed pack laws; EMPTY under STANDARD (no leakage)
    cancel_check: Callable[[], str | None] | None = None
    mode_a_attempts: dict[str, list[str]] = field(default_factory=dict)  # (target:bottleneck) -> Mode A brief fingerprints spent
    projection_memory: dict[str, list[str]] = field(default_factory=dict)  # (target:bottleneck) -> failure fingerprints
    mode_a_cooldown: dict[str, int] = field(default_factory=dict)  # (target:bottleneck) -> last inclusive cooldown cycle
    last_projection_failure: TranslationFailed | None = None
    init_max_output_tokens: int | None = None  # explicit per-call INIT_LOCK ceiling; adaptive affordability may lower it

    # --------------------------------------------------------------------------- deterministic Mode B -> Mode A state
    def export_mode_state(self) -> dict[str, Any]:
        """JSON-able escalation state: the control loop persists counts, attempts, fingerprints, and cooldowns in context."""
        return {"projection_failures": dict(self.projection_failures),
                "mode_a_attempts": {k: list(v) for k, v in self.mode_a_attempts.items()},
                "projection_memory": {k: list(v) for k, v in self.projection_memory.items()},
                "mode_a_cooldown": dict(self.mode_a_cooldown)}

    def load_mode_state(self, state: Mapping[str, Any] | None) -> None:
        if not state:
            return
        self.projection_failures = {str(k): int(v) for k, v in (state.get("projection_failures") or {}).items()}
        self.mode_a_attempts = {str(k): [str(x) for x in v] for k, v in (state.get("mode_a_attempts") or {}).items()}
        self.projection_memory = {str(k): [str(x) for x in v] for k, v in (state.get("projection_memory") or {}).items()}
        self.mode_a_cooldown = {str(k): int(v) for k, v in (state.get("mode_a_cooldown") or {}).items()}

    def cool_down_mode_a(self, proposal: HypothesisProposal, cycle_id: int) -> None:
        """Pause the prose fallback for this bottleneck through the configured inclusive cycle window."""
        key = self._mode_key(proposal)
        self.mode_a_cooldown[key] = int(cycle_id) + MODE_A_COOLDOWN_CYCLES

    @staticmethod
    def _mode_key(proposal: HypothesisProposal) -> str:
        """(target, bottleneck): stable across cycles and independent of model-chosen component/subsystem labels."""
        return f"{proposal.falsum_target_id}:{proposal.addresses_bottleneck_id or proposal.target_subsystem}"

    def _cycle_headroom(self, cycle_id: int) -> int | None:
        gov = getattr(self, "governor", None)
        fn = getattr(gov, "cycle_headroom_tokens", None)
        if fn is None:
            return None
        try:
            return int(fn(cycle_id))
        except Exception:  # noqa: BLE001 - planning input only; enforcement stays in reserve()
            return None

    def _init_output_override(self, step: str, requested: int) -> int:
        """Explicit user ceiling for INIT_LOCK output calls (constructor first, then environment)."""
        if step != "INIT_LOCK":
            return int(requested)
        raw: Any = getattr(self, "init_max_output_tokens", None)
        if raw is None:
            raw = os.environ.get("ARTIFAX_INIT_MAX_OUTPUT_TOKENS")
        if raw in (None, ""):
            return int(requested)
        try:
            override = int(raw)
        except (TypeError, ValueError):
            return int(requested)
        return max(1, min(int(requested), override))

    def _adaptive_output_tokens(self, *, model_id: str, messages: list[dict[str, str]], requested: int,
                                min_safe_tokens: int, step: str, cycle_id: int, role: str) -> int:
        """Clamp the wire max_tokens to what the remaining budget can reserve, never below the caller's safe floor.

        If even the floor is unaffordable the request is left unchanged and the normal `reserve()` denial fires before a
        socket opens. That deliberate fail-closed path is what the preflight minimum budget diagnostic is designed to
        explain before a doomed run is created."""
        req = self._init_output_override(step, requested)
        gov = getattr(self, "governor", None)
        affordable_fn = getattr(gov, "affordable_max_output_tokens", None)
        if not callable(affordable_fn):
            return req
        try:
            affordable = int(affordable_fn(model_id, estimate_prompt_tokens(messages), req, min_safe_tokens,
                                           cycle_id=cycle_id))
        except Exception:  # noqa: BLE001 - affordability is advisory; reserve() remains authoritative
            return req
        if affordable < req and affordable >= min_safe_tokens:
            self._emit("OUTPUT_TOKEN_CLAMPED", {"step": step, "role": role, "model": model_id,
                                                "requested_max_tokens": req, "max_tokens": affordable,
                                                "min_safe_tokens": min_safe_tokens})
            return affordable
        return req

    # --------------------------------------------------------------------------------------------------- clients
    def _client(self, model: str, tier: Tier, role: str, cycle_id: int) -> Any:
        hook = _RoleHook(self.governor, role, cycle_id, cancel_check=self.cancel_check)
        if self.tiers.provider == "deepseek" and self.tiers.transport is None:
            if not (self.tiers.api_key or os.environ.get("DEEPSEEK_API_KEY")):
                raise ConfigError("LLM_API_KEY_UNCONFIGURED", "set DEEPSEEK_API_KEY before starting a DeepSeek run")
            return DeepSeekChatClient(tier=tier, api_key=self.tiers.api_key, model=model,
                                      base_url=self.tiers.base_url, budget_hook=hook)
        return ChatLLMClient(provider=self.tiers.provider, model=model, api_key=self.tiers.api_key,
                             base_url=self.tiers.base_url, tier=tier, transport=self.tiers.transport,
                             budget_hook=hook)

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.diagnostics is not None:
            self.diagnostics(kind, payload)

    # ------------------------------------------------------------------------------------------------- Call 1
    def _refund(self, client: Any) -> None:
        """Zero the charge of this client's PROVIDER_ERROR reservations (a connection failure sent nothing)."""
        refund = getattr(self.governor, "refund_unsent", None)
        hook = getattr(client, "budget_hook", None)
        if refund is not None and hook is not None and hook.reservations:
            n = refund(list(hook.reservations))
            if n:
                self._emit("PROVIDER_CONNECTION_REFUNDED", {"reservations": n})

    def _generate(self, messages: list[dict[str, str]], step: str, cycle_id: int, max_tokens: int) -> tuple[Any, str]:
        """One Call-1 wire request. A connection failure (nothing sent) is refunded and retried with backoff."""
        max_tokens = self._adaptive_output_tokens(
            model_id=self.tiers.reasoning_model, messages=messages, requested=max_tokens,
            min_safe_tokens=REASONING_MIN_SAFE_OUTPUT_TOKENS, step=step, cycle_id=cycle_id, role="reasoning")

        def attempt() -> tuple[Any, str]:
            client = self._client(self.tiers.reasoning_model, Tier.REASONING, "reasoning", cycle_id)
            try:
                with llm_call_context(phase=f"artifax_{step.lower()}", tier="reasoning", attempt=1):
                    if isinstance(client, DeepSeekChatClient):
                        text = client.generate(messages, temperature=0.2, max_tokens=max_tokens,
                                               thinking=False)  # raw NL mode; disable hidden CoT burn on bounded budget
                    else:
                        text = client.generate(messages, temperature=0.2, max_tokens=max_tokens)  # raw NL mode
            except Exception as exc:  # noqa: BLE001
                if _pe.is_unsent_connection_error(exc):
                    self._refund(client)
                raise
            return client, text

        return _pe.retry_unsent(attempt, on_failure=lambda exc: self._emit(
            "PROVIDER_CONNECTION_RETRY", {"step": step, "error": str(exc)[:200]}))

    def reason(self, step: str, brief: str, *, cycle_id: int) -> ReasoningArtifact:
        messages = [{"role": "system", "content": REASONING_SYSTEM}, {"role": "user", "content": brief}]
        est = estimate_prompt_tokens(messages)
        if est > MAX_BRIEF_TOKENS:
            raise ConfigError("CYCLE_BRIEF_OVER_CAP", f"brief estimate {est} > {MAX_BRIEF_TOKENS} tokens")
        client, text = self._generate(messages, step, cycle_id, REASONING_MAX_OUTPUT_TOKENS)
        resp = client._last_response
        tin, tout = (resp.input_tokens, resp.output_tokens) if resp is not None else (est, 0)
        res_id = client.budget_hook.reservations[-1] if client.budget_hook.reservations else ""
        truncated = resp is not None and getattr(resp, "finish_reason", None) == "length"
        if truncated:
            # P1-2: a derivation cut off mid-equation reaches Call 2 / Mode B half written. One bounded continuation.
            self._emit("REASONING_TRUNCATED", {"step": step, "output_tokens": tout, "cap": REASONING_MAX_OUTPUT_TOKENS})
            cont = messages + [
                {"role": "assistant", "content": text or ""},
                {"role": "user", "content": "Your reply was cut off by the output limit. Continue exactly where it stopped "
                 "without repeating earlier text: finish the derivation and END with the final explicit law, with every "
                 "parameter value and SI unit, and the single claim."}]
            if estimate_prompt_tokens(cont) <= MAX_BRIEF_TOKENS + REASONING_MAX_OUTPUT_TOKENS:
                client2, more = self._generate(cont, step, cycle_id, CONTINUATION_MAX_OUTPUT_TOKENS)
                r2 = client2._last_response
                text = (text or "") + ("\n" if text and not str(text).endswith("\n") else "") + (more or "")
                if r2 is not None:
                    tin, tout = tin + r2.input_tokens, tout + r2.output_tokens
                    truncated = getattr(r2, "finish_reason", None) == "length"
                    res_id = client2.budget_hook.reservations[-1] if client2.budget_hook.reservations else res_id
                self._emit("REASONING_CONTINUED", {"step": step, "still_truncated": truncated})
        art = ReasoningArtifact(step=step, cycle_id=cycle_id, model_id=self.tiers.reasoning_model,
                                text=(text or "").strip(), input_tokens=tin, output_tokens=tout, reservation_id=res_id,
                                truncated=bool(truncated))
        self.calls.append(CallRecord(step, "reasoning", self.tiers.reasoning_model, tin, tout))
        self._emit("REASONING_ARTIFACT", art.model_dump(mode="json"))
        return art

    def _call_structured(self, *, step: str, **kwargs: Any) -> Any:
        """Call the structured stage while keeping the subclass-compatible `_structured` signature unchanged."""
        prior = getattr(self, "_active_structured_step", None)
        self._active_structured_step = step
        try:
            return self._structured(**kwargs)
        finally:
            if prior is None:
                self.__dict__.pop("_active_structured_step", None)
            else:
                self._active_structured_step = prior

    def _structured(self, *, stage: str, messages: list[dict[str, str]], schema: dict[str, Any], schema_name: str,
                    cycle_id: int) -> Any:
        """One structured Call-2 request; a connection failure (nothing sent) is refunded and retried with backoff."""
        step = str(getattr(self, "_active_structured_step", "") or "")
        route = resolve_nl_stage_route(stage, provider=self.tiers.provider)
        max_tokens = self._adaptive_output_tokens(
            model_id=self.tiers.fast_model, messages=messages, requested=route.max_tokens,
            min_safe_tokens=FAST_MIN_SAFE_OUTPUT_TOKENS, step=step, cycle_id=cycle_id, role="fast")
        routing_overrides = {stage: {"max_tokens": max_tokens}} if max_tokens != route.max_tokens else None
        attempt = 0
        while True:
            client = self._client(self.tiers.fast_model, Tier.FAST, "fast", cycle_id)
            res = call_structured_llm(stage=stage, messages=messages, schema=schema, schema_name=schema_name,
                                      provider=self.tiers.provider, api_key=self.tiers.api_key or "",
                                      tier_overrides={"fast": self.tiers.fast_model}, injected_client=client,
                                      routing_overrides=routing_overrides)
            if res.ok or not _pe.is_unsent_connection_text(res.error):
                return res
            self._refund(client)
            self._emit("PROVIDER_CONNECTION_RETRY", {"step": schema_name, "error": str(res.error)[:200]})
            if attempt >= _pe.MAX_CONNECTION_RETRIES:
                return res
            _pe.sleep(_pe.backoff_seconds(attempt))
            attempt += 1

    # ------------------------------------------------------------------------------------------------- Call 2
    def translate(self, step: str, source_text: str, model: type[M], inventory: Mapping[str, Any], *, cycle_id: int,
                  validate: Callable[[M], str | None] | None = None, max_attempts: int | None = None,
                  guidance: str = "", repair: Callable[[M], M] | None = None) -> M:
        """`guidance`: extra prompt rules (identifier format, taken ids). `repair`: deterministic cosmetic fix applied
        to a schema-valid object before `validate` (never touches physics). Cosmetic identifier fields of the parsed JSON
        are slug-normalized before schema validation (`normalize_cosmetic_slugs`); a rejection reason is fed back verbatim."""
        schema = model.model_json_schema()
        inv = json.dumps(inventory, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        error = ""
        validation_error = ""
        draft_inventory = ""
        guard = RepairGuard()   # monotonic repair: a retry that regresses is rolled back to the best attempt's feedback
        attempts = max_attempts or MAX_TRANSLATION_ATTEMPTS
        for attempt in range(1, attempts + 1):
            if attempt > 1 and step == "INIT_LOCK":
                self._emit("INIT_LOCK_TRANSLATION_RETRY", {"attempt": attempt, "error": error})
            user = (f"ENGINEER CONCLUSION\n{source_text}\n\nVALID INVENTORY\n{inv}\n\nTARGET SCHEMA {model.__name__}"
                    + (f"\n\n{guidance}" if guidance else "")
                    + (f"\n\nPREVIOUS ATTEMPT WAS REJECTED: {error}{draft_inventory}\nThis was attempt {attempt - 1} of {attempts}. Fix "
                       "exactly this problem and return the complete corrected JSON object." if error else ""))
            messages = [{"role": "system", "content": TRANSLATOR_SYSTEM}, {"role": "user", "content": user}]
            res = self._call_structured(step=step, stage=TRANSLATION_STAGE, messages=messages, schema=schema,
                                        schema_name=model.__name__, cycle_id=cycle_id)
            self.calls.append(CallRecord(step, "fast", self.tiers.fast_model, res.input_tokens, res.output_tokens,
                                         model.__name__))
            if not res.ok or res.parsed is None:
                error = res.error or "no JSON object"
                if not guard.observe(error, context=draft_inventory):
                    error, draft_inventory = self._rollback(step, guard, attempt)
                continue
            parsed, normalized = normalize_cosmetic_slugs(model.__name__, res.parsed)
            try:
                obj = model.model_validate(parsed)
            except ValidationError as exc:
                error = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:6])
                if not guard.observe(error, context=draft_inventory):
                    error, draft_inventory = self._rollback(step, guard, attempt)
                continue
            if repair is not None:
                repaired = repair(obj)
                if repaired is not obj:
                    before = obj.model_dump(mode="json")
                    normalized = [*normalized, *[k for k, v in repaired.model_dump(mode="json").items() if before[k] != v]]
                obj = repaired
            problem = validate(obj) if validate else None
            if problem:
                error = problem
                validation_error = problem
                if isinstance(obj, TaskSpecDraft):
                    symbol_units = {x.name: x.unit_expr for x in (*obj.design_variables, *obj.global_constants)}
                    symbol_units.update((x.metric_port, x.unit_expr) for x in (*obj.objectives, *obj.constraints)
                                        if x.metric_port not in symbol_units)
                    draft_inventory = "\nPrevious draft symbol/unit inventory (subject to correction): " + json.dumps(
                        symbol_units, sort_keys=True,
                    )
                if not guard.observe(error, candidate="V", context=draft_inventory):
                    error, draft_inventory = self._rollback(step, guard, attempt)
                    if guard.best is not None and guard.best.candidate == "V":
                        validation_error = error
                continue
            self._emit("TRANSLATION", {"step": step, "schema": model.__name__, "attempt": attempt,
                                       "tier_used": res.tier_used, "parsed": obj.model_dump(mode="json"),
                                       **({"normalized_fields": sorted(set(normalized))} if normalized else {})})
            return obj
        if step == "INIT_LOCK" and validation_error:
            error = validation_error
        self._emit("TRANSLATION_FAILED", {"step": step, "schema": model.__name__, "error": error})
        code = validation_error.partition(":")[0] if step == "INIT_LOCK" else ""
        raise TranslationFailed(step, error, code=code)

    def _rollback(self, step: str, guard: RepairGuard, attempt: int) -> tuple[str, str]:
        """Attempt `attempt` regressed (more/worse errors than the best so far): the next prompt carries the best attempt's
        feedback instead, on the record."""
        err, ctx = guard.feedback()
        self._emit("REPAIR_ROLLBACK", {"step": step, "attempt": attempt, "best_attempt": guard.best.index if guard.best else 0,
                                       "best_score": guard.best.score if guard.best else 0})
        return err, ctx

    def two_stage(self, step: str, brief: str, model: type[M], inventory: Mapping[str, Any], *, cycle_id: int,
                  validate: Callable[[M], str | None] | None = None, max_attempts: int | None = None,
                  guidance: str = "", repair: Callable[[M], M] | None = None) -> tuple[M, ReasoningArtifact]:
        art = self.reason(step, brief, cycle_id=cycle_id)
        if not art.text:
            # Call 1 spent its budget without a final answer (empty `content`): a Call-1 failure, never a Call-2 parse failure.
            # One bounded compact retry; if that is empty too, fail with the Call-1 code.
            self._emit(CALL1_EMPTY_REASONING, {"step": step, "output_tokens": art.output_tokens, "action": "bounded_compact_retry"})
            art = self.reason(step, brief + COMPACT_RETRY_DIRECTIVE, cycle_id=cycle_id)
            if not art.text:
                raise TranslationFailed(step, f"reasoning call returned no text [{CALL1_EMPTY_REASONING}]")
        return self.translate(step, art.text, model, inventory, cycle_id=cycle_id, validate=validate,
                              max_attempts=max_attempts, guidance=guidance, repair=repair), art

    # ------------------------------------------------------------------------------------------- the four steps
    def init_lock(self, goal_text: str, inventory: Mapping[str, Any], *, cycle_id: int = 0,
                  validate: Callable[[TaskSpecDraft], str | None] | None = None,
                  repair: Callable[[TaskSpecDraft], TaskSpecDraft] | None = None) -> TaskSpecDraft:
        brief = ("## Goal (verbatim)\n" + goal_text.strip() + "\n\n## Task\nState the design variables with SI units and "
                 "bounds, the objectives (direction, reference point, and exact definition_expr if the goal defines one), "
                 "the hard constraints, any explicit governing_equations, the locked physical constants and the required "
                 "subsystems. A hard constraint compares a metric against EITHER a numeric threshold OR, when the goal "
                 "states a relation between quantities (for example pi_d >= 1 - 0.075*(M_0 - 1)^1.35 or eta <= 1 - "
                 "T_C/T_H), a symbolic right-hand side over the locked design variables and constants with the same SI "
                 "unit as the metric. LOCK RULES: (1) copy every number of the goal EXACTLY (a fraction such as "
                 "100/1089 is the value 0.09183, never rewritten); invent no number, bound or constraint the goal does "
                 "not state; (2) every dimensional literal inside a symbolic right-hand side, definition_expr, or "
                 "governing equation (for example the 0.005 m in R >= 0.005 m + 0.002 m*(M-5)^1.5) must be declared as a "
                 "locked constant and referenced by name, because bare literals are dimensionless; (3) identifiers must "
                 "differ by more than letter case (W and w, T_w and t_w collide: use W_base and w_ch); (4) exact "
                 "rational SI unit exponents (such as kg^(1/2)/m for Sutton-Graves) are supported (an empirical "
                 "correlation's description ends with its range, as \'valid for Re >= 1e4\')—write them cleanly in "
                 "unit_expr; (5) a dependent state variable or unknown determined by a governing equation or balance (such as "
                 "equilibrium wall temperature T_wall in q_aero = eps*sigma*T_wall^4 + ...) is NEVER a design variable or "
                 "constant—it is an output produced by a component; (6) every independent free physical input the goal gives "
                 "a search range for (or limits without a governing equation determining it) is declared as a design variable "
                 "with its physical range, so a model can bind to it. A hard performance constraint is not a search range and never by itself promotes a constrained or derived metric into a design variable; (7) whenever the "
                 "goal explicitly defines a formula for an objective or constraint metric (for example D_proxy = M^2 * "
                 "R_n or R_th = (T_base - T_in) / Q), lock that exact infix formula in definition_expr, and whenever "
                 "the goal states an explicit physical equality balance that must hold identically (for example "
                 "q_aero = eps * sigma * T_w^4 + (k_w / t_w) * (T_w - T_c)), lock it in governing_equations; (8) a dimensionless "
                 "auxiliary variable you introduce that the goal gives NO bounds for (a thickness or fill ratio, a fraction, a "
                 "scale factor) must have a physically well-posed OPEN-interior range: never let its box contain a value that "
                 "makes a cross-section, a derived dimension or a denominator zero (a ratio whose lower bound 0 means zero "
                 "wall thickness), and never an endpoint at which a strict inequality such as a derived cavity size > 0 "
                 "collapses (an upper bound of 0.5 for a ratio entering 1 - 2*ratio); give it a strictly positive floor and an "
                 "upper bound strictly inside every collapse limit; (9) use exactly the design variables the goal explicitly lists or clearly marks as independently swept, and do not invent auxiliary sectors, mechanisms, or physics to evade an explicitly stated classical infeasibility—lock the stated model faithfully even when it is impossible. Objective and constraint ids must preserve the goal's full physical noun phrases rather than abbreviating them (for example maximize_operating_current and minimize_total_mass, not maximize_current or minimize_mass). " + _DIRECT_LOCK_CONSTRAINTS + " Use prose only.")
        try:
            return self.two_stage("INIT_LOCK", brief, TaskSpecDraft, inventory, cycle_id=cycle_id, validate=validate,
                                  max_attempts=INIT_LOCK_TRANSLATION_ATTEMPTS, guidance=_DIRECT_LOCK_CONSTRAINTS,
                                  repair=repair)[0]
        except TranslationFailed as exc:
            if not exc.code:
                raise
            self._emit("INIT_LOCK_REDRAFT", {"error": exc.error})
            return self.two_stage("INIT_LOCK", brief + "\n\nThe proposed lock failed deterministic validation:\n" + exc.error,
                                  TaskSpecDraft, inventory, cycle_id=cycle_id, validate=validate, max_attempts=1,
                                  guidance=_DIRECT_LOCK_CONSTRAINTS, repair=repair)[0]

    def revise_lock(self, parent_spec_json: str, directive: str, inventory: Mapping[str, Any], *, cycle_id: int = 0,
                    validate: Callable[[TaskSpecDelta], str | None] | None = None) -> TaskSpecDelta:
        """Linked Revision lock (P0-3): the engineer states ONLY what changes; a deterministic merge applies it to the
        parent's sealed specification, so nothing the directive does not mention can drift."""
        brief = ("## Parent locked specification (JSON, authoritative, do NOT restate it)\n" + parent_spec_json
                 + "\n\n## Refinement directive (verbatim)\n" + directive.strip()
                 + "\n\n## Task\nList ONLY the changes this directive asks for, in prose: which constraint, bound, "
                 "constant, objective, governing equation or variable is tightened, relaxed, added or removed, with its "
                 "exact new number and SI unit, and the id of the parent entry it replaces. Everything the directive "
                 "does not mention stays exactly as in the parent: say nothing about it. Copy every number of the "
                 "directive exactly. A new dimensional literal needed inside a symbolic right-hand side must be a new "
                 "locked constant. Use prose only.")
        return self.two_stage("INIT_LOCK", brief, TaskSpecDelta, inventory, cycle_id=cycle_id, validate=validate,
                              max_attempts=INIT_LOCK_TRANSLATION_ATTEMPTS)[0]

    def propose_hypothesis(self, brief: str, inventory: Mapping[str, Any], *, cycle_id: int,
                           validate: Callable[[HypothesisProposal], str | None] | None = None) -> HypothesisProposal:
        self.last_projection_failure = None

        def final_validated(out: HypothesisProposal) -> HypothesisProposal:
            if validate is not None:
                problem = validate(out)
                if problem:
                    raise TranslationFailed("HYPOTHESIS_VALIDATE", problem, fingerprint=problem[:170],
                                            code="HYPOTHESIS_VALIDATION")
            return out

        taken = frozenset(str(i) for i in (inventory.get("active_component_ids") or ()))
        proposal, art = self.two_stage(
            "PROPOSE_HYPOTHESIS", brief, HypothesisProposal, inventory, cycle_id=cycle_id, validate=validate,
            max_attempts=HYPOTHESIS_TRANSLATION_ATTEMPTS, guidance=hypothesis_guidance(inventory),
            repair=lambda p: disambiguate_candidate_id(p, taken, cycle_id))
        if proposal.shbt_law_id:
            return final_validated(self._instantiate_shbt_law(proposal))
        if proposal.hypothesis_intent in _FORMLESS_INTENTS:
            return final_validated(proposal)
        was_mode_a = proposal.falsum_mode == "MODE_A_NL"
        if was_mode_a and proposal.falsum_target_id not in MODE_B_TARGETS:
            return final_validated(proposal)  # no structured form exists for this target: prose verification is the only route
        # Structured targets always preflight/project through Mode B first, even when the prose brief must be generated
        # only if the deterministic fallback is later selected.
        form = proposal.structured_target_form if not was_mode_a else None
        constructive = (proposal.hypothesis_intent in _CONSTRUCTIVE_INTENTS
                        and proposal.falsum_target_id == "PARAM_SWEEP_UNIVERSAL")
        initial_problem = None
        if form is not None:
            form, initial_problem = self._compile_form(form, proposal.falsum_target_id, inventory,
                                                       constructive=constructive, refutation_ok=True)
            if initial_problem is None:
                getattr(self, "mode_a_cooldown", {}).pop(self._mode_key(proposal), None)
                # the translation already produced a form that dry-compiles: no extra call
                if form != proposal.structured_target_form:
                    proposal = proposal.model_copy(update={"structured_target_form": form})
                return final_validated(proposal)
        key = self._mode_key(proposal)
        # headroom is kept back for the Mode A fallback only when that fallback would really run at the end of this repair
        reserve = 0
        if (self.projection_failures.get(key, 0) + 1 >= MODE_A_FALLBACK_AFTER
                and proposal.falsum_target_id in MODE_B_TARGETS):
            refused, need = self._fallback_gate(proposal, key, cycle_id)
            reserve = need if refused is None else 0
        try:
            form = self.project_target_form(
                art.text, proposal.falsum_target_id, inventory, cycle_id=cycle_id, reserve_tokens=reserve,
                avoid=tuple(self.projection_memory.get(key, ())), initial_problem=initial_problem, initial_form=form,
                emit_failure=False, constructive=constructive)
        except TranslationFailed as exc:
            # Projection failures persist by (target, bottleneck), never by the component id or subsystem tag.
            prior_memory = [str(m)[:170] for m in self.projection_memory.get(key, [])]
            repeated_exact = bool(exc.fingerprint) and str(exc.fingerprint)[:170] in prior_memory
            # One deterministic Mode A fallback may still be the correct escalation after a repeated formulation failure;
            # what must not happen is spending further Mode A retries because the identical preflight fingerprint keeps
            # returning after a fallback brief has already been spent on this bottleneck.
            mode_a_already_spent = bool(self.mode_a_attempts.get(key))
            if not (repeated_exact and mode_a_already_spent):
                self.projection_failures[key] = self.projection_failures.get(key, 0) + 1
            if exc.fingerprint:
                mem = [m for m in self.projection_memory.get(key, []) if m != exc.fingerprint]
                self.projection_memory[key] = (mem + [exc.fingerprint])[-PROJECTION_MEMORY_PER_KEY:]
            fallback = None
            if self.projection_failures[key] >= MODE_A_FALLBACK_AFTER:
                fallback = self._mode_a_fallback(proposal, art.text, inventory, key, cycle_id)
            exc.proposal = {"mode": "MODE_B_STRUCTURED", "intent": proposal.hypothesis_intent,
                            "target_id": proposal.falsum_target_id, "bottleneck": proposal.addresses_bottleneck_id}
            payload = dict(getattr(exc, "diagnostic_payload", {}) or {})
            payload["mode_a_fallback"] = fallback is not None
            self._emit("TRANSLATION_FAILED", payload)
            if fallback is not None:
                self._emit("MODE_B_FALLBACK_MODE_A", {"target": proposal.falsum_target_id, "key": key,
                                                      "attempt": len(self.mode_a_attempts.get(key, ()))})
                self.last_projection_failure = exc
                return final_validated(fallback)
            raise
        self.projection_failures.pop(key, None)
        self.projection_memory.pop(key, None)
        getattr(self, "mode_a_cooldown", {}).pop(key, None)
        return final_validated(proposal.model_copy(update={"falsum_mode": "MODE_B_STRUCTURED", "structured_target_form": form}))

    def _compile_form(self, form: Mapping[str, Any], target_id: str, inventory: Mapping[str, Any], *,
                      constructive: bool, refutation_ok: bool = False) -> tuple[dict[str, Any], Any]:
        """(form, problem): the zero-token normalisation plus dry compile of one model-authored target form. The first
        variant that compiles wins: certified input ranges with the prompt rendered from the form, then the model's own
        input boxes, then the form exactly as written."""
        ranges = inventory.get("certified_output_ranges") or {}
        thresholds = inventory.get("locked_thresholds") or {}
        kwargs: dict[str, Any] = {"binding": binding_from_inventory(inventory)}
        if refutation_ok:
            kwargs["refutation_ok"] = True
        first: tuple[dict[str, Any], Any] | None = None
        for use in ([ranges, None] if constructive and ranges else [None]):
            candidate, notes = normalize_form(form, constructive=constructive, ranges=use, thresholds=thresholds)
            candidate, problem, more = preflight_with_rewrite(candidate, target_id=target_id, constructive=constructive,
                                                              thresholds=thresholds, preflight=preflight_form, **kwargs)
            if problem is None:
                if notes or more:
                    self._emit("TARGET_FORM_NORMALIZED", {"target": target_id, "repairs": (notes + more)[:6]})
                return candidate, None
            first = first or (candidate, problem)
        assert first is not None
        written = drop_unused_inputs(form)[0]
        if first[0] != written and preflight_form(written, target_id=target_id, deep=True, **kwargs) is None:
            return written, None
        return first

    def _fallback_gate(self, proposal: HypothesisProposal, key: str, cycle_id: int) -> tuple[str | None, int]:
        """(why the Mode A fallback would be refused now, or None; the cycle tokens it needs). The ONE predicate used both
        to reserve headroom during the Mode B repair and to admit the fallback, so the two can never disagree."""
        need = MODE_A_FALLBACK_MAX_TOKENS + (0 if proposal.nl_hypothesis_brief else NL_BRIEF_TRANSLATION_TOKENS)
        cooldown_until = getattr(self, "mode_a_cooldown", {}).get(key)
        if cooldown_until is not None and cycle_id <= cooldown_until:
            return "COOLDOWN", need
        spent = getattr(self, "mode_a_attempts", {}).get(key) or []
        if len(spent) >= MODE_A_MAX_PER_BOTTLENECK:
            return "MAX_ATTEMPTS", need
        if proposal.nl_hypothesis_brief and _brief_fingerprint(proposal.nl_hypothesis_brief) in spent:
            return "DUPLICATE_BRIEF", need
        room = self._cycle_headroom(cycle_id)
        if room is not None and room < need:
            return "CYCLE_HEADROOM", need
        return None, need

    def _mode_a_fallback(self, proposal: HypothesisProposal, reasoning_text: str, inventory: Mapping[str, Any], key: str,
                         cycle_id: int) -> HypothesisProposal | None:
        """Deterministic Mode B -> Mode A escalation, or None when a guard refuses it (the caller then keeps Mode B).

        Guards (each emits MODE_A_FALLBACK_SKIPPED with its reason): an active token-cap cooldown, a prose brief already
        spent on this bottleneck, MODE_A_MAX_PER_BOTTLENECK, or insufficient cycle headroom. BudgetGovernor enforcement
        remains authoritative."""
        refused, need = self._fallback_gate(proposal, key, cycle_id)
        cooldown_until = getattr(self, "mode_a_cooldown", {}).get(key)
        if cooldown_until is not None and refused != "COOLDOWN":
            getattr(self, "mode_a_cooldown", {}).pop(key, None)
        if refused is not None:
            detail: dict[str, Any] = {"target": proposal.falsum_target_id, "key": key, "reason": refused}
            if refused == "CYCLE_HEADROOM":
                detail.update(headroom_tokens=self._cycle_headroom(cycle_id), needed_tokens=need)
            self._emit("MODE_A_FALLBACK_SKIPPED", detail)
            return None
        spent = self.mode_a_attempts.setdefault(key, [])
        brief_text = proposal.nl_hypothesis_brief
        if not brief_text:
            try:
                brief_text = self.translate("NL_HYPOTHESIS_BRIEF", reasoning_text, NlBriefOut, inventory,
                                            cycle_id=cycle_id, guidance=NL_BRIEF_ATOMIC_GUIDANCE).nl_hypothesis_brief
            except TranslationFailed:
                brief_text = None
        if not brief_text:
            return None
        fp = _brief_fingerprint(brief_text)
        if fp in spent:
            self._emit("MODE_A_FALLBACK_SKIPPED", {"target": proposal.falsum_target_id, "key": key, "reason": "DUPLICATE_BRIEF"})
            return None
        spent.append(fp)
        return proposal.model_copy(update={"falsum_mode": "MODE_A_NL", "structured_target_form": None,
                                           "nl_hypothesis_brief": brief_text})

    def _instantiate_shbt_law(self, proposal: HypothesisProposal) -> HypothesisProposal:
        """M4: admit a pre-verified shbt_pack.v1 law by deterministic template instantiation (0 LLM tokens)."""
        from ..extensions.shbt.router import instantiate_mode_b_form

        law = self.shbt_laws.get(str(proposal.shbt_law_id))
        if law is None:  # also the whole STANDARD-mode case: `shbt_laws` is empty, so nothing of the pack is reachable
            raise TranslationFailed("SHBT_LAW_INSTANTIATION", f"{proposal.shbt_law_id} is not a routed SHBT law")
        form = instantiate_mode_b_form(law, domain_overrides=proposal.shbt_domain_box or None)
        target = "PARAM_SWEEP_UNIVERSAL" if form.get("quantifier") == "forall_domain" else None
        problem = "no structured target for this template" if target is None else preflight_form(
            form, target_id=target, deep=True)
        if problem:
            self._emit("SHBT_LAW_PREFLIGHT_REJECTED", {"law_id": law.law_id, "error": str(problem)[:600]})
            raise TranslationFailed("SHBT_LAW_INSTANTIATION", str(problem)[:600])
        self._emit("SHBT_LAW_INSTANTIATED", {"law_id": law.law_id, "box": proposal.shbt_domain_box or {},
                                             "regime_tier": str(law.regime_tier)})
        return proposal.model_copy(update={"falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": target,
                                           "structured_target_form": form, "nl_hypothesis_brief": None})

    # ------------------------------------------------------------------------- Call 2 (Mode B target-form projection)
    def project_target_form(self, reasoning_text: str, target_id: str, inventory: Mapping[str, Any], *,
                            cycle_id: int, reserve_tokens: int = 0, avoid: tuple[str, ...] = (),
                            initial_problem: str | None = None, initial_form: dict[str, Any] | None = None,
                            emit_failure: bool = True, constructive: bool = False) -> dict[str, Any]:
        """Fast-tier projection of the engineer's derivation into Falsum's target-conditioned micro-schema.

        Each attempt is gated by the zero-token deterministic dry compile (`preflight_form`: the same lifters, assembler,
        fidelity/Claim-Lock and SciIR lowering Mode B runs), so a payload that leaves here compiles in Falsum with zero
        Falsum LLM tokens and a rejected one is repaired from the exact compiler diagnostics: the retry prompt carries the
        structured error (code, offending field, offending expression, verifier text) and `avoid` lists the failure
        fingerprints of earlier cycles so the identical invalid pattern is not re-proposed.

        `reserve_tokens`: the cycle headroom to leave untouched for the Mode A fallback that this cycle's exhaustion would
        trigger; it is ignored once the fallback itself can no longer be paid for. A further attempt is only started while the cycle can still pay for it AND the reserve; the rejection that
        ends the loop is announced as `final` (no "retrying" promise), and the global BudgetGovernor caps are unchanged."""
        if target_id not in MODE_B_TARGETS:
            raise TranslationFailed("PROJECT_TARGET_FORM", f"target {target_id} has no structured form")
        schema = target_schema(target_id)
        version = expected_schema_version(target_id)
        inv = json.dumps(inventory, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        problem = initial_problem
        error = render_repair_feedback(problem) if problem else ""
        previous_obj: dict[str, Any] | None = dict(initial_form) if isinstance(initial_form, dict) and problem else None
        previous = json.dumps(previous_obj, ensure_ascii=True, separators=(",", ":"))[:3000] if previous_obj else ""
        seen: set[str] = set()
        rejection_entries: dict[str, str] = {}

        def remember_rejection(attempt_no: int, rej: Any) -> None:
            f = diagnostic_fields(rej)
            key = "|".join((f["code"], f["field"], f["expression"], str(rej)[:220]))
            if key in rejection_entries:
                return
            bits = [f"attempt {attempt_no}", f"ERROR CODE {f['code'] or 'E_UNCLASSIFIED'}"]
            if f["field"]:
                bits.append(f"FIELD {f['field']}")
            if f["expression"]:
                bits.append(f"EXPRESSION {f['expression']}")
            if f["diagnosis"]:
                bits.append(f"DIAGNOSIS {f['diagnosis']}")
            bits.append("VERIFIER " + " ".join(str(rej).split())[:260])
            rejection_entries[key] = "; ".join(bits)

        if problem:
            remember_rejection(0, problem)
        prior_projection_diagnosis = ""
        if problem:
            initial_diagnosis = diagnostic_fields(problem)["diagnosis"]
            if initial_diagnosis in ("INTERVAL_DEPENDENCY_OVERAPPROXIMATION", "DENOMINATOR_POLE"):
                prior_projection_diagnosis = initial_diagnosis
        last_tokens = DEFAULT_PROJECTION_ATTEMPT_TOKENS
        avoid_txt = ("\n\nINVALID PATTERNS ALREADY REJECTED IN EARLIER CYCLES (do not produce them again): "
                     + " | ".join(a[:170] for a in avoid[-PROJECTION_MEMORY_PER_KEY:])) if avoid else ""

        def held_back() -> int:
            """The fallback reserve while the fallback is still payable; once it is not, repair is the only use left."""
            room = self._cycle_headroom(cycle_id)
            reserve = max(0, int(reserve_tokens))
            return 0 if room is not None and room < reserve else reserve

        def affordable() -> bool:
            room = self._cycle_headroom(cycle_id)
            return room is None or room >= last_tokens + held_back()

        for attempt in range(1, MAX_PROJECTION_ATTEMPTS + 1):
            if attempt > 1 and not affordable():
                self._emit("TARGET_FORM_REPAIR_STOPPED", {"attempt": attempt - 1, "target": target_id,
                                                          "reason": "CYCLE_HEADROOM", "reserve_tokens": held_back()})
                break
            rejection_inventory = ""
            if rejection_entries:
                rejection_inventory = ("\n\nACCUMULATED VERIFIER REJECTIONS (exact deduplicated inventory; none may be "
                                       "repeated):\n" + "\n".join(f"{i + 1}. {entry}" for i, entry in enumerate(
                                           rejection_entries.values())))
            user = (f"ENGINEER CONCLUSION\n{reasoning_text}\n\nVALID INVENTORY (locked design variables and constants)\n"
                    f"{inv}\n\nSTRUCTURE GUIDANCE\n{form_guidance(target_id)}{avoid_txt}\n\nTARGET SCHEMA {version}"
                    + (f"\n\nYOUR PREVIOUS ATTEMPT (repair it, change only what the diagnostics name):\n{previous}"
                       f"\n\nIT FAILED THE VERIFIER DRY COMPILE (attempt {attempt - 1} of {MAX_PROJECTION_ATTEMPTS}):\n"
                       f"{error}{rejection_inventory}\n(When told a claim is false, keep the formulas "
                       "and restate only the numeric bound of the condition and the source_quote to a value that is true on "
                       "the whole box. Preserve every already valid symbol/unit table entry exactly.)" if error else ""))
            messages = [{"role": "system", "content": TRANSLATOR_SYSTEM}, {"role": "user", "content": user}]
            res = self._call_structured(step="PROJECT_TARGET_FORM", stage=PROJECTION_STAGE, messages=messages,
                                        schema=schema, schema_name=FORM_SCHEMA_NAME, cycle_id=cycle_id)
            self.calls.append(CallRecord("PROJECT_TARGET_FORM", "fast", self.tiers.fast_model, res.input_tokens,
                                         res.output_tokens, version))
            last_tokens = max(1, int(res.input_tokens or 0) + int(res.output_tokens or 0))
            if not res.ok or not isinstance(res.parsed, dict):
                error = ("ERROR CODE: E_SCHEMA\nVERIFIER DIAGNOSTIC: "
                         + (res.error or "no JSON object")[:900])
                problem = None
                continue
            form = dict(res.parsed)
            form.setdefault("schema_version", version)
            form, pruned_fields = prune_unknown_form_fields(form, target_id)
            form = canonicalize_scientific_literals(form)
            if pruned_fields:
                self._emit("TARGET_FORM_EXTRA_FIELDS_PRUNED", {"attempt": attempt, "target": target_id,
                                                               "fields": pruned_fields})
            protected = set(inventory.get("design_variables") or ()) | set(inventory.get("locked_constants") or ())
            form, renamed = disambiguate_case_collisions(form, protected)
            if renamed:
                self._emit("TARGET_FORM_CASE_DISAMBIGUATED", {"renamed": renamed})
            if previous_obj is not None and problem:
                diag = diagnostic_fields(problem)
                compile_fidelity_error = str(diag.get("code") or "").startswith("E_")
                form = merge_repair_skeleton(previous_obj, form, diag["field"],
                                             tuple(getattr(problem, "symbols", ()) or ()),
                                             ("source_quote",) if compile_fidelity_error else ())
            form, scaled = homogenise_zero_balances(form, binding_from_inventory(inventory).get("locked_constants") or {})
            if scaled:
                self._emit("TARGET_FORM_NORMALIZED", {"target": target_id, "repairs": scaled[:6]})
            form, problem = self._compile_form(form, target_id, inventory, constructive=constructive)
            previous_obj = dict(form)
            previous = json.dumps(form, ensure_ascii=True, separators=(",", ":"))[:3000]
            if problem:
                diagnosis = diagnostic_fields(problem)["diagnosis"]
                if diagnosis in ("INTERVAL_DEPENDENCY_OVERAPPROXIMATION", "DENOMINATOR_POLE"):
                    prior_projection_diagnosis = diagnosis
                error = render_repair_feedback(problem)
                remember_rejection(attempt, problem)
                sig = f"{diagnostic_fields(problem)['code']}|{diagnostic_fields(problem)['field']}|{str(problem)[:160]}"
                fp_now = (problem.fingerprint() if hasattr(problem, "fingerprint") else sig)[:170]
                repeated_cross_cycle = bool(fp_now) and fp_now in {str(a)[:170] for a in avoid}
                # `final` marks the rejection after which no further attempt is made (attempts exhausted, the same
                # diagnostic repeating, an exact cross-cycle repeat, or the cycle unable to pay another attempt plus the
                # Mode A reserve), so the web log never promises a retry that will not happen.
                final = attempt >= MAX_PROJECTION_ATTEMPTS or sig in seen or repeated_cross_cycle or not affordable()
                self._emit("TARGET_FORM_PREFLIGHT_REJECTED", {"attempt": attempt, "max_attempts": MAX_PROJECTION_ATTEMPTS,
                                                              "final": final, "target": target_id, "error": error,
                                                              "repeated_cross_cycle": repeated_cross_cycle,
                                                              **{k: v for k, v in diagnostic_fields(problem).items() if v
                                                                 and k != "hint"}})
                if repeated_cross_cycle:
                    self._emit("TARGET_FORM_REPEATED_REJECTION", {"attempt": attempt, "target": target_id,
                                                                  "fingerprint": fp_now})
                    break
                if sig in seen:      # the same compiler diagnostic twice: the repair is not converging, stop spending
                    self._emit("TARGET_FORM_REPAIR_STALLED", {"attempt": attempt, "target": target_id})
                    break
                seen.add(sig)
                continue
            self._emit("TARGET_FORM_PROJECTED", {"attempt": attempt, "target": target_id, "tier_used": res.tier_used,
                                                 "form": form})
            return form
        fields = diagnostic_fields(problem) if problem else {"code": "E_SCHEMA" if error else "", "field": "", "expression": "",
                                                              "hint": "", "diagnosis": ""}
        fingerprint = (problem.fingerprint() if problem is not None and hasattr(problem, "fingerprint")
                       else " ".join(" ".join(x for x in (fields["code"], fields["field"], fields["expression"]) if x).split()))
        payload = {"step": "PROJECT_TARGET_FORM", "schema": version, "error": error,
                   "error_code": fields["code"], "error_class": "VERIFIER_PREFLIGHT" if problem else "SCHEMA",
                   "diagnosis": fields["diagnosis"]}
        if prior_projection_diagnosis and fields["diagnosis"] != prior_projection_diagnosis:
            payload["prior_diagnosis"] = prior_projection_diagnosis
        if emit_failure:
            self._emit("TRANSLATION_FAILED", payload)
        raise TranslationFailed("PROJECT_TARGET_FORM", error, fingerprint=fingerprint[:170], code=fields["code"],
                                diagnostic_payload=payload)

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
