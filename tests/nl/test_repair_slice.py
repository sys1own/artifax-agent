"""The repair call sees every valid id, unknown targets never reach the model, and each attempt logs its diagnostics."""
from __future__ import annotations

import asyncio
import json
import os
from unittest import mock

from hypo_verify.nl.frontend import run_frontend
from hypo_verify.nl.repair2 import RewriteEquation, SetDomain, _slice_context, resolve_edit_targets
from hypo_verify.nl.sample import evaluate_payload
from tests.nl.core_fixtures import TINY_PROMPT, ScriptedCaller, broken_core, ok, q, tiny_core


def _failed(core):
    cand = evaluate_payload(0, "t", core, prompt=TINY_PROMPT)
    assert cand.compile is not None and not cand.compile.ok
    return cand


def test_the_slice_lists_every_equation_id_when_no_diagnostic_names_an_equation():
    """Root cause of the live `unknown equation 'eq_y'` rejections: a claim-level failure left `equations` empty."""
    core = tiny_core()
    core["claims"][0]["source_quote"] = "not in the prompt"
    cand = _failed(core)
    ctx = json.loads(_slice_context(cand.blueprint, cand.compile))
    assert ctx["valid_ids"]["equations"] == ["eq_decay"] and [e["id"] for e in ctx["equations"]] == ["eq_decay"]


def test_a_large_model_is_trimmed_by_rows_and_keeps_the_ids():
    """The second cause: the slice was cut at 2400 characters mid-JSON, after the symbols and before the equations."""
    core = tiny_core()
    core["quantities"] += [q(f"spare_parameter_{i}", "1", "parameter", str(i + 3)) for i in range(40)]
    core["claims"][0]["source_quote"] = "not in the prompt"
    cand = _failed(core)
    text = _slice_context(cand.blueprint, cand.compile)
    ctx = json.loads(text)
    assert len(text) <= 4000 and ctx["valid_ids"]["equations"] == ["eq_decay"] and ctx["equations"]


def test_only_an_unambiguous_alias_is_mapped_and_everything_else_is_refused_with_the_valid_ids():
    bp = _failed(broken_core()).blueprint
    for guess in ("decay", "eq_q"):  # the omitted prefix; the equation that defines q
        edits, notes, dropped = resolve_edit_targets(bp, [RewriteEquation(target_id=guess, new_rhs="1")])
        assert [e.target_id for e in edits] == ["eq_decay"] and notes == [f"target_alias:{guess}->eq_decay"] and not dropped
    for guess in ("eq_prob", "eq_contrast", "eq_z_score"):
        edits, _, dropped = resolve_edit_targets(bp, [RewriteEquation(target_id=guess, new_rhs="1")])
        assert not edits and "valid equation ids: eq_decay" in dropped[0]
    edits, notes, _ = resolve_edit_targets(bp, [SetDomain(symbol="K_rate", domain_low="0")])
    assert edits[0].symbol == "k_rate" and notes


def _script(target):
    edit = dict(operation="RewriteEquation", target_id=target, unit="", role="", value_expr="", domain_low="",
                domain_high="", new_lhs="", new_rhs="-k_rate * q", new_guard="", functional_op="", functional_target="",
                window_low="", window_high="", form="", rationale="r")
    return ok({"schema_version": "invar.edit_script.v1", "edits": [edit], "residual_clarification": []})


def test_the_second_round_is_told_the_valid_ids_and_each_attempt_keeps_its_diagnostics():
    seen: list[str] = []

    class Recorder(ScriptedCaller):
        async def __call__(self, stage, messages, schema):
            if stage.startswith("nl_repair"):
                seen.append(messages[-1]["content"])
            return await super().__call__(stage, messages, schema)

    caller = Recorder({"nl_stage2_core": [ok(broken_core())], "nl_repair": [_script("eq_prob"), _script("eq_prob")]})
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "1"}):
        fe = asyncio.run(run_frontend(TINY_PROMPT, mode="research", llm_caller=caller, skip_stage1=True))
    assert not fe.ok and len(seen) == 2
    assert "unknown equation 'eq_prob'" in seen[1] and "eq_decay" in seen[1]
    summary = fe.failure_summary()
    assert "no diagnostics" not in summary and "[repair2-tier1]: E_UNDEFINED_SYMBOL@equations:eq_decay" in summary
    assert all(entry["diagnostics"] for entry in fe.attempt_log)
