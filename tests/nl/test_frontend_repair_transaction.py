"""Legacy repair loop: contiguous attempt numbering, per-repair outcomes, and transactional rollback of a worsening patch."""
from __future__ import annotations

import copy
import dataclasses
import json

import pytest

from hypo_verify.llm.structured import StructuredResult
from hypo_verify.nl import frontend
from hypo_verify.nl.contracts import DiagnosticItem
from hypo_verify.nl.frontend import run_frontend
from tests.fixtures.nl.golden_blueprints import REPAIR_PATCH, TRACE2, TRACE2_PROMPT


def _broken() -> dict:
    bp = copy.deepcopy(TRACE2)
    for s in bp["symbols"]:
        if s["name"] == "u":
            s["unit"] = "mM"
    return bp


def _caller(repair_replies: list[dict | None]):
    """Stage 1/2 replies, then one scripted reply per repair call (None = no usable patch)."""
    calls: list[str] = []
    stage2 = _broken()
    repairs = list(repair_replies)

    async def _call(stage: str, messages: list[dict[str, str]], schema: dict | None) -> StructuredResult:
        calls.append(stage)
        if stage == "nl_stage1":
            return StructuredResult(ok=True, raw_text="## 1. Problem Summary\nMock derivation.", tier_used="FREE_MARKDOWN")
        if stage in ("nl_stage2", "nl_stage2_reask"):
            return StructuredResult(ok=True, raw_text=json.dumps(stage2), parsed=copy.deepcopy(stage2), tier_used="A_STRICT_SCHEMA")
        if stage.startswith("nl_repair"):
            reply = repairs.pop(0) if repairs else REPAIR_PATCH
            if reply is None:
                return StructuredResult(ok=False, error="No valid JSON patch returned")
            return StructuredResult(ok=True, raw_text=json.dumps(reply), parsed=copy.deepcopy(reply), tier_used="A_STRICT_SCHEMA")
        return StructuredResult(ok=False, error="unexpected stage")

    return _call, calls


def _extra(n: int) -> tuple[DiagnosticItem, ...]:
    return tuple(DiagnosticItem(error_code="E_UNSUPPORTED_SYNTAX", offending_collection="equations", offending_id=f"eq_x{i}",
                                math_explanation="synthetic", valid_options=[]) for i in range(n))


@pytest.mark.asyncio
async def test_worsening_patch_is_rolled_back_not_kept(monkeypatch) -> None:
    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")
    real = frontend.compile_blueprint
    seen: list[int] = []

    def flaky(*a, **k):
        res = real(*a, **k)
        seen.append(len(res.diagnostics))
        if len(seen) == 2:  # the recompile after the first applied patch is worse than the original
            return dataclasses.replace(res, ok=False, diagnostics=res.diagnostics + _extra(5), failed_pass="structure")
        return res

    monkeypatch.setattr(frontend, "compile_blueprint", flaky)
    caller, calls = _caller([REPAIR_PATCH, REPAIR_PATCH])
    events: list[tuple[str, dict]] = []
    res = await run_frontend(TRACE2_PROMPT, mode="research", llm_caller=caller,
                             progress_cb=lambda e, p: events.append((e, p)))
    first = res.attempt_log[0]
    assert "patch rolled back" in first["outcome"] and "from 1 to 5" in first["outcome"]
    assert any(e == "nl_repair_rejected" and "rolled back" in p["error"] for e, p in events)
    assert calls.count("nl_repair_1") + calls.count("nl_repair_2") == 2  # the rollback consumed budget, nothing else
    assert res.ok  # the second (conservative) patch is applied to the restored blueprint and compiles


@pytest.mark.asyncio
async def test_attempt_numbers_are_contiguous_and_every_repair_outcome_is_kept(monkeypatch) -> None:
    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")
    real = frontend.compile_blueprint
    n = [0]

    def always_failing_after_first_patch(*a, **k):
        n[0] += 1
        res = real(*a, **k)
        if n[0] >= 2:
            return dataclasses.replace(res, ok=False, diagnostics=_extra(1), failed_pass="structure")
        return res

    monkeypatch.setattr(frontend, "compile_blueprint", always_failing_after_first_patch)
    caller, _ = _caller([None, REPAIR_PATCH, REPAIR_PATCH])
    res = await run_frontend(TRACE2_PROMPT, mode="research", llm_caller=caller)
    assert [e["attempt"] for e in res.attempt_log] == list(range(1, len(res.attempt_log) + 1))
    out = res.attempt_log[0]["outcome"]
    assert "repair 1: no usable patch" in out and "repair 2: patch applied" in out
    assert "attempt 2" in res.failure_summary()


def test_failure_summary_names_the_unsupported_class_when_errors_show_indexed_sums() -> None:
    log = ({"attempt": 1, "pass": "structure", "outcome": "",
            "diagnostics": [{"code": "E_PARSE_SYNTAX", "collection": "equations", "id": "eq_P",
                             "message": "Syntax error in expression 'sum_{k=0}^{16} binomial(16, k) * p^k': unexpected character '{'"}]},)
    assert "unsupported class INDEXED_SUMS_OR_COMBINATORICS" in frontend._summarize_attempt_log(log)
    plain = ({"attempt": 1, "pass": "structure", "outcome": "",
              "diagnostics": [{"code": "E_PARSE_SYNTAX", "collection": "equations", "id": "eq_P", "message": "unbalanced parenthesis"}]},)
    assert "unsupported class" not in frontend._summarize_attempt_log(plain)
