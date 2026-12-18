"""Degrees convert by pi/180, which no double or fraction is: no verdict may rest on the rounding (zero LLM calls).

The factor used to be the fraction 10909893763/625090867556, 2.9e-19 below pi/180, so ``r = theta`` over ``theta`` in
[0, 90] deg "proved" ``r <= 1.5707963267948966`` rad although 90 degrees is pi/2 = 1.57079632679489661923..., which is
larger. The sealed model now keeps ``pi`` by name: a proof holds for every value in its enclosure, and so does every
witness and counterexample, whose point stays in the stated range in the stated unit.
"""
from __future__ import annotations

from fractions import Fraction
import math

import pytest

from hypo_verify.ir.expr_ast import render_expr
from hypo_verify.ir.unit_algebra import build_symbol_unit_map, rewrite_expression_units
from hypo_verify.ir.units import IrrationalScale, parse_unit
from hypo_verify.research.claims import (
    ClaimRecord, ClaimRole, ClaimSet, Relation, SpanRef, check_claim_coverage_and_strength, detect_contradiction,
)
from tests.audit.authored import claim, core, eq, q
from tests.test_edge_case_fixes import _run

TRUE_PI = Fraction("3.1415926535897932384626433832795028841971")  # longer than the brackets under test
TRUE_LN2 = Fraction("0.6931471805599453094172321214581765680755")
HALF_PI = TRUE_PI / 2
BELOW = "1.5707963267948966"  # less than pi/2
ABOVE = "1.5707963267948968"  # more than pi/2


# ------------------------------------------------------------------------------------------------------------------- units
@pytest.mark.parametrize("label,true", [
    ("deg", TRUE_PI / 180), ("deg/s", TRUE_PI / 180), ("deg^2", (TRUE_PI / 180) ** 2), ("J/deg", 180 / TRUE_PI),
    ("nat", 1 / TRUE_LN2), ("sqrt(mm)", None), ("deg^0.5", None),
])
def test_an_irrational_scale_is_bracketed_and_never_rounded(label, true):
    scale = parse_unit(label).scale
    assert isinstance(scale, IrrationalScale)
    lo, hi = scale.bounds()
    assert 0 < lo < hi and hi - lo < lo * Fraction(1, 10**30)
    if true is None:  # a root: its square brackets the radicand
        assert lo**2 < {"sqrt(mm)": Fraction(1, 1000), "deg^0.5": TRUE_PI / 180}[label] * (1 + Fraction(1, 10**30))
    else:
        assert lo < true < hi
    assert math.isclose(float(scale), float(lo), rel_tol=1e-15)


def test_rational_and_cancelling_scales_stay_fractions():
    assert parse_unit("mrad").scale == Fraction(1, 1000)
    assert parse_unit("deg/deg").scale == 1
    assert parse_unit("sqrt(km^2)").scale == 1000


@pytest.mark.parametrize("expression,source,target,rendered", [
    ("a", "deg", "rad", "(((1 / 180) * pi) * a)"),
    ("a", "rad", "deg", "((180 / pi) * a)"),
    ("sin(a)", "deg", "1", "sin((((1 / 180) * pi) * a))"),
])
def test_the_conversion_names_pi(expression, source, target, rendered):
    symbols = build_symbol_unit_map({"a": source, "r": target})
    result = rewrite_expression_units(expression, symbols["r"], symbols)
    assert result.expr is not None and render_expr(result.expr, "sci_text") == rendered


# ---------------------------------------------------------------------------------------------------------------- pipeline
def _verdict(tmp_path, op: str, threshold: str, quantifier: str = "forall_domain", *, result_unit: str = "rad") -> str | None:
    word = {"<=": r"\le", ">=": r"\ge", ">": ">"}[op]
    scope = "some" if quantifier == "exists_domain" else "all"
    quote = rf"Does the angle satisfy $r {word} {threshold}$ (rad) for {scope} $\theta \in [0, 90]$ (deg)"
    prompt = rf"Consider the angle $r = \theta$ ({result_unit}) with $\theta \in [0, 90]$ (deg). " + quote + "?"
    form = core(problem_summary="replay", scientific_domain="MATHEMATICS",
                quantities=[q("theta", "deg", "sweep_param", low="0", high="90", sign="nonnegative"), q("r", result_unit, "observable")],
                equations=[eq("r_def", "algebraic_explicit", "r", "theta")],
                claims=[claim("r", op, threshold, quote, "rad", quantifier=quantifier)])
    certificate = _run(prompt, form, tmp_path).meaningfulness_certificate
    return certificate and certificate.model_dump(mode="json")["epistemic_verdict"]


# ``rad``: the model converts the input. ``deg``: the model stays in degrees and the claimed threshold's unit converts it.
@pytest.mark.parametrize("result_unit", ["rad", "deg"])
def test_a_claim_false_only_by_the_rounding_of_the_degree_is_never_verified(tmp_path, result_unit):
    assert Fraction(BELOW) < HALF_PI
    assert _verdict(tmp_path, "<=", BELOW, result_unit=result_unit) != "VERIFIED_DISCOVERY"


@pytest.mark.parametrize("result_unit", ["rad", "deg"])
@pytest.mark.parametrize("threshold,expected", [
    ("1.6", "VERIFIED_DISCOVERY"),
    (ABOVE, "VERIFIED_DISCOVERY"),
    ("1.5", "VERIFIED_FALSIFICATION"),
])
def test_converted_claims_beyond_the_rounding_still_certify(tmp_path, result_unit, threshold, expected):
    assert _verdict(tmp_path, "<=", threshold, result_unit=result_unit) == expected


@pytest.mark.parametrize("op", [">=", ">"])
def test_no_witness_beyond_the_true_domain_proves_existence(tmp_path, op):
    assert Fraction(ABOVE) > HALF_PI  # no angle up to 90 degrees reaches it
    assert _verdict(tmp_path, op, ABOVE, "exists_domain") != "VERIFIED_DISCOVERY"


def test_a_witness_inside_the_true_domain_still_certifies(tmp_path):
    assert _verdict(tmp_path, ">=", "1.5", "exists_domain") == "VERIFIED_DISCOVERY"


# -------------------------------------------------------------------------------------------------------- claim thresholds
def _record(cid: str, relation: Relation, value: str, unit: str, prompt: str, quote: str,
            modality: str = "CLAIM") -> ClaimRecord:
    start = prompt.index(quote)
    return ClaimRecord(id=cid, role=ClaimRole.HYPOTHESIS, modality=modality, subject="r", symbol="r", relation=relation,
                       value=value, unit=unit,
                       span=SpanRef(start=start, end=start + len(quote), quote=quote))


def _contradiction(first, second):
    prompt = f"r {first[0].value} {first[1]} {first[2]} and r {second[0].value} {second[1]} {second[2]}"
    records = [_record(f"c{i}", op, value, unit, prompt, f"r {op.value} {value} {unit}", "REQUIREMENT")
               for i, (op, value, unit) in enumerate((first, second), 1)]
    return detect_contradiction(ClaimSet(records=records), prompt=prompt)[0]


@pytest.mark.parametrize("first,second", [
    ((Relation.LE, "90", "deg"), (Relation.GE, "1.57079632679489660", "rad")),  # both hold just below pi/2
    ((Relation.GE, "90", "deg"), (Relation.LE, ABOVE, "rad")),
])
def test_compatible_claims_in_degrees_and_radians_are_not_refused(first, second):
    assert _contradiction(first, second) is None


@pytest.mark.parametrize("first,second", [
    ((Relation.GE, "90", "deg"), (Relation.LE, BELOW, "rad")),
    ((Relation.EQ, "90", "deg"), (Relation.LE, "1.5", "rad")),
])
def test_incompatible_claims_in_degrees_and_radians_are_still_refused(first, second):
    assert _contradiction(first, second) is not None


@pytest.mark.parametrize("relation", [Relation.LE, Relation.GE])
def test_a_synthesized_threshold_is_at_least_as_strong_as_the_claim_in_degrees(relation):
    prompt = f"Is r {relation.value} 90 deg?"
    record = _record("c1", relation, "90", "deg", prompt, f"r {relation.value} 90 deg")
    _, synthesized = check_claim_coverage_and_strength(prompt, ClaimSet(records=[record]), [])
    [obligation] = synthesized
    threshold = Fraction(obligation["expression"].split()[-1])
    assert threshold < HALF_PI if relation == Relation.LE else threshold > HALF_PI


@pytest.mark.parametrize("relation,threshold,weakened", [
    (Relation.LE, BELOW, False), (Relation.LE, ABOVE, True), (Relation.GE, BELOW, True), (Relation.GE, ABOVE, False),
])
def test_claim_strength_is_judged_against_the_true_converted_bound(relation, threshold, weakened):
    prompt = f"Is r {relation.value} 90 deg?"
    record = _record("c1", relation, "90", "deg", prompt, f"r {relation.value} 90 deg")
    obligations = [{"id": "o1", "expression": f"r {relation.value} {threshold}", "claim_ids": ["c1"]}]
    diagnostics, _ = check_claim_coverage_and_strength(prompt, ClaimSet(records=[record]), obligations)
    assert any(d["code"] == "CLAIM_WEAKENED" for d in diagnostics) is weakened
