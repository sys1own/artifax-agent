"""Target-conditioned Stage 2 forms (`nl/target_schemas.py`). Zero LLM calls."""
from __future__ import annotations

import asyncio
import copy
import os
from unittest import mock

import pytest

from hypo_verify.ir.capabilities import get_manifest
from hypo_verify.nl.frontend import run_frontend
from hypo_verify.nl.sample import evaluate_payload, structured_error_digest
from hypo_verify.nl.target_schemas import (
    _c,
    _f,
    _s,
    _sweep_example,
    EXAMPLES,
    FORM_BY_TARGET,
    classify_target,
    form_wire_schema,
    render_stage2_prompt,
    target_form_to_intent_core,
)
from hypo_verify.research import global_opt  # noqa: F401  (registers the certified extremum oracle, as production does)
from tests.nl.core_fixtures import ScriptedCaller, ok, tiny_core
from tests.test_capability_contract import _result_verdict, _run_result

TARGETS = get_manifest().known_target_ids


def _example(target):
    prompt, answer = EXAMPLES[target]
    return prompt, copy.deepcopy(answer)


def test_forms_and_examples_map_one_to_one_onto_the_manifest():
    assert set(FORM_BY_TARGET) == set(EXAMPLES) == set(TARGETS)


@pytest.mark.parametrize("target", TARGETS)
def test_every_example_compiles_against_its_own_prompt(target):
    prompt, answer = _example(target)
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    assert cand.clean, cand.error or [(d.error_code, d.math_explanation) for d in cand.compile.diagnostics]


@pytest.mark.parametrize("target", TARGETS)
def test_the_prompt_shows_one_target_and_is_much_smaller_than_the_full_contract(target):
    text = render_stage2_prompt(target)
    assert f"Target {target}" in text and "CAPABILITY CONTRACT" in text
    assert not any(f"Target {other}" in text for other in TARGETS if other != target)
    assert len(text) // 4 <= 800
    assert form_wire_schema(target)["additionalProperties"] is False


def test_the_form_copies_the_models_claim_and_never_chooses_the_quantifier():
    """A misclassified target must not be able to turn 'for every' into 'there exists' (that could falsify a true claim)."""
    _, answer = _example("PARAM_SWEEP_UNIVERSAL")
    for target in ("PARAM_SWEEP_EXISTENCE", "PARAM_SWEEP_UNIVERSAL"):
        assert FORM_BY_TARGET[target] is FORM_BY_TARGET["PARAM_SWEEP_UNIVERSAL"]
    claim = target_form_to_intent_core(answer).claims[0]
    assert (claim.quantifier, claim.op, claim.rhs, claim.source_quote) == (
        "forall_domain", "<=", "0.8", answer["source_quote"])


def test_a_dash_comparator_and_a_hand_written_pmf_cannot_be_expressed():
    prompt, answer = _example("FIXED_VALUE_CLAIM_CHECK")
    answer["claim"]["op"] = "-"
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    assert cand.compile is None and cand.error_items[0].path == "claim.op"

    prompt, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    answer["estimands"][0]["target"] = "binom_pmf(1, 24, 0.3)"
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    assert cand.compile is None and cand.error_items[0].code == "E_CONTRAST_CLOSED_FORM"

    for missing in ("draws", "derived_counts", "estimands", "contrast_claim"):
        _, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
        del answer[missing]
        assert evaluate_payload(0, "t", answer, prompt=prompt).compile is None, missing


def test_a_deterministic_target_rejects_random_draws():
    prompt, answer = _example("PARAM_SWEEP_EXISTENCE")
    answer["formulas"][0]["expr"] = "a * b * rand_normal01()"
    assert evaluate_payload(0, "t", answer, prompt=prompt).error_items[0].code == "E_FORM_RANDOM"


@pytest.mark.parametrize("prompt,target", [
    ("Does there exist x in [0, 2] with x*x >= 1?", "PARAM_SWEEP_EXISTENCE"),
    ("For every x in [0, 2], x^2 <= 5.", "PARAM_SWEEP_UNIVERSAL"),
    ("dC/dt = -k*C, C(0) = 8. Claim: C stays at least 1 for all t in [0, 6] h.", "ODE_TRAJECTORY_CLAIM"),
    ("dC/dt = -k*C, C(0) = 8. For every k in [0.1, 0.2], C at t = 6 is at least 1.", "ODE_PARAM_THRESHOLD"),
    ("Locate the drive u in [0, 2] at which the branch stops existing.", "FIXED_POINT_BOUNDARY"),
    ("Compute y = x^2 for x = 3", "COMPUTE_ONLY"),
    ("Target: FIXED_VALUE_CLAIM_CHECK\nanything", "FIXED_VALUE_CLAIM_CHECK"),
    ("A(t) is initialised at 8 and stays above 4 for all t in [0, 60] s.", None),
    ("Is the climate getting worse?", None),
])
def test_classification_is_conservative(prompt, target):
    assert classify_target(prompt) == target
    assert classify_target(prompt, "COMPUTE_ONLY") == "COMPUTE_ONLY"  # an explicit match wins


def _run_core(prompt, script, **kw):
    caller = ScriptedCaller(script)
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3"}):
        fe = asyncio.run(run_frontend(prompt, mode="research", llm_caller=caller, skip_stage1=True, **kw))
    return fe, caller


def test_outside_form_falls_back_to_the_full_contract():
    from tests.nl.core_fixtures import TINY_PROMPT

    outside = {"schema_version": "invar.form.ode.v1", "verdict": "OUTSIDE_FORM", "note": "needs conservation pools"}
    fe, caller = _run_core(TINY_PROMPT, {"nl_stage2_core": [ok(outside), ok(tiny_core())]},
                           matched_target_id="ODE_TRAJECTORY_CLAIM")
    assert fe.ok and fe.early_verdict is None
    assert caller.calls == ["nl_stage2_core", "nl_stage2_core"]  # one form draw, then one full-contract draw


def test_a_form_refusal_stays_a_refusal():
    refusal = {"schema_version": "invar.form.compute.v1", "verdict": "REFUSED_UNSUITABLE", "note": "not a model"}
    fe, _ = _run_core("Compute the meaning of 3 things", {"nl_stage2_core": [ok(refusal)]}, matched_target_id="COMPUTE_ONLY")
    assert fe.early_verdict == "REFUSED_UNSUITABLE"


def test_the_re_ask_carries_a_structured_digest_and_the_schema_name():
    prompt, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    bad = copy.deepcopy(answer)
    bad["contrast_claim"]["op"] = "-"
    seen: list[str] = []

    class Recorder(ScriptedCaller):
        async def __call__(self, stage, messages, schema):
            seen.append(messages[-1]["content"])
            return await super().__call__(stage, messages, schema)

    caller = Recorder({"nl_stage2_core_reask": [ok(answer)], "nl_stage2_core": [ok(bad), ok(bad), ok(bad)]})
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
        fe = asyncio.run(run_frontend(prompt, mode="research", llm_caller=caller, skip_stage1=True,
                                      matched_target_id="MONTE_CARLO_PROBABILITY_CONTRAST"))
    assert fe.ok, fe.failure_summary()
    reask = seen[-1]
    assert "E_SCHEMA at contrast_claim.op" in reask and "invar.form.mc_contrast.v1" in reask
    assert "Names you declared" in reask and "C_a" in reask


def test_the_digest_is_bounded_without_cutting_a_line_in_half():
    prompt, answer = _example("FIXED_VALUE_CLAIM_CHECK")
    for row in answer["parameters"]:
        row["sign"] = "x" * 500
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    digest = structured_error_digest([cand], limit=400)
    assert digest.startswith("- E_SCHEMA at parameters.0.sign") and len(digest) <= 400


# ------------------------------------------------------------------ end to end: the forms reach the engine's verdicts

def _verdict(target, mutate):
    prompt, answer = _example(target)
    prompt = mutate(prompt, answer)
    calls = [{"stage": "nl_stage2_core", "ok": True, "parsed": answer}]
    calls.insert(0, {"stage": "nl_stage1", "ok": True, "raw_text": f"## 6. Feasibility\nMatched target: {target}\n"})
    return _result_verdict(asyncio.run(_run_result(prompt, calls)))


def _threshold(old, new):
    def mutate(prompt, answer):
        answer["source_quote"] = answer["source_quote"].replace(old, new)
        for row in answer["conditions"]:
            if row["rhs"] == old:
                row["rhs"] = new
        return prompt.replace(old, new)
    return mutate


@pytest.mark.parametrize("target,old,false_value", [
    ("PARAM_SWEEP_UNIVERSAL", "0.8", "0.5"),
    ("PARAM_SWEEP_GLOBAL_EXTREMUM", "0.9", "0.99"),
    ("ODE_TRAJECTORY_CLAIM", "295", "320"),
    ("ODE_PARAM_THRESHOLD", "300", "320"),
])
def test_a_false_claim_written_in_a_form_is_falsified_and_the_true_one_is_not(target, old, false_value):
    if target == "PARAM_SWEEP_GLOBAL_EXTREMUM":
        def mutate(prompt, answer):
            answer["source_quote"] = answer["source_quote"].replace("0.9 *", f"{false_value} *")
            answer["conditions"][1]["rhs"] = f"{false_value} * g_max"
            return prompt.replace("0.9 *", f"{false_value} *")
    else:
        mutate = _threshold(old, false_value)
    assert _verdict(target, mutate) == "VERIFIED_FALSIFICATION"
    assert _verdict(target, lambda prompt, answer: prompt) != "VERIFIED_FALSIFICATION"


def test_a_false_existence_claim_in_a_form_is_falsified_and_the_true_one_is_not():
    assert _verdict("PARAM_SWEEP_EXISTENCE", _threshold("9", "13")) == "VERIFIED_FALSIFICATION"
    assert _verdict("PARAM_SWEEP_EXISTENCE", lambda prompt, answer: prompt) != "VERIFIED_FALSIFICATION"


def test_a_stage1_guess_only_confirms_what_the_wording_says():
    existence = "Does there exist x in [1, 2] with x^2 >= 3?"
    assert classify_target(existence, suggested="PARAM_SWEEP_EXISTENCE") == "PARAM_SWEEP_EXISTENCE"
    assert classify_target(existence, suggested="ODE_TRAJECTORY_CLAIM") is None  # disagreement: full IntentCore
    assert classify_target("Is halving the potential enough to stop synthesis?", suggested="FIXED_POINT_BOUNDARY") is None
    assert classify_target(existence, "COMPUTE_ONLY", suggested="ODE_TRAJECTORY_CLAIM") == "COMPUTE_ONLY"  # caller wins


def test_thresholds_in_different_units_leave_the_form_instead_of_guessing_a_unit():
    form = _sweep_example("exists_domain", [_s("L", "cm", "1", "4"), _s("W", "cm", "1", "3")],
                          [_f("A", "cm^2", "L * W"), _f("P", "cm", "2 * (L + W)")],
                          [_c("A", ">=", "6"), _c("P", "<=", "12")], "Does there exist a plate with A >= 6 and P <= 12",
                          [], [], "cm^2")
    cand = evaluate_payload(0, "t", form, prompt="irrelevant")
    assert cand.outside_form and "different units" in cand.error


@pytest.mark.parametrize("target,level", [("C_a > C_b", "0"), ("C_b < C_a", "0"), ("C_a", "C_b")])
def test_an_event_written_as_a_comparison_lifts_to_the_same_difference(target, level):
    _, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    answer["estimands"][0].update(target=target, level=level)
    functional = target_form_to_intent_core(answer).functionals[0]
    assert (functional.target, functional.level) == ("(C_a) - (C_b)", "0")


@pytest.mark.parametrize("target,level", [("C_a > C_b", "1"), ("C_a >= C_b", "0"), ("C_a > 1 and C_b > 1", "0")])
def test_only_exact_event_identities_are_rewritten(target, level):
    _, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    answer["estimands"][0].update(target=target, level=level)
    assert target_form_to_intent_core(answer).functionals[0].target == target


def test_an_event_quote_that_is_not_in_the_prompt_is_dropped_and_recorded():
    prompt, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    answer["estimands"][0]["event_quote"] = "the chance that the first count is large"
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    assert cand.clean, cand.error or cand.compile.diagnostics
    assert cand.recovery_steps == ("dropped_unquoted_event:P_a",)


def test_a_quoted_event_is_kept_and_the_claim_quote_is_never_dropped():
    prompt, answer = _example("MONTE_CARLO_PROBABILITY_CONTRAST")
    verbatim = prompt.split(".")[0]
    answer["estimands"][0]["event_quote"] = verbatim
    core = target_form_to_intent_core(answer, prompt=prompt)
    assert [c.source_quote for c in core.claims if c.name == "event_P_a"] == [verbatim]
    answer["contrast_claim"]["source_quote"] = "a paraphrase of the claim"
    cand = evaluate_payload(0, "t", answer, prompt=prompt)
    assert not cand.clean and "E_PREDICATE_DRIFT" in {d.error_code for d in cand.compile.diagnostics}

