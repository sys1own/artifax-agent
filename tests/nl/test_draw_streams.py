"""Every random call site gets its own stream (before: stream 0 was shared, so independent draws came out perfectly coupled)."""
from __future__ import annotations

import pytest

from hypo_verify.nl.draw_streams import assign_draw_streams
from tests.audit.authored import eq, q
from tests.test_rand_binomial import _compile, _slot_mean, _with


def test_unstreamed_sites_get_distinct_ids_in_order_and_explicit_ids_are_kept():
    out = assign_draw_streams(["rand_normal01() + rand_normal01()", "rand_binomial(8, 0.5)", "rand_binomial(8, 0.5, 2) + rand_uniform01()"])
    assert out == ["rand_normal01(1) + rand_normal01(3)", "rand_binomial(8, 0.5, 4)", "rand_binomial(8, 0.5, 2) + rand_uniform01(5)"]


def test_the_pass_is_idempotent_and_leaves_streamless_texts_alone():
    texts = ["x + y", "rand_binomial(16, normal_cdf((0.25 - 0.5) / 0.02))", "exp(rand_normal01())"]
    once = assign_draw_streams(texts)
    assert once[0] == "x + y" and assign_draw_streams(once) == once
    assert once == ["x + y", "rand_binomial(16, normal_cdf((0.25 - 0.5) / 0.02), 1)", "exp(rand_normal01(2))"]


def test_nested_and_unusual_spacing_are_handled():
    assert assign_draw_streams(["rand_binomial (4, min(0.9, 1 - rand_uniform01()))"]) == [
        "rand_binomial (4, min(0.9, 1 - rand_uniform01(2)), 1)"]


def test_a_repeated_explicit_id_is_kept_coupled_on_purpose():
    out = assign_draw_streams(["rand_normal01(7)", "rand_normal01(7)", "rand_normal01()"])
    assert out[0] == out[1] == "rand_normal01(7)" and out[2] == "rand_normal01(1)"


@pytest.mark.parametrize("dist", ["Binomial(1, 0.5)", "Normal(0, 1)", "Uniform(0, 1)", "Exponential(1)"])
def test_two_independent_random_variables_are_not_coupled_in_the_native_evaluator(dist):
    """The regression: with a shared stream 0, X and Y were identical, so P(X > Y) was exactly 0."""
    ir = _compile([q("X", "1", "random_var", "", low="-10", high="10", dist=dist), q("Y", "1", "random_var", "", low="-10", high="10", dist=dist),
                   q("G", "1", "observable", "")], [eq("g", "algebraic_explicit", "G", "step(X - Y - 0.000001)")])
    p = _slot_mean(_with(ir, 20000), "G")
    assert 0.2 < p < 0.55, (dist, p)  # independent continuous draws: ~0.5; independent Bernoulli(1/2): ~0.25; coupled: 0


def test_a_sum_of_two_default_draws_is_not_twice_one_draw():
    ir = _compile([q("U", "1", "observable", "", low="0", high="2")], [eq("u", "algebraic_explicit", "U", "rand_uniform01() + rand_uniform01()")])
    ir["config"].update(replicates=20000, base_seed=1)
    import json

    from hypo_verify import _native

    summary = json.loads(_native.py_solve_sciir_mc(json.dumps(ir)))
    slot = next(o["target_slot"] for o in ir["observables"] if o["target"] == "U")
    assert abs(summary["observable_means"][slot] - 1.0) < 0.02  # mean 1 either way ...
    sq = _compile([q("W", "1", "observable", "", low="0", high="2"), q("V", "1", "observable", "", low="0", high="4")],
                  [eq("w", "algebraic_explicit", "W", "rand_uniform01() + rand_uniform01()"), eq("v", "algebraic_explicit", "V", "W * W")])
    sq["config"].update(replicates=20000, base_seed=1)
    slot_v = next(o["target_slot"] for o in sq["observables"] if o["target"] == "V")
    mean_sq = json.loads(_native.py_solve_sciir_mc(json.dumps(sq)))["observable_means"][slot_v]
    assert abs(mean_sq - (1.0 + 1.0 / 6.0)) < 0.03  # ... but E[W^2] = 7/6 for independent draws (4/3 if the two draws coincide)
