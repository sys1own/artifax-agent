"""Advisory claim check for fixed-input models (P1-8, option A2). Zero LLM calls.

The check never changes a verdict or a certificate. Its own soundness is the contract tested here: against exact oracles a true
claim is never REFUTED and a false claim is never HOLDS, and the exact boundary stays UNDECIDED.
"""
from __future__ import annotations

import asyncio
import json
import math
import random
from fractions import Fraction

import pytest

from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.lower_sciir import lower_to_sciir
from hypo_verify.nl.structure import analyze_structure
from hypo_verify.research.epistemic import parse_run_certificate
from hypo_verify.research.fixed_claims import SLACK, collect_claim_check, render_claim_check
from tests.audit.authored import claim, core, eq, q
from tests.test_capability_contract import _core_calls, _result_verdict, _run_result


def _sealed(quantities, equations, op, threshold, lhs="y", archetype=""):
    pr = f"Given the fixed inputs, is y at least {threshold}?"
    c = IntentCore.model_validate(core(scientific_domain="MATHEMATICS", problem_summary="fixed value claim", archetype_hint=archetype,
                                       question_kind="POLAR", quantities=quantities, equations=equations, functionals=[],
                                       claims=[claim(lhs, op, threshold, f"is y at least {threshold}?", "1", quantifier="point_eval",
                                                     time_scope="none")]))
    a = assemble_blueprint(c, user_prompt=pr)
    r = lower_to_sciir(a.blueprint, analyze_structure(a.blueprint, mode="research"), user_prompt=pr)
    assert r.ok, [d.math_explanation for d in r.diagnostics]
    return r.sealed.ir.to_rust_json()


def _check(op, threshold, expr="a * b + 0.5", a="2", b="3"):
    qs = [q("a", "1", "parameter", a), q("b", "1", "parameter", b), q("y", "1", "observable", "")]
    out = collect_claim_check(_sealed(qs, [eq("e", "algebraic_explicit", "y", expr)], op, threshold))
    return out["claims"][0] if out else None


@pytest.mark.parametrize("op, threshold, expected", [
    (">=", "10", "REFUTED"), (">=", "6", "HOLDS"), (">", "6", "HOLDS"), ("<=", "7", "HOLDS"), ("<", "6", "REFUTED"),
    ("<=", "6", "REFUTED"), (">=", "6.5", "UNDECIDED"), ("==", "6.5", "UNDECIDED"), ("==", "7", "REFUTED"),
])
def test_verdicts_against_an_exactly_known_value(op, threshold, expected):
    """y = 2 * 3 + 0.5 = 6.5 exactly; at the exact boundary the check must stay UNDECIDED (never optimistic)."""
    assert _check(op, threshold)["verdict"] == expected


def test_the_enclosure_contains_the_exact_value_and_the_report_says_it_is_not_a_verdict():
    c = _check(">=", "6")
    lo, hi = c["lhs"]
    assert lo <= 6.5 <= hi and hi - lo < 1e-12
    text = render_claim_check({"claims": [c], "provenance": {"method": "m", "trust_boundary": "t", "model_digest": "0" * 64}})
    assert "advisory, not a verdict" in text and "not a verified falsification" in text and "**HOLDS**" in text


def test_an_erf_model_is_enclosed_with_the_true_value_inside():
    c = _check(">=", "0", expr="a * b + normal_cdf(0.1)")  # 6 + Phi(0.1) = 6.539827837277029
    assert c["lhs"][0] <= 6.539827837277029 <= c["lhs"][1]
    assert _check(">", "6.539828", expr="a * b + normal_cdf(0.1)")["verdict"] == "REFUTED"  # 1.6e-7 above the true value
    assert _check(">=", "6.5398", expr="a * b + normal_cdf(0.1)")["verdict"] == "HOLDS"


def test_false_verdict_control_random_exact_models_never_hold_a_false_claim_nor_refute_a_true_one():
    """Rational models with exact Fraction oracles; thresholds sit on both sides of the exact value at random distances."""
    rng = random.Random(20240607)
    seen = {"HOLDS": 0, "REFUTED": 0, "UNDECIDED": 0}
    for _ in range(60):
        a, b, c0 = (Fraction(rng.randint(-40, 40), rng.choice([1, 2, 4, 5, 10])) for _ in range(3))
        gap = Fraction(rng.choice([1, 1000, 1000000]), 1) ** -1 * rng.choice([1, -1]) * rng.choice([1, 25])
        op = rng.choice([">=", ">", "<=", "<"])
        qs = [q("a", "1", "parameter", str(float(a))), q("b", "1", "parameter", str(float(b))), q("c", "1", "parameter", str(float(c0))),
              q("y", "1", "observable", "")]
        # the sealed model holds the doubles of a, b, c and the printed threshold, so judge against that same exact data
        e2 = Fraction(float(a)) * Fraction(float(b)) + Fraction(float(c0)) / 3
        t = f"{float(e2 + gap):.12f}"
        res = collect_claim_check(_sealed(qs, [eq("e", "algebraic_explicit", "y", "a * b + c / 3")], op, t))["claims"][0]
        truth = {">=": e2 >= Fraction(t), ">": e2 > Fraction(t), "<=": e2 <= Fraction(t), "<": e2 < Fraction(t)}[op]
        seen[res["verdict"]] += 1
        assert not (res["verdict"] == "HOLDS" and not truth), (op, t, float(e2))
        assert not (res["verdict"] == "REFUTED" and truth), (op, t, float(e2))
    assert seen["HOLDS"] > 5 and seen["REFUTED"] > 5  # the control is not vacuous


@pytest.mark.parametrize("kind", ["random", "free_parameter", "no_claim", "garbage"])
def test_it_does_not_apply_and_never_raises(kind):
    if kind == "garbage":
        out = collect_claim_check("not json")
        assert out is None or out.get("error")
        return
    if kind == "random":
        # the claim reads only the fixed input `a`; the model also samples `y`, so there is no fixed-input model to enclose
        qs = [q("a", "1", "parameter", "2"), q("y", "1", "observable", "", low="0", high="9")]
        ir = _sealed(qs, [eq("e", "algebraic_explicit", "y", "a + rand_uniform01()")], ">=", "1", archetype="MONTE_CARLO", lhs="a")
    elif kind == "free_parameter":
        qs = [q("a", "1", "sweep_param", "", low="0", high="5"), q("y", "1", "observable", "")]
        ir = _sealed(qs, [eq("e", "algebraic_explicit", "y", "a * 2")], ">=", "1", archetype="PARAM_SWEEP")
    else:
        d = json.loads(_sealed([q("a", "1", "parameter", "2"), q("y", "1", "observable", "")], [eq("e", "algebraic_explicit", "y", "a * 2")], ">=", "1"))
        d["obligations"] = []
        ir = json.dumps(d)
    assert collect_claim_check(ir) is None


def test_the_slack_is_a_documented_conservative_constant():
    assert 0 < SLACK <= 1e-6


# ---------------------------------------------------------------------------------------------------------------------
# through the pipeline: the verdict and the certificate are unchanged, only an advisory section is added
# ---------------------------------------------------------------------------------------------------------------------
def _point_run(threshold: str):
    prompt = f"A gain a = 2 and a factor b = 3 give y = a * b. Is y at least {threshold}?"
    resp = core(scientific_domain="MATHEMATICS", problem_summary="point value claim", archetype_hint="ALGEBRAIC_CLOSURE", question_kind="POLAR",
                quantities=[q("a", "1", "parameter", "2"), q("b", "1", "parameter", "3"), q("y", "1", "observable", "")],
                equations=[eq("e", "algebraic_explicit", "y", "a * b")], functionals=[],
                claims=[claim("y", ">=", threshold, f"Is y at least {threshold}?", "1", quantifier="point_eval", time_scope="none")])
    return asyncio.run(_run_result(prompt, _core_calls(resp)))


def test_a_false_fixed_value_claim_stays_inconclusive_but_is_reported_as_refuted_by_the_enclosure():
    result = _point_run("10")
    assert _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"  # the verdict is untouched
    [c] = result.claim_check["claims"]
    assert c["verdict"] == "REFUTED" and result.claim_check["advisory"] is True
    assert "## Claim check (advisory, not a verdict)" in result.report
    assert result.report.index("Claim check (advisory") > result.report.index("INCONCLUSIVE_UNVERIFIED")
    parse_run_certificate(result.meaningfulness_certificate)  # the certificate and its receipt are intact


def test_a_true_fixed_value_claim_is_refused_as_tautological_and_the_failure_now_says_what_the_enclosure_shows():
    """Unchanged behaviour: a claim entailed by the fixed model is a TAUTOLOGICAL_TARGET planning failure (nothing to falsify).
    The failure now carries the advisory enclosure, so the user learns the claim holds and by how much; it is never a verification."""
    result = _point_run("5")
    assert type(result).__name__ == "ResearchPlanningFailure" and _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"
    text = str(result.meaningfulness_certificate)
    assert "TAUTOLOGICAL_TARGET" in text and "advisory claim check, not a verdict" in text and "HOLDS" in text
    assert "VERIFIED_" not in text.split("advisory claim check")[1]


def test_the_verdict_and_certificate_are_identical_with_and_without_the_check(monkeypatch):
    with_check = _point_run("10")
    monkeypatch.setattr("hypo_verify.research.fixed_claims.collect_claim_check", lambda _ir: None)
    without = _point_run("10")
    assert without.claim_check is None
    assert _result_verdict(with_check) == _result_verdict(without)
    assert with_check.meaningfulness_certificate.blake3_receipt == without.meaningfulness_certificate.blake3_receipt


def test_a_true_claim_on_the_exact_stochastic_resonance_model_reports_its_enclosure_on_the_fidelity_tautology_path():
    """The exact M = 8 model's true claim is refused by the claim-fidelity check (a different TAUTOLOGICAL_TARGET site than y = a * b,
    which the obligation classifier catches). The failure code and verdict are unchanged; the advisory now says it holds and by how much.
    The blueprint-preflight site uses the same helper but is not reached by a fixture here."""
    from tests.nl.test_sum_unroll import _SR_PROMPT, _exact_sr_core

    quote = "increase the single-shot discrimination probability P(C(s2) > C(s1)) by at least +0.50"
    resp = _exact_sr_core(8, [claim("P_hi - P_lo", ">=", "0.50", quote, "1", quantifier="point_eval", time_scope="none")], "POLAR")
    result = asyncio.run(_run_result(_SR_PROMPT, _core_calls(resp)))
    text = str(result.meaningfulness_certificate)
    assert type(result).__name__ == "ResearchPlanningFailure" and _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"
    assert "TAUTOLOGICAL_TARGET" in text and "advisory claim check, not a verdict" in text and "HOLDS" in text
    assert "VERIFIED_" not in text.replace("INCONCLUSIVE_UNVERIFIED", "")
