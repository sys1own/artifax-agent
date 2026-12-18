"""Dual-entry embedded invocation API (layer: research/api, SAFE_SEAM_EXTENDED; zero imports from any embedding host).

Mode A (:func:`run_discovery_nl`): the full natural-language pipeline (literature, Stage 1/2 compilation, Claim Lock,
sealing, isolated execution, all eight epistemic gates, Vault Manifest v2 commit).

Mode B (:func:`run_structured_fastpath`): the caller supplies a typed TargetForm (``invar.form.*.v1``). A deterministic
in-process stage caller hands that form to the unchanged compiler front end, so assembly, normalization, expression and
structure validation, fidelity / Claim Lock, lowering, sealing, execution and all eight gates run exactly as in Mode A,
with zero LLM tokens. The question text is rendered deterministically from the form, so every literal the claim uses is
grounded in it.

Read-only grounding: ``grounding_annotations`` is shown to the LLM stages as reference context (Mode A) and archived
with the outcome; it is never part of the question text, so it can never enter the Claim Lock ``0x07 || JCS(claims)``.

Budget: an optional host hook (see ``hypo_verify/llm/budget.py``) reserves before every LLM HTTP request. When the
host denies a reservation mid-pipeline, no further request is sent; the run is sealed as a planning record with verdict
``INCONCLUSIVE_UNVERIFIED`` and reason ``BUDGET_CAP_REACHED`` and returned normally.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Protocol, runtime_checkable

from hypo_verify.llm.budget import BudgetScopeAborted, budget_hook_scope
from hypo_verify.llm.structured import StructuredResult

FORM_PREFIX = "invar.form."
BUDGET_CAP_REACHED = "BUDGET_CAP_REACHED"
WALL_CLOCK_EXCEEDED = "WALL_CLOCK_EXCEEDED"
_STAGE1_FASTPATH_NOTE = "Structured fast path: the typed target form below is supplied verbatim by the caller."


@runtime_checkable
class EmbeddedBudgetHook(Protocol):
    def reserve(self, *, scope: Literal["OUTER_AGENT", "FALSUM_MODE_A", "FALSUM_MODE_B"], cycle_id: int, model_id: str,
                prompt_tokens_est: int, max_output_tokens: int) -> str: ...

    def reconcile(self, reservation_id: str, *, actual_input_tokens: int, actual_output_tokens: int,
                  status: Literal["COMMITTED", "PROVIDER_ERROR", "CANCELLED"]) -> None: ...


# ------------------------------------------------------------------------------------------------ NL callers
def build_nl_caller(provider: str, api_key: str, *, tier_overrides: Optional[Dict[str, str]] = None,
                    budget_hook: Any = None):
    """Provider-backed structured caller for the NL compiler (replaces the dropped server's helper)."""
    from hypo_verify.config import load_nl_routing_overrides, load_provider_capabilities_overrides
    from hypo_verify.llm.structured import call_structured_llm
    from hypo_verify.llm.two_call import call_two_call_structured, eligible_stage, two_call_enabled
    from hypo_verify.nl import sap_recover_for_structured

    async def _call(stage: str, messages: List[Dict[str, str]], schema: Optional[Dict[str, Any]]):
        schema_name = ("invar_patch_v1" if "repair" in stage else
                       "invar_intent_core_v2" if "core" in stage else "invar_intent_v1")
        fn = call_two_call_structured if (two_call_enabled() and eligible_stage(stage)) else call_structured_llm
        kwargs: Dict[str, Any] = dict(
            stage=stage, messages=messages, schema=schema, schema_name=schema_name, provider=provider,
            api_key=api_key or "", tier_overrides=dict(tier_overrides or {}),
            capability_overrides=load_provider_capabilities_overrides(), routing_overrides=load_nl_routing_overrides(),
            recover_json_fn=sap_recover_for_structured)
        if fn is call_structured_llm and budget_hook is not None:
            kwargs["budget_hook"] = budget_hook
        return await asyncio.to_thread(fn, **kwargs)

    return _call


class _GroundedCaller:
    """Wraps an NL caller: prepends the read-only grounding block to the Stage 1/2 system context only."""

    def __init__(self, inner: Any, grounding: Optional[Dict[str, Any]]) -> None:
        self.inner = inner
        self.block = ""
        if grounding:
            self.block = ("\n\nREFERENCE CONTEXT (read-only; NOT part of the hypothesis; never restate it as a claim):\n"
                          + json.dumps(grounding, sort_keys=True, separators=(",", ":"))[:4000])

    async def __call__(self, stage: str, messages: List[Dict[str, str]], schema: Optional[Dict[str, Any]]):
        if self.block and messages and messages[0].get("role") == "system":
            messages = [dict(messages[0], content=messages[0]["content"] + self.block)] + list(messages[1:])
        return await self.inner(stage, messages, schema)


class StructuredFormCaller:
    """Deterministic zero-token stage caller for Mode B: every compiler stage receives the supplied target form."""

    def __init__(self, form: Dict[str, Any], allow_bounded_repair: bool = True) -> None:
        self.form = json.loads(json.dumps(form))
        self.allow_bounded_repair = allow_bounded_repair
        self.calls: List[str] = []

    async def __call__(self, stage: str, messages: List[Dict[str, str]], schema: Optional[Dict[str, Any]]):
        self.calls.append(stage)
        if stage == "nl_stage1":
            return StructuredResult(ok=True, raw_text=_STAGE1_FASTPATH_NOTE, tier_used="MODE_B_STRUCTURED")
        if "repair" in stage and (not self.allow_bounded_repair or sum("repair" in c for c in self.calls) > 1):
            return StructuredResult(ok=False, error="structured fast path: bounded repair exhausted", tier_used="MODE_B_STRUCTURED")
        payload = json.loads(json.dumps(self.form))
        return StructuredResult(ok=True, raw_text=json.dumps(payload, sort_keys=True), parsed=payload,
                                tier_used="MODE_B_STRUCTURED")


# ------------------------------------------------------------------------------------------- prompt rendering
def render_form_question(form: Dict[str, Any]) -> str:
    """Deterministic question text for a target form: the verbatim claim quote plus every given value and range."""
    parts: List[str] = []
    quote = str(form.get("source_quote") or form.get("problem_summary") or "").strip()
    if quote:
        parts.append(quote.rstrip(".") + ".")
    given = [f"{g['name']} = {g['value']} {g.get('unit', '1')}".rstrip() for g in form.get("parameters") or ()]
    if given:
        parts.append("Given " + "; ".join(given) + ".")
    ranges = [f"{s['name']} in [{s['low']}, {s['high']}] {s.get('unit', '1')}".rstrip()
              for s in list(form.get("searched") or ()) + list(form.get("unknowns") or ()) if s.get("low") or s.get("high")]
    if ranges:
        parts.append("Ranges: " + "; ".join(ranges) + ".")
    formulas = [f"{f['name']} = {f['expr']}" for f in form.get("formulas") or ()]
    if formulas:
        parts.append("Model: " + "; ".join(formulas) + ".")
    balances = [f"0 = {b['expr']}" if b.get("kind") == "zero_balance" else f"{b['unknown']} = {b['expr']}"
                for b in form.get("balances") or ()]
    if balances:
        parts.append("Balance: " + "; ".join(balances) + ".")
    return " ".join(parts)


# -------------------------------------------------------------------------------------------- outcome projection
def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return json.loads(json.dumps(value, default=str))


def _outcome_from_result(result: Any, workspace_root: Path, mode: str, started: float,
                         grounding: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    from hypo_verify.research.meaningfulness import meaningfulness_gates
    from hypo_verify.research.vault import ResearchVaultManager

    certificate = getattr(result, "meaningfulness_certificate", None)
    verdict = str(getattr(getattr(result, "epistemic_verdict", None), "value", getattr(result, "epistemic_verdict", None))
                  or getattr(certificate, "epistemic_verdict", "INCONCLUSIVE_UNVERIFIED"))
    run_id = str(getattr(certificate, "run_id", None) or getattr(result, "run_id", ""))
    vault_dir = ResearchVaultManager(workspace_root).run_dir(run_id)
    manifest = json.loads((vault_dir / "manifest.json").read_text(encoding="utf-8")) if (vault_dir / "manifest.json").is_file() else {}
    sciir = json.loads((vault_dir / "sci_ir.json").read_text(encoding="utf-8")) if (vault_dir / "sci_ir.json").is_file() else None
    out: Dict[str, Any] = {
        "invocation_mode": mode, "verdict": verdict, "vault_run_id": run_id, "vault_dir": str(vault_dir),
        "vault_manifest_blake3": manifest.get("manifest_digest", ""), "sciir_v2_payload": sciir,
        "failure_reason": getattr(certificate, "failure_reason", None), "reason_code": None,
        "llm_telemetry": manifest.get("llm_telemetry") or {}, "wall_clock_s": time.monotonic() - started,
        "grounding_annotations": grounding or {}, "gates": None, "positive_certificate": None,
        "falsification_certificate": None, "certified_valid_domain": None, "uniqueness_digest": None,
    }
    if certificate is not None and hasattr(certificate, "ihcg_anchor"):
        out["gates"] = meaningfulness_gates(certificate)
        out["ihcg_digest"] = certificate.ihcg_anchor.ihcg_digest
        if certificate.positive_certificate is not None:
            out["positive_certificate"] = _jsonable(certificate.positive_certificate)
        if certificate.falsification_certificate is not None:
            out["falsification_certificate"] = _jsonable(certificate.falsification_certificate)
        if certificate.certified_valid_domain is not None:
            out["certified_valid_domain"] = _jsonable(certificate.certified_valid_domain)
        ua = certificate.uniqueness_audit
        out["uniqueness_digest"] = getattr(ua, "canonical_claim_digest", None) or getattr(ua, "cds_digest", None)
    return out


def _sealed_abort_record(workspace_root: Path, question: str, mode: str, reason: str, started: float,
                         grounding: Optional[Dict[str, Any]], detail: str) -> Dict[str, Any]:
    """Seal a partial Vault record for a run stopped by the host (budget) or the wall clock."""
    from hypo_verify.research.epistemic import incomplete_certificate
    from hypo_verify.research.vault import ResearchVaultManager, write_planning_record

    run_id = f"aborted_{uuid.uuid4().hex}"
    certificate = incomplete_certificate(run_id, question, "INCONCLUSIVE_UNVERIFIED",
                                         diagnostics={"reason_code": reason, "detail": detail[:500]})
    directory = ResearchVaultManager(workspace_root).run_dir(run_id)
    manifest = write_planning_record(
        directory, run_id=run_id, question=question, outcome="INCONCLUSIVE_UNVERIFIED",
        certificate_json=certificate.model_dump_json(indent=2),
        report_md=f"# Run stopped ({reason})\n\n{detail[:500]}\n",
        metadata=dict(run_id=run_id, kind="planning", status=reason, epistemic_verdict="INCONCLUSIVE_UNVERIFIED",
                      failure_reason=reason))
    return {"invocation_mode": mode, "verdict": "INCONCLUSIVE_UNVERIFIED", "reason_code": reason, "vault_run_id": run_id,
            "vault_dir": str(directory), "vault_manifest_blake3": manifest["manifest_digest"], "sciir_v2_payload": None,
            "failure_reason": reason, "llm_telemetry": {}, "wall_clock_s": time.monotonic() - started,
            "grounding_annotations": grounding or {}, "gates": None, "positive_certificate": None,
            "falsification_certificate": None, "certified_valid_domain": None, "uniqueness_digest": None}


def _run_coro(coro):
    """Run a coroutine to completion whether or not the calling thread already runs an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _execute(question: str, *, nl_caller: Any, workspace_root: Path, mode: str, scope: str, budget_hook: Any,
             cycle_id: int, max_wall_clock_s: float, enable_literature: bool,
             grounding: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    from hypo_verify.research.pipeline import HypothesisPipeline
    from hypo_verify.research.search import LiteratureSearchClient

    workspace_root = Path(workspace_root)
    workspace_root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    search = LiteratureSearchClient(offline=not enable_literature or os.environ.get("HYPO_OFFLINE") == "1")

    async def _go():
        pipe = HypothesisPipeline(workspace_root, workspace_root=workspace_root, nl_caller=nl_caller, search_client=search)
        return await asyncio.wait_for(pipe.plan_and_run(question), timeout=max_wall_clock_s)

    state = None
    try:
        if budget_hook is not None:
            with budget_hook_scope(budget_hook, scope=scope, cycle_id=cycle_id) as state:
                result = _run_coro(_go())
        else:
            result = _run_coro(_go())
    except (asyncio.TimeoutError, TimeoutError) as exc:
        return _sealed_abort_record(workspace_root, question, mode, WALL_CLOCK_EXCEEDED, started, grounding, str(exc))
    except BudgetScopeAborted as exc:
        return _sealed_abort_record(workspace_root, question, mode, BUDGET_CAP_REACHED, started, grounding, str(exc.cause))
    except Exception as exc:  # noqa: BLE001 - a host abort raised through the pipeline is still a budget stop
        if state is not None and state.aborted:
            return _sealed_abort_record(workspace_root, question, mode, BUDGET_CAP_REACHED, started, grounding,
                                        str(state.abort_exc))
        raise
    if state is not None and state.aborted:
        # The pipeline swallowed the denial (it treats a failed stage as a failed compile): never report that run as
        # a regular outcome; seal it as a budget stop instead.
        return _sealed_abort_record(workspace_root, question, mode, BUDGET_CAP_REACHED, started, grounding,
                                    str(state.abort_exc))
    return _outcome_from_result(result, workspace_root, mode, started, grounding)


# --------------------------------------------------------------------------------------------- public entries
def run_discovery_nl(
    hypothesis_brief: str,
    target_id_hint: str | None,
    *,
    workspace_root: Path,
    grounding_annotations: dict[str, Any] | None = None,
    budget_hook: EmbeddedBudgetHook | None = None,
    nl_caller: Any = None,
    provider: str | None = None,
    api_key: str | None = None,
    tier_overrides: Optional[Dict[str, str]] = None,
    enable_literature: bool = True,
    max_wall_clock_s: float = 180.0,
    cycle_id: int = 0,
) -> dict[str, Any]:
    """Mode A: Full Falsum NL + literature + 8-gate pipeline returning a raw outcome dict."""
    if nl_caller is None:
        if provider and not api_key:
            from hypo_verify.config import PROVIDER_KEY_ENVS, env_get
            api_key = os.environ.get(PROVIDER_KEY_ENVS.get(provider.lower(), ""), "") or env_get("API_KEY", "")
        if not provider or not api_key:
            raise ValueError("Mode A needs an nl_caller or a provider and api_key")
        nl_caller = build_nl_caller(provider, api_key, tier_overrides=tier_overrides, budget_hook=budget_hook)
    question = hypothesis_brief.strip()
    if target_id_hint:
        question = f"{question}\n(Target class: {target_id_hint}.)"
    return _execute(question, nl_caller=_GroundedCaller(nl_caller, grounding_annotations), workspace_root=workspace_root,
                    mode="MODE_A_NL", scope="FALSUM_MODE_A", budget_hook=budget_hook, cycle_id=cycle_id,
                    max_wall_clock_s=max_wall_clock_s, enable_literature=enable_literature, grounding=grounding_annotations)


def run_structured_fastpath(
    target_form_payload: dict[str, Any],
    *,
    workspace_root: Path,
    grounding_annotations: dict[str, Any] | None = None,
    budget_hook: EmbeddedBudgetHook | None = None,
    allow_bounded_repair: bool = True,
    enable_literature_check: bool = False,
    max_wall_clock_s: float = 120.0,
    cycle_id: int = 0,
) -> dict[str, Any]:
    """Mode B: Structured TargetForm fast-path executing assembly, Claim Lock, sealing, solvers, and all 8 gates."""
    if not (isinstance(target_form_payload, dict) and str(target_form_payload.get("schema_version", "")).startswith(FORM_PREFIX)):
        raise ValueError("Mode B requires an invar.form.*.v1 target form payload")
    question = render_form_question(target_form_payload)
    caller = StructuredFormCaller(target_form_payload, allow_bounded_repair=allow_bounded_repair)
    env_backup = os.environ.get("HYPO_NL_STAGE2")
    os.environ["HYPO_NL_STAGE2"] = "core"
    try:
        out = _execute(question, nl_caller=caller, workspace_root=workspace_root, mode="MODE_B_STRUCTURED",
                       scope="FALSUM_MODE_B", budget_hook=budget_hook, cycle_id=cycle_id, max_wall_clock_s=max_wall_clock_s,
                       enable_literature=enable_literature_check, grounding=grounding_annotations)
    finally:
        if env_backup is None:
            os.environ.pop("HYPO_NL_STAGE2", None)
        else:
            os.environ["HYPO_NL_STAGE2"] = env_backup
    out["question"] = question
    out["compiler_stage_calls"] = list(caller.calls)
    return out


__all__ = [
    "EmbeddedBudgetHook", "StructuredFormCaller", "build_nl_caller", "render_form_question", "run_discovery_nl",
    "run_structured_fastpath", "BUDGET_CAP_REACHED", "WALL_CLOCK_EXCEEDED",
]
