"""Opt-in two-call derive->project protocol: guards, fallback and token accounting (no network)."""
from __future__ import annotations

from hypo_verify.llm.structured import StructuredResult
from hypo_verify.llm.two_call import call_two_call_structured, eligible_stage, two_call_enabled

SCHEMA = {"type": "object"}


class Script:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, **kw):
        self.calls.append((kw["stage"], kw["schema"] is None))
        return self.answers.pop(0)


def R(ok=True, text="", parsed=None, fin="stop", i=10, o=20):
    return StructuredResult(ok=ok, raw_text=text, parsed=parsed, finish_reason=fin, input_tokens=i, output_tokens=o)


def run(script, stage="nl_stage2_core"):
    return call_two_call_structured(stage=stage, messages=[{"role": "user", "content": "q"}], schema=SCHEMA,
                                    provider="p", api_key="k", call=script)


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HYPO_NL_TWO_CALL_THINKING", raising=False)
    monkeypatch.delenv("INVAR_NL_TWO_CALL_THINKING", raising=False)
    assert not two_call_enabled()
    monkeypatch.setenv("HYPO_NL_TWO_CALL_THINKING", "1")
    assert two_call_enabled()


def test_only_primary_and_sample_draws_are_eligible():
    assert eligible_stage("nl_stage2_core") and eligible_stage("nl_stage2_core_sample")
    assert not any(eligible_stage(s) for s in ("nl_stage2_core_reask", "nl_repair_1", "nl_stage1", "nl_stage2_core_derive"))


def test_happy_path_derive_then_project_sums_tokens():
    s = Script([R(text="analysis"), R(parsed={"a": 1}, i=5, o=7)])
    out = run(s)
    assert [c for c in s.calls] == [("nl_stage2_core_derive", True), ("nl_stage2_core_project", False)]
    assert out.parsed == {"a": 1} and out.input_tokens == 15 and out.output_tokens == 27
    assert out.recovery_steps[-1] == "two_call_ok"


def test_truncated_or_empty_derivation_falls_back_to_one_single_call():
    for bad in (R(text="x", fin="length"), R(text="   "), R(ok=False), R(text="x", o=12288)):
        s = Script([bad, R(parsed={"b": 2})])
        out = run(s)
        assert [c[0] for c in s.calls] == ["nl_stage2_core_derive", "nl_stage2_core"]
        assert out.parsed == {"b": 2} and out.recovery_steps[-1].startswith("two_call_fallback:derive_")


def test_failed_projection_falls_back_without_losing_the_answer():
    s = Script([R(text="analysis"), R(ok=False), R(parsed={"c": 3})])
    out = run(s)
    assert [c[0] for c in s.calls] == ["nl_stage2_core_derive", "nl_stage2_core_project", "nl_stage2_core"]
    assert out.parsed == {"c": 3} and out.recovery_steps[-1] == "two_call_fallback:projection"


def test_ineligible_stage_and_freeform_pass_straight_through():
    s = Script([R(parsed={"d": 4})])
    out = run(s, stage="nl_repair_1")
    assert [c[0] for c in s.calls] == ["nl_repair_1"] and out.parsed == {"d": 4}
