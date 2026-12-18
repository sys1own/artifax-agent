"""An equilibrium unknown is defined by its search range, not by an initial value; a state integrated in time is not.

Zero LLM calls: the Stage 2 payloads are authored and replayed through the real compiler and pipeline.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from unittest import mock

import pytest

from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.sample import evaluate_payload
from hypo_verify.nl.target_schemas import classify_target, equilibrium_core
from hypo_verify.research.meaningfulness import meaningfulness_gates
from hypo_verify.research.vault import ResearchVaultManager, verify_vault_manifest
from tests.nl.core_fixtures import q
from tests.test_capability_contract import PROVIDER_ENV, ReplayCaller, _core_calls, _result_verdict, _run_result, claim, core, eq, fn

QUOTE = (r"Does this system admit a unique, locally asymptotically stable equilibrium $(x_1^*, x_2^*)$ within the box "
         r"$x_1 \in [0.5, 4.0]\ \text{mol/m}^3$ and $x_2 \in [0.5, 4.0]\ \text{mol/m}^3$?")
RATE_1 = r"$dx_1/dt = s_1 - d_1 x_1 - a_1 x_1 x_2 / (K_1 + x_2)$"
PROMPT = (r"Consider a two-species cross-inhibited continuous-stirred biochemical reactor with species concentrations "
          r"$x_1, x_2$ (in $\text{mol/m}^3$) governed by " + RATE_1 +
          r" and $dx_2/dt = s_2 - d_2 x_2 - a_2 x_1 x_2 / (K_2 + x_1)$, where $s_1 = 3.0\ \text{mol/(m}^3\cdot\text{s)}$, "
          r"$s_2 = 2.5\ \text{mol/(m}^3\cdot\text{s)}$, $d_1 = 1.0\ \text{s}^{-1}$, $d_2 = 1.2\ \text{s}^{-1}$, "
          r"$a_1 = 0.8\ \text{s}^{-1}$, $a_2 = 0.6\ \text{s}^{-1}$, $K_1 = 1.0\ \text{mol/m}^3$, and "
          r"$K_2 = 1.0\ \text{mol/m}^3$. " + QUOTE)

C = "mol/m^3"
F1 = "s1 - d1*x1 - a1*x1*x2/(K1 + x2)"
F2 = "s2 - d2*x2 - a2*x1*x2/(K2 + x1)"
IN_BOX = "x1 >= 0.5 and x1 <= 4.0 and x2 >= 0.5 and x2 <= 4.0"


def _params(s1: str = "3.0") -> list[tuple[str, str, str]]:
    return [("s1", "mol/(m^3*s)", s1), ("s2", "mol/(m^3*s)", "2.5"), ("d1", "1/s", "1.0"), ("d2", "1/s", "1.2"),
            ("a1", "1/s", "0.8"), ("a2", "1/s", "0.6"), ("K1", C, "1.0"), ("K2", C, "1.0")]


def _reactor(*, as_rates: bool = False, low: str = "0.5", high: str = "4.0", f1: str = F1, s1: str = "3.0",
             quote: str = QUOTE, **over) -> dict:
    """The full-contract draw: balances `0 = f`, or the prompt's own `dx/dt = f`. No unknown has a value."""
    states = [q(n, C, "state", "", low=low, high=high) for n in ("x1", "x2")]
    params = [q(n, u, "parameter", v) for n, u, v in _params(s1)]
    fields = dict(scientific_domain="BIOCHEM_SYSTEMS", problem_summary="cross-inhibited reactor equilibrium",
                  claims=[claim(IN_BOX, "", "", quote, C, quantifier="exists_domain", time_scope="none")])
    if as_rates:
        fields.update(archetype_hint="ODE_PDE", independent_var="t",
                      quantities=[q("t", "s", "independent_var", "0")] + states + params,
                      equations=[eq("d1x", "ode", "d(x1)/dt", f1), eq("d2x", "ode", "d(x2)/dt", F2)])
    else:
        fields.update(archetype_hint="FIXED_POINT", quantities=states + params, equations=[
            eq("b1", "implicit_residual", "0", f1, solve_for="x1"), eq("b2", "implicit_residual", "0", F2, solve_for="x2")])
    fields.update(over)
    return core(**fields)


def _form() -> dict:
    """The target form, which carries no initial value either."""
    return dict(
        schema_version="invar.form.fixed_point.v1", reasoning_notes="", verdict="FORMALISED", note="",
        problem_summary="cross-inhibited reactor equilibrium", scientific_domain="BIOCHEM_SYSTEMS",
        parameters=[dict(name=n, unit=u, value=v, sign="unspecified", origin="user_explicit") for n, u, v in _params()],
        searched=[], unknowns=[dict(name=n, unit=C, low="0.5", high="4.0") for n in ("x1", "x2")],
        balances=[dict(unknown=n, kind="zero_balance", expr=f) for n, f in (("x1", F1), ("x2", F2))], formulas=[],
        conditions=[dict(lhs=n, op=o, rhs=v) for n in ("x1", "x2") for o, v in ((">=", "0.5"), ("<=", "4.0"))],
        claim_unit=C, source_quote=QUOTE)


def _compiled(payload: dict, prompt: str = PROMPT):
    candidate = evaluate_payload(0, "nl_stage2_core", payload, prompt=prompt)
    assert candidate.compile is not None, candidate.error
    return candidate


def _codes(candidate) -> dict[tuple[str, str], str]:
    return {(d.error_code, d.offending_id): d.math_explanation for d in candidate.compile.diagnostics}


@pytest.mark.serial
@pytest.mark.parametrize("payload", [_reactor(), _reactor(as_rates=True), _form()], ids=["balances", "rates", "form"])
def test_the_reactor_equilibrium_is_certified_from_its_box_alone(payload):
    assert _compiled(payload).clean  # no repair: the first draw seals

    from hypo_verify.research.pipeline import HypothesisPipeline

    env = {"HYPO_NL_STAGE2": "core", "HYPO_MODE1_BUDGET_S": "120", "HYPO_MODE1_CALL_MS": "30000"}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        root = pathlib.Path(tmp)
        pipe = HypothesisPipeline(root, workspace_root=root, nl_caller=ReplayCaller({"calls": _core_calls(payload)}))
        result = asyncio.run(pipe.plan_and_run(PROMPT))
        assert _result_verdict(result) == "VERIFIED_DISCOVERY"
        verify_vault_manifest(ResearchVaultManager(root).run_dir(result.blueprint.blueprint_id))

    certificate = result.meaningfulness_certificate
    gates = meaningfulness_gates(certificate)
    assert len(gates) == 8 and all(gates.values()), gates
    positive = certificate.positive_certificate
    assert positive.mode == "FIXED_POINT_KRAWCZYK_HURWITZ"
    for name, expected in (("x1", 2.01657), ("x2", 1.56143)):
        low, high = positive.equilibrium_box[name]
        assert 0.5 < low <= high < 4.0 and abs(low - expected) < 1e-4 and abs(high - expected) < 1e-4
        assert positive.domain[name] == (0.5, 4.0)  # the sealed search box is the stated one, not the solver's seed
        assert any(abs(v) > 0 for v in positive.ift_sensitivities[name].values())
    assert positive.stability_margin > 1.0
    assert "Equilibrium box X" in result.report


@pytest.mark.serial
@pytest.mark.parametrize("case", ["no_root_in_the_box", "unstable_root"])
def test_a_reactor_without_a_stable_equilibrium_in_the_box_is_falsified(case):
    if case == "no_root_in_the_box":
        prompt, payload = PROMPT.replace("s_1 = 3.0", "s_1 = 30.0"), _reactor(s1="30.0")
    else:  # the same root, with the first rate reversed: a saddle
        prompt = PROMPT.replace(RATE_1, r"$dx_1/dt = -(s_1 - d_1 x_1 - a_1 x_1 x_2 / (K_1 + x_2))$")
        payload = _reactor(f1=f"-({F1})")
    result = asyncio.run(_run_result(prompt, _core_calls(payload)))
    assert _result_verdict(result) == "VERIFIED_FALSIFICATION"
    assert result.meaningfulness_certificate.falsification_certificate.mode == "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"


@pytest.mark.parametrize("low, high", [("", ""), ("2.0", "2.0"), ("4.0", "0.5")], ids=["unbounded", "point", "reversed"])
def test_an_unknown_without_a_searchable_range_or_a_value_fails_closed(low, high):
    candidate = _compiled(_reactor(low=low, high=high))
    assert not candidate.compile.ok
    assert {("E_DOMAIN_UNBOUND", "x1"), ("E_DOMAIN_UNBOUND", "x2")} <= set(_codes(candidate))


def _assert_needs_initial_values(candidate) -> None:
    assert not candidate.compile.ok
    for name in ("x1", "x2"):
        message = _codes(candidate)[("E_UNDERDETERMINED_SYSTEM", name)]
        assert message == f"state symbol {name!r} requires a numeric value_expr."


def test_a_trajectory_claim_without_initial_values_still_fails_closed():
    quote = "x1 stays at most 4.0 mol/m^3 for all t in [0, 10] s"
    prompt = f"The reactor obeys dx1/dt = {F1} and dx2/dt = {F2}. Claim: {quote}, with x1 and x2 searched in [0.5, 4.0]."
    payload = _reactor(as_rates=True, horizon_low="0", horizon_high="10", functionals=[fn("x1_max", "max", "x1")],
                       claims=[claim("x1_max <= 4.0", "", "", quote, C, quantifier="forall_domain", time_scope="always")])
    _assert_needs_initial_values(_compiled(payload, prompt))


def test_an_equilibrium_question_with_a_stated_start_is_not_restated():
    """The prompt gives initial values the model dropped: restating the rates would answer a different question."""
    prompt = PROMPT + " The reactor is started from x_1(0) = 1.0 and x_2(0) = 1.0."
    _assert_needs_initial_values(_compiled(_reactor(as_rates=True), prompt))


@pytest.mark.parametrize("change", [
    dict(horizon_low="0", horizon_high="10"),
    dict(functionals=[fn("x1_end", "final", "x1")]),
    dict(claims=[claim(IN_BOX, "", "", QUOTE, C, quantifier="forall_domain", time_scope="none")]),
    dict(claims=[claim(IN_BOX, "", "", QUOTE, C, quantifier="exists_domain", time_scope="eventually")]),
    dict(equations=[eq("d1x", "ode", "d(x1)/dt", F1 + " + t"), eq("d2x", "ode", "d(x2)/dt", F2)]),
    dict(equations=[eq("d1x", "ode", "d(x1)/dt", F1)]),
], ids=["horizon", "functional", "universal", "eventually", "time_in_rate", "state_without_rate"])
def test_only_a_pure_equilibrium_reading_of_the_rates_is_restated(change):
    model = IntentCore.model_validate(_reactor(as_rates=True, **change))
    restated, notes = equilibrium_core(model, PROMPT)
    assert restated is model and not notes


def test_the_rates_of_an_equilibrium_question_become_balances():
    restated, notes = equilibrium_core(IntentCore.model_validate(_reactor(as_rates=True)), PROMPT)
    assert notes == ("equilibrium_balances_from_rates:x1,x2",)
    assert restated.archetype_hint == "FIXED_POINT" and not restated.independent_var
    assert [(e.form, e.lhs, e.solve_for, e.rhs) for e in restated.equations] == [
        ("implicit_residual", "0", "x1", F1), ("implicit_residual", "0", "x2", F2.replace("d2", "d_2"))]  # `d2` is an operator
    assert "t" not in {quantity.name for quantity in restated.quantities}
    assert restated.claims == IntentCore.model_validate(_reactor(as_rates=True)).claims


def test_a_trajectory_guess_does_not_displace_an_equilibrium_question():
    for suggested in (None, "FIXED_POINT_STABILITY", "ODE_TRAJECTORY_CLAIM", "ODE_PARAM_THRESHOLD"):
        assert classify_target(PROMPT, suggested=suggested) == "FIXED_POINT_STABILITY", suggested
    assert classify_target(PROMPT + " Initially x_1 = 1.0.", suggested="ODE_TRAJECTORY_CLAIM") is None
    assert classify_target(PROMPT, suggested="PARAM_SWEEP_EXISTENCE") is None


def _claimless_draw() -> dict:
    """What a live draft did: claim a sign the question never states, which is set aside as not the user's claim."""
    return _reactor(claims=[claim("x1 * x2 > 0", "", "", QUOTE, "mol^2/m^6", quantifier="exists_domain", time_scope="none")])


def test_a_draft_that_leaves_an_equilibrium_question_without_a_claim_is_not_clean():
    candidate = evaluate_payload(0, "nl_stage2_core", _claimless_draw(), prompt=PROMPT)
    assert not candidate.clean and candidate.compile is None
    assert [item.code for item in candidate.error_items] == ["E_UNGROUNDED_CLAIM"] and "box bounds" in candidate.error


def test_the_same_draft_of_a_question_that_is_not_about_stability_is_left_alone():
    """Only the stable-equilibrium wording demands a claim; elsewhere "computed, nothing claimed" stays a result."""
    prompt = PROMPT.replace("unique, locally asymptotically stable equilibrium", "unique equilibrium")
    assert evaluate_payload(0, "nl_stage2_core", _claimless_draw(), prompt=prompt).compile is not None


@pytest.mark.serial
def test_a_claimless_first_draft_gives_way_to_a_sample_that_claims_the_box():
    from hypo_verify.research.pipeline import HypothesisPipeline

    env = {"HYPO_NL_STAGE2": "core", "HYPO_NL_TARGET_FORMS": "0", "HYPO_MODE1_BUDGET_S": "120", "HYPO_MODE1_CALL_MS": "30000"}
    calls = _core_calls(_claimless_draw())
    calls += [dict(_core_calls(_reactor())[1], stage="nl_stage2_core_sample")]
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        root = pathlib.Path(tmp)
        pipe = HypothesisPipeline(root, workspace_root=root, nl_caller=ReplayCaller({"calls": calls}))
        assert _result_verdict(asyncio.run(pipe.plan_and_run(PROMPT))) == "VERIFIED_DISCOVERY"
