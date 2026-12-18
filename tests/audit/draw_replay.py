"""Offline recorded-draw yield harness (zero LLM tokens).

    python -m tests.audit.draw_replay                  # table for every fixture
    python -m tests.audit.draw_replay --write-baseline # accept the current counts

A fixture holds one prompt and N Stage 2 draws. Each draw is replayed two ways:

* single   `lift -> assemble -> compile` of that draw alone (`evaluate_payload`);
* pipeline the real core front end (schema re-ask, Tier 0 and typed repair) fed that draw, then whatever follow-up
           responses the fixture recorded for it. A recorded live draw has no follow-ups, so its pipeline count shows only
           what deterministic recovery adds.

`origin` says what a count means: "recorded-live" draws are model output, so k/n with its Wilson interval estimates a
yield; "authored" draws are hand-written failure signatures, so their counts are regression checks and nothing else.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
from typing import Any
import unicodedata
from unittest import mock

from hypo_verify.llm.structured import StructuredResult
from hypo_verify.nl.frontend import run_frontend
from hypo_verify.nl.sample import Candidate, evaluate_payload
from hypo_verify.research import global_opt  # noqa: F401  (registers the certified extremum oracle, as production does)

DRAWS_DIR = Path(__file__).resolve().parent / "fixtures" / "draws"
BASELINE = DRAWS_DIR / "baseline.json"
SCHEMA = "falsum.audit.draws.v1"


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - half) / denom), min(1.0, (centre + half) / denom)


def failure_code(c: Candidate) -> str:
    """'' for a clean draw, else one stable label for why it did not compile."""
    if c.clean:
        return ""
    if c.compile is None:
        message = c.error
        if "over the limit" in message:
            return "E_EXPANSION_LIMIT"
        if "sum bound" in message:
            return "E_SUM_BOUND"
        return c.error_items[0].code if c.error_items else "E_DRAW"
    if c.compile.ok:
        return f"EARLY:{c.compile.early_verdict}"
    return "+".join(sorted({d.error_code for d in c.compile.diagnostics}))


def _result(payload: dict[str, Any] | None, error: str = "") -> StructuredResult:
    if payload is None:
        return StructuredResult(ok=False, error=error or "no recorded response", tier_used="replay")
    return StructuredResult(ok=True, parsed=payload, tier_used="replay")


class _Caller:
    """One draw, then its recorded follow-ups per stage family (`nl_stage2_core_reask`, `nl_repair`)."""

    def __init__(self, draw: dict[str, Any]) -> None:
        self.queues = {"nl_stage2_core_reask": [draw["reask"]] if draw.get("reask") else [],
                       "nl_repair": list(draw.get("repairs") or []),
                       "nl_stage2_core": [draw.get("payload")]}
        self.error = str(draw.get("error") or "")
        self.stages: list[str] = []

    async def __call__(self, stage: str, messages: list[dict[str, str]], schema: dict[str, Any] | None) -> StructuredResult:
        self.stages.append(stage)
        key = "nl_stage2_core_reask" if stage.endswith("_reask") else "nl_repair" if stage.startswith("nl_repair") else "nl_stage2_core"
        queue = self.queues[key]
        return _result(queue.pop(0) if queue else None, self.error)


@dataclass
class Replay:
    name: str
    target_id: str
    origin: str
    n: int = 0
    single: int = 0
    pipeline: int = 0
    failures: Counter = field(default_factory=Counter)
    details: list[dict[str, Any]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {"n": self.n, "single": self.single, "pipeline": self.pipeline}


def load_fixtures() -> list[dict[str, Any]]:
    out = []
    for path in sorted(DRAWS_DIR.glob("*.json")):
        fx = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(fx, dict) and fx.get("schema") == SCHEMA:
            out.append(fx)
    return out


async def _pipeline(fx: dict[str, Any], draw: dict[str, Any]) -> bool:
    caller = _Caller(draw)
    fe = await run_frontend(fx["prompt"], mode="research", llm_caller=caller, skip_stage1=True,
                            matched_target_id=fx["target_id"])
    return bool(fe.ok and fe.early_verdict is None and fe.compile_result is not None and fe.compile_result.ok)


def replay(fx: dict[str, Any], *, pipeline: bool = True) -> Replay:
    prompt = unicodedata.normalize("NFC", fx["prompt"])
    rep = Replay(fx["name"], fx["target_id"], fx["origin"])
    env = {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "1", "HYPO_NL_TARGET_FORMS": "1"}
    with mock.patch.dict(os.environ, env):
        for i, draw in enumerate(fx["draws"]):
            rep.n += 1
            if draw.get("payload") is None:
                code = "E_NO_PAYLOAD"
            else:
                code = failure_code(evaluate_payload(i, "replay", draw["payload"], prompt=prompt))
            rep.single += code == ""
            if code:
                rep.failures[code] += 1
            recovered = asyncio.run(_pipeline(fx, draw)) if pipeline else False
            rep.pipeline += recovered
            rep.details.append({"label": draw.get("label", str(i)), "single": code or "CLEAN", "pipeline": recovered})
    return rep


def render(replays: list[Replay]) -> str:
    lines = [f"{'fixture':<28} {'origin':<14} {'single k/n':<11} {'Wilson 95%':<11} {'pipeline k/n':<13} {'Wilson 95%':<11}"]
    total: Counter = Counter()
    for r in replays:
        lo, hi = wilson(r.single, r.n)
        plo, phi = wilson(r.pipeline, r.n)
        lines.append(f"{r.name:<28} {r.origin:<14} {f'{r.single}/{r.n}':<11} {f'{lo:.2f}-{hi:.2f}':<11} "
                     f"{f'{r.pipeline}/{r.n}':<13} {f'{plo:.2f}-{phi:.2f}':<11}")
        total.update(r.failures)
    lines.append("\nfailure codes of single draws (all fixtures)")
    lines += [f"  {n:3d}  {code}" for code, n in sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))]
    lines.append("\n'authored' rows are regression counts on hand-written signatures, not model yields.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write-baseline", action="store_true")
    args = ap.parse_args(argv)
    replays = [replay(fx) for fx in load_fixtures()]
    print(render(replays))
    current = {r.name: r.counts() for r in replays}
    if args.write_baseline:
        BASELINE.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"\nbaseline written: {len(current)} fixtures")
        return 0
    baseline = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
    worse = [n for n, b in baseline.items() if n not in current or any(current[n][k] < b[k] for k in ("n", "single", "pipeline"))]
    print(f"\nregressions against baseline: {len(worse)}" + (f" ({', '.join(worse)})" if worse else ""))
    return 1 if worse else 0


if __name__ == "__main__":
    raise SystemExit(main())
