"""Sweep-7 E1/E2: exact rational exponents in dimension inference, and no healing refusal for a constant root (no LLM)."""
from __future__ import annotations

import json

import pytest

from hypo_verify import _native
from hypo_verify.research import meaningfulness as m
from tests.audit.authored import claim, core, eq, q
from tests.test_edge_case_fixes import _run

M3_S3 = [0, 3, -3, 0, 0, 0, 0]  # a velocity cubed


def _sym(name):
    return {"kind": "symbol", "name": name}


def _lit(value):
    return {"kind": "literal", "value": float(value)}


def _bin(op, left, right):
    return {"kind": "binary", "op": op, "left": left, "right": right}


def _neg(arg):
    return {"kind": "unary", "op": "-", "arg": arg}


def _call(func, *args):
    return {"kind": "call", "func": func, "args": list(args)}


def _infer(expression, *, scale=1, dims=M3_S3, extra=()):
    quantities = [{"symbol": "x", "si_dimension": [d * scale for d in dims], "interval": [1.0, 2.0],
                   "is_state_variable": False, "semantic_tag": 0}, *extra]
    arena = _native.PyHolographicHin(json.dumps(quantities), dim_scale=scale)
    result = json.loads(arena.verify_equations(json.dumps({"out": expression})))
    return result, result["equations"][0]


@pytest.mark.parametrize("expression,power", [
    (_bin("^", _sym("x"), _lit(2)), (2, 1)),
    (_bin("^", _sym("x"), _bin("/", _lit(1), _lit(3))), (1, 3)),
    (_bin("^", _sym("x"), _lit(0.5)), (1, 2)),
    (_bin("^", _sym("x"), _neg(_lit(1))), (-1, 1)),
    (_bin("^", _sym("x"), _neg(_lit(2))), (-2, 1)),
    (_bin("^", _sym("x"), _bin("/", _lit(2), _lit(1))), (2, 1)),
    (_call("pow", _sym("x"), _lit(3)), (3, 1)),
    (_call("cbrt", _sym("x")), (1, 3)),
    (_bin("**", _sym("x"), _bin("/", _lit(2), _lit(3))), (2, 3)),
    (_bin("^", _sym("x"), _neg(_bin("/", _lit(1), _lit(3)))), (-1, 3)),
    (_call("sqrt", _sym("x")), (1, 2)),
])
def test_every_constant_exponent_scales_the_dimension_exactly(expression, power):
    result, report = _infer(expression, scale=6)
    p, denominator = power
    assert result["all_valid"] and not report["dimensional_warnings"]
    assert report["output_dimensions"] == [d * 6 * p // denominator for d in M3_S3]


@pytest.mark.parametrize("expression,dims", [
    (_call("sqrt", _sym("x")), [0, 3, -3, 0, 0, 0, 0]),                                    # odd: never truncated
    (_bin("^", _sym("x"), _lit(0.5)), [0, 1, 0, 0, 0, 0, 0]),
    (_call("cbrt", _sym("x")), [0, 2, 0, 0, 0, 0, 0]),
    (_bin("^", _sym("x"), _sym("x")), M3_S3),                                              # exponent not constant
    (_call("pow", _sym("x"), _sym("x")), M3_S3),
    (_bin("^", _sym("x"), _lit(50)), M3_S3),                                               # leaves i8
    (_bin("*", _bin("^", _sym("x"), _lit(30)), _bin("^", _sym("x"), _lit(30))), M3_S3),    # so does the product
])
def test_an_unrepresentable_dimension_fails_closed(expression, dims):
    result, report = _infer(expression, dims=dims)
    assert not result["all_valid"] and not report["valid"] and report["dimensional_warnings"]


def test_a_dimensionless_base_takes_any_exponent():
    result, report = _infer(_bin("^", _sym("x"), _sym("x")), dims=[0] * 7)
    assert result["all_valid"] and report["output_dimensions"] == [0] * 7


def test_a_reciprocal_is_not_dimensionless():
    _, report = _infer(_bin("^", _sym("x"), _neg(_lit(1))))
    assert report["output_dimensions"] == [-d for d in M3_S3]


def test_the_time_symbol_is_scaled_with_everything_else():
    result, report = _infer(_bin("*", _call("sqrt", _sym("x")), _sym("t")), scale=2)
    assert result["all_valid"] and report["output_dimensions"] == [0, 3, -1, 0, 0, 0, 0]


@pytest.mark.parametrize("box", [(0.0, 2.0), (-1.0, 2.0), (-2.0, -1.0)])
@pytest.mark.parametrize("exponent", ["1/3", "2/3", "-1/3", "0.5", "-7/2"])
def test_a_base_that_is_not_strictly_positive_is_still_refused_under_a_fractional_power(box, exponent):
    assert not m._native_equation_domain_valid(m._parse(f"x ** ({exponent})"), {"x": box})


@pytest.mark.parametrize("exponent", ["1/3", "2/3", "-1/3", "1/5", "2/5", "1/2", "-7/2"])
def test_a_constant_rational_power_of_a_positive_base_is_not_healing(exponent):
    assert m._native_equation_domain_valid(m._parse(f"x ** ({exponent})"), {"x": (1.0, 2.0)})


@pytest.mark.parametrize("expression", ["x ** 1.0000000000000002", "x ** y"])
def test_near_integer_and_varying_exponents_are_still_refused(expression):
    assert not m._native_equation_domain_valid(m._parse(expression), {"x": (1.0, 2.0), "y": (0.3, 0.4)})


def _cruise(tmp_path, limit: str):
    quote = rf"Does the steady cruising speed satisfy $v \le {limit}\ \text{{m/s}}$"
    prompt = (r"An underwater vehicle has $A = 0.25\ \text{m}^2$, $C_d = 0.40$ (dimensionless) and "
              r"$\rho = 1025.0\ \text{kg/m}^3$. The power $P_{\text{shaft}} \in [100.0, 2200.0]\ \text{W}$ is capped at "
              r"$P_{\text{cap}} = 1200.0\ \text{W}$, $P_{\text{eff}} = \min(P_{\text{shaft}}, P_{\text{cap}})$ and "
              r"$v = (2.0 P_{\text{eff}} / (\rho C_d A))^{1/3}$. " + quote + r" for all $P_{\text{shaft}} \in [100.0, 2200.0]\ \text{W}$?")
    form = core(problem_summary="replay",
                quantities=[q("A", "m^2", "parameter", value="0.25"), q("C_d", "1", "parameter", value="0.40"),
                            q("rho", "kg/m^3", "parameter", value="1025.0"), q("P_cap", "W", "parameter", value="1200.0"),
                            q("P_shaft", "W", "sweep_param", low="100.0", high="2200.0", sign="positive"),
                            q("P_eff", "W", "observable"), q("v", "m/s", "observable")],
                equations=[eq("p", "algebraic_explicit", "P_eff", "min(P_shaft, P_cap)"),
                           eq("speed", "algebraic_explicit", "v", "(2.0 * P_eff / (rho * C_d * A))^(1/3)")],
                claims=[claim("v", "<=", limit, quote, "m/s")])
    certificate = _run(prompt, form, tmp_path).meaningfulness_certificate
    gates = m.meaningfulness_gates(certificate)
    return certificate.epistemic_verdict.value, sum(gates.values()), len(gates)


@pytest.mark.parametrize("limit,expected", [("3.00", "VERIFIED_DISCOVERY"), ("2.50", "VERIFIED_FALSIFICATION")])
def test_a_cube_root_model_certifies_both_ways(tmp_path, limit, expected):
    assert _cruise(tmp_path, limit) == (expected, 8, 8)
