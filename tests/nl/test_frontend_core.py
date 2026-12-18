"""M1/M2 integration: `run_frontend` in minimal-core mode with scripted callers (zero LLM tokens)."""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.nl import run_frontend
from hypo_verify.nl.frontend_core import stage2_mode
from hypo_verify.nl.repair2 import EditScript, EditWire
from tests.fixtures.nl.golden_blueprints import ALL
from tests.nl.core_fixtures import TINY_PROMPT, ScriptedCaller, bad, broken_core, ok, tiny_core


def _run(caller, prompt=TINY_PROMPT):
    return asyncio.run(run_frontend(prompt, mode="research", llm_caller=caller))


def _rewrite_script(rhs: str):
    w = EditWire(operation="RewriteEquation", target_id="eq_decay", unit="", role="", value_expr="", domain_low="",
                 domain_high="", new_lhs="", new_rhs=rhs, new_guard="", functional_op="", functional_target="",
                 window_low="", window_high="", form="", rationale="fix the name")
    return ok(EditScript(schema_version="invar.edit_script.v1", edits=[w], residual_clarification=[]).model_dump())


@pytest.fixture(autouse=True)
def _core_mode(monkeypatch):
    monkeypatch.setenv("HYPO_NL_STAGE2", "core")
    monkeypatch.setenv("HYPO_NL_SAMPLE_N", "3")


def test_core_is_the_default_and_legacy_stays_selectable(monkeypatch) -> None:
    monkeypatch.delenv("HYPO_NL_STAGE2", raising=False)
    assert stage2_mode() == "core"
    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")
    assert stage2_mode() == "legacy"
    caller = ScriptedCaller({"nl_stage1": [ok(text="derivation")], "nl_stage2": [ok(ALL["trace1"][2])]})
    fe = asyncio.run(run_frontend(ALL["trace1"][1], mode="research", llm_caller=caller))
    assert fe.ok and caller.calls == ["nl_stage1", "nl_stage2"] and fe.telemetry == {}


def test_clean_first_draw_seals_with_one_stage2_call_and_full_telemetry() -> None:
    caller = ScriptedCaller({"nl_stage1": [ok(text="derivation", inp=30, out=20)], "nl_stage2_core": [ok(tiny_core())]})
    fe = _run(caller)
    assert fe.ok and fe.early_verdict is None and fe.compile_result.sealed_sciir is not None
    assert caller.calls == ["nl_stage1", "nl_stage2_core"] and fe.compile_repair_count == 0
    t = fe.telemetry
    assert t["draws"] == 1 and t["early_exit"] is True and t["input_tokens"] == 130 and t["output_tokens"] == 70
    assert fe.to_report_dict()["telemetry"]["draws"] == 1


def test_broken_draws_are_repaired_by_one_typed_edit() -> None:
    caller = ScriptedCaller({
        "nl_stage1": [ok(text="d")],
        "nl_stage2_core": [ok(broken_core())],
        "nl_stage2_core_sample": [ok(broken_core()), ok(broken_core())],
        "nl_repair": [_rewrite_script("-k_rate * q")],
    })
    fe = _run(caller)
    assert fe.ok and fe.compile_result.sealed_sciir is not None
    assert fe.compile_repair_count == 1 and caller.calls.count("nl_repair_1") == 1
    assert fe.telemetry["draws"] == 3 and fe.telemetry["repair_llm_calls"] == 1


def test_unrepairable_prompt_fails_closed_with_typed_trace() -> None:
    caller = ScriptedCaller({
        "nl_stage1": [ok(text="d")], "nl_stage2_core": [ok(broken_core())],
        "nl_stage2_core_sample": [ok(broken_core()), ok(broken_core())],
        "nl_repair": [bad("INVALID_VALUE_JSON"), bad("PATCH_SCHEMA_INVALID")],
    })
    fe = _run(caller)
    assert not fe.ok and fe.halt_reason == "MAX_REPAIRS_REACHED"
    assert fe.reason_code.value == "NL_FRONTEND_UNRESOLVED"
    assert "E_UNDEFINED_SYMBOL" in fe.failure_summary()


def test_garbage_stage2_gets_one_reask_then_schema_failure() -> None:
    caller = ScriptedCaller({"nl_stage1": [ok(text="d")], "nl_stage2_core": [bad("not json")],
                             "nl_stage2_core_sample": [bad("not json"), bad("not json")],
                             "nl_stage2_core_reask": [bad("still not json")]})
    fe = _run(caller)
    assert not fe.ok and fe.reason_code.value == "NL_SCHEMA_UNRECOVERABLE"
    assert caller.calls[-1] == "nl_stage2_core_reask"


def test_model_refusal_short_circuits_without_resampling() -> None:
    refused = tiny_core(feasibility_verdict="REFUSED_IMPOSSIBLE", equations=[], functionals=[], claims=[], quantities=[],
                        problem_summary="not formalisable", independent_var="", horizon_low="", horizon_high="")
    caller = ScriptedCaller({"nl_stage1": [ok(text="d")], "nl_stage2_core": [ok(refused)]})
    fe = _run(caller)
    assert fe.ok and fe.early_verdict == "REFUSED_IMPOSSIBLE" and "nl_stage2_core_sample" not in caller.calls
