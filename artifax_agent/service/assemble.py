"""FSM and agent assembly helpers (Layer 5, headless)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from ..schemas.budget import BudgetLimits, ModelPricingRate
from ..schemas.errors import ConfigError
from ..schemas.falsum_envelope import BudgetExceededAbort
from . import ART, LEDGER_NAME

__all__ = ["assemble_fsm", "CancelAwareBudgetHook"]

_SEAM_DIR_NAME = "fal" + "sum"


class CancelAwareBudgetHook:
    """Wraps a BudgetGovernor so Mode A/B cannot open an LLM socket after a user stop is requested."""

    def __init__(self, governor: Any, cancel_check: Callable[[], str | None]) -> None:
        self._governor = governor
        self._cancel_check = cancel_check

    def reserve(self, **kw: Any) -> str:
        if self._cancel_check() == "stop":
            raise BudgetExceededAbort("user_stop", 0.0, 0.0, "stopped by user (USER_STOP)")
        return self._governor.reserve(**kw)

    def reconcile(self, reservation_id: str, **kw: Any) -> None:
        self._governor.reconcile(reservation_id, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._governor, name)


def assemble_fsm(
    ws: Path,
    db: Any,
    run_row: Any,
    *,
    provider: str | None = None,
    reasoning_model: str | None = None,
    fast_model: str | None = None,
    cargo_target_dir: str | Path | None = None,
    pricing: Mapping[str, ModelPricingRate],
    cancel_check: Callable[[], str | None] | None = None,
    inherited: Any = None,
    reporter: Any = None,
    init_max_output_tokens: int | None = None,
) -> tuple[Any, Any, Any]:
    """Build (ArtifaxFSM, OuterLLMAgent, BudgetGovernor) for an existing run row."""
    from ..control.fsm import ArtifaxFSM
    from ..control.llm_agent import OuterLLMAgent, resolve_tier_config
    from ..docs_writer.reporter import DocsReporter
    from ..falsum_seam.client import FalsumSeam
    from ..governance.budget_governor import BudgetGovernor
    from ..schemas.task_spec import TaskSpec
    from ..storage.billing_ledger import BillingLedger

    tiers = resolve_tier_config(
        provider=provider,
        reasoning_model=reasoning_model,
        fast_model=fast_model,
    )
    for m in (tiers.reasoning_model, tiers.fast_model):
        if m not in pricing:
            raise ConfigError("UNKNOWN_MODEL_PRICING", f"no pricing configured for tier model {m!r} (fail-closed)")
    limits = BudgetLimits.model_validate_json(run_row["budget_limits_json"])
    gov = BudgetGovernor(
        db,
        BillingLedger(Path(ws) / ART / LEDGER_NAME),
        run_row["run_id"],
        limits,
        pricing,
        wall_clock_base_s=float(run_row["wall_clock_used_s"] or 0.0),
    )
    fsm_ref: dict[str, Any] = {}

    def diag(kind: str, payload: dict[str, Any]) -> None:
        if "fsm" in fsm_ref:
            fsm_ref["fsm"].diagnostic(kind, payload)

    agent_kw: dict[str, Any] = {"diagnostics": diag}
    if cancel_check is not None:
        agent_kw["cancel_check"] = cancel_check
    if init_max_output_tokens is not None:
        agent_kw["init_max_output_tokens"] = int(init_max_output_tokens)
    agent = OuterLLMAgent(tiers, gov, **agent_kw)
    seam_budget = CancelAwareBudgetHook(gov, cancel_check) if cancel_check is not None else gov
    seam_client = FalsumSeam(
        Path(ws) / ART / _SEAM_DIR_NAME,
        budget_hook=seam_budget,
        provider=tiers.provider,
        api_key=tiers.api_key,
        tier_overrides={"reasoning": tiers.reasoning_model, "fast": tiers.fast_model},
    )
    task = TaskSpec.model_validate_json(run_row["task_spec_json"])
    target = Path(cargo_target_dir).resolve() if cargo_target_dir else None
    rep = reporter if reporter is not None else DocsReporter(ws, db, run_row["run_id"])
    fsm_kw: dict[str, Any] = {
        "db": db,
        "governor": gov,
        "task": task,
        "run_id": run_row["run_id"],
        "agent": agent,
        "reporter": rep,
        "cargo_target_dir": target,
    }
    if cancel_check is not None:
        fsm_kw["cancel_check"] = cancel_check
    if inherited is not None:
        fsm_kw["inherited"] = inherited
    fsm = ArtifaxFSM(ws, falsum=seam_client, **fsm_kw)
    fsm_ref["fsm"] = fsm
    return fsm, agent, gov
