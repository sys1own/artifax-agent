"""`rand_binomial(n, p)`: seeded exact Binomial intrinsic, fail-closed arguments, and the certified two-estimand contrast.

Zero LLM calls. The native evaluator, the Python kernel prelude and the interval layer must agree on the contract: `n` is an
integer literal in [1, 4096], `p` must lie in [0, 1] at run time (else NaN), the range is [0, n], draws are exact (no normal
approximation) and monotone in `p` for fixed streams.
"""
from __future__ import annotations

import json
import math

import pytest

from hypo_verify import _native, nl
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY
from hypo_verify.ir.lower import _SPLITMIX64_HELPERS
from hypo_verify.nl.assemble import assemble_blueprint, distribution_to_sampler
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.expressions import parse_and_validate_expr
from hypo_verify.research import meaningfulness as m
from hypo_verify.research.mc_contrast import (
    ContrastError,
    certify_contrast,
    certify_indicator_contrast,
    certify_native_contrast,
    clopper_pearson,
    indicator_counts_from_native,
)
from tests.audit.authored import claim, core, eq, q


def _prelude() -> dict:
    from hypo_verify.algorithms import prng as kr  # parity-tested against the intrinsics the kernel child injects

    scope: dict = {"math": math, "invar_rand_u01": kr.invar_rand_u01, "invar_rand_normal": kr.invar_rand_normal}
    exec(_SPLITMIX64_HELPERS, scope)  # test-only: the helper block is a fixed source constant, not model output
    return scope


def _compile(quantities, equations, quote: str = "x"):
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="binomial", archetype_hint="MONTE_CARLO",
                quantities=quantities, equations=equations,
                claims=[claim(quantities[0]["name"], "", "", quote, "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")])
    result = nl.compile_blueprint(assemble_blueprint(IntentCore.model_validate(resp)).blueprint.model_dump(mode="json"),
                                  mode="research", user_prompt=quote)
    assert result.ok, [d.math_explanation for d in result.diagnostics]
    return json.loads(result.sealed_sciir.ir.to_rust_json())


def _with(ir: dict, replicates: int, seed: int = 42) -> str:
    ir["config"].update(replicates=replicates, base_seed=seed)
    return json.dumps(ir)


def _slot_mean(ir_json: str, name: str) -> float:
    ir = json.loads(ir_json)
    slot = next(o["target_slot"] for o in ir["observables"] if o["target"] == name)
    return json.loads(_native.py_solve_sciir_mc(ir_json))["observable_means"][slot]


# ---------------------------------------------------------------------------------------------------------------------
# registry / grammar / assembly
# ---------------------------------------------------------------------------------------------------------------------
def test_registry_entry_is_a_stochastic_two_or_three_argument_primitive():
    spec = FUNCTION_REGISTRY["rand_binomial"]
    assert spec.is_stochastic and spec.arity == (2, 3) and spec.formal_supported


def test_binomial_distribution_assembles_and_unknown_arity_is_rejected():
    assert distribution_to_sampler("Binomial(16, 0.25)") == "rand_binomial(16, 0.25)"
    assert distribution_to_sampler("Binomial(16)") is None


@pytest.mark.parametrize("bad", ["rand_binomial(0, 0.5)", "rand_binomial(4097, 0.5)", "rand_binomial(2.5, 0.5)", "rand_binomial(k, 0.5)"])
def test_n_must_be_an_integer_literal_in_range(bad):
    parsed, diags = parse_and_validate_expr(bad, declared_symbols=frozenset({"k"}), independent_var="t")
    assert diags and any(d.error_code == "E_PARSE_SYNTAX" for d in diags), bad
    with pytest.raises(ValueError):
        _native.py_parse_sci_expr(bad)


def test_valid_call_parses_and_flags_randomness():
    parsed, diags = parse_and_validate_expr("rand_binomial(16, 0.25)", declared_symbols=frozenset(), independent_var="t")
    assert parsed is not None and not diags and parsed.has_rand


# ---------------------------------------------------------------------------------------------------------------------
# Python kernel prelude (exact, fail closed)
# ---------------------------------------------------------------------------------------------------------------------
def test_python_prelude_draw_is_exact_bounded_and_fails_closed():
    scope = _prelude()
    draw = scope["_splitmix64_binomial"]
    n, p, reps = 16, 0.3, 4000

    def one_replicate(seed, *args):
        scope["MC_SEED"] = seed  # one replicate = one seed: the helpers carry no state
        return draw(*args)

    assert one_replicate(7, 1, n, p) == one_replicate(7, 1, n, p)  # stateless: a repeated call is the same draw
    counts = [one_replicate(seed, 1, n, p) for seed in range(reps)]
    assert all(0.0 <= c <= n and c == int(c) for c in counts)
    mean = sum(counts) / reps
    assert abs(mean - n * p) < 5 * math.sqrt(n * p * (1 - p) / reps)
    zero = sum(1 for c in counts if c == 0)
    ci = clopper_pearson(zero, reps, 1e-6)
    assert ci.lo <= (1 - p) ** n <= ci.hi  # exact P(C = 0), no approximation
    assert draw(2, 16, 0.0) == 0.0 and draw(3, 16, 1.0) == 16.0
    for bad_n, bad_p in ((0, 0.5), (4097, 0.5), (2.5, 0.5), (16, -0.1), (16, 1.1), (16, float("nan"))):
        assert math.isnan(draw(4, bad_n, bad_p)), (bad_n, bad_p)


# ---------------------------------------------------------------------------------------------------------------------
# interval layer: range [0, n]
# ---------------------------------------------------------------------------------------------------------------------
def test_interval_range_is_zero_to_n_and_rejects_nonliteral_n_or_bad_p():
    box = {"x": (0.0, 1.0)}
    iv = m._iv(m._parse("rand_binomial(16, 0.25, 0)"), box)
    assert (iv.lo, iv.hi) == (0.0, 16.0)
    with pytest.raises(m._DomainError):
        m._iv(m._parse("rand_binomial(16, 2.0, 0)"), box)
    with pytest.raises(m._DomainError):
        m._iv(m._parse("rand_binomial(x, 0.5, 0)"), {"x": (1.0, 2.0)})


# ---------------------------------------------------------------------------------------------------------------------
# native evaluator, end to end from the NL compiler
# ---------------------------------------------------------------------------------------------------------------------
def test_native_binomial_matches_moments_is_deterministic_and_monotone_in_p():
    def ir_for(p: str) -> dict:
        return _compile([q("C", "1", "random_var", "", low="0", high="16", dist=f"Binomial(16, {p})")], [])

    lo = _with(ir_for("0.25"), 4000)
    assert _slot_mean(lo, "C") == _slot_mean(lo, "C")  # seeded: reproducible
    assert abs(_slot_mean(lo, "C") - 4.0) < 5 * math.sqrt(16 * 0.25 * 0.75 / 4000)
    hi = _with(ir_for("0.5"), 4000)
    assert _slot_mean(hi, "C") > _slot_mean(lo, "C")  # common random numbers: more success probability, more successes
    assert _slot_mean(_with(ir_for("0.25"), 4000, seed=7), "C") != _slot_mean(lo, "C")


@pytest.mark.parametrize("p", ["1.5", "-0.25"])
def test_native_out_of_range_probability_is_nan_not_clamped(p):
    ir = _compile([q("C", "1", "random_var", "", low="0", high="16", dist=f"Binomial(16, {p})")], [])
    mean = _slot_mean(_with(ir, 256), "C")
    assert mean is None or math.isnan(mean)  # NaN serialises as JSON null; never a clamped count
    with pytest.raises(ContrastError):
        indicator_counts_from_native(_with(ir, 256), ["C"])


# ---------------------------------------------------------------------------------------------------------------------
# certified two-estimand contrast (16 comparators, sigma 0.02 V -> 0.20 V): offline, zero LLM calls
# ---------------------------------------------------------------------------------------------------------------------
def _comparator_arm(sigma: float, stream0: int) -> str:
    # comparator i fires when signal 0.50 V + N(0, sigma) exceeds its threshold 0.52 + 0.02 i; P(fire) uses the registry normal_cdf (erf)
    return " + ".join(f"rand_binomial(1, normal_cdf((0.50 - {0.52 + 0.02 * i:.2f}) / {sigma}), {stream0 + i})" for i in range(16))


def _noise_model(replicates: int = 4000) -> str:
    quantities = [q(name, "1", "observable", "") for name in ("C1", "C2", "Iup", "Idn")]
    equations = [eq("c1", "algebraic_explicit", "C1", _comparator_arm(0.02, 0)),
                 eq("c2", "algebraic_explicit", "C2", _comparator_arm(0.20, 100)),
                 eq("iu", "algebraic_explicit", "Iup", "step(C2 - C1 - 0.5)"),
                 eq("idn", "algebraic_explicit", "Idn", "step(C1 - C2 - 0.5)")]
    return _with(_compile(quantities, equations), replicates)


def test_false_contrast_claim_is_certified_separated_below():
    cert = certify_native_contrast(_noise_model(), "Iup", "Idn", 0.98)  # claim: P(C2>C1) - P(C1>C2) >= 0.98
    assert cert.status == "SEPARATED_BELOW" and cert.refutes_claim and not cert.supports_claim
    assert cert.diff_hi < 0.98 <= 1.0 and cert.a.trials == cert.b.trials == 4000


def test_true_contrast_claim_control_is_never_refuted():
    ir = _noise_model()
    for delta in (0.5, 0.8):
        cert = certify_native_contrast(ir, "Iup", "Idn", delta)
        assert cert.status == "SEPARATED_ABOVE" and not cert.refutes_claim, (delta, cert)
    assert certify_native_contrast(ir, "Iup", "Idn", 0.9669).status != "SEPARATED_BELOW"  # inside the certified band: no verdict


def test_contrast_is_deterministic_and_replicates_share_streams():
    ir = _noise_model(1000)
    assert certify_native_contrast(ir, "Iup", "Idn", 0.5) == certify_native_contrast(ir, "Iup", "Idn", 0.5)


def test_contrast_fails_closed_on_bad_inputs():
    ir = _noise_model(512)
    with pytest.raises(ContrastError):
        certify_native_contrast(ir, "Iup", "Missing", 0.5)
    with pytest.raises(ContrastError):  # C2 is a count in [0, 16], not a Bernoulli indicator
        certify_native_contrast(ir, "C2", "Idn", 0.5)
    with pytest.raises(ContrastError):
        certify_indicator_contrast([0.0, 1.0, 0.5], [0.0, 1.0, 1.0], 0.1)
    with pytest.raises(ContrastError):
        certify_contrast(clopper_pearson(1, 10, 0.05), clopper_pearson(1, 11, 0.05), 0.1, alpha=0.1)
    with pytest.raises(ContrastError):
        clopper_pearson(5, 4, 0.05)


def test_undecided_when_the_interval_straddles_the_threshold():
    cert = certify_indicator_contrast([1.0] * 6 + [0.0] * 4, [0.0] * 10, 0.5)  # 10 trials: far too few to separate 0.6 from 0.5
    assert cert.status == "UNDECIDED" and not cert.refutes_claim and not cert.supports_claim


# ---------------------------------------------------------------------------------------------------------------------
# capability honesty: the intrinsic and the contrast primitive exist, but no pipeline verdict is certified yet
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.serial
def test_binomial_claim_through_the_pipeline_is_never_falsified_and_the_class_stays_unsupported():
    import asyncio

    from hypo_verify.ir.capabilities import get_manifest
    from tests.test_capability_contract import _core_calls, _result_verdict, _run_result

    quote = "16 comparators each fire with probability 0.25, so the count C is at least 5"
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="binomial count", archetype_hint="MONTE_CARLO",
                quantities=[q("C", "1", "random_var", "", low="0", high="16", dist="Binomial(16, 0.25)")], equations=[],
                claims=[claim("C >= 5", "", "", quote, "1", quantifier="point_eval", time_scope="none")])
    result = asyncio.run(_run_result(quote, _core_calls(resp)))
    assert _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"  # refused at planning; a single sampled draw never certifies anything
    manifest = get_manifest()
    assert "STATISTICAL_MONTE_CARLO_CLAIM" in manifest.unsupported_ids and "INDEXED_SUMS_OR_COMBINATORICS" in manifest.unsupported_ids


def test_a_non_indicator_observable_with_a_k_over_n_mean_is_never_read_as_successes():
    """The native summary exposes only a mean: a constant 0.5 (mean k/n) must not be mistaken for a 0/1 indicator."""
    quantities = [q(name, "1", "observable", "") for name in ("C1", "Half", "Ind")]
    equations = [eq("c1", "algebraic_explicit", "C1", _comparator_arm(0.02, 0)),
                 eq("h", "algebraic_explicit", "Half", "0.5"),
                 eq("i", "algebraic_explicit", "Ind", "step(C1 - 0.5)")]
    ir = _with(_compile(quantities, equations), 256)
    with pytest.raises(ContrastError, match="NOT_STRUCTURAL_INDICATOR"):
        indicator_counts_from_native(ir, ["Half"])
    assert indicator_counts_from_native(ir, ["Ind"])[0] == 256  # a real step() indicator is still accepted
