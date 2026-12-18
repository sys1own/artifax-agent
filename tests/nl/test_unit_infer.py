"""Q^7 dimensional inference for `unknown`-unit coefficients (Correction 5): exact, unique-only, fail-closed."""
from __future__ import annotations

from fractions import Fraction

from hypo_verify.ir.units import parse_unit
from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import intent_core_from_wire
from hypo_verify.nl.unit_infer import format_unit, infer_unknown_units
from tests.nl.core_fixtures import TINY_PROMPT, q, tiny_core


def _bp(core, prompt=TINY_PROMPT):
    return assemble_blueprint(intent_core_from_wire(core), user_prompt=prompt).blueprint


def _unit_of(bp, name):
    return next(s.unit for s in bp.symbols if s.name == name)


def test_multiplicative_decay_rate_inferred_as_inverse_time():
    core = tiny_core()
    core["quantities"][2]["unit"] = "unknown"
    inf = infer_unknown_units(_bp(core))
    assert _dim(dict(inf.inferred)["k_rate"]) == _dim("1/s")
    assert _dim(_unit_of(inf.blueprint, "k_rate")) == _dim("1/s")
    assert inf.ledger_notes[0].startswith("InferredCoefficientUnit:k_rate=")


def _dim(u):
    return tuple(parse_unit(u).dim)


def _scaled(u, k):
    return tuple(d * k for d in _dim(u))


def _combine(*pairs):
    out = [Fraction(0)] * 7
    for u, k in pairs:
        out = [o + d * k for o, d in zip(out, _dim(u))]
    return tuple(out)


def test_additive_homogeneity_and_power_with_rational_exponent():
    core = tiny_core()
    core["quantities"] += [q("a", "unknown", "parameter", "2.0"), q("b", "unknown", "parameter", "3.0")]
    core["equations"][0]["rhs"] = "-k_rate * q + a * q^2 + b"
    got = dict(infer_unknown_units(_bp(core)).inferred)
    assert _dim(got["b"]) == _combine(("mM", 1), ("s", -1))        # b ~ dq/dt
    assert _dim(got["a"]) == _combine(("mM", -1), ("s", -1))       # a*q^2 ~ dq/dt


def test_rational_root_exponent_is_exact():
    core = tiny_core()
    core["quantities"] += [q("c", "unknown", "parameter", "2.0")]
    core["equations"][0]["rhs"] = "-k_rate * q + c * sqrt(q)"
    got = dict(infer_unknown_units(_bp(core)).inferred)
    assert _dim(got["c"]) == _combine(("mM", Fraction(1, 2)), ("s", -1))
    assert "(1/2)" in got["c"]


def test_transcendental_argument_must_be_dimensionless():
    core = tiny_core()
    core["quantities"] += [q("beta", "unknown", "parameter", "0.3")]
    core["equations"][0]["rhs"] = "-k_rate * q * exp(-beta * q)"
    got = dict(infer_unknown_units(_bp(core)).inferred)
    assert _dim(got["beta"]) == _scaled("mM", -1)


def test_underdetermined_stays_unknown():
    core = tiny_core()
    core["quantities"] += [q("a", "unknown", "parameter", "2.0"), q("b", "unknown", "parameter", "3.0")]
    core["equations"][0]["rhs"] = "-k_rate * q * a * b"      # only a*b is determined
    inf = infer_unknown_units(_bp(core))
    assert inf.inferred == ()
    assert _unit_of(inf.blueprint, "a") == "unknown"


def test_contradiction_fails_closed_and_leaves_units_unknown():
    core = tiny_core()
    core["quantities"] += [q("a", "unknown", "parameter", "2.0")]
    core["equations"][0]["rhs"] = "-k_rate * q + a * q"      # a ~ 1/s
    core["equations"].append(dict(name="alg", form="algebraic_explicit", lhs="q", rhs="a * t", solve_for="", guard="",
                                  origin="user_explicit"))   # a ~ mM/s -> contradicts
    inf = infer_unknown_units(_bp(core))
    assert inf.inferred == ()
    assert any(n.startswith("dimensional_inference_contradiction") for n in inf.ledger_notes)
    assert _unit_of(inf.blueprint, "a") == "unknown"


def test_declared_units_are_never_changed_and_only_coefficients_qualify():
    core = tiny_core()
    inf = infer_unknown_units(_bp(core))
    assert inf.inferred == () and inf.blueprint == _bp(core)
    core2 = tiny_core()
    core2["quantities"][1]["unit"] = "unknown"   # a state is never inferred
    assert infer_unknown_units(_bp(core2)).inferred == ()


def test_compile_blueprint_applies_inference_and_records_ledger():
    core = tiny_core()
    core["quantities"][2]["unit"] = "unknown"
    bp = _bp(core)
    res = compile_blueprint(bp, mode="research", user_prompt=TINY_PROMPT)
    assert res.ok, res.diagnostics
    assert any("InferredCoefficientUnit" in a for a in res.advisories)
    assert _dim(_unit_of(res.blueprint, "k_rate")) == _dim("1/s")


def test_format_unit_round_trips_through_parse_unit():
    vec = tuple(Fraction(x) for x in ("1", "-3", "1/2", "0", "0", "-1/3", "0"))
    assert parse_unit(format_unit(vec)).dim == vec
    assert format_unit(tuple(Fraction(0) for _ in range(7))) == "1"
