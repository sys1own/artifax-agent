"""Opt-in two-call "derive, then project" protocol for Stage 2 (`HYPO_NL_TWO_CALL_THINKING=1`, off by default).

Call A runs the stage's reasoning with thinking enabled and *no schema* (free-form derivation, generous token cap).
Call B projects that derivation into the structured wire object with thinking off. Any weakness in call A (empty text,
refusal, a truncated `length` finish, or a token count that hit the cap) falls back to ONE ordinary single-call
structured request, so the protocol can only add a derivation, never lose the answer. Layer 1: imports no `ir`/`nl`.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable, Mapping

from hypo_verify.config import env_get
from hypo_verify.llm.nl_routing import resolve_nl_stage_route
from hypo_verify.llm.structured import StructuredResult, call_structured_llm

DERIVE_SUFFIX = "_derive"
PROJECT_SUFFIX = "_project"
_TRUTHY = ("1", "true", "yes", "on")
_PROJECTION_NOTE = (
    "The analysis below is your own prior derivation of this problem. Convert it faithfully into the required JSON "
    "object. Do not add quantities, numbers or claims that the analysis and the user's request do not contain.\n\n"
    "=== ANALYSIS ===\n{derivation}\n=== END ANALYSIS ==="
)


def two_call_enabled() -> bool:
    return env_get("NL_TWO_CALL_THINKING", "").strip().lower() in _TRUTHY


def eligible_stage(stage: str) -> bool:
    """Only the primary and sampled Stage-2 core draws; derive/project/reask/repair stages never recurse."""
    return stage in ("nl_stage2_core", "nl_stage2_core_sample")


def _merge(a: StructuredResult, b: StructuredResult, note: str) -> StructuredResult:
    return dataclasses.replace(
        b,
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        recovery_steps=tuple(a.recovery_steps) + tuple(b.recovery_steps) + (note,),
        wire_attempts=a.wire_attempts + b.wire_attempts,
    )


def _derivation_unusable(res: StructuredResult, cap: int) -> str:
    if getattr(res, "refused", False):
        return "derive_refused"
    if not res.ok or not (res.raw_text or "").strip():
        return "derive_empty"
    if (res.finish_reason or "").lower() in ("length", "max_tokens"):
        return "derive_truncated"
    if cap and res.output_tokens >= int(cap * 0.98):
        return "derive_at_token_cap"
    return ""


def call_two_call_structured(
    *,
    stage: str,
    messages: list[dict[str, str]],
    schema: dict[str, Any] | None,
    routing_overrides: Mapping[str, Any] | None = None,
    call: Callable[..., StructuredResult] = call_structured_llm,
    **kwargs: Any,
) -> StructuredResult:
    """Derive-then-project with fallback; `kwargs` are forwarded unchanged to `call_structured_llm`."""
    if schema is None or not eligible_stage(stage):
        return call(stage=stage, messages=messages, schema=schema, routing_overrides=routing_overrides, **kwargs)
    provider = str(kwargs.get("provider", ""))
    derive_stage = stage + DERIVE_SUFFIX
    cap = resolve_nl_stage_route(derive_stage, provider=provider, config_overrides=routing_overrides).max_tokens
    derive_msgs = list(messages) + [{"role": "user", "content": (
        "First work the problem through in plain prose: identify every quantity, equation, functional and claim, state "
        "units and any ambiguity. Do NOT output JSON yet.")}]
    derived = call(stage=derive_stage, messages=derive_msgs, schema=None, routing_overrides=routing_overrides, **kwargs)
    why = _derivation_unusable(derived, cap)
    if why:
        single = call(stage=stage, messages=messages, schema=schema, routing_overrides=routing_overrides, **kwargs)
        return _merge(derived, single, f"two_call_fallback:{why}")
    project_msgs = list(messages) + [{"role": "user", "content": _PROJECTION_NOTE.format(derivation=derived.raw_text.strip())}]
    projected = call(stage=stage + PROJECT_SUFFIX, messages=project_msgs, schema=schema,
                     routing_overrides=routing_overrides, **kwargs)
    if not projected.ok or projected.parsed is None:
        single = call(stage=stage, messages=messages, schema=schema, routing_overrides=routing_overrides, **kwargs)
        return _merge(_merge(derived, projected, "two_call_projection_failed"), single, "two_call_fallback:projection")
    return _merge(derived, projected, "two_call_ok")
