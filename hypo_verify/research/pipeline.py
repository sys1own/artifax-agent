"""Linear 5-stage hypothesis pipeline (replaces the legacy cyclic 9-stage agent loop).

  Stage 1  literature grounding    research/search.py            (bounded, before sealing)
  Stage 2  compile + seal          nl/frontend.py, nl_plan.py    (unified v2 NL compiler)
  Stage 3  sandboxed execution     runtime/kernel_runner.py      (AST allow-list + OS isolation)
  Stage 4  8-gate epistemic audit  research/epistemic.py         (+ archetype adapters)
  Stage 5  vault + report          research/vault.py, reporter   (atomic, digest-checked)

There is no code synthesis, healing or accretion here: a sealed kernel either passes
every static and dynamic gate or the run ends in a typed, committed terminal verdict.
``HypothesisPipeline.execute`` wraps the whole flow in ``TotalBoundaryAdapter`` so every
boundary fault lifts into a ``VerdictReceipt`` instead of an HTTP 500.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Literal, Optional, Tuple

from ..config import env_get
from ..ir.evidence import AbsorbingVerdictState, InconclusiveReasonCode, VerdictReceipt
from ..ir.total_fsm import TotalBoundaryAdapter, classify_exception_to_reason
from ..llm.errors import LLMProviderError, backoff_delay
from ..llm.telemetry import LLMTelemetrySession, ensure_llm_telemetry_scope
from ..runtime.isolation import validate_kernel_ast_allowlist
from ..runtime.kernel_runner import KernelExecutionError, IsolatedKernelRunner
from ..runtime.purity import inject_intrinsics, instrument_purity, purity_audit_from_diag
from ..runtime.research_reference import ReferenceError
from ..schemas.research import (
    FeasibilityAssessment,
    ResearchBlueprint,
    SimulationResult,
    VerificationContract,
)
from . import global_opt as _global_opt  # noqa: F401  (registers the certified extremum oracle used by the NL assembler)
from .diagnostics import formulate_diagnostic_search_query
from .horizon import _reconcile_time_horizon, program_has_temporal_equations
from .invariants import (
    PreWriteGuardError,
    RESERVED_NAMES,
    eval_invariant,
    invariant_env,
    observed_terms,
)
from .scientific_integrity import (observed_roundoff_scales, validate_observables, validate_protocol,
                                   validate_variant_schemes)
from .search import LiteratureSearchClient, compute_literature_digest, retrieve_before_sealing
from .slot_schema import validate_contract_faithfulness, validate_contract_slots, validate_slot_writes
from .smt import check_invariants_consistent

logger = logging.getLogger(__name__)

DEFAULT_INITIAL_STATE = [1.0] * 16
_VAULT_STATUS_VERIFIED = {"VERIFIED", "VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"}
_TERMINAL_VERDICTS = {"VERIFIED_FALSIFICATION", "VERIFIED_BOUNDARY_DISCOVERY", "VERIFIED_DISCOVERY"}
_REFUSAL_VERDICTS = {"REFUSED_IMPOSSIBLE", "REFUSED_UNSUITABLE"}
_NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
MAX_EXECUTIONS = 2  # one execution plus at most one precision refinement (Lyapunov b_exec <= 2)

ProgressFn = Callable[[str, Dict[str, Any]], Awaitable[None]]
LLMFn = Callable[[str], Awaitable[Optional[str]]]


# --------------------------------------------------------------------------- helpers shared with
# the archetype adapters (default_verification.py, stochastic_equilibrium.py, epistemic.py)
def _distinct_code_details(diags: List[Dict[str, Any]], limit: int = 3) -> str:
    """` - CODE: first message` for each distinct error code (at most ``limit``), so a syntax error on an equation is
    never hidden behind a ledger error that happens to come first."""
    seen: List[str] = []
    parts: List[str] = []
    for d in diags:
        code = str(d.get("code") or "")
        msg = " ".join(str(d.get("message") or "").split())
        if not code or code in seen or not msg:
            continue
        seen.append(code)
        parts.append(f"{code}: {msg}")
        if len(parts) >= limit:
            break
    return "".join(f" - {p}" for p in parts)


def _clip_error(exc: BaseException, limit: int = 2000) -> str:
    """The terminal error text, cut (if ever) at a word boundary with an ellipsis, never mid-word.

    The limit is generous because the NL compiler's terminal message carries every attempt's error code, offending id and
    first diagnostic; clipping it at a few hundred characters hid the concrete failure.
    """
    text = " ".join(str(exc).split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " …"


def v9_transpiler_violations(code: str) -> List[str]:
    """AST allow-list check applied to every sealed kernel before it can run."""
    return validate_kernel_ast_allowlist(code, require_simulation_step=True)


def _lower_kernel(code_template: str) -> Tuple[None, None]:
    """No compiler stage exists; adapters execute through ``bridge.run_python``."""
    return None, None


def contracts_through_stage(bp: ResearchBlueprint, stage: int = 1) -> List[VerificationContract]:
    """Sealed blueprints carry a single stage, so every contract applies."""
    return list(bp.contracts or [])


def code_hash(code: str) -> str:
    return hashlib.blake2b(code.encode(), digest_size=32).hexdigest()


def _sha256(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- typed stage results
def _reason_code(terminal: AbsorbingVerdictState, certificate: Any) -> InconclusiveReasonCode:
    """The typed reason behind an inconclusive receipt, read from the certificate's failure codes through the same mapping
    that types exceptions. A code the mapping does not know stays NONE rather than becoming an internal fault."""
    if terminal is not AbsorbingVerdictState.INCONCLUSIVE_ILL_POSED or certificate is None:
        return InconclusiveReasonCode.NONE
    parts = (certificate, getattr(certificate, "fidelity_audit", None), getattr(certificate, "positive_certificate", None))
    for part in parts:
        if reason := getattr(part, "failure_reason", None):
            _, code = classify_exception_to_reason(RuntimeError(str(reason)))
            if code is not InconclusiveReasonCode.INTERNAL_FAULT:
                return code
    return InconclusiveReasonCode.NONE


@dataclass(frozen=True)
class LiteratureStageResult:
    items: list[dict[str, Any]]
    digest: str
    status: Literal["OK", "EMPTY", "DEADLINE", "DISABLED", "ERROR"]


@dataclass(frozen=True)
class CompileStageResult:
    feasibility: Optional[FeasibilityAssessment]
    blueprint: Optional[ResearchBlueprint]
    sealed_sciir: Any
    nl_report: dict[str, Any]
    analyses: dict[str, Any]


@dataclass(frozen=True)
class ExecutionStageResult:
    kernel_code: str
    executed_module_digest: str
    simulation_results: list[SimulationResult]
    telemetry: dict[str, float]
    purity_audit: dict[str, Any]


@dataclass(frozen=True)
class AuditStageResult:
    epistemic_verdict: str
    certificate: dict[str, Any]
    gate_summary: dict[str, Any]


@dataclass(frozen=True)
class PipelineReceipt:
    run_uid: str
    run_id: str
    status: str  # COMPLETED | REFUSED | NEEDS_CLARIFICATION | FAILED
    epistemic_verdict: str
    report_markdown: str
    vault_dir: Optional[Path]
    verdict_receipt: dict[str, Any]


@dataclass
class ResearchPlanningFailure:
    run_id: str
    meaningfulness_certificate: Any
    status: str = "INCONCLUSIVE_UNVERIFIED"
    epistemic_verdict: str = "INCONCLUSIVE_UNVERIFIED"
    blueprint: None = None
    feasibility: Any = None
    report: str = ""


@dataclass
class ResearchRunState:
    blueprint: ResearchBlueprint
    stage: str = "Ingest"
    results: List[SimulationResult] = field(default_factory=list)
    memory: List[Dict[str, Any]] = field(default_factory=list)
    aborted: bool = False
    status: str = "PENDING"  # VERIFIED | FAILED | REFUSED | ABORTED | <epistemic verdict>
    research_stage: int = 1
    literature: List[Dict[str, Any]] = field(default_factory=list)
    refusal: Optional[Dict[str, Any]] = None
    report: Optional[str] = None
    ihcg: Any = None
    meaningfulness_certificate: Any = None
    canonical_signature: Any = None
    epistemic_verdict: str = "INCONCLUSIVE_UNVERIFIED"
    preserved_vs_enforced: Dict[str, Any] = field(default_factory=dict)
    heal_count: int = 0  # kept for certificate/audit compatibility; the pipeline never heals
    precision_refined: bool = False
    executed_module_digest: Optional[str] = None
    accepted_repairs: List[str] = field(default_factory=list)
    last_error: Optional[str] = None
    checkpoint_path: Optional[str] = None
    statistical_evidence: Optional[Dict[str, Any]] = None  # advisory (P1-7): never read by a gate or a verdict
    claim_check: Optional[Dict[str, Any]] = None  # advisory (P1-8 A2): never read by a gate or a verdict

    def snapshot(self) -> Dict[str, Any]:
        bp = self.blueprint
        cert = self.meaningfulness_certificate
        return {
            "blueprint_id": bp.blueprint_id,
            "title": bp.title,
            "stage": self.stage,
            "status": self.status,
            "research_stage": self.research_stage,
            "target_research_stages": bp.target_research_stages,
            "verified_layers": [layer.layer_id for layer in bp.verified_layers],
            "evolution_history": [h.model_dump() for h in bp.evolution_history],
            "round": len(self.memory) + (1 if self.results else 0),
            "aborted": self.aborted,
            "checkpoint_path": self.checkpoint_path,
            "refusal": self.refusal,
            "report": self.report,
            "epistemic_verdict": self.epistemic_verdict,
            "heal_count": self.heal_count,
            "meaningfulness_certificate": cert.model_dump(mode="json") if cert else None,
            "results": [r.model_dump() for r in self.results],
        }


# --------------------------------------------------------------------------- telemetry helpers
def _l2(xs: List[float]) -> float:
    return math.sqrt(sum(x * x for x in xs)) if xs else 0.0


_TRACKER_SEED = 1e299


def _telemetry(run: Dict[str, Any], initial: List[float]) -> Dict[str, float]:
    state = run["state"]
    finite = bool(run.get("finite", True))
    # a windowed extremum tracker starts at +-1e300, the identity of its reduction: a bookkeeping slot, not a physical state
    kept = [i for i, value in enumerate(initial) if abs(value) < _TRACKER_SEED]
    if len(kept) < len(initial):
        state = [state[i] for i in kept] if len(state) == len(initial) else state
        initial = [initial[i] for i in kept]
    tel = {
        "execution_time_ms": max(0.0, float(run.get("execution_time_ms", 0.0))),
        "steps": float(run.get("steps", 0)),
        "finite": 1.0 if finite else 0.0,
        "initial_l2": _l2(initial),
    }
    if finite and state:
        drift = float(max(abs(a - b) for a, b in zip(state, initial)))
        tel.update(final_min=float(min(state)), final_max=float(max(state)),
                   final_mean=float(sum(state) / len(state)), final_l2=_l2(state),
                   final_norm=_l2(state), max_abs_change=drift, energy_drift=drift)
    else:
        nan = float("nan")
        tel.update(final_min=nan, final_max=nan, final_mean=nan, final_l2=nan,
                   final_norm=nan, max_abs_change=nan, energy_drift=nan)
    return tel


def _json_safe(tel: Dict[str, float]) -> Dict[str, float]:
    return {k: (v if isinstance(v, (int, float)) and math.isfinite(v) else -1.0) for k, v in tel.items()}


def _aggregate_telemetry(results: Iterable[SimulationResult]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for result in results or []:
        for key, value in (getattr(result, "telemetry", {}) or {}).items():
            if isinstance(value, (int, float)) and math.isfinite(value):
                out[key] = float(value)
    return out


def _fmt_vec(values: List[float], limit: int = 4) -> str:
    vals = [float(v) for v in values]
    if len(vals) <= 2 * limit:
        return "[" + ", ".join(f"{v:.6g}" for v in vals) + "]"
    head = ", ".join(f"{v:.6g}" for v in vals[:limit])
    tail = ", ".join(f"{v:.6g}" for v in vals[-limit:])
    return f"[{head}, ...({len(vals)} values)..., {tail}]"


def _counterexample_context(run: Dict[str, Any]) -> str:
    state = run.get("state") or []
    return (f"final_state={_fmt_vec(state)}; trace_min={_fmt_vec(run.get('trace_min', state))}; "
            f"trace_max={_fmt_vec(run.get('trace_max', state))}; "
            f"first_nonfinite_step={run.get('first_nonfinite_step', -1)}")


def kernel_mode_for_blueprint(bp: ResearchBlueprint) -> str:
    """``custom_discrete_map`` for novel discrete-time update laws, else the RK4/ODE stepping mode."""
    evidence = getattr(bp, "structured_evidence", None)
    stepper = str(getattr(evidence, "recommended_stepper", "") or "").strip().lower() if evidence is not None else ""
    text = f"{getattr(bp, 'falsifiable_hypothesis', '') or ''} {getattr(bp, 'title', '') or ''}"
    if stepper in _CUSTOM_STEPPERS or _DISCRETE_MAP_RE.search(text):
        return "custom_discrete_map"
    return "rk4_ode"


_DISCRETE_MAP_RE = re.compile(
    r"discrete[\s_\-]*(?:time|map|gradient)|gonzalez|biorthogonal|automata|metriplectic|symplectic|"
    r"strang|verlet|cayley|fixed[\s_\-]*point|discrete[\s_\-]*update", re.IGNORECASE)
_CUSTOM_STEPPERS = {
    "custom_discrete_map", "discrete_map", "discrete_gradient", "gonzalez", "biorthogonal",
    "symplectic_verlet", "metriplectic", "semi_implicit_euler", "monte_carlo_xoshiro", "hin_exact_reduction",
}


def kernel_log_label(mode: str) -> str:
    """Human-readable kernel archetype for stage log lines."""
    if mode == "custom_discrete_map":
        return "custom discrete-map (z[k+1] = Phi_dt(z[k]))"
    if mode == "rk4_ode":
        return "RK4 trajectory"
    return mode.replace("_", " ")


def _sealed_value(name: str, pack: Dict[str, Any]) -> Optional[float]:
    """The value the sealed evidence gives a symbol: its control value, else the midpoint of its box."""
    evidence = pack.get("evidence") or {}
    value = (evidence.get("control_values") or {}).get(name)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    for table in (pack.get("domain"), evidence.get("claim_bounds")):
        box = (table or {}).get(name)
        if (isinstance(box, (list, tuple)) and len(box) == 2
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in box)):
            return 0.5 * box[0] + 0.5 * box[1]
    return None


def _sealed_inputs(contract: Optional[VerificationContract], bp: ResearchBlueprint) -> List[Optional[float]]:
    """Per-slot sealed inputs: the contract's initial vector, then the evidence boxes. ``None`` = nothing sealed."""
    declared = list((contract.initial_state if contract is not None else None) or [])
    mapped = {n: i for n, i in (bp.variable_map or {}).items() if isinstance(i, int) and 0 <= i < 4096}
    out: List[Optional[float]] = declared + [None] * (max(mapped.values(), default=-1) + 1 - len(declared))
    pack = bp.ihcg_evidence or {}
    for name, slot in mapped.items():
        if slot >= len(declared) and out[slot] is None:
            out[slot] = _sealed_value(name, pack)
    return out


def _declared_initial_state(contract: VerificationContract, bp: ResearchBlueprint) -> List[float]:
    """The sealed contract's own initial vector, padded to every mapped slot (sealed values first)."""
    sealed = _sealed_inputs(contract, bp)
    initial = list(contract.initial_state if contract.initial_state is not None else DEFAULT_INITIAL_STATE)
    initial.extend([0.0] * (len(sealed) - len(initial)))
    for slot, value in enumerate(sealed):
        if value is not None:
            initial[slot] = value
    return initial


def _format_literature(items: List[Dict[str, Any]], limit: int = 6, max_chars: int = 2800) -> str:
    """Bounded evidence digest handed to the Stage-1 derivation prompt."""
    lines: List[str] = []
    used = 0
    for it in items[:limit]:
        if not isinstance(it, dict):
            continue
        year = f" ({it.get('year')})" if it.get("year") else ""
        summary = str(it.get("summary") or "")[:220]
        eqs = "; ".join(str(e) for e in (it.get("equations") or [])[:2])[:160]
        consts = it.get("constants") or {}
        const_bits = ", ".join(f"{k}={v}" for k, v in list(consts.items())[:4])[:120] if isinstance(consts, dict) else ""
        extra = f" [eqs: {eqs}]" if eqs else ""
        extra += f" [consts: {const_bits}]" if const_bits else ""
        line = f"- [{it.get('source')}] {it.get('title')}{year}: {summary}{extra}"
        if used + len(line) + 1 > max_chars and lines:
            break
        lines.append(line[:max_chars])
        used += len(line) + 1
    return "\n".join(lines) if lines else "(none retrieved)"


# --------------------------------------------------------------------------- pipeline
class HypothesisPipeline:
    """Runs one hypothesis through Stages 1-5 and reports through ``progress_cb`` (SSE v2.0)."""

    def __init__(self, workspace: Path, progress_cb: Optional[ProgressFn] = None,
                 llm_planner: Optional[LLMFn] = None, llm_fast: Optional[LLMFn] = None,
                 search_client: Optional[LiteratureSearchClient] = None,
                 abort_flag: Optional[Callable[[], bool]] = None,
                 workspace_root: Optional[Path] = None,
                 verification_runner: Optional[Callable[..., Any]] = None,
                 llm_formalizer: Optional[LLMFn] = None,
                 preretrieved_literature: Optional[List[Dict[str, Any]]] = None,
                 literature_digest: Optional[str] = None,
                 nl_caller: Optional[Any] = None):
        self.nl_caller = nl_caller
        self._preretrieved_literature = list(preretrieved_literature) if preretrieved_literature is not None else None
        self._literature_digest = literature_digest
        self.workspace = Path(workspace)
        self.progress_cb = progress_cb
        self._provider_failure: Optional[BaseException] = None
        self.llm_planner = self._retry_provider(llm_planner)
        self.llm_formalizer = self._retry_provider(llm_formalizer) if llm_formalizer is not None else self.llm_planner
        self.llm_fast = self.llm_planner if llm_fast is llm_planner else self._retry_provider(llm_fast)
        if search_client is None:
            offline = env_get("OFFLINE") == "1" or (
                "PYTEST_CURRENT_TEST" in os.environ and env_get("RESEARCH_SEARCH_LIVE") != "1")
            search_client = LiteratureSearchClient(offline=offline)
        self.search_client = search_client
        self.abort_flag = abort_flag
        root = Path(workspace_root) if workspace_root else (
            self.workspace.parent if self.workspace.name == "research" else self.workspace)
        self.workspace_root = root
        self.bridge = IsolatedKernelRunner(root / ".hypo" / "scratch" / "kernel")
        self.retrieved_sources: List[Dict[str, Any]] = []
        self._retrieved_source_keys: set = set()
        self.blueprint: Optional[ResearchBlueprint] = None
        self.planner_result: Optional[Dict[str, Any]] = None
        self._runtime_purity: Dict[str, Any] = {}
        if verification_runner is None:
            from .default_verification import DefaultVerificationRunner
            verification_runner = DefaultVerificationRunner(self)
        self.verification_runner = verification_runner

    # -- plumbing -------------------------------------------------------------------------------
    def _retry_provider(self, callback):
        if callback is None:
            return None

        async def complete(prompt):
            if self._provider_failure is not None:
                raise self._provider_failure
            for attempt in range(3):
                try:
                    result = callback(prompt)
                    return await result if inspect.isawaitable(result) else result
                except LLMProviderError as error:
                    if not error.retryable or attempt == 2:
                        self._provider_failure = error
                        raise
                    await asyncio.sleep(backoff_delay(attempt))
        return complete

    def _record_literature(self, items: Iterable[Dict[str, Any]]) -> int:
        added = 0
        for item in items or []:
            key = "|".join(str((item or {}).get(k) or "") for k in ("source", "title", "url"))
            if not key.strip("|") or key in self._retrieved_source_keys:
                continue
            self._retrieved_source_keys.add(key)
            self.retrieved_sources.append(dict(item))
            added += 1
        return added

    def _literature_count(self) -> int:
        return len(self.retrieved_sources)

    async def _emit(self, channel: str, event: str, data: Dict[str, Any]) -> None:
        if self._provider_failure is not None:
            raise self._provider_failure
        if self.progress_cb is not None:
            await self.progress_cb(channel, {"event": event, **data, "event_version": "2.0"})

    async def emit_activity(self, stage: str, step: str, message: str, level: str = "info",
                            telemetry: Optional[Dict[str, Any]] = None) -> None:
        await self._emit("activity_log", "activity", {
            "timestamp": datetime.now(timezone.utc).isoformat(), "stage": stage, "step": step,
            "message": message, "level": level, "literature_count": self._literature_count(),
            "telemetry": telemetry or {}})

    def _aborted(self, state: Optional[ResearchRunState] = None) -> bool:
        flagged = self.abort_flag is not None and bool(self.abort_flag())
        if flagged and state is not None:
            state.aborted = True
        return flagged or bool(state and state.aborted)

    async def _stage(self, state: ResearchRunState, name: str, tag: Dict[str, Any]) -> None:
        state.stage = name
        await self._emit("accelerator_log", "kernel_stage", {**tag, "stage": name})

    # -- Stage 1: literature -----------------------------------------------------------------------
    async def literature_stage(self, question: str, *, deadline_s: Optional[float] = None) -> LiteratureStageResult:
        kwargs: Dict[str, Any] = {"progress_cb": self.progress_cb}
        if deadline_s is not None:
            kwargs["deadline_s"] = deadline_s
        try:
            items, digest, status = await retrieve_before_sealing(question, self.search_client, **kwargs)
        except Exception as exc:  # noqa: BLE001 - retrieval never fails a run
            logger.warning("literature stage failed: %s", exc)
            return LiteratureStageResult([], compute_literature_digest([]), "ERROR")
        self._record_literature(items)
        return LiteratureStageResult(list(items), digest, status)  # type: ignore[arg-type]

    async def _literature_search(self, queries: List[str], tag: Dict[str, Any]) -> List[Dict[str, Any]]:
        if self.search_client is None:
            for q in queries:
                await self._emit("search_log", "query", {**tag, "query": q, "results": 0, "note": "search client disabled"})
            return []
        from .search import is_numerical_method_query, strip_internal_diagnostic_tokens, strip_math_markup
        bp = self.blueprint
        bp_text = f"{bp.research_prompt} {bp.title} {bp.falsifiable_hypothesis}" if bp is not None else ""
        out: List[Dict[str, Any]] = []
        for q in queries:
            q = strip_internal_diagnostic_tokens(strip_math_markup(q))
            if not q:
                continue
            await self._emit("search_log", "query", {**tag, "query": q})
            await self.emit_activity("INGEST", "literature_query", f"Querying multi-channel literature for '{q}'...")
            ctx = q if is_numerical_method_query(q) else (f"{bp_text} {q}".strip() if bp_text else q)
            try:
                try:
                    hits = await asyncio.to_thread(self.search_client.search, q, 3, None, ctx)
                except TypeError:  # custom clients without prompt routing
                    hits = await asyncio.to_thread(self.search_client.search, q, 3)
            except Exception as exc:  # noqa: BLE001
                await self._emit("search_log", "search_error", {**tag, "query": q, "error": str(exc)[:200]})
                continue
            for h in hits:
                out.append(dict(h.__dict__))
                badge = getattr(h, "badge", "") or h.source
                await self._emit("search_log", "paper", {
                    **tag, "query": q, "source": h.source, "badge": badge, "title": h.title[:200],
                    "year": h.year, "url": h.url, "citation_count": getattr(h, "citation_count", None)})
                if getattr(h, "tldr", ""):
                    await self._emit("search_log", "insight", {
                        **tag, "source": h.source, "badge": badge, "title": h.title[:120], "insight": h.tldr[:400]})
                for eq in (getattr(h, "equations", None) or [])[:4]:
                    await self._emit("search_log", "equation", {
                        **tag, "source": h.source, "badge": badge, "title": h.title[:120], "latex": str(eq)[:400]})
            meta = getattr(self.search_client, "last_query_meta", None) or {}
            await self._emit("search_log", "query_done", {
                **tag, "query": q, "results": len(hits), "status": meta.get("status"),
                "channel_counts": meta.get("channel_counts") or {}, "raw_counts": meta.get("raw_counts") or {},
                "channel_errors": meta.get("channel_errors") or {}, "by_source": meta.get("by_source") or {},
                "arxiv_categories": meta.get("arxiv_categories") or [], "relaxed_query": meta.get("relaxed_query") or "",
                "error": meta.get("error") or "",
                "offline": bool(meta.get("offline", getattr(self.search_client, "offline", True))),
                "elapsed_ms": meta.get("elapsed_ms", 0)})
        return out

    async def _ingest(self, state: ResearchRunState, tag: Dict[str, Any]) -> None:
        bp = state.blueprint
        queries = list(bp.search_queries)
        await self._emit("search_log", "ingest", {
            **tag, "hypothesis": bp.falsifiable_hypothesis, "queries": queries, "query_source": "blueprint"})
        if self._preretrieved_literature is not None:
            fresh = list(self._preretrieved_literature)
            self._record_literature(fresh)
            await self._emit("search_log", "literature_reused", {
                **tag, "count": len(fresh), "literature_digest": self._literature_digest or ""})
        else:
            fresh = await self._literature_search(queries, tag)
        merged: List[Dict[str, Any]] = []
        seen: set = set()
        for h in list(state.literature) + list(fresh or []):
            if not isinstance(h, dict):
                continue
            h.setdefault("stage", 1)
            title = re.sub(r"[^a-z0-9]+", " ", str(h.get("title") or "").lower()).strip()
            url = str(h.get("url") or "").strip().lower().rstrip("/")
            key = ("title", h.get("source"), h.get("badge"), title) if title else ("url", url)
            if key not in seen:
                seen.add(key)
                merged.append(h)
        state.literature = merged
        from .extractor import QuantitativeInsightExtractor, extract_parameters_from_text
        extractor = QuantitativeInsightExtractor()
        for h in state.literature:
            summary = str(h.get("summary") or "")
            blob = f"{h.get('title') or ''}. {summary}".strip() if summary else ""
            if not blob:
                continue
            src = str(h.get("source") or "literature")
            eqs = list(h.get("equations") or [])
            known = {str(x) for x in eqs}
            for eq in extractor.equations_from_text(blob, source=src):
                lhs = str(getattr(eq, "lhs", "") or "").strip()
                rhs = str(getattr(eq, "rhs_latex", "") or getattr(eq, "rhs_python_hint", "") or "").strip()
                text = f"{lhs} = {rhs}" if (lhs and rhs) else ""
                if text and text not in known:
                    known.add(text)
                    eqs.append(text)
            if eqs:
                h["equations"] = eqs[:12]
            params = extract_parameters_from_text(blob, source=src)
            if params:
                h.setdefault("constants", {}).update(
                    {p.name: p.si_value for p in params[:8] if p.name not in (h.get("constants") or {})})
        by_source: Dict[str, int] = {}
        for h in state.literature:
            name = str(h.get("source") or "unknown")
            by_source[name] = by_source.get(name, 0) + 1
        await self.emit_activity(
            "INGEST", "literature_hit", f"Ingested {len(state.literature)} sources (by_source={by_source}).",
            telemetry={"source_breakdown": by_source})

    # -- Stage 2: compile + seal ---------------------------------------------------------------------
    async def compile_stage(self, question: str, literature: str = "", *, assume_feasible: bool = False,
                            matched_target_id: Optional[str] = None) -> CompileStageResult:
        from .nl_plan import plan_with_nl_frontend

        repair_no = [0]

        async def _progress(event: str, payload: Dict[str, Any]) -> None:
            await self._emit("activity_log", event, payload)
            if event == "nl_diagnostics":
                # Every failed compile attempt is a visible ``[COMPILE]`` line: pass, ErrorCode(s) and offending ids.
                diags = payload.get("diagnostics") or []
                shown = ", ".join(f"{d.get('code')}@{d.get('collection')}:{d.get('id')}" for d in diags[:4]) or "no diagnostics"
                await self.emit_activity(
                    "COMPILE", "compile_attempt_failed",
                    f"attempt {payload.get('attempt_number')} [{payload.get('pass')}]: {shown}" + _distinct_code_details(diags),
                    level="warning", telemetry={"attempt": payload.get("attempt_number"), "pass": payload.get("pass"),
                                                "diagnostics": diags[:6]})
            elif event in ("nl_repair2_tier0", "nl_repair2_tier1"):
                # Typed (core-path) repair: every attempt, kept or rolled back, is one visible line in order.
                items = payload.get("attempts") or ([payload["attempt"]] if payload.get("attempt") else [])
                for item in items:
                    repair_no[0] += 1
                    before, after = item.get("before"), item.get("after")
                    delta = f" (severity {before} -> {after})" if before and after else ""
                    await self.emit_activity(
                        "COMPILE", "compile_repair_attempt",
                        f"repair {repair_no[0]} [tier {item.get('tier')}]: {item.get('description')} -> {item.get('outcome')}{delta}",
                        level="info" if str(item.get("outcome")) == "accepted" else "warning",
                        telemetry={"repair": repair_no[0], "tier": item.get("tier"), "outcome": item.get("outcome")})
            elif event == "nl_repair_rejected":
                # A repair that produced no usable patch, was rejected, or was rolled back is a visible line too.
                await self.emit_activity(
                    "COMPILE", "compile_repair_rejected",
                    f"repair {payload.get('attempt')} not kept: {' '.join(str(payload.get('error') or '').split())[:300]}",
                    level="warning", telemetry={"repair": payload.get("attempt")})

        from .formalization import FormalizationError
        try:
            planned = await plan_with_nl_frontend(
                question, nl_caller=self.nl_caller, literature=literature,
                progress_cb=_progress, assume_feasible=assume_feasible, matched_target_id=matched_target_id)
        except FormalizationError as exc:
            # Per-attempt progress events are scheduled as tasks by the synchronous planner bridge; let them land
            # (in order) before the terminal line so the stream reads attempt 1, 2, 3, then the failure.
            for _ in range(8):
                await asyncio.sleep(0)
            for item in exc.validation_attempts:
                await self.emit_activity(
                    "COMPILE", "compile_failed", f"Compilation failed: {item.get('error')}", level="error",
                    telemetry={"code": item.get("code"), "attempt": item.get("attempt"),
                               "halt_reason": item.get("halt_reason") or "",
                               "compile_attempts": list(item.get("compile_attempts") or [])[:4]})
            raise
        self.planner_result = planned
        await self._emit_compile_summary(planned)
        return CompileStageResult(
            feasibility=planned.get("feasibility"), blueprint=planned.get("blueprint"),
            sealed_sciir=planned.get("sealed_sciir"), nl_report=planned.get("nl_report") or {},
            analyses=planned.get("equilibrium_analytics") or {})

    async def _emit_compile_summary(self, planned: Dict[str, Any]) -> None:
        """``[COMPILE]``: what the sealed SciIR contains (archetype, quantifier, symbol/equation counts, digest)."""
        bp = planned.get("blueprint")
        feasibility = planned.get("feasibility")
        if feasibility is not None:
            verdict = str(getattr(getattr(feasibility, "verdict", None), "value", getattr(feasibility, "verdict", "")) or "")
            if verdict:
                target = str(getattr(feasibility, "matched_target_id", "") or "")
                await self.emit_activity(
                    "FEASIBILITY", "feasibility_verdict",
                    f"Feasibility verdict {verdict}" + (f" (target {target})" if target else "") + ".",
                    telemetry={"matched_target_id": target} if target else None)
        if bp is None:
            return
        view = bp.model_dump() if hasattr(bp, "model_dump") else dict(bp)
        evidence = view.get("ihcg_evidence") or {}
        inner = evidence.get("evidence") or {}
        sci = planned.get("sci_ir") or {}
        archetype = sci.get("archetype") or evidence.get("archetype") or "n/a"
        quantifier = inner.get("quantifier_mode") or "n/a"
        symbols = len(view.get("variable_map") or {})
        equations = len(inner.get("equations") or {})
        digest = str(view.get("sciir_commitment_blake3") or evidence.get("sciir_commitment_blake3") or "")[:16]
        await self.emit_activity(
            "COMPILE", "sciir_sealed",
            f"Sealed SciIR: archetype {archetype}, quantifier {quantifier}, {symbols} symbols, {equations} equations"
            + (f", digest {digest}" if digest else "") + ".",
            telemetry={"archetype": archetype, "quantifier_mode": quantifier, "symbols": symbols, "equations": equations})

    async def plan_and_run(self, question: str):
        """Stages 1-5 from a natural-language question (legacy entry kept for the server/CLI)."""
        # Opened before planning, so the run's archived telemetry counts the Stage 1 and Stage 2 calls. The run id is
        # named once it exists (a scope the caller already holds keeps its own).
        with ensure_llm_telemetry_scope(run_id="") as session:
            return await self._plan_and_run_scoped(question, session)

    async def _plan_and_run_scoped(self, question: str, session: LLMTelemetrySession):
        from .epistemic import incomplete_certificate
        from .vault import ResearchVaultManager, write_planning_record
        self._provider_failure = None
        try:
            lit = await self.literature_stage(question)
            planned = await self.compile_stage(question, _format_literature(lit.items))
            if self._provider_failure is not None:
                raise self._provider_failure
            feas = planned.feasibility
            verdict = str(getattr(getattr(feas, "verdict", None), "value", getattr(feas, "verdict", None)) or "").upper()
            if planned.blueprint is None and (verdict in _REFUSAL_VERDICTS or verdict == _NEEDS_CLARIFICATION):
                run_id = ("refused_" if verdict in _REFUSAL_VERDICTS else "clarify_") + uuid.uuid4().hex
                rationale = getattr(feas, "rationale", "") or ""
                violated = getattr(feas, "violated_boundary", "") or ""
                questions = list(getattr(feas, "questions", []) or [])
                title = "Research Request Refused" if verdict in _REFUSAL_VERDICTS else "Clarification Needed"
                boundary_line = f"**Violated Boundary:** {violated}\n\n" if violated else ""
                report_md = f"# {title} ({verdict})\n\n{boundary_line}{rationale}\n"
                if questions:
                    report_md += "\n" + "\n".join(f"- {q}" for q in questions) + "\n"
                # The compile attempts (diagnostics and the claims/quotes Stage 2 chose) explain WHY a clarification was asked for;
                # without them a clarification that came from a failed compile is undiagnosable after the fact. Diagnostics only.
                attempts = list((planned.nl_report or {}).get("attempt_log") or [])[:4]
                certificate = incomplete_certificate(
                    run_id, question, verdict,
                    diagnostics={"feasibility": feas.model_dump(mode="json") if hasattr(feas, "model_dump") else str(feas),
                                 **({"compile_attempts": attempts} if attempts else {})})
                # archived like any planning outcome, so `vault verify` can check it; it is never evidence
                session.run_id = session.run_id or run_id
                telemetry = session.summary()
                write_planning_record(
                    ResearchVaultManager(self.workspace_root).run_dir(run_id), run_id=run_id, question=question,
                    outcome=verdict, certificate_json=certificate.model_dump_json(indent=2), report_md=report_md,
                    metadata=dict(run_id=run_id, kind="planning", status=verdict, epistemic_verdict=verdict,
                                  failure_reason=verdict, llm_telemetry=telemetry),
                    llm_telemetry=telemetry)
                await self._emit("accelerator_log", "research_completed", dict(
                    epistemic_verdict=verdict, reason=verdict,
                    meaningfulness_certificate=certificate.model_dump(mode="json")))
                return ResearchPlanningFailure(run_id=run_id, meaningfulness_certificate=certificate, status=verdict,
                                               epistemic_verdict=verdict, blueprint=None, feasibility=feas, report=report_md)
            blueprint = ResearchBlueprint.model_validate(planned.blueprint) if not isinstance(planned.blueprint, ResearchBlueprint) else planned.blueprint
            if self._preretrieved_literature is None:
                self._preretrieved_literature = list(lit.items)
                self._literature_digest = lit.digest
        except (LLMProviderError, ValueError, SyntaxError, TypeError, RuntimeError) as error:
            self._provider_failure = None
            run_id = "planning_" + uuid.uuid4().hex
            if isinstance(error, LLMProviderError):
                reason = "LLM_PROVIDER_RETRIES_EXHAUSTED" if error.retryable else "LLM_PROVIDER_ERROR"
                detail = reason
            else:
                reason, detail = "PLANNING_VALIDATION_FAILED", str(error)
            diagnostics = dict(error_type=type(error).__name__, error=detail,
                               validation_attempts=list(getattr(error, "validation_attempts", ())))
            certificate = incomplete_certificate(run_id, question, reason, diagnostics=diagnostics)
            session.run_id = session.run_id or run_id
            telemetry = session.summary()
            write_planning_record(
                ResearchVaultManager(self.workspace_root).run_dir(run_id), run_id=run_id, question=question,
                outcome="INCONCLUSIVE_UNVERIFIED", certificate_json=certificate.model_dump_json(indent=2),
                report_md=f"# Research planning did not complete\n\n{reason}\n\n{detail}\n",
                metadata=dict(run_id=run_id, kind="planning", status="INCONCLUSIVE_UNVERIFIED",
                              epistemic_verdict="INCONCLUSIVE_UNVERIFIED", failure_reason=reason, planning_error=detail,
                              diagnostics=diagnostics, llm_telemetry=telemetry),
                llm_telemetry=telemetry)
            await self._emit("accelerator_log", "research_completed", dict(
                epistemic_verdict="INCONCLUSIVE_UNVERIFIED", reason=reason,
                meaningfulness_certificate=certificate.model_dump(mode="json")))
            return ResearchPlanningFailure(run_id, certificate)
        session.run_id = session.run_id or blueprint.blueprint_id
        return await self.run(blueprint)

    async def execute(self, question: str, *, run_uid: Optional[str] = None) -> PipelineReceipt:
        """Total entry point: always returns a committed receipt, never raises."""
        uid = run_uid or uuid.uuid4().hex[:12]
        holder: Dict[str, Any] = {}

        async def _body() -> VerdictReceipt:
            outcome = await self.plan_and_run(question)
            holder["outcome"] = outcome
            return self._verdict_receipt(outcome)

        receipt = await TotalBoundaryAdapter.execute(_body)
        outcome = holder.get("outcome")
        verdict = str(getattr(outcome, "epistemic_verdict", None) or "INCONCLUSIVE_UNVERIFIED")
        if outcome is None:
            status = "FAILED"
        elif isinstance(outcome, ResearchPlanningFailure):
            status = "NEEDS_CLARIFICATION" if outcome.status == _NEEDS_CLARIFICATION else (
                "REFUSED" if outcome.status in _REFUSAL_VERDICTS else "FAILED")
        else:
            status = {"REFUSED": "REFUSED", "FAILED": "FAILED", "ABORTED": "FAILED"}.get(outcome.status, "COMPLETED")
        run_id = getattr(getattr(outcome, "blueprint", None), "blueprint_id", None) or getattr(outcome, "run_id", "") or ""
        vault_dir = None
        if run_id:
            from .vault import ResearchVaultManager
            candidate = ResearchVaultManager(self.workspace_root).run_dir(run_id)
            vault_dir = candidate if candidate.exists() else None
        return PipelineReceipt(run_uid=uid, run_id=run_id, status=status, epistemic_verdict=verdict,
                               report_markdown=str(getattr(outcome, "report", "") or ""),
                               vault_dir=vault_dir, verdict_receipt=receipt.model_dump(mode="json"))

    @staticmethod
    def _verdict_receipt(outcome: Any) -> VerdictReceipt:
        verdict = str(getattr(outcome, "epistemic_verdict", "") or "INCONCLUSIVE_UNVERIFIED")
        state_map = {
            "VERIFIED_DISCOVERY": AbsorbingVerdictState.VERIFIED,
            "VERIFIED_BOUNDARY_DISCOVERY": AbsorbingVerdictState.VERIFIED,
            "COMPUTED_NO_CLAIM": AbsorbingVerdictState.VERIFIED,
            "VERIFIED_FALSIFICATION": AbsorbingVerdictState.FALSIFIED,
            "REFUSED_IMPOSSIBLE": AbsorbingVerdictState.REFUTED_FEASIBILITY,
            "REFUSED_UNSUITABLE": AbsorbingVerdictState.REFUTED_FEASIBILITY,
        }
        terminal = state_map.get(verdict, AbsorbingVerdictState.INCONCLUSIVE_ILL_POSED)
        bp = getattr(outcome, "blueprint", None)
        cert = getattr(outcome, "meaningfulness_certificate", None)
        reason = getattr(cert, "failure_reason", None) if cert is not None else None
        return VerdictReceipt(
            terminal_state=terminal, reason_code=_reason_code(terminal, cert),
            sciir_commitment_blake3=str(getattr(bp, "sciir_commitment_blake3", "") or ""),
            kernel_commitment_blake3=str(getattr(outcome, "executed_module_digest", "") or ""),
            summary=f"{verdict}" + (f": {reason}" if reason else ""),
        ).finalize_commitment()

    # -- run (Stages 3-5 for a sealed blueprint) -------------------------------------------------------
    async def run(self, blueprint: ResearchBlueprint) -> ResearchRunState:
        with ensure_llm_telemetry_scope(run_id=blueprint.blueprint_id):
            return await self._run_scoped(blueprint)

    async def _run_scoped(self, blueprint: ResearchBlueprint) -> ResearchRunState:
        self._provider_failure = None
        from .epistemic import compile_blueprint_ihcg
        from .formal_evidence import attach_formal_evidence
        ingest_error = None
        try:
            blueprint = attach_formal_evidence(blueprint)
        except (ValueError, SyntaxError) as error:
            ingest_error = str(error)
        self.blueprint = blueprint
        state = ResearchRunState(blueprint=blueprint)
        # Stage-1 hits reach the report whatever path the run takes (a deductive closure never re-ingests).
        state.literature = [dict(h) for h in (self._preretrieved_literature if self._preretrieved_literature is not None
                                              else self.retrieved_sources) if isinstance(h, dict)]
        self._runtime_purity = {}
        if ingest_error:
            return await self._conclude_unverified(state, f"FORMAL_INGEST_REJECTED: {ingest_error}")
        try:
            state.ihcg = compile_blueprint_ihcg(blueprint)
        except ValueError as error:
            return await self._conclude_unverified(state, str(error))
        if state.ihcg is not None:
            await self._evaluate_epistemic(state, phase="deductive", code=blueprint.code_template)
            await self._emit_smt_summary(state)
            if state.epistemic_verdict == "VERIFIED_FALSIFICATION":
                state.status = state.epistemic_verdict
                await self.emit_activity("EXECUTE", "execution_skipped",
                                         "Numerical execution skipped: the deductive proof closed the claim with zero heals.")
                await self._emit_report(state)
                return state
        refusal = await self._feasibility_gate(state)
        if refusal:
            return state
        await self.emit_activity("FEASIBILITY", "gate_passed", "Feasibility gate passed; starting verified execution.")
        await self.emit_activity("EXECUTE", "execution_started", self._execution_banner(state))
        try:
            await self._execute_stage(state)
            if not getattr(state, "_report_emitted", False):
                await self._emit_report(state)
            return state
        except Exception as exc:  # noqa: BLE001 - total boundary: never lose a run to an exception
            return await self._handle_exception(state, exc)
        finally:
            try:
                self.bridge.cleanup_scratch()
            except Exception:  # noqa: BLE001
                pass

    async def _emit_smt_summary(self, state: ResearchRunState) -> None:
        """``[SMT]``: model consistency, Z3 tier, and the Mode 1 deductive result when it was attempted."""
        cert = state.meaningfulness_certificate
        f = getattr(cert, "falsification_certificate", None)
        if cert is None or not hasattr(cert, "contract_audit"):
            return
        tier = getattr(cert, "z3_tier_used", None) or getattr(cert.contract_audit, "z3_logic_tier", "n/a")
        if f is None:
            await self.emit_activity("SMT", "smt_checked", f"Z3 {tier}: contract audit {cert.contract_audit.classification}.")
            return
        mode = str(f.mode).split("_")[0]
        result = "refuted (minimal UNSAT core, " + str(len(f.minimal_unsat_core or ())) + " constraints)" if f.passed \
            else f"not closed ({f.failure_reason or 'inconclusive'})"
        await self.emit_activity(
            "SMT", "deductive_proof",
            f"Z3 {tier}: model consistency {f.model_consistency_status or 'n/a'}; {mode} deductive proof {result}; "
            f"{f.solver_calls} solver calls.",
            telemetry={"z3_tier": str(tier), "solver_calls": f.solver_calls, "mode": f.mode})

    def _execution_banner(self, state: ResearchRunState) -> str:
        bp = state.blueprint
        archetype = str((bp.ihcg_evidence or {}).get("archetype") or "") if isinstance(bp.ihcg_evidence, dict) else ""
        temporal = archetype == "ODE_PDE"
        engine = "isolated kernel runner (native Rust lowering when available, else isolated Python)"
        detail = (f"{len(bp.contracts)} contract(s)" + (", time-integrated" if temporal else ", static evaluation"))
        return f"Running {detail} on the {engine}."

    async def _conclude_unverified(self, state: ResearchRunState, reason: str) -> ResearchRunState:
        from .epistemic import incomplete_certificate
        bp = state.blueprint
        state.meaningfulness_certificate = incomplete_certificate(bp.blueprint_id, bp.falsifiable_hypothesis, reason)
        state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
        state.status = "INCONCLUSIVE_UNVERIFIED"
        await self._emit_report(state)
        return state

    async def _feasibility_gate(self, state: ResearchRunState) -> bool:
        """Return True when the run was refused (report already emitted)."""
        from .feasibility import _heuristic_verdict, override_refusal_for_computational_benchmark
        bp = state.blueprint
        raw = getattr(getattr(bp, "feasibility", None), "verdict", None)
        verdict = str(getattr(raw, "value", raw) or "").upper()
        if verdict in ("OPTIMAL_DIRECT", "REFORMULATED_SURROGATE"):
            return False
        text = f"{bp.title}. {bp.falsifiable_hypothesis}"
        if verdict in _REFUSAL_VERDICTS and bp.feasibility is not None:
            overridden = override_refusal_for_computational_benchmark(text, bp.feasibility)
            if str(getattr(overridden.verdict, "value", overridden.verdict)).upper() == "REFORMULATED_SURROGATE":
                state.blueprint = self.blueprint = bp.model_copy(update={"feasibility": overridden})
                return False
            state.refusal = bp.feasibility.model_dump()
        else:
            gate = _heuristic_verdict(text)
            if not str(gate.verdict.value).upper().startswith("REFUSED"):
                return False
            state.refusal = gate.model_dump()
        state.status = "REFUSED"
        await self._emit("search_log", "refused", {"feasibility": state.refusal})
        await self._emit_report(state)
        return True

    # -- Stage 3: guarded execution --------------------------------------------------------------------
    def _prewrite_guard(self, state: ResearchRunState, code: str) -> Optional[str]:
        bp = state.blueprint
        try:
            validate_contract_slots(bp.contracts, bp.variable_map)
            validate_slot_writes(code, bp.variable_map, bp.slot_roles)
            validate_observables(code, bp.contracts, bp.variable_map, bp.slot_roles)
            validate_contract_faithfulness(bp.contracts, bp.variable_map, prompt=bp.research_prompt,
                                           code=code, require_sweep_coverage=False)
        except (ValueError, SyntaxError, ReferenceError) as error:
            return f"PreWrite_Guard: {error}"
        violations = v9_transpiler_violations(code)
        if violations:
            return "PreWrite_Guard: " + "; ".join(violations)
        return None

    async def _horizon_guard(self, state: ResearchRunState, code: str, tag: Dict[str, Any]) -> Optional[str]:
        """Temporal models must honour the requested physical horizon and visit every protocol phase."""
        bp = state.blueprint
        view = {**bp.model_dump(), "code_template": code, "unified_module_code": code}
        if not program_has_temporal_equations(view):
            return None
        committed = bool(getattr(bp, "sciir_commitment_blake3", None)
                         or (isinstance(bp.ihcg_evidence, dict) and bp.ihcg_evidence.get("sciir_commitment_blake3")))
        schedule = ((bp.ihcg_evidence.get("evidence") or {}).get("forcing_schedule")) if isinstance(bp.ihcg_evidence, dict) else None
        for contract in bp.contracts:
            expected = _reconcile_time_horizon({**view, "contracts": [contract.model_dump()]}, bp.research_prompt)["contracts"][0]
            if not math.isclose(contract.dt * contract.steps, expected["dt"] * expected["steps"], rel_tol=1e-12):
                prefix = "COMPILER_INVARIANT" if committed else "SCIENTIFIC_INTEGRITY"
                return f"PreWrite_Guard: {prefix}: horizon mismatch for {contract.contract_id}"
            coverage = await asyncio.to_thread(validate_protocol, code, contract, bp.research_prompt, forcing_schedule=schedule)
            if coverage:
                await self._emit("accelerator_log", "phase_coverage", {**tag, "contract_id": contract.contract_id, "coverage": coverage})
        schemes = await asyncio.to_thread(validate_variant_schemes, code, bp, list(bp.contracts))
        if schemes:
            await self._emit("accelerator_log", "integration_schemes", {**tag, "schemes": schemes})
        return None

    async def _execute_stage(self, state: ResearchRunState) -> None:
        bp = state.blueprint
        try:
            code = inject_intrinsics(bp.unified_module_code or bp.code_template)
        except SyntaxError as error:
            return await self._fail(state, f"PreWrite_Guard: kernel is not parseable Python: {error}")
        tag = {"round": 1, "research_stage": 1, "attempt": 1}
        await self._stage(state, "Ingest", tag)
        await self._ingest(state, tag)
        if self._aborted(state):
            state.status = "ABORTED"
            return
        # Stage 3a: static gates
        await self._stage(state, "PreWrite_Guard", tag)
        failure = self._prewrite_guard(state, code)
        if failure is None:
            try:
                failure = await self._horizon_guard(state, code, tag)
            except (ValueError, SyntaxError, ReferenceError) as error:
                failure = f"PreWrite_Guard: {error}"
        if failure:
            await self._emit("accelerator_log", "guard_reject", {**tag, "violations": [failure]})
            return await self._fail(state, failure)
        try:
            from ..runtime.isolation import run_isolated_kernel_smoke
            # One step per distinct sealed input vector: a synthetic uniform buffer leaves the sealed domain
            # (k_1 == k_2, j == j_lim) and rejects valid models.
            seeds = dict.fromkeys((tuple(_sealed_inputs(c, bp)), c.dt if c is not None else 0.01) for c in bp.contracts or [None])
            for seed, dt in seeds:
                await asyncio.to_thread(run_isolated_kernel_smoke, code, dt=dt, timeout_s=8.0, validate_ast=True,
                                        initial_state=seed)
        except Exception as exc:  # noqa: BLE001
            msg = f"PreWrite_Guard python_smoke: {type(exc).__name__}: {exc}"
            await self._emit("accelerator_log", "guard_reject", {**tag, "violations": [msg]})
            return await self._fail(state, msg)
        await self._emit("accelerator_log", "guard_pass", {**tag, "kernel_bytes": len(code)})
        await self._stage(state, "SMT_Concolic_Verify", tag)
        for contract in bp.contracts:
            report = check_invariants_consistent([i.assertion for i in contract.invariants])
            await self._emit("goi_stream", "smt", {
                **tag, "contract_id": contract.contract_id, "ok": report.satisfiable, "checked": report.checked,
                "engine": report.engine, "unsat_core": report.unsat_core})
            if not report.satisfiable:
                state.status = "REFUSED"
                state.refusal = {
                    "verdict": "REFUSED_IMPOSSIBLE",
                    "rationale": "Z3 proved the contract's invariants mutually unsatisfiable; no simulation can satisfy them.",
                    "violated_boundary": "contradictory SMT constraints", "unsat_core": report.unsat_core,
                    "reformulation": "Drop or relax one of the conflicting invariants."}
                await self._emit("search_log", "refused", {**tag, "feasibility": state.refusal})
                await self._emit_report(state)
                return
        if self._aborted(state):
            state.status = "ABORTED"
            return
        # Stage 3b: dynamic execution (+ Stage 4 audit; one bounded precision refinement allowed)
        for attempt in range(1, MAX_EXECUTIONS + 1):
            tag = {"round": attempt, "research_stage": 1, "attempt": attempt}
            await self._stage(state, "Sandbox_Execute", tag)
            state.executed_module_digest = _sha256(code)
            state.blueprint = state.blueprint.model_copy(update={"unified_module_code": code})
            kernel_mode = kernel_mode_for_blueprint(state.blueprint)
            state.results = [await self._execute_contract(state.blueprint, code, c, "execute_step", kernel_mode, tag)
                             for c in state.blueprint.contracts]
            for r in state.results:
                await self._emit("accelerator_log", "result", {
                    **tag, "contract_id": r.contract_id, "status": r.status,
                    "execution_time_ms": round(r.execution_time_ms, 3), "telemetry": _json_safe(r.telemetry),
                    "counterexample": r.failure_counterexample})
            verified = sum(1 for r in state.results if r.status == "VERIFIED")
            await self.emit_activity(
                "STAGE_1_EXEC", "sandbox_step",
                f"Sandbox execution complete: {len(state.results)} contract run(s); invariants held at the nominal point in "
                f"{verified} (the verdict is decided by the epistemic gates, not by this point).",
                telemetry=_json_safe(_aggregate_telemetry(state.results)))
            if state.ihcg is None or state.ihcg.claimless:
                break
            await self._stage(state, "Epistemic_Audit", tag)
            decision = await self._evaluate_epistemic(state, phase="post_execution", code=code, contracts=state.blueprint.contracts)
            if state.epistemic_verdict in _TERMINAL_VERDICTS or state.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED":
                break
            if decision is not None and decision.action == "REFINE_PRECISION_ONCE" and not state.precision_refined \
                    and attempt < MAX_EXECUTIONS:
                state.precision_refined = True
                continue
            if decision is not None and decision.action == "REFLEX_HEAL":
                return await self._fail(state, decision.reason, verdict="INCONCLUSIVE_UNVERIFIED")
            break
        if state.ihcg is not None and not state.ihcg.claimless:
            state.status = state.epistemic_verdict
        elif state.results and all(r.status == "VERIFIED" for r in state.results):
            state.status = "VERIFIED"
        else:
            failed = next((r for r in state.results if r.status != "VERIFIED"), None)
            state.status = "FAILED"
            if failed is not None:
                state.last_error = f"{failed.status} on {failed.contract_id}: {failed.failure_counterexample}"
                queries = formulate_diagnostic_search_query(bp, failed)
                await self._emit("search_log", "diagnostic_queries",
                                 {**tag, "contract_id": failed.contract_id, "status": failed.status, "queries": queries})

    async def _fail(self, state: ResearchRunState, reason: str, *, verdict: str = "INCONCLUSIVE_UNVERIFIED") -> None:
        from .epistemic import incomplete_certificate
        bp = state.blueprint
        state.last_error = reason
        state.status = "FAILED"
        state.epistemic_verdict = verdict
        state.meaningfulness_certificate = incomplete_certificate(bp.blueprint_id, bp.falsifiable_hypothesis, reason)

    async def _run_kernel(self, code: str, initial: List[float], contract: VerificationContract, entry: str,
                          kernel_mode: str, trace_slots: tuple = ()) -> Dict[str, Any]:
        kw: Dict[str, Any] = {}
        if kernel_mode != "rk4_ode":
            kw["kernel_mode"] = kernel_mode
        if trace_slots:
            kw["trace_slots"] = trace_slots
        return await asyncio.to_thread(
            self.bridge.run_python, instrument_purity(code), initial, contract.dt, contract.steps, entry,
            contract.timeout_seconds, contract.max_memory_mb, **kw)

    async def _execute_contract(self, bp: ResearchBlueprint, code: str, contract: VerificationContract, entry: str,
                                kernel_mode: str, tag: Dict[str, Any]) -> SimulationResult:
        start = time.perf_counter()
        initial = _declared_initial_state(contract, bp)
        telemetry: Dict[str, float] = {}
        counterexample: Optional[str] = None
        status = "ERROR"
        try:
            if contract.target_backend == "multi_variant" and any("variants" in str(i.assertion) for i in contract.invariants):
                raise PreWriteGuardError("VARIANT_RUNNER_UNAVAILABLE: multi-variant execution is not part of this build")
            pack = bp.ihcg_evidence or {}
            reductions = {n: e for n, e in pack.get("evidence", {}).get("equations", {}).items()
                          if e.get("kind") in {"TRAJECTORY_MAX", "TRAJECTORY_MIN"}}
            trace_slots = tuple(bp.variable_map[e["state_symbol"]] for e in reductions.values())
            schedule_data = pack.get("evidence", {}).get("forcing_schedule")
            if schedule_data:
                from .forcing import apply_forcing, forcing_grid, merge_segment_result
                from .meaningfulness import ForcingSchedule
                schedule = ForcingSchedule.model_validate_json(json.dumps(schedule_data))
                run, vector = None, initial
                for count, values in forcing_grid(schedule, bp.variable_map, contract.dt, contract.steps):
                    segment = await self._run_kernel(code, apply_forcing(vector, values),
                                                     contract.model_copy(update={"steps": count}), entry, kernel_mode, trace_slots)
                    run = merge_segment_result(run, segment)
                    if not segment.get("finite"):
                        break
                    vector = segment["state"]
            else:
                run = await self._run_kernel(code, initial, contract, entry, kernel_mode, trace_slots)
            if reductions:
                from .meaningfulness import windowed_quadratic_peak
                run["state"] = list(run["state"])
                for column, (name, equation) in enumerate(reductions.items()):
                    source = bp.variable_map[equation["state_symbol"]]
                    samples = [initial[source], *[row[column] for row in run["trace_values"]]]
                    times = [i * contract.dt for i in range(len(samples))]
                    window = equation.get("window")
                    value = windowed_quadratic_peak(times, samples, tuple(window) if window else None,
                                                    minimum=equation["kind"] == "TRAJECTORY_MIN", fold_abs=equation.get("fold") == "abs")[0]
                    target = bp.variable_map[name]
                    run["state"][target] = value
                    run["trace_min"][target] = min(initial[target], value)
                    run["trace_max"][target] = max(initial[target], value)
            telemetry = _telemetry(run, initial)
            if "diag" in run:
                evidence = bp.ihcg_evidence if isinstance(bp.ihcg_evidence, dict) else {}
                # a static model has no integrator: its purity row must not be labelled with a time stepper
                static = str(evidence.get("archetype") or "ODE_PDE") != "ODE_PDE"
                domain_tag = f"stage1/{'static' if static else kernel_mode}/{contract.contract_id}"
                audit = purity_audit_from_diag(run["diag"], domain_tag=domain_tag, static_purity_passed=False,
                                               violations=("ARENA_PURITY_NOT_CERTIFIED",))
                self._runtime_purity[domain_tag] = audit
                for key in ("total_steps", "preserved_steps", "projected_steps", "stabilized_steps", "enforcement_ratio"):
                    telemetry[f"purity_{key}"] = float(getattr(audit, key))
                await self._emit("accelerator_log", "purity_audit", {"research_stage": 1, "audit": audit.model_dump(mode="json")})
            telemetry.setdefault("dt", float(contract.dt))
            state_vec = run.get("state") or []
            for name, idx in (bp.variable_map or {}).items():
                if isinstance(idx, int) and 0 <= idx < len(state_vec):
                    try:
                        telemetry[f"obs_{name}"] = float(state_vec[idx])
                    except (TypeError, ValueError):
                        continue
            for inv in contract.invariants or []:
                if inv.variable_name and f"obs_{inv.variable_name}" not in telemetry:
                    slots = [int(x) for x in re.findall(r"(?:state|initial|buf(?:\.data)?|data)\[(\d+)\]", str(inv.assertion or ""))]
                    if len(set(slots)) == 1 and 0 <= slots[0] < len(state_vec):
                        try:
                            telemetry[f"obs_{inv.variable_name}"] = float(state_vec[slots[0]])
                        except (TypeError, ValueError):
                            pass
            run_ctx = _counterexample_context(run)
            extra: Dict[str, Any] = {"initial": initial, "initial_state": initial,
                                     "trace_min": run.get("trace_min", run["state"]),
                                     "trace_max": run.get("trace_max", run["state"])}
            for name, idx in (bp.variable_map or {}).items():
                key = str(name)
                if key in RESERVED_NAMES or not (isinstance(idx, int) and 0 <= idx < len(state_vec)):
                    continue
                try:
                    extra[key] = float(state_vec[idx])
                except (TypeError, ValueError):
                    continue
            if not run.get("finite", True):
                status = "DIVERGED"
                counterexample = (f"non-finite state at step {run.get('first_nonfinite_step', -1)} "
                                  f"(dt={contract.dt}, steps={contract.steps}); {run_ctx}")
            else:
                status = "VERIFIED"
                failed = []
                roundoff = observed_roundoff_scales(code, run)
                for inv in contract.invariants:
                    env_extra = dict(extra, tol=inv.tolerance, _roundoff_scales=roundoff)
                    if not eval_invariant(inv.assertion, run["state"], telemetry, env_extra):
                        failed.append((inv, observed_terms(inv.assertion, invariant_env(run["state"], telemetry, env_extra))))
                if failed:
                    status = "FALSIFIED"
                    counterexample = ("; ".join(f"`{inv.assertion}` ({inv.variable_name}) observed {obs}" for inv, obs in failed)
                                      + f"; {run_ctx}")[:1500]
        except KernelExecutionError as exc:
            status = "DIVERGED" if exc.timed_out else "ERROR"
            counterexample = str(exc)[:1500]
            telemetry = telemetry or {"error": 1.0}
        except PreWriteGuardError as exc:
            status, counterexample = "ERROR", str(exc)[:1500]
            telemetry = telemetry or {"error": 1.0}
        except Exception as exc:  # noqa: BLE001
            status, counterexample = "ERROR", f"{type(exc).__name__}: {str(exc)[:1400]}"
            telemetry = telemetry or {"error": 1.0}
        return SimulationResult(
            blueprint_id=bp.blueprint_id, contract_id=contract.contract_id, status=status,
            execution_time_ms=(time.perf_counter() - start) * 1000.0, telemetry=telemetry,
            bundle_hash=code_hash(code), failure_counterexample=counterexample, stage=1)

    # -- Stage 4: epistemic audit ------------------------------------------------------------------------
    async def _evaluate_epistemic(self, state: ResearchRunState, *, phase: str, code: str, contracts=None):
        if state.ihcg is None or state.ihcg.claimless or self.verification_runner is None:
            return None
        from dataclasses import replace
        from .epistemic import evaluate_execution, incomplete_certificate
        from .vault import ResearchVaultManager
        try:
            evidence = self.verification_runner(phase=phase, state=state, code=code, uast=None, results=state.results)
            if inspect.isawaitable(evidence):
                evidence = await evidence
            if evidence is None:
                return None
            for domain, audit in self._runtime_purity.items():
                enforced = audit.projected_steps > 0 or audit.stabilized_steps > 0
                violations = (*evidence.purity.violations, "RUNTIME_ENFORCEMENT") if enforced else evidence.purity.violations
                state.preserved_vs_enforced[domain] = audit.model_copy(update={
                    "static_purity_passed": evidence.purity.static_purity_passed and not enforced, "violations": violations})
                if enforced:
                    evidence = replace(evidence, purity=evidence.purity.model_copy(update={
                        "static_purity_passed": False, "violations": violations}))
            state.preserved_vs_enforced[evidence.purity.domain_tag] = evidence.purity
            blueprint = state.blueprint if contracts is None else state.blueprint.model_copy(update={"contracts": contracts})
            certificate, signature, decision = evaluate_execution(
                blueprint, state.ihcg, evidence, executable_digest=code_hash(code),
                vault=ResearchVaultManager(self.workspace_root), attempt=state.heal_count,
                precision_refined=state.precision_refined, preserved=state.preserved_vs_enforced)
            state.meaningfulness_certificate, state.canonical_signature = certificate, signature
            state.blueprint = state.blueprint.model_copy(update={"unified_module_code": code})
            state.epistemic_verdict = certificate.epistemic_verdict.value
            await self._emit("accelerator_log", "purity_audit", {"audit": evidence.purity.model_dump(mode="json"), "research_stage": 1})
            await self._emit("epistemic_log", "epistemic_route", {
                "action": decision.action, "halt_healing": state.epistemic_verdict == "VERIFIED_FALSIFICATION",
                "epistemic_verdict": state.epistemic_verdict, "phase": phase})
            return decision
        except (ValueError, KeyError, TypeError) as error:
            state.meaningfulness_certificate = incomplete_certificate(
                state.blueprint.blueprint_id, state.blueprint.falsifiable_hypothesis, f"FORMAL_EVIDENCE_UNVERIFIED: {error}")
            state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
            await self._emit("accelerator_log", "epistemic_unverified", {"reason": str(error)})
            return None

    # -- Stage 5: report + vault -----------------------------------------------------------------------------
    def _claimless_certificate(self, state: ResearchRunState):
        import blake3 as _b3
        from .claims import ComputationCertificate, ComputedQuantity, seal_computation_certificate
        quantities: list = []
        # A value is certified only when a real enclosure of the sealed model contains it. Otherwise it is a kernel float with no
        # bound, and says so (it used to be written as lo == hi, epsilon 0, "ALGEBRAIC_INTERVAL": a zero-width interval nobody computed).
        sealed = (self.planner_result if isinstance(self.planner_result, dict) else {}).get("sealed_sciir")
        boxes = None
        if sealed is not None:
            from .fixed_claims import enclosures
            boxes = enclosures(sealed.ir.to_rust_json())
        for r in state.results:
            for key, value in (getattr(r, "telemetry", {}) or {}).items():
                if key.startswith("obs_") and isinstance(value, (int, float)) and math.isfinite(float(value)):
                    fv, name = float(value), key[4:]
                    box = boxes.get(name) if boxes else None
                    if box is not None and box[0] - 1e-12 * max(1.0, abs(fv)) <= fv <= box[1] + 1e-12 * max(1.0, abs(fv)):
                        lo, hi = min(box[0], fv), max(box[1], fv)  # the kernel value is reported inside its own enclosure
                        quantities.append(ComputedQuantity(name=name, expression=name, unit="1", value=fv, lo=lo, hi=hi,
                                                           epsilon_total=max(fv - lo, hi - fv), method="ALGEBRAIC_INTERVAL"))
                    else:
                        quantities.append(ComputedQuantity(name=name, expression=name, unit="1", value=fv, lo=fv, hi=fv,
                                                           epsilon_total=0.0, method="UNENCLOSED_KERNEL_VALUE"))
        if not quantities:
            return None
        return seal_computation_certificate(ComputationCertificate(
            run_id=state.blueprint.blueprint_id,
            ihcg_digest=getattr(state.ihcg, "ihcg_digest", "") or "0" * 64,
            uast_digest=state.executed_module_digest or "0" * 64,
            purity_audit={"preserved_vs_enforced": {k: str(v) for k, v in state.preserved_vs_enforced.items()}},
            quantities=tuple(quantities[:32]), claim_set_digest=_b3.blake3(b"claimless").hexdigest(),
            blake3_receipt="0" * 64))

    async def _emit_audit_summary(self, state: ResearchRunState) -> None:
        """``[AUDIT]``: the eight-gate epistemic summary (passed count, verdict, error bound where applicable)."""
        cert = state.meaningfulness_certificate
        if cert is None or not hasattr(cert, "ihcg_anchor"):
            await self.emit_activity("AUDIT", "epistemic_audit", f"Epistemic verdict {state.epistemic_verdict}; no certificate gates evaluated.")
            return
        from .meaningfulness import meaningfulness_gates
        gates = meaningfulness_gates(cert)
        failed = [name for name, ok in gates.items() if not ok]
        extras = []
        fid = cert.fidelity_audit
        if fid is not None and fid.epsilon_total:
            extras.append(f"epsilon_total={fid.epsilon_total:.3g}")
        if cert.convergence_reliability_ratio is not None:
            extras.append(f"rho_conv={cert.convergence_reliability_ratio:.3g}")
        await self.emit_activity(
            "AUDIT", "epistemic_audit",
            f"{sum(gates.values())}/{len(gates)} epistemic gates passed -> {state.epistemic_verdict}"
            + (f" (failed: {', '.join(failed)})" if failed else "") + (f"; {', '.join(extras)}" if extras else "") + ".",
            level="info" if not failed or state.epistemic_verdict.startswith("VERIFIED_") else "warning",
            telemetry={"gates": gates})

    async def _emit_report(self, state: ResearchRunState, *, terminal_event: str = "research_completed",
                           extra: Optional[Dict[str, Any]] = None) -> None:
        """Synthesize, archive and stream the verdict-derived report (exactly once per run)."""
        if getattr(state, "_report_emitted", False):
            return
        state._report_emitted = True
        state.preserved_vs_enforced.update(self._runtime_purity)
        from .epistemic import incomplete_certificate
        bp = state.blueprint
        if (state.meaningfulness_certificate is not None and state.epistemic_verdict in {"VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"}
                and state.status not in _VAULT_STATUS_VERIFIED):
            state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
            state.meaningfulness_certificate = incomplete_certificate(bp.blueprint_id, bp.falsifiable_hypothesis, "RUN_DID_NOT_COMPLETE")
        if state.meaningfulness_certificate is None:
            claimless_ok = (str(bp.blueprint_id or "").startswith("nl_") and state.ihcg is not None and state.ihcg.claimless
                            and state.status in {"VERIFIED", "COMPLETE", "COMPLETED", "RUNNING"} and state.results)
            cert = self._claimless_certificate(state) if claimless_ok else None
            if cert is not None:
                state.meaningfulness_certificate, state.epistemic_verdict = cert, "COMPUTED_NO_CLAIM"
            else:
                state.meaningfulness_certificate = incomplete_certificate(
                    bp.blueprint_id, bp.falsifiable_hypothesis,
                    "NO_PROMPT_GROUNDED_HYPOTHESIS" if state.ihcg is not None and state.ihcg.claimless
                    else "FORMAL_IHCG_OR_EXECUTION_EVIDENCE_MISSING")
        await self._certify_statistical_claim(state)
        # Execute-and-archive identical bytes: fail closed on any digest mismatch.
        if state.executed_module_digest is not None:
            archived = state.blueprint.unified_module_code or state.blueprint.code_template or ""
            if _sha256(archived) != state.executed_module_digest:
                state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
                state.meaningfulness_certificate = incomplete_certificate(
                    bp.blueprint_id, bp.falsifiable_hypothesis, "EXECUTED_ARCHIVE_DIGEST_MISMATCH")
        if state.ihcg is not None and state.status == "VERIFIED":
            state.status = state.epistemic_verdict
        await self._emit_audit_summary(state)
        await self._emit("accelerator_log", "synthesizing_report", {"research_stage": 1, "status": state.status})
        planned_sci_ir = (self.planner_result or {}).get("sci_ir") if isinstance(self.planner_result, dict) else None
        try:
            from .reporter import generate_comprehensive_research_report
            telemetry = dict(state.results[-1].telemetry) if state.results else {}
            # the planner's feasibility verdict is shown in the report only: attaching it to the run's blueprint would
            # let it answer the feasibility gate
            report_bp = state.blueprint
            planned_feas = self.planner_result.get("feasibility") if isinstance(self.planner_result, dict) else None
            if report_bp.feasibility is None and planned_feas is not None:
                report_bp = report_bp.model_copy(update={"feasibility": planned_feas})
            state.report = generate_comprehensive_research_report(
                report_bp, telemetry, state.literature, results=state.results, status=state.status,
                checkpoint_path=state.checkpoint_path, epistemic_verdict=state.epistemic_verdict,
                certificate=state.meaningfulness_certificate, sci_ir=planned_sci_ir)
        except Exception as exc:  # noqa: BLE001 - report is best-effort
            state.report = f"(report synthesis failed: {str(exc)[:200]})"
        from .report import render_meaningfulness_certificate
        state.report += "\n\n" + render_meaningfulness_certificate(
            state.meaningfulness_certificate, state.preserved_vs_enforced,
            sealed_hypothesis=state.ihcg is not None and not state.ihcg.claimless)
        await self._attach_statistical_evidence(state)
        await self._attach_claim_check(state)
        from .reporter import display_names
        state.report = display_names(state.report or "", planned_sci_ir)
        await self.emit_activity("REPORT", "report_generated",
                                 f"Synthesized report ({len(state.report or '')} chars, status {state.status}).")
        report_path: Optional[Path] = None
        digest_mismatch = False
        try:
            from ..llm.telemetry import get_llm_telemetry_summary
            from .vault import ResearchVaultManager
            vault = ResearchVaultManager(self.workspace_root)
            telemetry_all: Dict[str, Any] = {}
            for result in state.results or []:
                telemetry_all.update(getattr(result, "telemetry", {}) or {})
            llm_summary = get_llm_telemetry_summary()
            for src, dst in (("prompt_tokens", "llm_prompt_tokens"), ("completion_tokens", "llm_completion_tokens"),
                             ("reasoning_tokens", "llm_reasoning_tokens"), ("cache_hit_tokens", "llm_cache_hit_tokens"),
                             ("total_calls", "llm_total_calls"), ("total_latency_s", "llm_total_latency_s")):
                telemetry_all[dst] = float(llm_summary.get(src, 0) or 0)
            backend = next((str(telemetry_all[k]) for k in ("backend", "target_backend", "accelerator") if k in telemetry_all), "")
            if not backend:
                from .reporter import _ReportContext
                backend = ",".join(_ReportContext.build(
                    state.blueprint, certificate=state.meaningfulness_certificate, results=state.results).engines)
            planned = self.planner_result if isinstance(self.planner_result, dict) else {}
            meta = vault.register_run(
                run_id=bp.blueprint_id, title=bp.title, blueprint=state.blueprint, report_md=state.report,
                status=state.status, telemetry=telemetry_all, target_backend=backend,
                literature_count=(self._literature_count() or len(state.literature)), literature=state.literature,
                meaningfulness_certificate=state.meaningfulness_certificate,
                canonical_signature=state.canonical_signature, llm_telemetry=llm_summary,
                sci_ir=planned.get("sci_ir"), intent_blueprint_jcs=planned.get("intent_blueprint_jcs"),
                nl_compile_report=planned.get("nl_report"))
            run_dir = vault.run_dir(bp.blueprint_id)
            retained = bool(meta.get("retained_prior_record"))  # the files on disk belong to the earlier verified run
            report_path = None if retained else run_dir / "report.md"
            archived_file = run_dir / "unified_module.py"
            if not retained and state.executed_module_digest is not None and archived_file.exists():
                on_disk = _sha256(archived_file.read_text(encoding="utf-8"))
                digest_mismatch = on_disk != state.executed_module_digest
            await self._emit("accelerator_log", "vault_archived", {"run_id": meta.get("run_id"), "status": state.status})
            await self._emit("accelerator_log", "vault_updated", {"run_id": meta.get("run_id"), "status": state.status})
            saved = (f"Kept the earlier verified record of run `{meta.get('run_id')}`; this unverified rerun was not archived over it."
                     if retained else f"Archived run `{meta.get('run_id')}` to the Research Vault (status {state.status}).")
            await self.emit_activity("VAULT", "vault_saved", saved)
        except Exception as exc:  # noqa: BLE001 - vault archival is best-effort
            await self._emit("accelerator_log", "vault_archive_error", {"error": str(exc)[:200]})
        if digest_mismatch:
            state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
            state.meaningfulness_certificate = incomplete_certificate(
                bp.blueprint_id, bp.falsifiable_hypothesis, "EXECUTED_ARCHIVE_DIGEST_MISMATCH")
            await self._emit("accelerator_log", "vault_archive_error", {"error": "EXECUTED_ARCHIVE_DIGEST_MISMATCH"})
        payload: Dict[str, Any] = {
            "epistemic_verdict": state.epistemic_verdict,
            "meaningfulness_certificate": state.meaningfulness_certificate.model_dump(mode="json"),
            "status": state.status, "report": state.report, "run_id": bp.blueprint_id,
            "report_path": str(report_path) if report_path else "",
            "statistical_evidence": state.statistical_evidence,
            "claim_check": state.claim_check,
            "literature_count": self._literature_count() or len(getattr(bp, "retrieved_sources", []) or [])}
        if extra:
            payload.update(extra)
        await self._emit("accelerator_log", terminal_event, payload)

    async def _certify_statistical_claim(self, state: ResearchRunState) -> None:
        """Opt-in Clopper-Pearson certification of a Monte Carlo probability claim (`research/mc_certification.py`).

        Off unless `mc_statistical_certification` is set; then a computation-without-a-claim run whose model carries one
        prompt-grounded probability claim is re-judged by the eight gates. Any failure leaves the run unverified.
        """
        from ..config import mc_statistical_certification

        planned = self.planner_result if isinstance(self.planner_result, dict) else {}
        sealed, jcs = planned.get("sealed_sciir"), planned.get("intent_blueprint_jcs")
        if (not mc_statistical_certification() or sealed is None or not jcs or state.ihcg is None
                or state.epistemic_verdict != "COMPUTED_NO_CLAIM"):
            return
        from .mc_certification import certify_statistical
        from .vault import ResearchVaultManager
        bp = state.blueprint
        try:
            certified = await asyncio.to_thread(
                certify_statistical, graph=state.ihcg, sci_ir_json=sealed.ir.to_rust_json(), blueprint=json.loads(jcs),
                prompt=bp.research_prompt or bp.falsifiable_hypothesis, run_id=bp.blueprint_id,
                vault=ResearchVaultManager(self.workspace_root), preserved=state.preserved_vs_enforced,
                executable_digest=state.executed_module_digest or "0" * 64)
        except Exception as exc:  # noqa: BLE001 - a certification failure must leave the run as it was
            await self._emit("accelerator_log", "statistical_certification_error", {"error": type(exc).__name__})
            return
        if certified is None:
            return
        state.meaningfulness_certificate, state.canonical_signature = certified
        state.epistemic_verdict = state.status = certified[0].epistemic_verdict.value

    async def _attach_statistical_evidence(self, state: ResearchRunState) -> None:
        """Advisory certified-interval evidence for a sealed Monte Carlo model with probability estimands (P1-7).

        Runs after the verdict and the certificate are final and appends a clearly labelled report section. It never changes
        `epistemic_verdict`, the certificate or any gate, and any failure is reported as an advisory error, never raised.
        """
        planned = self.planner_result if isinstance(self.planner_result, dict) else {}
        sealed, jcs = planned.get("sealed_sciir"), planned.get("intent_blueprint_jcs")
        cert = state.meaningfulness_certificate
        proof = getattr(cert, "positive_certificate", None) or getattr(cert, "falsification_certificate", None)
        if sealed is None or not jcs or getattr(proof, "mode", None) == "MC_CLOPPER_PEARSON":
            return  # a certified statistical claim already states its interval; the advisory section would contradict it
        try:
            from .mc_replicates import collect_statistical_evidence, render_statistical_evidence
            blueprint = json.loads(jcs)
            if not any(str(s.get("name", "")).startswith("IND_") for s in blueprint.get("symbols", [])):
                return
            evidence = await asyncio.to_thread(collect_statistical_evidence, sealed.ir.to_rust_json(), blueprint)
            if evidence:
                state.statistical_evidence = evidence
                state.report = (state.report or "") + "\n\n" + render_statistical_evidence(evidence)
        except Exception as exc:  # noqa: BLE001 - advisory evidence must never break or alter a run
            await self._emit("accelerator_log", "statistical_evidence_error", {"error": type(exc).__name__})

    async def _attach_claim_check(self, state: ResearchRunState) -> None:
        """Advisory interval check of the prompt claims of a fixed-input sealed model (P1-8, option A2).

        Runs after the verdict and the certificate are final, appends a clearly labelled report section, and never changes
        `epistemic_verdict`, the certificate or any gate. Any failure is reported as an advisory error, never raised.
        """
        sealed = (self.planner_result if isinstance(self.planner_result, dict) else {}).get("sealed_sciir")
        if sealed is None:
            return
        try:
            from .fixed_claims import collect_claim_check, render_claim_check
            check = await asyncio.to_thread(collect_claim_check, sealed.ir.to_rust_json())
            if check:
                state.claim_check = check
                state.report = (state.report or "") + "\n\n" + render_claim_check(check)
        except Exception as exc:  # noqa: BLE001 - advisory evidence must never break or alter a run
            await self._emit("accelerator_log", "claim_check_error", {"error": type(exc).__name__})

    async def _handle_exception(self, state: ResearchRunState, exc: Exception) -> ResearchRunState:
        from .epistemic import incomplete_certificate
        provider_error = self._provider_failure or (exc if isinstance(exc, LLMProviderError) else None)
        bp = state.blueprint
        if provider_error is not None:
            self._provider_failure = None
            reason = "LLM_PROVIDER_RETRIES_EXHAUSTED" if getattr(provider_error, "retryable", False) else "LLM_PROVIDER_ERROR"
            state.status = state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
            state._report_emitted = False
            state.meaningfulness_certificate = incomplete_certificate(bp.blueprint_id, bp.research_prompt or bp.falsifiable_hypothesis, reason)
            await self._emit_report(state)
            return state
        trace = traceback.format_exc()
        logger.error("Research pipeline error in stage %s: %s", state.stage, trace)
        await self.emit_activity("ERROR", "exception_caught", f"Execution halted: {_clip_error(exc)}", level="error",
                                 telemetry={"traceback": trace[-600:]})
        lifted_state, reason = classify_exception_to_reason(exc)
        state.status = "FAILED"
        state.last_error = str(exc)
        state.epistemic_verdict = "INCONCLUSIVE_UNVERIFIED"
        state._report_emitted = False
        state.meaningfulness_certificate = incomplete_certificate(
            bp.blueprint_id, bp.falsifiable_hypothesis, f"{reason.value}: {type(exc).__name__}: {_clip_error(exc)}")
        try:
            await self._emit_report(state, terminal_event="research_failed", extra={
                "blueprint_id": bp.blueprint_id, "error": str(exc), "traceback": trace, "partial_results_available": False})
        except Exception:  # noqa: BLE001 - last resort: still signal failure
            await self._emit("accelerator_log", "research_failed", {
                "blueprint_id": bp.blueprint_id, "error": str(exc), "traceback": trace})
        return state
