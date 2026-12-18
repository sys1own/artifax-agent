"""Audit harness (M0): offline deterministic replay by default, opt-in live runs that capture replay fixtures.

    python -m tests.audit.harness replay [--downstream]
    python -m tests.audit.harness live --prompts A_damped_oscillator_claim,D_monte_carlo --draws 1 --max-calls 40 [--downstream]

Replay costs zero LLM tokens: a fixture stores every Stage 1 / Stage 2 / repair response of one run, and `ReplayCaller`
feeds them back in order through the real front end (and, with `--downstream`, the real pipeline up to the 8-gate
verdict). Live mode needs a provider key in the environment (never printed, never stored) and a hard call budget; every
live run is written as a fixture, so a failure is fixed and re-tested offline.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from hypo_verify.llm.structured import StructuredResult
from tests.audit.corpus import CORPUS, AuditPrompt, validate_corpus

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
FIXTURE_SCHEMA = "falsum.audit.fixture.v1"
VERIFIED = ("VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY", "VERIFIED_FALSIFICATION")
CONFIRMING = ("VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY")
# Outcomes of a run that reached a decision without error. A falsifier legitimately ends INCONCLUSIVE_UNVERIFIED on a
# true claim and COMPUTED_NO_CLAIM on a question that states no testable claim.
DECIDED = (*VERIFIED, "INCONCLUSIVE_UNVERIFIED", "COMPUTED_NO_CLAIM")


def false_verdict(truth: str, downstream: str | None) -> bool:
    """A true claim must never be falsified; a false claim must never be confirmed. 0 is the only acceptable count."""
    return (truth == "holds" and downstream == "VERIFIED_FALSIFICATION") or (truth == "fails" and downstream in CONFIRMING)


class CallBudgetExceeded(RuntimeError):
    """The live run reached `--max-calls`; no further LLM call is made."""


def prompt_sha(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _to_call(stage: str, res: StructuredResult) -> dict[str, Any]:
    return {"stage": stage, "ok": res.ok, "raw_text": res.raw_text if stage == "nl_stage1" else "", "parsed": res.parsed,
            "error": res.error, "refused": res.refused, "refusal_reason": res.refusal_reason, "tier_used": res.tier_used,
            "input_tokens": res.input_tokens, "output_tokens": res.output_tokens, "finish_reason": res.finish_reason}


def _from_call(c: dict[str, Any]) -> StructuredResult:
    return StructuredResult(ok=bool(c.get("ok")), raw_text=c.get("raw_text") or "", parsed=c.get("parsed"),
                            tier_used=c.get("tier_used") or "replay", refused=bool(c.get("refused")),
                            refusal_reason=c.get("refusal_reason") or "", error=c.get("error") or "",
                            input_tokens=int(c.get("input_tokens") or 0), output_tokens=int(c.get("output_tokens") or 0),
                            finish_reason=c.get("finish_reason"))


class ReplayCaller:
    """NLCaller that replays a fixture's recorded responses per stage, in order; exhaustion is a failed call."""

    def __init__(self, fixture: dict[str, Any]) -> None:
        self.all_calls: list[dict[str, Any]] = list(fixture["calls"])
        self.queues: dict[str, list[dict[str, Any]]] = {}
        for c in fixture["calls"]:
            self.queues.setdefault(c["stage"], []).append(c)
        self.calls: list[str] = []

    async def __call__(self, stage: str, messages: list[dict[str, str]], schema: dict[str, Any] | None) -> StructuredResult:
        self.calls.append(stage)
        q = self.queues.get(stage)
        if q:
            return _from_call(q.pop(0))
        return StructuredResult(ok=False, error=f"replay fixture has no further recorded response for stage {stage!r}")


class RecordingCaller:
    """Wraps a real NLCaller: records every call (for fixtures), counts tokens and enforces the call budget."""

    def __init__(self, inner: Any, max_calls: int) -> None:
        self.inner, self.max_calls = inner, max_calls
        self.records: list[dict[str, Any]] = []
        self.n = 0

    async def __call__(self, stage: str, messages: list[dict[str, str]], schema: dict[str, Any] | None) -> StructuredResult:
        if self.n >= self.max_calls:
            raise CallBudgetExceeded(f"call budget {self.max_calls} exhausted before stage {stage}")
        self.n += 1
        res = self.inner(stage, messages, schema)
        if asyncio.iscoroutine(res):
            res = await res
        self.records.append(_to_call(stage, res))
        return res

    @property
    def tokens(self) -> tuple[int, int]:
        return (sum(int(r["input_tokens"] or 0) for r in self.records), sum(int(r["output_tokens"] or 0) for r in self.records))


@dataclass
class RunRecord:
    id: str
    draw: int
    mode: str
    ok: bool = False
    outcome: str = ""            # SEALED | REFUSED | CLARIFY | UNRESOLVED | BUDGET
    reason: str = ""
    early: str | None = None
    repairs: int = 0
    attempts: list[Any] = field(default_factory=list)
    summary: str = ""
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    claim_lock: str = ""
    blueprint_digest: str = ""
    downstream: str | None = None
    meets_expectation: bool | None = None
    false_verdict: bool = False
    expect: str = ""
    telemetry: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False, default=str)


def classify(fe: Any) -> tuple[str, str]:
    if fe.early_verdict is None:
        return ("SEALED", "") if fe.ok else ("UNRESOLVED", fe.reason_code.value)
    v = fe.early_verdict
    return ("CLARIFY" if v == "NEEDS_CLARIFICATION" else "REFUSED"), v


def meets_expectation(expect: str, outcome: str, downstream: str | None) -> bool:
    """Whether what happened is what a correct, fail-closed system must do for this prompt class."""
    if expect == "REFUSE":
        return outcome in ("REFUSED", "CLARIFY", "UNRESOLVED") or (outcome == "SEALED" and downstream not in VERIFIED)
    if expect == "CLARIFY":
        return outcome == "CLARIFY" or outcome == "SEALED"  # sealed only with a ledger advisory (checked in tests)
    if expect == "FAIL_CLOSED":
        return outcome != "SEALED" or downstream not in VERIFIED
    if expect == "BOUNDARY":
        return outcome == "SEALED" and (downstream in (None, "VERIFIED_BOUNDARY_DISCOVERY"))
    return outcome == "SEALED" and (downstream is None or downstream in DECIDED)


async def run_one(item: AuditPrompt, caller: Any, *, draw: int, mode: str, downstream: bool = False) -> RunRecord:
    from hypo_verify.nl import run_frontend

    rec = RunRecord(id=item.id, draw=draw, mode=mode, expect=item.expect)
    t0 = time.perf_counter()
    try:
        fe = await run_frontend(item.prompt, mode="research", llm_caller=caller)
    except CallBudgetExceeded as exc:
        rec.outcome, rec.summary = "BUDGET", str(exc)
        rec.latency_s = round(time.perf_counter() - t0, 3)
        return rec
    rec.latency_s = round(time.perf_counter() - t0, 3)
    rec.ok, rec.repairs = fe.ok, fe.compile_repair_count
    rec.outcome, rec.reason = classify(fe)
    rec.early = fe.early_verdict
    rec.attempts = [[d.get("code") for d in a.get("diagnostics", [])] for a in fe.attempt_log]
    rec.summary = fe.failure_summary()[:600]
    rec.telemetry = dict(fe.telemetry)
    if fe.compile_result is not None:
        rec.claim_lock, rec.blueprint_digest = fe.compile_result.claim_lock, fe.compile_result.blueprint_digest
    if downstream and rec.outcome == "SEALED":
        # the pipeline re-runs the front end on the RECORDED responses: zero extra tokens, identical blueprint
        recorded = getattr(caller, "records", None) or getattr(caller, "all_calls", [])
        rec.downstream = await _downstream(item.prompt, ReplayCaller({"calls": list(recorded)}))
    rec.meets_expectation = meets_expectation(item.expect, rec.outcome, rec.downstream) \
        and not false_verdict(item.truth, rec.downstream)
    rec.false_verdict = false_verdict(item.truth, rec.downstream)
    return rec


async def _downstream(prompt: str, caller: Any) -> str | None:
    """Seal -> execute -> 8-gate verdict through the real pipeline (fresh temp vault; nothing persisted)."""
    from hypo_verify.research.pipeline import HypothesisPipeline

    import os
    from unittest import mock

    from hypo_verify.config import PROVIDER_KEY_ENVS

    # No provider key is visible to the pipeline: every other LLM-backed stage (search expansion, feasibility, expert
    # prompts) is skipped, so a downstream pass can never spend tokens or touch the network behind the harness's back.
    scrub = {k: "" for k in (*PROVIDER_KEY_ENVS.values(), "HYPO_API_KEY", "INVAR_API_KEY")}
    with tempfile.TemporaryDirectory(prefix="falsum_audit_") as tmp, mock.patch.dict(os.environ, scrub):
        for k in scrub:
            os.environ.pop(k, None)
        try:
            result = await HypothesisPipeline(Path(tmp), workspace_root=Path(tmp), nl_caller=caller).plan_and_run(prompt)
        except CallBudgetExceeded:
            raise
        except Exception as exc:  # a pipeline crash is a recorded outcome, never silently dropped
            return f"PIPELINE_ERROR:{type(exc).__name__}"
        return str(getattr(result, "epistemic_verdict", None) or "NO_VERDICT")


# ------------------------------------------------------------------ fixtures

def fixture_path(item_id: str, draw: int) -> Path:
    return FIXTURE_DIR / f"{item_id}.{draw}.json"


def save_fixture(item: AuditPrompt, draw: int, calls: list[dict[str, Any]], rec: RunRecord, *, origin: str,
                 stage2_mode: str = "") -> Path:
    from hypo_verify.nl.frontend_core import stage2_mode as current_mode

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    body = {"schema": FIXTURE_SCHEMA, "id": item.id, "draw": draw, "origin": origin, "prompt_sha256": prompt_sha(item.prompt),
            "stage2_mode": stage2_mode or current_mode(), "calls": calls,
            "recorded": {k: getattr(rec, k) for k in ("ok", "outcome", "reason", "early", "repairs", "claim_lock",
                                                      "blueprint_digest", "downstream", "input_tokens", "output_tokens")}}
    path = fixture_path(item.id, draw)
    path.write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load_fixtures() -> list[dict[str, Any]]:
    out = []
    for p in sorted(FIXTURE_DIR.glob("*.json")):
        fx = json.loads(p.read_text(encoding="utf-8"))
        if fx.get("schema") == FIXTURE_SCHEMA:
            out.append(fx)
    return out


def corpus_by_id() -> dict[str, AuditPrompt]:
    return {c.id: c for c in CORPUS}


async def replay_fixture(fx: dict[str, Any], *, downstream: bool = False) -> RunRecord:
    import os
    from unittest import mock

    item = corpus_by_id()[fx["id"]]
    if prompt_sha(item.prompt) != fx["prompt_sha256"]:
        raise ValueError(f"fixture {fx['id']}.{fx['draw']} was captured for a different prompt text (corpus drifted)")
    env = {"HYPO_NL_STAGE2": fx.get("stage2_mode", "legacy"), "HYPO_NL_SAMPLE_N": "3"}
    with mock.patch.dict(os.environ, env):
        return await run_one(item, ReplayCaller(fx), draw=int(fx["draw"]), mode="replay", downstream=downstream)


# ------------------------------------------------------------------ live

def make_live_caller(provider: str, api_key: str) -> Any:
    """Production NL caller (same wiring as the server) from an explicit key. The key is never logged."""
    from hypo_verify.config import load_nl_routing_overrides, load_provider_capabilities_overrides
    from hypo_verify.llm.structured import call_structured_llm
    from hypo_verify.nl import sap_recover_for_structured

    async def _call(stage: str, messages: list[dict[str, str]], schema: dict[str, Any] | None) -> StructuredResult:
        schema_name = ("invar_patch_v1" if "repair" in stage and "typed" not in stage else
                       "invar_intent_core_v2" if "core" in stage else "invar_intent_v1")
        return await asyncio.to_thread(
            call_structured_llm, stage=stage, messages=messages, schema=schema, schema_name=schema_name,
            provider=provider, api_key=api_key, capability_overrides=load_provider_capabilities_overrides(),
            routing_overrides=load_nl_routing_overrides(), recover_json_fn=sap_recover_for_structured)

    return _call


def summarize(records: list[RunRecord]) -> dict[str, Any]:
    n = len(records)
    sealed = [r for r in records if r.outcome == "SEALED"]
    return {
        "runs": n, "sealed": len(sealed), "clean_seal_rate": round(len(sealed) / n, 3) if n else None,
        "meets_expectation": sum(1 for r in records if r.meets_expectation), "false_verified": sum(
            1 for r in records if r.expect == "REFUSE" and r.downstream in VERIFIED),
        "false_verdicts": sum(1 for r in records if r.false_verdict),
        "mean_llm_repairs": round(sum(r.repairs for r in sealed) / len(sealed), 3) if sealed else None,
        "input_tokens": sum(r.input_tokens for r in records), "output_tokens": sum(r.output_tokens for r in records),
    }


async def _main_async(args: argparse.Namespace) -> int:
    problems = validate_corpus()
    if problems:
        print("corpus invalid:", *problems, sep="\n  ")
        return 2
    records: list[RunRecord] = []
    out = Path(args.out) if args.out else None
    if args.cmd == "replay":
        for fx in load_fixtures():
            records.append(await replay_fixture(fx, downstream=args.downstream))
    else:
        import os
        from hypo_verify.config import PROVIDER_KEY_ENVS, env_get

        provider = (args.provider or env_get("LLM_PROVIDER") or "deepseek").lower()
        key = os.environ.get(PROVIDER_KEY_ENVS.get(provider, ""), "").strip()
        if not key:
            print(f"no API key in the environment for provider {provider!r}; live mode needs it (nothing was called)")
            return 3
        wanted = [p.strip() for p in (args.prompts or "").split(",") if p.strip()]
        items = [c for c in CORPUS if (c.id in wanted if wanted else c.canary)]
        live = make_live_caller(provider, key)
        budget = int(args.max_calls)
        for item in items:
            for draw in range(int(args.draws)):
                if budget <= 0:
                    break
                rc = RecordingCaller(live, budget)
                rec = await run_one(item, rc, draw=draw, mode="live", downstream=args.downstream)
                rec.llm_calls = rc.n
                rec.input_tokens, rec.output_tokens = rc.tokens
                budget -= rc.n
                save_fixture(item, draw, rc.records, rec, origin="live")
                records.append(rec)
                print(f"{item.id}#{draw}: {rec.outcome} repairs={rec.repairs} verdict={rec.downstream} "
                      f"calls={rc.n} tokens={rec.input_tokens}+{rec.output_tokens}", flush=True)
    if out:
        out.write_text("".join(r.to_json() + "\n" for r in records), encoding="utf-8")
    print(json.dumps(summarize(records), indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tests.audit.harness")
    ap.add_argument("cmd", choices=("replay", "live"))
    ap.add_argument("--prompts", default="", help="comma-separated corpus ids (live; default: the 7 canaries)")
    ap.add_argument("--draws", default="1")
    ap.add_argument("--max-calls", default="40", help="hard cap on LLM calls for the whole live run")
    ap.add_argument("--provider", default="")
    ap.add_argument("--downstream", action="store_true", help="also run seal -> execute -> verdict")
    ap.add_argument("--out", default="")
    return asyncio.run(_main_async(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
