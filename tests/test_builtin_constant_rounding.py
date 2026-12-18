"""``pi`` and ``e`` are stored as doubles, which are not the constants: no proof may rest on the rounding (zero LLM calls).

The double nearest pi lies 1.2e-16 below it and prints as ``3.141592653589793``, so read as an exact decimal it "proved"
``pi * tau <= 3.141592653589793`` over ``tau`` in [0.5, 1] and refuted the claim's true negation. Every prover must treat a
built-in constant as an unknown inside an enclosure of its true value, while claims with a real margin keep certifying.
"""
from __future__ import annotations

from fractions import Fraction
import json
import math

import pytest

from hypo_verify import _native
from hypo_verify.research import meaningfulness as m
from tests.audit.authored import claim, core, eq, q
from tests.test_edge_case_fixes import _run

TRUE_PI = Fraction("3.14159265358979323846264338327950288")
TRUE_E = Fraction("2.71828182845904523536028747135266250")
CONSTANTS = [(math.pi, TRUE_PI), (math.e, TRUE_E), (-math.pi, -TRUE_PI)]


# ----------------------------------------------------------------------------------------------------------------- provers
@pytest.mark.parametrize("value,true", CONSTANTS)
def test_both_interval_evaluators_enclose_the_true_constant(value, true):
    native = _native.evaluate_interval_f64(json.dumps({"kind": "literal", "value": value}), {})
    python = m._iv(m._parse(repr(value)), {})
    for lo, hi in (native, (python.lo, python.hi)):
        assert Fraction(lo) < true < Fraction(hi)


def test_an_ordinary_literal_stays_a_point():
    assert tuple(_native.evaluate_interval_f64(json.dumps({"kind": "literal", "value": 3.14159}), {})) == (3.14159, 3.14159)


def test_a_built_in_constant_is_not_an_exact_rational():
    assert m._fraction(m._parse(repr(math.pi))) is None and m._fraction(m._parse(repr(math.e))) is None
    assert m._fraction(m._parse("3.14159")) == Fraction("3.14159")


BOX = {"x": (0.5, 1.0)}


@pytest.mark.parametrize("query", [
    "pi * x > 3.141592653589793",                      # satisfiable at x = 1
    "pi * x - 3 > 0.14159265358979312",                # likewise, after a cancellation
    "x / pi < 0.3183098861837907 and x >= 1",          # 1/pi = 0.31830988618379067...
    "e * x > 2.718281828459045",
])
def test_the_exact_solver_never_calls_a_satisfiable_constant_query_unsat(query):
    text = query.replace("pi", repr(math.pi)).replace("e * x", f"{math.e!r} * x")
    assert m.solve_query(text, BOX).status != "UNSAT"


@pytest.mark.parametrize("query", ["pi * x > 3.1415926535897937", "pi * x > 10", "pi * x < 1.5"])
def test_the_exact_solver_still_refutes_with_a_margin(query):
    assert m.solve_query(query.replace("pi", repr(math.pi)), BOX).status == "UNSAT"


# ---------------------------------------------------------------------------------------------------------------- pipeline
def _verdict(tmp_path, rhs: str, op: str, threshold: str, quantifier: str = "forall_domain") -> str:
    word = {"<=": r"\le", ">=": r"\ge", ">": ">"}[op]
    scope = "some" if quantifier == "exists_domain" else "all"
    quote = (rf"Does the scaled ratio satisfy $r {word} {threshold}$ (dimensionless) for {scope} "
             rf"$\tau \in [0.5, 1.0]$ (dimensionless)")
    prompt = (rf"Consider the dimensionless quantity $r$ built from the circle constant $\pi$ and "
              rf"$\tau \in [0.5, 1.0]$ (dimensionless). " + quote + "?")
    form = core(problem_summary="replay", scientific_domain="MATHEMATICS",
                quantities=[q("tau", "1", "sweep_param", low="0.5", high="1.0", sign="positive"), q("r", "1", "observable")],
                equations=[eq("r_def", "algebraic_explicit", "r", rhs)],
                claims=[claim("r", op, threshold, quote, "1", quantifier=quantifier)])
    certificate = _run(prompt, form, tmp_path).meaningfulness_certificate
    return certificate.model_dump(mode="json")["epistemic_verdict"]


@pytest.mark.parametrize("rhs,threshold", [
    ("pi * tau", "3.141592653589793"),                 # exact SMT path
    ("2 * pi * tau", "6.283185307179586"),
    ("pi * tau - 3", "0.14159265358979312"),
])
def test_a_claim_false_only_by_the_rounding_of_pi_is_never_verified(tmp_path, rhs, threshold):
    assert _verdict(tmp_path, rhs, "<=", threshold) != "VERIFIED_DISCOVERY"


def test_a_claim_true_only_beyond_the_rounding_of_pi_is_never_falsified(tmp_path):
    assert _verdict(tmp_path, "pi * tau", ">", "3.141592653589793", "exists_domain") != "VERIFIED_FALSIFICATION"


@pytest.mark.parametrize("op,threshold,expected", [
    ("<=", "10", "VERIFIED_DISCOVERY"),
    ("<=", "3.1416", "VERIFIED_DISCOVERY"),
    (">=", "1.5", "VERIFIED_DISCOVERY"),
    ("<=", "3.14159", "VERIFIED_FALSIFICATION"),
    (">", "3.0", "VERIFIED_FALSIFICATION"),
])
def test_pi_claims_with_a_real_margin_still_certify(tmp_path, op, threshold, expected):
    assert _verdict(tmp_path, "pi * tau", op, threshold) == expected
