"""Stage-to-tier routing, token budgets, and thinking policy for `hypo_verify/nl/` (Section 6.4).

Layer 1 (`llm`): must not import `ir` or `nl`. Models come exclusively from
`hypo_verify.config.resolve_tier_model`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from hypo_verify.config import Tier, env_get


@dataclass(frozen=True)
class NLStageRoute:
    stage: str
    tier: Tier
    max_tokens: int
    temperature: float
    disable_thinking: bool


_DEFAULTS: dict[str, tuple[Tier, int, float, bool]] = {
    "nl_stage1": (Tier.REASONING, 8192, 0.2, True),
    "nl_stage2": (Tier.REASONING, 8192, 0.0, True),
    "nl_stage2_reask": (Tier.REASONING, 8192, 0.0, True),
    # Minimal-core Stage 2 (`invar.intent_core.v2`): primary draw is deterministic, extra Best-of-N draws sample at T=0.5.
    # The tier is resolved like every other stage (config / `nl_routing.<stage>` overrides); no model is named here.
    "nl_stage2_core": (Tier.REASONING, 8192, 0.0, True),
    "nl_stage2_core_sample": (Tier.REASONING, 8192, 0.5, True),
    "nl_stage2_core_reask": (Tier.REASONING, 8192, 0.0, True),
    # Opt-in two-call protocol (`HYPO_NL_TWO_CALL_THINKING=1`): derivation thinks (generous cap), projection does not.
    "nl_stage2_core_derive": (Tier.REASONING, 12288, 0.0, False),
    "nl_stage2_core_project": (Tier.REASONING, 8192, 0.0, True),
    "nl_stage2_core_sample_derive": (Tier.REASONING, 12288, 0.5, False),
    "nl_stage2_core_sample_project": (Tier.REASONING, 8192, 0.0, True),
    "nl_repair_1": (Tier.REASONING, 1536, 0.0, True),
    "nl_repair_2": (Tier.REASONING, 2048, 0.0, True),
}


def resolve_nl_stage_route(
    stage: str,
    *,
    provider: str = "",
    config_overrides: Mapping[str, Any] | None = None,
) -> NLStageRoute:
    """Resolve tier, max_tokens, temperature, and thinking toggle for an NL compiler stage."""
    base = _DEFAULTS.get(stage, (Tier.FAST, 4096, 0.0, True))
    tier, max_tokens, temperature, disable_thinking = base
    explicit_max_tokens = False

    # Config overrides under `nl_routing.<stage>`
    if config_overrides and isinstance(config_overrides.get(stage), Mapping):
        ov = config_overrides[stage]
        if "tier" in ov:
            tier = Tier(str(ov["tier"]).lower())
        if "max_tokens" in ov:
            max_tokens = int(ov["max_tokens"])
            explicit_max_tokens = True
        if "temperature" in ov:
            temperature = float(ov["temperature"])
        if "disable_thinking" in ov:
            disable_thinking = bool(ov["disable_thinking"])

    # Environment overrides: HYPO_NL_MAX_TOKENS_<STAGE> & HYPO_NL_STAGE1_THINKING (legacy INVAR_ spellings accepted)
    env_tok = env_get(f"NL_MAX_TOKENS_{stage.upper()}")
    if env_tok and env_tok.strip().isdigit():
        max_tokens = max(256, min(16384, int(env_tok.strip())))
        explicit_max_tokens = True

    if stage == "nl_stage1":
        env_think = env_get("NL_STAGE1_THINKING", "").strip().lower()
        if env_think in ("1", "true", "yes", "on"):
            disable_thinking = False
        elif env_think in ("0", "false", "no", "off"):
            disable_thinking = True
        elif provider.lower() == "deepseek":
            disable_thinking = True

    # Right-size DeepSeek non-thinking defaults so pre-flight worst-case budget reservations do not abort tight caps.
    if provider.lower() == "deepseek" and disable_thinking and not explicit_max_tokens:
        if stage == "nl_stage1":
            max_tokens = min(max_tokens, 3072)
        elif stage.startswith("nl_stage2"):
            max_tokens = min(max_tokens, 4096)

    return NLStageRoute(
        stage=stage,
        tier=tier,
        max_tokens=max_tokens,
        temperature=temperature,
        disable_thinking=disable_thinking,
    )
