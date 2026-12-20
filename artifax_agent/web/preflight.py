"""Zero-token, zero-network preflight checks, config snapshot, and capabilities contract (Layer 5)."""
from __future__ import annotations

import os
import shutil
import subprocess
from importlib import metadata as importlib_metadata
from typing import Any

from hypo_verify.config import PROVIDER_KEY_ENVS, Tier, env_get, resolve_tier_model

from ..schemas.errors import ArtifaxError
from ..service.pricing import tier_price_status
from ..service.engine_preflight import get_engine_contract
from .config import BUDGET_PRESETS, WebConfig
from .schemas import (
    Blocker,
    CapabilitiesOut,
    CargoStatus,
    ConfigOut,
    HealthOut,
    PlannerUsage,
    PresetView,
    ProfileCapability,
    ShbtCapability,
    TierView,
)

__all__ = ["Preflight", "app_version"]


def app_version() -> str:
    try:
        return importlib_metadata.version("artifax-agent")
    except importlib_metadata.PackageNotFoundError:
        return "0.1.0"


def _first(*values: str | None) -> str | None:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _check_cargo() -> CargoStatus:
    exe = shutil.which("cargo")
    if not exe:
        return CargoStatus(present=False, version=None)
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return CargoStatus(present=True, version=proc.stdout.strip()[:80])
    except Exception:
        pass
    return CargoStatus(present=False, version=None)


def _check_shbt() -> ShbtCapability:
    from ..extensions.shbt.loader import verify_shbt_pack_seal

    try:
        man = verify_shbt_pack_seal()
        return ShbtCapability(available=True, pack_blake3=man.pack_blake3, seal_ok=True)
    except (ArtifaxError, Exception):
        return ShbtCapability(available=False, pack_blake3=None, seal_ok=False)


def _check_native_core() -> bool:
    try:
        import hypo_verify._native  # noqa: F401

        return True
    except Exception:
        return False


def _check_z3() -> bool:
    try:
        import z3  # noqa: F401

        return True
    except Exception:
        return False


class Preflight:
    """Evaluates runtime readiness for runs, planner calls, and capabilities."""

    def __init__(self, config: WebConfig) -> None:
        self.config = config
        self._cargo_cache: CargoStatus | None = None
        self._shbt_cache: ShbtCapability | None = None

    def cargo_status(self) -> CargoStatus:
        if self._cargo_cache is None:
            self._cargo_cache = _check_cargo()
        return self._cargo_cache

    def shbt_status(self) -> ShbtCapability:
        if self._shbt_cache is None:
            self._shbt_cache = _check_shbt()
        return self._shbt_cache

    def resolve_provider_and_tiers(self) -> tuple[str | None, dict[str, TierView], bool, str | None]:
        prov = _first(self.config.provider, os.environ.get("ARTIFAX_LLM_PROVIDER"), env_get("LLM_PROVIDER"))
        if prov:
            prov = prov.lower()
        r_model = _first(
            self.config.reasoning_model,
            os.environ.get("ARTIFAX_LLM_TIER_REASONING"),
            resolve_tier_model(prov, Tier.REASONING) if prov else None,
        )
        f_model = _first(
            self.config.fast_model,
            os.environ.get("ARTIFAX_LLM_TIER_FAST"),
            resolve_tier_model(prov, Tier.FAST) if prov else None,
        )
        r_src = (
            "flag"
            if self.config.reasoning_model
            else ("env" if os.environ.get("ARTIFAX_LLM_TIER_REASONING") else ("default" if r_model else "unset"))
        )
        f_src = (
            "flag"
            if self.config.fast_model
            else ("env" if os.environ.get("ARTIFAX_LLM_TIER_FAST") else ("default" if f_model else "unset"))
        )
        priced = tier_price_status(self.config.pricing, reasoning_model=r_model, fast_model=f_model)
        tiers = {
            "reasoning": TierView(model=r_model, priced=priced["reasoning"], source=r_src),
            "fast": TierView(model=f_model, priced=priced["fast"], source=f_src),
        }
        key_env = PROVIDER_KEY_ENVS.get(prov or "", None)
        key_present = False
        if prov == "test":
            key_present = True
            key_env = None
        elif key_env and os.environ.get(key_env):
            key_present = True
        elif env_get("API_KEY"):
            key_present = True
            key_env = key_env or "HYPO_API_KEY"
        return prov, tiers, key_present, key_env

    def check(
        self,
        *,
        require_reasoning: bool = True,
        require_cargo: bool = True,
        physics_profile: str = "standard",
        budget_limits: Any = None,
        prompt_chars: int | None = None,
    ) -> list[Blocker]:
        blockers: list[Blocker] = []
        prov, tiers, key_present, key_env = self.resolve_provider_and_tiers()
        if not prov:
            blockers.append(
                Blocker(
                    code="NO_PROVIDER",
                    message="No LLM provider is configured.",
                    fix="Launch with --provider <gemini|openai|deepseek|openrouter> or set ARTIFAX_LLM_PROVIDER.",
                )
            )
        elif not key_present:
            env_hint = key_env or "ARTIFAX_API_KEY"
            blockers.append(
                Blocker(
                    code="NO_API_KEY",
                    message=f"No API key found for provider {prov}.",
                    fix=f"Set {env_hint} in the environment that launched `artifax serve`, then reload.",
                )
            )

        if prov:
            if require_reasoning and (not tiers["reasoning"].model or not tiers["reasoning"].priced):
                m = tiers["reasoning"].model or "<unset>"
                blockers.append(
                    Blocker(
                        code="UNKNOWN_MODEL_PRICING",
                        message=f"Model {m} has no price in the pricing table, so Artifax cannot cap spend.",
                        fix="Pass --pricing FILE or set ARTIFAX_PRICING_FILE with input_usd_per_1m and output_usd_per_1m.",
                    )
                )
            if not tiers["fast"].model or not tiers["fast"].priced:
                m = tiers["fast"].model or "<unset>"
                if not any(b.code == "UNKNOWN_MODEL_PRICING" and m in b.message for b in blockers):
                    blockers.append(
                        Blocker(
                            code="UNKNOWN_MODEL_PRICING",
                            message=f"Model {m} has no price in the pricing table, so Artifax cannot cap spend.",
                            fix="Pass --pricing FILE or set ARTIFAX_PRICING_FILE with input_usd_per_1m and output_usd_per_1m.",
                        )
                    )

        if require_cargo and not self.cargo_status().present:
            blockers.append(
                Blocker(
                    code="CARGO_MISSING",
                    message="Rust toolchain (cargo) not found — simulations cannot be compiled.",
                    fix="Install Rust (cargo/rustc) and ensure `cargo` is on PATH.",
                )
            )

        if physics_profile in ("shbt", "auto-frontier") and not self.shbt_status().available:
            blockers.append(
                Blocker(
                    code="SHBT_UNAVAILABLE",
                    message="Extended-physics pack failed integrity check or is unavailable.",
                    fix="Select the Standard physics profile or reinstall the verified package data.",
                )
            )

        if budget_limits is not None and prompt_chars is not None:
            r_model = tiers["reasoning"].model
            f_model = tiers["fast"].model
            if r_model in self.config.pricing and f_model in self.config.pricing:
                from ..governance.budget_governor import estimate_min_lock_budget_usd

                min_required = estimate_min_lock_budget_usd(
                    self.config.pricing, str(r_model), str(f_model), int(prompt_chars),
                    pricing_safety_multiplier=budget_limits.pricing_safety_multiplier)
                if float(budget_limits.max_cost_usd) < min_required:
                    blockers.append(
                        Blocker(
                            code="BUDGET_BELOW_INIT_LOCK_MINIMUM",
                            message=f"Budget cap is below the minimum INIT_LOCK reservation floor; min_required_usd={min_required:.6f}.",
                            fix="Raise max_cost_usd or lower prompt/output requirements; reserve-before-socket is never weakened.",
                        )
                    )
        return blockers

    def health_snapshot(self, *, active_runs: int) -> HealthOut:
        return HealthOut(
            status="ok",
            version=app_version(),
            native_core=_check_native_core(),
            z3_available=_check_z3(),
            cargo_present=self.cargo_status().present,
            shbt_seal_ok=self.shbt_status().seal_ok,
            runner=self.config.runner,
            active_runs=active_runs,
        )

    def config_snapshot(self, *, planner_usage: PlannerUsage) -> ConfigOut:
        prov, tiers, key_present, key_env = self.resolve_provider_and_tiers()
        presets = [
            PresetView(
                id=p["id"],
                label=p["label"],
                max_cost_usd=p["max_cost_usd"],
                max_cycles=p["max_cycles"],
                max_wall_clock_s=p["max_wall_clock_s"],
            )
            for p in BUDGET_PRESETS.values()
        ]
        blockers = self.check(require_reasoning=True, require_cargo=True, physics_profile="standard")
        return ConfigOut(
            version=app_version(),
            runner=self.config.runner,
            projects_dir_label=self.config.projects_dir.name or "projects",
            provider=prov,
            tiers=tiers,
            api_key_present=key_present,
            api_key_env=key_env,
            cargo=self.cargo_status(),
            presets=presets,
            planner=planner_usage,
            token_required=bool(self.config.token),
            max_run_cost_usd=self.config.max_run_cost_usd,
            blockers=blockers,
        )

    def capabilities_snapshot(self) -> CapabilitiesOut:
        contract = get_engine_contract()
        shbt = self.shbt_status()
        shbt_reason = None if shbt.available else "SHBT pack failed integrity check."
        profiles = [
            ProfileCapability(
                id="standard",
                label="Standard",
                epistemic_scope="STANDARD_PHYSICS",
                available=True,
                reason=None,
            ),
            ProfileCapability(
                id="shbt",
                label="SHBT (conditional)",
                epistemic_scope="CONDITIONAL_SHBT_MODEL",
                available=shbt.available,
                reason=shbt_reason,
            ),
            ProfileCapability(
                id="auto-frontier",
                label="Auto-frontier",
                epistemic_scope="STANDARD_PHYSICS",
                available=shbt.available,
                reason=shbt_reason,
            ),
        ]
        return CapabilitiesOut(
            physics_profiles=profiles,
            shbt=shbt,
            functions=list(contract.functions),
            comparators=list(contract.comparators),
            unit_grammar_examples=list(contract.unit_examples),
            limits={
                "directive_chars": contract.limits.directive_chars,
                "task_goal_chars": 4000,
                "max_design_variables": contract.limits.max_design_variables,
                "max_constraints": contract.limits.max_constraints,
            },
            export_langs=["rust", "python", "cpp20"],
        )
