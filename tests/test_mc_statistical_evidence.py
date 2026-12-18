"""Advisory statistical evidence on a sealed Monte Carlo run (P1-7, option A). Zero LLM calls.

The evidence is attached to the result and the report AFTER the verdict and the certificate are final. It must never change
either: the verdict stays what the 8-gate engine decided (a computation with no claim), whatever the statistical statement is.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from hypo_verify.research.epistemic import parse_run_certificate
from hypo_verify.research.mc_replicates import collect_statistical_evidence, plan_from_blueprint, render_statistical_evidence
from tests.audit.authored import claim, core, eq, fn, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result

QUOTE = "Does the readout probability rise by at least 0.50?"
TRUE_DIFF = 0.63671875 - 0.0050  # P(Bin(8,.5) > 3) - P(Bin(8,.1) > 3), exact to ~1e-4


def _response(delta: str, *, op: str = ">="):
    quantities = [q("X", "1", "observable", "", low="0", high="8"), q("Y", "1", "observable", "", low="0", high="8")]
    equations = [eq("x", "algebraic_explicit", "X", "rand_binomial(8, 0.5, 1)"), eq("y", "algebraic_explicit", "Y", "rand_binomial(8, 0.1, 2)")]
    functionals = [dict(fn("Pa", "prob_exceed", "X"), level="3"), dict(fn("Pb", "prob_exceed", "Y"), level="3")]
    return core(scientific_domain="ENGINEERING_CTRL", problem_summary="two binomial arms probability contrast",
                archetype_hint="MONTE_CARLO", quantities=quantities, equations=equations, functionals=functionals, question_kind="POLAR",
                claims=[claim("Pa - Pb", op, delta, f"Is the difference at least {delta}?" if op == ">=" else QUOTE, "1",
                              quantifier="point_eval", time_scope="none")])


def _run(delta: str, op: str = ">="):
    quote = f"Is the difference at least {delta}?" if op == ">=" else QUOTE
    return asyncio.run(_run_result(quote, _core_calls(_response(delta, op=op))))


@pytest.mark.parametrize("delta, verdict", [("0.5", "SUPPORTED"), ("0.7", "REFUTED")])
def test_the_evidence_states_the_certified_result_and_never_touches_the_verdict(delta, verdict):
    result = _run(delta)
    assert type(result).__name__ == "ResearchRunState"
    assert _result_verdict(result) == "COMPUTED_NO_CLAIM"  # unchanged: no gate consumed the statistical result
    assert result.status == "COMPUTED_NO_CLAIM"
    parse_run_certificate(result.meaningfulness_certificate)  # the certificate and its receipt are intact
    evidence = result.statistical_evidence
    assert evidence["advisory"] is True and evidence["schema"] == "invar.mc_statistical_evidence.v1"
    [claim_ev] = evidence["claims"]
    assert claim_ev["verdict"] == verdict
    lo, hi = claim_ev["interval"]
    assert lo <= TRUE_DIFF <= hi  # the certified interval encloses the exact difference
    assert claim_ev["provenance"]["engine"] == "native-sciir-mc" and len(claim_ev["provenance"]["model_digest"]) == 64


def test_the_report_labels_the_section_as_advisory_and_not_a_verdict():
    result = _run("0.5")
    assert "## Statistical evidence (advisory, not a verdict)" in result.report
    assert "NOT an epistemic verdict" in result.report and "Clopper-Pearson" in result.report
    assert "Pa - Pb >= 1/2" in result.report and "SUPPORTED" in result.report
    assert result.report.index("Statistical evidence (advisory") > result.report.index("COMPUTED_NO_CLAIM")  # after the verdict section
    assert "VERIFIED_" not in result.report.split("Statistical evidence (advisory")[1]


def test_a_claim_at_the_boundary_is_reported_undecided_not_guessed():
    result = _run("0.6317")  # within the Monte Carlo resolution of the true difference at every scheduled look
    assert result.statistical_evidence["claims"][0]["verdict"] == "UNDECIDED"
    assert _result_verdict(result) == "COMPUTED_NO_CLAIM"


def test_a_model_without_probability_estimands_carries_no_evidence():
    quantities = [q("X", "1", "observable", "", low="0", high="8")]
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="a single binomial count", archetype_hint="MONTE_CARLO",
                quantities=quantities, equations=[eq("x", "algebraic_explicit", "X", "rand_binomial(8, 0.5, 1)")],
                claims=[claim("X", ">=", "0", "The count X is at least 0", "1", quantifier="point_eval", time_scope="none")])
    result = asyncio.run(_run_result("The count X is at least 0", _core_calls(resp)))
    assert getattr(result, "statistical_evidence", None) is None
    assert "Statistical evidence (advisory" not in (result.report or "")


def test_extraction_failures_are_reported_as_advisory_errors_never_raised():
    blueprint = {"symbols": [{"name": "IND_Pa"}, {"name": "IND_Pb"}],
                 "intent_items": [{"id": "c1", "role": "HYPOTHESIS_CLAIM", "predicate_expr": "IND_Pa * IND_Pb >= 0.1"}]}
    out = collect_statistical_evidence("{}", blueprint)
    assert out["error"].startswith("E_CONTRAST_FORM") and out["claims"] == []
    assert "unavailable" in render_statistical_evidence(out)
    no_claim = {"symbols": [{"name": "IND_Pa"}], "intent_items": []}
    assert collect_statistical_evidence("{}", no_claim)["error"] == "NO_PROBABILITY_CLAIM"
    assert collect_statistical_evidence("{}", {"symbols": [], "intent_items": []}) is None
    assert plan_from_blueprint({"symbols": [], "intent_items": []}) is None
    assert render_statistical_evidence(None) == ""


@pytest.mark.parametrize("threshold_text", ["0.5", "0.50", "0.500"])
def test_planning_does_not_depend_on_how_the_threshold_is_written(threshold_text):
    """A probability claim used to become a gated target only when the prompt spelled the number exactly as the model did; it must
    be a statistical claim either way, with no deterministic obligation and no NONTRIVIALITY_UNDECIDED planning failure."""
    quote = f"Does the probability rise by at least {threshold_text}?"
    resp = _response("0.5")
    resp["claims"][0]["source_quote"] = quote
    result = asyncio.run(_run_result(quote, _core_calls(resp)))
    assert type(result).__name__ == "ResearchRunState" and _result_verdict(result) == "COMPUTED_NO_CLAIM"
    assert result.statistical_evidence["claims"][0]["verdict"] == "SUPPORTED"
    assert not any("IND_" in o.expression for o in result.ihcg.obligations)  # no per-draw obligation over a probability


def test_a_claim_mixing_a_probability_with_a_per_draw_quantity_is_refused_at_assembly():
    from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
    from hypo_verify.nl.core_schema import IntentCore

    resp = _response("0.5")
    resp["claims"][0]["lhs"] = "Pa - X"
    with pytest.raises(AssemblyError, match="E_CONTRAST_MIXED|E_CONTRAST_FORM"):
        assemble_blueprint(IntentCore.model_validate(resp))


def test_the_report_carries_the_advisory_section_and_the_certificate_is_still_valid():
    result = _run("0.5")
    assert "## Statistical evidence (advisory, not a verdict)" in result.report
    cert = parse_run_certificate(result.meaningfulness_certificate)
    assert cert.schema_version == "computation_no_claim.v1" and result.epistemic_verdict == "COMPUTED_NO_CLAIM"
    assert json.dumps(result.statistical_evidence, allow_nan=False)  # JSON-clean for the API payload


# ---------------------------------------------------------------------------------------------------------------------
# the 16-comparator stochastic-resonance model (a count of identical comparators is ONE Binomial draw), with analytic truth
# ---------------------------------------------------------------------------------------------------------------------
SR_PROMPT = ("An array of M = 16 identical 1-bit threshold comparators with hard threshold 0.50 V measures two sub-threshold DC "
             "signals, s1 = 0.25 V and s2 = 0.40 V. Does increasing per-sensor RMS noise tenfold from 0.02 V to 0.20 V increase the "
             "single-shot discrimination probability P(C(s2) > C(s1)) by at least +0.50?")
SR_QUOTE = "increase the single-shot discrimination probability P(C(s2) > C(s1)) by at least +0.50"


def _phi(x: float) -> float:
    import math

    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _exact_discrimination(sigma: float) -> float:
    """Exact P(C2 > C1) for two independent Binomial(16, p) counts, p = P(s + noise > 0.50) = Phi((s - 0.50) / sigma)."""
    import math

    def pmf(p: float) -> list[float]:
        return [math.comb(16, k) * p**k * (1 - p) ** (16 - k) for k in range(17)]

    a, b = pmf(_phi((0.25 - 0.5) / sigma)), pmf(_phi((0.40 - 0.5) / sigma))
    return sum(b[k2] * a[k1] for k2 in range(17) for k1 in range(k2))


def _sr_response():
    def count(name: str, s: float, sigma: float):
        return q(name, "1", "random_var", "", low="0", high="16", dist=f"Binomial(16, normal_cdf(({s} - 0.5) / {sigma}))")

    quantities = [count("C1_lo", 0.25, 0.02), count("C2_lo", 0.40, 0.02), count("C1_hi", 0.25, 0.20), count("C2_hi", 0.40, 0.20)]
    functionals = [dict(fn("P_lo", "prob_exceed", "C2_lo - C1_lo"), level="0"), dict(fn("P_hi", "prob_exceed", "C2_hi - C1_hi"), level="0")]
    return core(scientific_domain="ENGINEERING_CTRL", problem_summary="stochastic resonance of a 16-comparator threshold array",
                archetype_hint="MONTE_CARLO", question_kind="POLAR", quantities=quantities, equations=[], functionals=functionals,
                claims=[claim("P_hi - P_lo", ">=", "0.50", SR_QUOTE, "1", quantifier="point_eval", time_scope="none")])


def test_the_stochastic_resonance_model_gets_a_certified_interval_around_the_analytic_gain():
    truth = _exact_discrimination(0.20) - _exact_discrimination(0.02)
    # Exact convolution gives P_hi = 0.8942 (the prompt's hand estimate "approximately 0.891" is 0.3% low); P_lo is about 4.6e-6.
    assert _exact_discrimination(0.20) == pytest.approx(0.8942, abs=5e-4) and _exact_discrimination(0.02) < 1e-5
    result = asyncio.run(_run_result(SR_PROMPT, _core_calls(_sr_response())))
    assert type(result).__name__ == "ResearchRunState" and _result_verdict(result) == "COMPUTED_NO_CLAIM"
    [ev] = result.statistical_evidence["claims"]
    assert ev["verdict"] == "SUPPORTED" and ev["interval"][0] <= truth <= ev["interval"][1]
    assert ev["interval"][0] >= 0.5  # the whole certified interval clears the +0.50 threshold
    assert "VERIFIED_" not in result.report.split("Statistical evidence (advisory")[1]


def test_the_advisory_target_is_matched_and_never_listed_as_certified():
    from hypo_verify.ir.capabilities import (ADVISORY_TARGETS, get_manifest, infer_target_id, manifest_to_public_dict,
                                             render_manifest_for_prompt)

    manifest = get_manifest()
    advisory_id = ADVISORY_TARGETS[0].target_id
    assert advisory_id in manifest.advisory_ids and advisory_id not in manifest.target_ids  # not a certified target
    assert advisory_id in manifest.known_target_ids
    assert infer_target_id(archetype="MONTE_CARLO", has_claim=True, has_statistical_claim=True) == advisory_id
    assert infer_target_id(archetype="MONTE_CARLO", has_claim=True) is None  # a per-draw claim matches nothing
    public = manifest_to_public_dict()
    assert public["advisory_targets"][0]["certified_verdict_possible"] is False and advisory_id not in public["available_target_ids"]
    for mode in ("planner", "feasibility", "compiler"):
        text = render_manifest_for_prompt(mode)
        assert advisory_id in text and ("not a verified verdict" in text or "no verified verdict" in text), mode
        if mode != "compiler":
            assert "ACCEPTED" in text and "do NOT refuse" in text  # a live planner refused the target because it read "never a verdict" as unusable
    for mode in ("planner", "feasibility"):  # a live planner asked for clarification when the contrast form was not spelled out
        text = render_manifest_for_prompt(mode)
        assert "P_a - P_b >= d" in text and "contrast across settings" in text and "independent" in text, mode
    assert "prob_exceed" in public["functional_ops"]["advisory"] and "prob_exceed" not in public["functional_ops"]["unsupported"]


def test_the_compiled_model_reports_the_advisory_target_on_its_feasibility_result():
    from hypo_verify.research.nl_plan import _advisory_notes

    assert "never a verified verdict" in _advisory_notes("MONTE_CARLO_PROBABILITY_CONTRAST")[0]
    assert _advisory_notes("PARAM_SWEEP_EXISTENCE") == () and _advisory_notes(None) == ()


def test_a_stage1_answer_naming_the_advisory_target_is_accepted():
    from hypo_verify.nl.frontend import _parse_stage1_capability

    md = "## 6. Feasibility\nOPTIMAL_DIRECT. A probability contrast.\nMatched target: MONTE_CARLO_PROBABILITY_CONTRAST\nUnsupported class: NONE\n"
    assert _parse_stage1_capability(md) == (None, None, "MONTE_CARLO_PROBABILITY_CONTRAST")


# a prompt that DEFINES the probability's event with a comparator (the original stochastic-resonance prompt does): the anti-gaming
# gate must see that clause covered, by binding it as a DEFINITIONAL_IDENTITY (never by loosening the gate)
SR_EVENT_SENTENCE = "A trial correctly discriminates s2 > s1 if C(s2) > C(s1)."
SR_PROMPT_WITH_EVENT = SR_PROMPT.replace("Does increasing", SR_EVENT_SENTENCE + " Does increasing")


def _sr_response_with_event(definitional: bool):
    base = _sr_response()
    if definitional:
        base["claims"] = [dict(claim("C2_hi - C1_hi", ">", "0", SR_EVENT_SENTENCE, "1", quantifier="point_eval", time_scope="none",
                                     role="DEFINITIONAL_IDENTITY"), name="event_def"), *base["claims"]]
    return base


def test_an_event_definition_sentence_is_covered_only_when_bound_as_a_definitional_identity():
    unbound = asyncio.run(_run_result(SR_PROMPT_WITH_EVENT, _core_calls(_sr_response_with_event(False))))
    assert type(unbound).__name__ == "ResearchPlanningFailure" and "E_GAMED_CLAIM_DEMOTION" in str(unbound.meaningfulness_certificate)
    bound = asyncio.run(_run_result(SR_PROMPT_WITH_EVENT, _core_calls(_sr_response_with_event(True))))
    assert type(bound).__name__ == "ResearchRunState" and _result_verdict(bound) == "COMPUTED_NO_CLAIM"
    [ev] = bound.statistical_evidence["claims"]
    assert ev["verdict"] == "SUPPORTED"
