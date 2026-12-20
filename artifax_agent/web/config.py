"""Immutable WebConfig, budget presets, and defaults (Layer 5)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

from ..schemas.budget import BudgetLimits, ModelPricingRate
from ..service.pricing import load_pricing

__all__ = [
    "WebConfig",
    "BUDGET_PRESETS",
    "DEFAULT_WEB_MAX_RUN_USD",
    "WEB_MAX_RUN_USD",
    "resolve_budget_limits",
]

DEFAULT_WEB_MAX_RUN_USD = 25.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


WEB_MAX_RUN_USD = _env_float("ARTIFAX_WEB_MAX_RUN_USD", DEFAULT_WEB_MAX_RUN_USD)

BUDGET_PRESETS: dict[str, dict[str, Any]] = {
    "quick": {
        "id": "quick",
        "label": "Quick",
        "max_cost_usd": 0.50,
        "max_cycles": 8,
        "max_wall_clock_s": 900.0,
        "max_total_input_tokens": 120_000,
        "max_total_output_tokens": 40_000,
        "max_tokens_per_cycle": 30_000,
    },
    "standard": {
        "id": "standard",
        "label": "Standard",
        "max_cost_usd": 2.00,
        "max_cycles": 40,
        "max_wall_clock_s": 3600.0,
        "max_total_input_tokens": 500_000,
        "max_total_output_tokens": 150_000,
        "max_tokens_per_cycle": 60_000,
    },
    "deep": {
        "id": "deep",
        "label": "Deep",
        "max_cost_usd": 10.00,
        "max_cycles": 80,
        "max_wall_clock_s": 14400.0,
        "max_total_input_tokens": 2_500_000,
        "max_total_output_tokens": 750_000,
        "max_tokens_per_cycle": 80_000,
    },
}


def resolve_budget_limits(
    preset: str = "standard",
    *,
    max_cost_usd: float | None = None,
    max_cycles: int | None = None,
    max_wall_clock_s: float | None = None,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
    max_tokens_per_cycle: int | None = None,
    ceiling_usd: float = WEB_MAX_RUN_USD,
) -> BudgetLimits:
    """Resolve a preset or custom budget request into a validated BudgetLimits."""
    from ..schemas.errors import ConfigError

    base = dict(BUDGET_PRESETS.get(preset, BUDGET_PRESETS["standard"]))
    base.pop("id", None)
    base.pop("label", None)
    if preset == "custom" or any(
        v is not None
        for v in (max_cost_usd, max_cycles, max_wall_clock_s, max_input_tokens, max_output_tokens, max_tokens_per_cycle)
    ):
        if max_cost_usd is not None:
            base["max_cost_usd"] = float(max_cost_usd)
        if max_cycles is not None:
            base["max_cycles"] = int(max_cycles)
        if max_wall_clock_s is not None:
            base["max_wall_clock_s"] = float(max_wall_clock_s)
        if max_input_tokens is not None:
            base["max_total_input_tokens"] = int(max_input_tokens)
        if max_output_tokens is not None:
            base["max_total_output_tokens"] = int(max_output_tokens)
        if max_tokens_per_cycle is not None:
            base["max_tokens_per_cycle"] = int(max_tokens_per_cycle)
    if float(base["max_cost_usd"]) > float(ceiling_usd):
        raise ConfigError(
            "BUDGET_ABOVE_CEILING",
            f"requested max_cost_usd ({base['max_cost_usd']}) exceeds ceiling ({ceiling_usd})",
        )
    try:
        return BudgetLimits(**base)
    except ValueError as exc:
        raise ConfigError("BUDGET_LIMITS_INVALID", str(exc)[:200]) from exc


@dataclass(frozen=True)
class WebConfig:
    projects_dir: Path
    host: str = "127.0.0.1"
    port: int = 8000
    provider: str | None = None
    reasoning_model: str | None = None
    fast_model: str | None = None
    init_max_output_tokens: int | None = None
    pricing_path: Path | None = None
    pricing: Mapping[str, ModelPricingRate] = field(default_factory=dict)
    cargo_target_dir: Path | None = None
    runner: Literal["process", "thread"] = "process"
    max_concurrent_runs: int = 2
    planner_max_cost_usd: float = 0.50
    max_run_cost_usd: float = DEFAULT_WEB_MAX_RUN_USD
    token: str | None = None
    allow_hosts: tuple[str, ...] = ()
    shutdown_grace_s: float = 20.0
    stop_workers_on_exit: bool = False
    enable_openapi: bool = False
    heartbeat_interval_s: float = 15.0

    @classmethod
    def from_cli(
        cls,
        *,
        projects_dir: Path,
        host: str = "127.0.0.1",
        port: int = 8000,
        provider: str | None = None,
        reasoning_model: str | None = None,
        fast_model: str | None = None,
        init_max_output_tokens: int | None = None,
        pricing_path: str | Path | None = None,
        cargo_target_dir: str | Path | None = None,
        runner: Literal["process", "thread"] = "process",
        max_concurrent_runs: int = 2,
        planner_max_cost_usd: float = 0.50,
        token: str | None = None,
        allow_hosts: tuple[str, ...] = (),
        stop_workers_on_exit: bool = False,
    ) -> "WebConfig":
        p_path = Path(pricing_path).resolve() if pricing_path else (
            Path(os.environ["ARTIFAX_PRICING_FILE"]).resolve() if os.environ.get("ARTIFAX_PRICING_FILE") else None
        )
        loaded_pricing: dict[str, ModelPricingRate] = {}
        if p_path is not None and p_path.is_file():
            loaded_pricing = load_pricing(p_path)
        elif pricing_path is not None:
            loaded_pricing = load_pricing(pricing_path)
        ctd = Path(cargo_target_dir).resolve() if cargo_target_dir else (
            Path(os.environ["ARTIFAX_CARGO_TARGET_DIR"]).resolve()
            if os.environ.get("ARTIFAX_CARGO_TARGET_DIR")
            else None
        )
        return cls(
            projects_dir=Path(projects_dir).resolve(),
            host=host,
            port=int(port),
            provider=provider,
            reasoning_model=reasoning_model,
            fast_model=fast_model,
            init_max_output_tokens=(int(init_max_output_tokens) if init_max_output_tokens is not None else None),
            pricing_path=p_path,
            pricing=loaded_pricing,
            cargo_target_dir=ctd,
            runner=runner,
            max_concurrent_runs=max(1, int(max_concurrent_runs)),
            planner_max_cost_usd=max(0.01, float(planner_max_cost_usd)),
            max_run_cost_usd=_env_float("ARTIFAX_WEB_MAX_RUN_USD", DEFAULT_WEB_MAX_RUN_USD),
            token=token,
            allow_hosts=tuple(allow_hosts),
            stop_workers_on_exit=stop_workers_on_exit,
        )
