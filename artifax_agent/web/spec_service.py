"""On-demand TECH_SPEC.md generation for the Web Workspace (Layer 5).

Spend is metered on the server's daily Flash governor (the planner's own UTC-day ledger and cap), so an unauthenticated or
repeated request can never spend more than the configured daily planner cap. When the provider is unconfigured or the
daily cap is reached, the deterministic (zero-token) structured summary is written instead and the sidecar says why.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..docs_writer.tech_spec import generate_tech_spec, spec_matches_sealed_state, tech_spec_status
from ..schemas.errors import ArtifaxError, ConfigError
from ..service import ART
from ..service.locking import RunLock
from ..service.tech_spec_service import emit_tech_spec_event, synthesize_with_governor
from .config import WebConfig
from .planner import PlannerService
from .preflight import Preflight

__all__ = ["generate_on_demand"]


def generate_on_demand(ws: Path, *, planner: PlannerService, preflight: Preflight, config: WebConfig,
                       force: bool = True) -> dict[str, Any]:
    ws = Path(ws).resolve()
    cur = tech_spec_status(ws)
    if cur["exists"] and spec_matches_sealed_state(ws) and not force:
        return {"markdown": cur["markdown"], "meta": cur["meta"]}
    try:
        lock = RunLock(ws / ART)
        lock.acquire()
    except ConfigError as exc:
        busy = ArtifaxError("PROJECT_BUSY", "the project workspace is locked by another operation")
        busy.busy_kind = "run"  # type: ignore[attr-defined]
        raise busy from exc
    try:
        blockers = preflight.check(require_reasoning=False, require_cargo=False)
        emit_tech_spec_event(ws, "start", "Writing technology specification…")
        if blockers:  # no provider/key: zero-token deterministic summary, never an error for a read-only reader
            res = generate_tech_spec(ws, llm=None, model_id="unconfigured",
                                     cargo_target_dir=config.cargo_target_dir)
        else:
            prov, tiers, _, _ = preflight.resolve_provider_and_tiers()
            fast = tiers["fast"].model
            db, gov, _ = planner.open_daily_governor()
            try:
                res = synthesize_with_governor(ws, gov=gov, provider=str(prov), fast_model=str(fast),
                                               client_factory=planner.client_factory,
                                               cargo_target_dir=config.cargo_target_dir, require_fit=False)
            finally:
                db.close()
        emit_tech_spec_event(ws, "ready", "Technology specification ready", source=res.source,
                             grounding_ok=res.grounding_ok, cost_usd=res.meta.get("cost_usd", 0.0))
        return {"markdown": res.markdown, "meta": res.meta}
    finally:
        lock.release()
