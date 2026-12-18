"""Monte Carlo SciIR lowers to a STATELESS kernel the pipeline guard accepts (P1-7 item 2, piece 1). Zero LLM calls.

Before this change the emitted kernel carried a dict-backed `_SPLITMIX_STATE`, which `PreWrite_Guard` rejects, so no NL-compiled
Monte Carlo model could execute. Draws are now `invar_rand_u01(MC_SEED, step_key, site)`: no mutable state, one seed per replicate.
"""
from __future__ import annotations

import math
import re

import pytest

from hypo_verify import nl
from hypo_verify.ir.lower import emit_python_kernel_from_sciir
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.research.pipeline import v9_transpiler_violations
from hypo_verify.runtime.kernel_runner import IsolatedKernelRunner
from hypo_verify.runtime.purity import inject_intrinsics
from tests.audit.authored import claim, core, eq, q


def _sealed(quantities, equations):
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="stateless draws", archetype_hint="MONTE_CARLO",
                quantities=quantities, equations=equations,
                claims=[claim(quantities[0]["name"], "", "", "x", "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")])
    result = nl.compile_blueprint(assemble_blueprint(IntentCore.model_validate(resp)).blueprint.model_dump(mode="json"),
                                  mode="research", user_prompt="x")
    assert result.ok, [d.math_explanation for d in result.diagnostics]
    return result.sealed_sciir.ir


def _binomial_ir():
    return _sealed([q("C", "1", "observable", "", low="0", high="16")], [eq("c", "algebraic_explicit", "C", "rand_binomial(16, 0.3, 5)")])


def _mixed_ir():
    quantities = [q("U", "1", "observable", "", low="0", high="1"), q("Z", "1", "observable", ""), q("E", "1", "observable", "")]
    equations = [eq("u", "algebraic_explicit", "U", "rand_uniform01(1)"), eq("z", "algebraic_explicit", "Z", "rand_normal01(2)"),
                 eq("e", "algebraic_explicit", "E", "rand_exponential1(3)")]
    return _sealed(quantities, equations)


@pytest.mark.parametrize("make", [_binomial_ir, _mixed_ir])
def test_the_kernel_passes_the_pipeline_guard_and_has_no_mutable_state(make):
    code = emit_python_kernel_from_sciir(make())
    assert v9_transpiler_violations(inject_intrinsics(code)) == []  # the pipeline injects the canonical intrinsics before the guard
    assert "invar_splitmix64_stateless" in inject_intrinsics(code)  # and they are the trusted stateless ones
    assert "_SPLITMIX_STATE" not in code and "{}" not in code and ".get(" not in code
    assert re.search(r"^MC_SEED = \d+$", code, re.M)


def test_mc_seed_is_a_validated_integer_literal():
    ir = _binomial_ir()
    assert "MC_SEED = 12345" in emit_python_kernel_from_sciir(ir, mc_seed=12345)
    for bad in (-1, 2**53, 1.5, True, "7; import os"):
        with pytest.raises(ValueError, match="mc_seed"):
            emit_python_kernel_from_sciir(ir, mc_seed=bad)


def _run(tmp_path, code, n_slots):
    out = IsolatedKernelRunner(tmp_path).run_python(code, [0.0] * n_slots, 0.1, 1)
    assert out["finite"]
    return out["state"]


def test_a_seed_fixes_the_draw_and_different_seeds_give_independent_replicates(tmp_path):
    ir = _binomial_ir()
    slot = next(s.slot_index for s in ir.symbols if s.name == "C")
    n_slots = len(ir.symbols)
    first = _run(tmp_path, emit_python_kernel_from_sciir(ir, mc_seed=11), n_slots)[slot]
    assert first == _run(tmp_path, emit_python_kernel_from_sciir(ir, mc_seed=11), n_slots)[slot]
    reps = 300
    draws = [_run(tmp_path, emit_python_kernel_from_sciir(ir, mc_seed=s), n_slots)[slot] for s in range(reps)]
    assert all(d == int(d) and 0 <= d <= 16 for d in draws)
    assert len(set(draws)) > 4  # replicates are not all the same draw
    mean = sum(draws) / reps
    assert abs(mean - 16 * 0.3) < 5 * math.sqrt(16 * 0.3 * 0.7 / reps)


def test_distinct_draw_sites_in_one_kernel_are_not_the_same_stream(tmp_path):
    ir = _mixed_ir()
    slots = {s.name: s.slot_index for s in ir.symbols}
    state = _run(tmp_path, emit_python_kernel_from_sciir(ir, mc_seed=3), len(ir.symbols))
    values = {state[slots[n]] for n in ("U", "Z", "E")}
    assert len(values) == 3 and 0.0 < state[slots["U"]] < 1.0 and state[slots["E"]] > 0.0


def test_random_draws_inside_a_stateful_model_are_refused_not_silently_repeated():
    """A fixed key would give the same noise at every step; refusing is the only sound choice until draws are step-keyed."""
    from hypo_verify.ir.schema import SlotRole

    ir = _binomial_ir()
    stateful = ir.model_copy(update={"symbols": [s.model_copy(update={"role": SlotRole.STATE}) if s.name == "C" else s for s in ir.symbols]})
    with pytest.raises(ValueError):
        emit_python_kernel_from_sciir(stateful)


def test_a_sealed_probability_contrast_now_executes_but_is_never_judged_on_one_draw():
    """Piece 1 lets the sealed model run; piece 3 (the contrast verdict in the 8 gates) does not exist yet, so the only sound
    outcomes are an unverified or no-claim result. A verified verdict here would mean a probability was judged on one replicate."""
    import asyncio

    from hypo_verify.ir.capabilities import get_manifest
    from tests.test_capability_contract import _core_calls, _result_verdict, _run_result
    from tests.test_rand_binomial import _comparator_arm

    quote = "Does the readout probability rise by at least 0.50?"
    quantities = [q(n, "1", "observable", "", low="0", high="16") for n in ("C1", "C2")] + [
        q(n, "1", "observable", "", low="0", high="1") for n in ("Ihi", "Ilo", "Gap")]
    equations = [eq("c1", "algebraic_explicit", "C1", _comparator_arm(0.02, 0)), eq("c2", "algebraic_explicit", "C2", _comparator_arm(0.20, 100)),
                 eq("ihi", "algebraic_explicit", "Ihi", "1 - step(0 - (C2 - C1))"), eq("ilo", "algebraic_explicit", "Ilo", "1 - step(0 - (C1 - C2))"),
                 eq("gap", "algebraic_explicit", "Gap", "Ihi - Ilo")]
    resp = core(scientific_domain="ENGINEERING_CTRL", problem_summary="comparator array probability contrast", archetype_hint="MONTE_CARLO",
                quantities=quantities, equations=equations,
                claims=[claim("Gap", ">=", "0.5", quote, "1", quantifier="point_eval", time_scope="none")])
    result = asyncio.run(_run_result(quote, _core_calls(resp)))
    # P1-8 B0: the claim "Gap >= 0.5" now grounds (value comparison), and a per-draw claim over a sampled quantity cannot be
    # decided, so planning refuses it (fail closed). Whatever the outcome, a probability is never judged on one replicate.
    assert type(result).__name__ in {"ResearchRunState", "ResearchPlanningFailure"}
    assert _result_verdict(result) not in {"VERIFIED_FALSIFICATION", "VERIFIED_DISCOVERY"}
    # with no claim the sealed model executes: the guard accepts the generated stateless kernel
    nq = "Compute the readout Gap for the comparator array"
    claimless = core(scientific_domain="ENGINEERING_CTRL", problem_summary="comparator array probability contrast", archetype_hint="MONTE_CARLO",
                     question_kind="COMPUTE", quantities=quantities, equations=equations,
                     claims=[claim("Gap", "", "", nq, "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")])
    ran = asyncio.run(_run_result(nq, _core_calls(claimless)))
    assert type(ran).__name__ == "ResearchRunState"
    assert "STATISTICAL_MONTE_CARLO_CLAIM" in get_manifest().unsupported_ids  # still not a supported target
