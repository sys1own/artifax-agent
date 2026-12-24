"""TECH_SPEC.md orchestration (Layer 5 service, headless): post-run hook, `artifax spec`, and the Web on-demand path.

`control/` never imports this module; `lifecycle.start_run` / `resume_run` call it right after `fsm.run()` returns, so the
acyclic layer DAG stays intact. Every Flash request is metered through a `BudgetGovernor` (pre-flight reserve inside the
client's budget hook, reconcile after the response). The post-run path is strictly non-blocking: any shortage of budget,
client, pricing or provider health is logged as one clean note and never alters the run's verdict or exit code.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from hypo_verify.config import Tier
from hypo_verify.llm.clients import ChatLLMClient
from hypo_verify.llm.deepseek import DeepSeekChatClient
from hypo_verify.llm.errors import redact_secrets

from ..docs_writer.spec_context import SpecEvidencePacket, build_spec_evidence_packet
from ..docs_writer.tech_spec import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    LLMReply,
    TechSpecResult,
    build_messages,
    generate_tech_spec,
    spec_matches_sealed_state,
    tech_spec_status,
)
from ..schemas.budget import BudgetLimits, ModelPricingRate
from ..schemas.errors import ArtifaxError, ConfigError
from ..schemas.falsum_envelope import BudgetExceededAbort
from . import ART, LEDGER_NAME

__all__ = [
    "TechSpecOptions",
    "TechSpecUnavailable",
    "SpecRoleHook",
    "emit_tech_spec_event",
    "make_llm_call",
    "run_post_run_tech_spec",
    "generate_for_workspace",
    "synthesize_with_governor",
    "EVENT_KIND",
    "DEFAULT_CLI_MAX_COST_USD",
]

EVENT_KIND = "TECH_SPEC_PROGRESS"
DEFAULT_CLI_MAX_COST_USD = 0.05
_FLASH_ROLE = "tech_spec"

ClientFactory = Callable[..., Any]


class TechSpecUnavailable(ArtifaxError):
    """No usable Flash transport (no provider, key, pricing or budget). Non-fatal by contract."""

    def __init__(self, message: str, *, quiet: bool = False) -> None:
        super().__init__("TECH_SPEC_UNAVAILABLE", message)
        self.quiet = quiet  # configuration absence (no key/provider/pricing): note on stderr only, no events.jsonl line


@dataclass
class TechSpecOptions:
    """Post-run auto-generation settings. `enabled=False` is `--no-tech-spec`."""
    enabled: bool = True
    provider: str | None = None
    fast_model: str | None = None
    pricing: Mapping[str, ModelPricingRate] = field(default_factory=dict)
    cargo_target_dir: str | Path | None = None
    client_factory: ClientFactory | None = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS


class SpecRoleHook:
    """Budget hook of the Flash spec writer: every wire request reserves scope OUTER_AGENT with role `tech_spec`."""
    default_scope = "OUTER_AGENT"

    def __init__(self, governor: Any, cycle_id: int = 0) -> None:
        self.governor, self.cycle_id = governor, cycle_id
        self.reservations: list[str] = []

    def reserve(self, *, scope: str, cycle_id: int, model_id: str, prompt_tokens_est: int, max_output_tokens: int) -> str:
        del scope, cycle_id
        rid = self.governor.reserve(scope="OUTER_AGENT", cycle_id=self.cycle_id, model_id=model_id,
                                    prompt_tokens_est=prompt_tokens_est, max_output_tokens=max_output_tokens,
                                    role=_FLASH_ROLE)
        self.reservations.append(rid)
        return rid

    def reconcile(self, reservation_id: str, **kw: Any) -> None:
        self.governor.reconcile(reservation_id, **kw)


# ======================================================================================================== events
def emit_tech_spec_event(ws: Path, phase: str, text: str, **extra: Any) -> None:
    """One clean progress line in events.jsonl (projected to the Web SSE log). Best effort, never raises."""
    try:
        from ..storage.state_db import utc_now

        art = Path(ws) / ART
        art.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": utc_now(), "kind": EVENT_KIND, "phase": phase, "text": text, **extra}, sort_keys=True,
                          default=str)
        with open(art / "events.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
            fh.flush()
    except Exception:  # noqa: BLE001
        pass


# ======================================================================================================== client
def _build_client(provider: str, fast_model: str, hook: SpecRoleHook, factory: ClientFactory | None) -> Any:
    if factory is not None:
        return factory(provider=provider, model=fast_model, tier=Tier.FAST, budget_hook=hook)
    try:
        if provider == "deepseek":
            client: Any = DeepSeekChatClient(tier=Tier.FAST, model=fast_model, budget_hook=hook)
        else:
            client = ChatLLMClient(provider=provider, model=fast_model, tier=Tier.FAST, budget_hook=hook)
    except Exception as exc:  # noqa: BLE001 - unknown provider, bad config: no usable transport
        raise TechSpecUnavailable(f"FAST-tier client unavailable ({type(exc).__name__})", quiet=True) from exc
    if not getattr(client, "api_key", ""):
        raise TechSpecUnavailable("no API key configured for the FAST tier", quiet=True)
    return client


def make_llm_call(client: Any, gov: Any) -> Callable[[list[dict[str, str]], int], LLMReply]:
    """Wrap a budget-hooked chat client as the `LLMCall` of `generate_tech_spec`; usage/cost come from the governor."""

    def call(messages: list[dict[str, str]], max_tokens: int) -> LLMReply:
        before = gov.usage()
        if isinstance(client, DeepSeekChatClient):
            text = client.generate(messages, temperature=0.2, max_tokens=max_tokens, thinking=False)
        else:
            text = client.generate(messages, temperature=0.2, max_tokens=max_tokens)
        after = gov.usage()
        return LLMReply(text=text or "", input_tokens=max(0, after.total_in - before.total_in),
                        output_tokens=max(0, after.total_out - before.total_out),
                        cost_usd=max(0.0, after.total_cost - before.total_cost))

    return call


def _fits_budget(gov: Any, model_id: str, packet: SpecEvidencePacket, max_out: int) -> str | None:
    """None when one worst-case Flash reservation fits every governor axis, else the reason it does not."""
    msgs = build_messages(packet)
    est_in = sum(len(m["content"]) for m in msgs) // 3 + 8 * len(msgs)
    rem = gov.remaining(cycles_used=0)
    try:
        need = gov.worst_case_cost(model_id, est_in, max_out)
    except Exception as exc:  # noqa: BLE001 - unknown model price is fail-closed
        return f"no pricing for {model_id}: {type(exc).__name__}"
    if need > rem.cost_usd:
        return f"remaining budget ${rem.cost_usd:.4f} cannot cover the ${need:.4f} worst-case reservation"
    if est_in > rem.input_tokens or max_out > rem.output_tokens:
        return "remaining token budget cannot cover the reservation"
    if rem.wall_clock_s <= 0.0:
        return "wall-clock budget exhausted"
    lim = gov.limits
    if gov.usage(cycle_id=0).cycle_tok + est_in + max_out > lim.max_tokens_per_cycle:
        return "per-cycle token budget cannot cover the reservation"
    return None


def synthesize_with_governor(
    ws: Path,
    *,
    gov: Any,
    provider: str,
    fast_model: str,
    client_factory: ClientFactory | None,
    cargo_target_dir: str | Path | None = None,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    packet: SpecEvidencePacket | None = None,
    require_fit: bool = False,
    progress: Callable[[str], None] | None = None,
    on_start: Callable[[], None] | None = None,
) -> TechSpecResult:
    """Build client + hook around `gov`, run the grounded synthesis (<= 2 metered calls) and write the files.

    With `require_fit` (post-run auto mode) an unusable transport, or a budget that cannot cover one worst-case
    reservation, raises `TechSpecUnavailable` BEFORE anything is reserved or written. Without it (explicit `artifax spec`
    or Web refresh) any Flash failure degrades to the deterministic summary. `on_start` fires once the transport is
    known to be usable, before the (slower) zero-token evidence packet is built."""
    ws = Path(ws).resolve()
    target = Path(cargo_target_dir) if cargo_target_dir else None
    hook = SpecRoleHook(gov)
    llm = None
    try:
        llm = make_llm_call(_build_client(provider, fast_model, hook, client_factory), gov)
    except TechSpecUnavailable:
        if require_fit:
            raise
        llm = None  # explicit generation still returns the deterministic summary
    if on_start is not None:
        on_start()
    pk = packet if packet is not None else build_spec_evidence_packet(ws, cargo_target_dir=target)
    if require_fit:
        why = _fits_budget(gov, fast_model, pk, max_output_tokens)
        if why:
            raise TechSpecUnavailable(why)
    return generate_tech_spec(ws, llm=llm, model_id=fast_model, packet=pk, cargo_target_dir=target,
                              max_output_tokens=max_output_tokens, progress=progress,
                              fallback_on_error=not require_fit)


# ======================================================================================================== post-run
def run_post_run_tech_spec(ws: Path, db: Any, run_row: Any, opts: TechSpecOptions | None, *,
                           log: Callable[[str], None] | None = None) -> dict[str, Any] | None:
    """Non-blocking post-run generation on the run's own governor. Never raises, never changes the run outcome."""
    say = log or (lambda _m: None)
    if opts is None or not opts.enabled:
        return None
    ws = Path(ws).resolve()
    try:
        if "USER_STOP" in str(json.loads(run_row["fsm_context_json"] or "{}").get("terminal_reason", "")):
            return None  # the user asked the run to stop; do not start new spend
        if spec_matches_sealed_state(ws):
            return None  # an up-to-date spec (e.g. resume of an already-terminal run): no new spend, edits preserved
        provider = opts.provider or os.environ.get("ARTIFAX_LLM_PROVIDER") or os.environ.get("HYPO_LLM_PROVIDER")
        fast = opts.fast_model
        if not fast and provider:
            from ..control.llm_agent import resolve_tier_config

            try:
                fast = resolve_tier_config(provider=provider, fast_model=None).fast_model
            except ConfigError:
                fast = None
        if not provider or not fast:
            raise TechSpecUnavailable("no LLM provider or FAST model configured", quiet=True)
        if fast not in opts.pricing:
            raise TechSpecUnavailable(f"no pricing configured for {fast}", quiet=True)
        from ..governance.budget_governor import BudgetGovernor
        from ..storage.billing_ledger import BillingLedger

        limits = BudgetLimits.model_validate_json(run_row["budget_limits_json"])
        gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), run_row["run_id"], limits, dict(opts.pricing),
                             wall_clock_base_s=float(run_row["wall_clock_used_s"] or 0.0))

        def _started() -> None:
            emit_tech_spec_event(ws, "start", "Writing technology specification…")
            say("writing technology specification")

        res = synthesize_with_governor(ws, gov=gov, provider=provider, fast_model=fast, client_factory=opts.client_factory,
                                       cargo_target_dir=opts.cargo_target_dir, max_output_tokens=opts.max_output_tokens,
                                       require_fit=True, progress=say, on_start=_started)
        emit_tech_spec_event(ws, "ready", "Technology specification ready", source=res.source,
                             grounding_ok=res.grounding_ok, cost_usd=res.meta.get("cost_usd", 0.0))
        say(f"technology specification ready ({res.source}, grounding_ok={res.grounding_ok})")
        return res.meta
    except TechSpecUnavailable as exc:
        if not exc.quiet:
            emit_tech_spec_event(ws, "skipped", "Technology specification skipped",
                                 reason=redact_secrets(exc.message)[:160])
        say(f"technology specification skipped: {exc.message[:160]}")
    except BudgetExceededAbort as exc:
        from ..governance.budget_governor import budget_stop_reason

        emit_tech_spec_event(ws, "skipped", "Technology specification skipped", reason=budget_stop_reason(exc.axis))
        say(f"technology specification skipped: {budget_stop_reason(exc.axis)}")
    except Exception as exc:  # noqa: BLE001 - strictly non-blocking by contract
        emit_tech_spec_event(ws, "skipped", "Technology specification skipped",
                             reason=redact_secrets(f"{type(exc).__name__}: {exc}")[:160])
        say(f"technology specification skipped: {type(exc).__name__}")
    return None


# ======================================================================================================== explicit
def generate_for_workspace(
    ws: Path,
    *,
    provider: str | None,
    fast_model: str | None,
    pricing: Mapping[str, ModelPricingRate],
    max_cost_usd: float = DEFAULT_CLI_MAX_COST_USD,
    force: bool = False,
    cargo_target_dir: str | Path | None = None,
    client_factory: ClientFactory | None = None,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """`artifax spec`: generate or refresh TECH_SPEC.md on any existing workspace; the Flash spend is charged to the run
    ledger inside an incremental allowance of `max_cost_usd`. Falls back deterministically when Flash is unavailable."""
    from ..control.llm_agent import resolve_tier_config
    from ..governance.budget_governor import BudgetGovernor
    from ..storage.billing_ledger import BillingLedger
    from .locking import RunLock
    from .readonly import latest_run, open_db

    ws = Path(ws).resolve()
    say = progress or (lambda _m: None)
    if max_cost_usd <= 0:
        raise ConfigError("BUDGET_LIMITS_INVALID", "--max-cost-usd must be positive")
    if not (ws / ART).is_dir():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "no .artifax directory in this workspace")
    st = tech_spec_status(ws)
    if st["exists"] and spec_matches_sealed_state(ws) and not force:
        return {"status": "unchanged", "path": "TECH_SPEC.md", "meta": st["meta"],
                "note": "TECH_SPEC.md is current; use --force to regenerate"}
    prov = provider or os.environ.get("ARTIFAX_LLM_PROVIDER") or os.environ.get("HYPO_LLM_PROVIDER")
    fast = fast_model
    if prov and not fast:
        try:
            fast = resolve_tier_config(provider=prov, fast_model=None).fast_model
        except ConfigError:
            fast = None
    with RunLock(ws / ART):
        db = open_db(ws, read_only=False)
        try:
            row = latest_run(db)
            gov: Any = None
            if prov and fast and fast in pricing:
                base_limits = BudgetLimits.model_validate_json(row["budget_limits_json"])
                probe_gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), row["run_id"], base_limits,
                                           dict(pricing))
                u = probe_gov.usage()
                limits = base_limits.model_copy(update={
                    "max_cost_usd": u.total_cost + float(max_cost_usd),
                    "max_total_input_tokens": u.total_in + 400_000,
                    "max_total_output_tokens": u.total_out + 40_000,
                    "max_tokens_per_cycle": 10_000_000,
                    "max_wall_clock_s": 1.0e9,
                })
                gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), row["run_id"], limits, dict(pricing))
                gov.recover_orphaned_reservations()
            say("writing technology specification")
            emit_tech_spec_event(ws, "start", "Writing technology specification…")
            if gov is None:
                res = generate_tech_spec(ws, llm=None, model_id=fast or "unconfigured",
                                         cargo_target_dir=Path(cargo_target_dir) if cargo_target_dir else None,
                                         max_output_tokens=max_output_tokens, progress=say)
            else:
                res = synthesize_with_governor(ws, gov=gov, provider=prov or "", fast_model=fast or "",
                                               client_factory=client_factory, cargo_target_dir=cargo_target_dir,
                                               max_output_tokens=max_output_tokens, require_fit=False, progress=say)
            emit_tech_spec_event(ws, "ready", "Technology specification ready", source=res.source,
                                 grounding_ok=res.grounding_ok, cost_usd=res.meta.get("cost_usd", 0.0))
        finally:
            db.close()
    return {"status": "generated", "path": "TECH_SPEC.md", "source": res.source, "grounding_ok": res.grounding_ok,
            "anchor_coverage": res.anchor_coverage, "llm_calls": res.llm_calls, "cost_usd": res.meta.get("cost_usd", 0.0),
            "warnings": res.warnings, "meta": res.meta}
