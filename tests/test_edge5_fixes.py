"""Offline regression and anti-gaming tests (0 LLM calls) for three engine gaps seen in an edge-case session.

1. A negative / fractional constant exponent, ``(1 + 0.2 M^2)^(-3.5)``, is healed, certified and differentiated natively.
2. A BOUNDARY prompt that says "probability" / "noise" still routes to ``FIXED_POINT_BOUNDARY``, and the two complementary
   partition clauses (``P <= c`` and ``P > c``) are covered by the one canonical boundary claim.
3. An ODE initial value may name a swept or constant parameter (``v1(0) = v0``) and then follows it on every evaluation.
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.fidelity import asks_boundary_discovery
from hypo_verify.nl.target_schemas import classify_target
from hypo_verify.runtime.kernel_runner import IsolatedKernelRunner
from tests import edge5_cases as c
from tests.test_edge_case_fixes import _outcome, _run


def _failure_text(result) -> str:
    return " ".join(str(x) for x in (getattr(result, "meaningfulness_certificate", ""), getattr(result, "diagnostics", ""),
                                      getattr(result, "report", "")))


# ---------------------------------------------------------------------------------------------------------------------
# Fix 1: negative / fractional constant exponents
# ---------------------------------------------------------------------------------------------------------------------

def test_isentropic_nozzle_certifies_with_a_negative_fractional_exponent(tmp_path):
    result = _run(c.NOZZLE_PROMPT, c.nozzle_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    assert certificate["positive_certificate"]["mode"] == "DUAL_MODE2B_UNIVERSAL_INTERVAL"
    assert "NATIVE_HEALING_DOMAIN_MISMATCH" not in str(certificate)


def test_a_fractional_power_of_a_base_that_can_reach_zero_is_not_certified(tmp_path):
    # `(1.0 - M**2)` is positive at M = 0.4 but reaches 0 inside the swept range: the negative power is undefined there.
    form = c.nozzle_form(q_expr="0.5 * gamma * p_0 * M**2 * (1.0 - 0.2 * M**2)**(-3.5)", m=("0.4", "3.0"))
    result = _run(c.NOZZLE_PROMPT, form, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_DISCOVERY"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 2: boundary routing and complementary partition coverage
# ---------------------------------------------------------------------------------------------------------------------

def test_a_boundary_prompt_that_mentions_probability_and_noise_routes_to_boundary_discovery():
    assert asks_boundary_discovery(c.RECEIVER_PROMPT)
    assert classify_target(c.RECEIVER_PROMPT) == "FIXED_POINT_BOUNDARY"


@pytest.mark.parametrize("prompt", [
    "Estimate by Monte Carlo the probability that the noise exceeds 3 sigma over 10000 trials.",
    "Find the probability of the event that a random photon is absorbed, separating P <= 0.01 from P > 0.01.",
])
def test_genuinely_stochastic_prompts_are_not_routed_to_boundary_discovery(prompt):
    assert not asks_boundary_discovery(prompt)


def test_receiver_boundary_is_certified_with_both_partition_clauses_covered(tmp_path):
    result = _run(c.RECEIVER_PROMPT, c.receiver_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_BOUNDARY_DISCOVERY"
    assert certificate["fidelity_audit"]["failure_reason"] in (None, "")
    text = str(certificate["boundary_certificate"] if certificate.get("boundary_certificate") else certificate)
    assert "0.24" in text


@pytest.mark.parametrize("quote", [
    c.RECEIVER_CLAUSES,
    r"separating acceptable error rate ($P_e \le 0.01$, dimensionless)",   # only the `<=` side is quoted
])
def test_the_complementary_side_is_covered_by_the_canonical_boundary_claim(tmp_path, quote):
    result = _run(c.RECEIVER_PROMPT, c.receiver_form(quote=quote), tmp_path)
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY"


def test_a_dropped_independent_conjunct_still_trips_the_claim_lock(tmp_path):
    prompt = c.RECEIVER_PROMPT.replace(r"($P_e \le 0.01$, dimensionless) from", r"($P_e \le 0.01$ and $Q \ge 3.0$) from")
    quote = (r"separating acceptable error rate ($P_e \le 0.01$ and $Q \ge 3.0$) from unacceptable error rate "
             r"($P_e > 0.01$, dimensionless)")
    # the form's claim covers only `P_e <= 0.01`; `Q >= 3.0` is an independent conjunct that nothing binds
    result = _run(prompt, c.receiver_form(quote=r"separating acceptable error rate ($P_e \le 0.01$"), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_BOUNDARY_DISCOVERY"
    assert "E_GAMED_CLAIM_DEMOTION" in _failure_text(result), quote


def test_an_altered_boundary_threshold_is_not_a_complement(tmp_path):
    result = _run(c.RECEIVER_PROMPT, c.receiver_form(rhs="0.02"), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_BOUNDARY_DISCOVERY"
    assert "E_GAMED_CLAIM_DEMOTION" in _failure_text(result)


# ---------------------------------------------------------------------------------------------------------------------
# Fix 3: parameterised ODE initial conditions
# ---------------------------------------------------------------------------------------------------------------------

def test_absorber_with_a_swept_initial_velocity_is_falsified_with_all_eight_gates(tmp_path):
    result = _run(c.ABSORBER_PROMPT, c.absorber_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"


def test_the_swept_parameter_drives_the_state_at_every_kernel_evaluation(tmp_path, monkeypatch):
    seen = []
    original = IsolatedKernelRunner.run_python

    def spy(self, python_code, initial_state, *args, **kwargs):
        seen.append(list(initial_state))
        return original(self, python_code, initial_state, *args, **kwargs)

    monkeypatch.setattr(IsolatedKernelRunner, "run_python", spy)
    result = _run(c.ABSORBER_PROMPT, c.absorber_form(), tmp_path)
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION"
    # one slot is v0 and another is v1; on every run that has a v0 slot, v1(0) equals it exactly
    pairs = {(round(s[i], 12), round(s[j], 12)) for s in seen for i in range(len(s)) for j in range(len(s))
             if i != j and s[i] == s[j] and s[i] != 0.0}
    values = {v for pair in pairs for v in pair}
    assert len(values) >= 2, "v1(0) never moved with v0: it was frozen at one value"
    assert any(0.5 <= v <= 3.0 for v in values)


@pytest.mark.parametrize("initial", ["undeclared_var", "x2", "v0 + 1.0", "2.0 * v0"])
def test_an_initial_value_that_is_not_a_bare_declared_parameter_still_fails_closed(tmp_path, initial):
    result = _run(c.ABSORBER_PROMPT, c.absorber_form(v1_initial=initial), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION", initial
    assert "E_UNDEFINED_SYMBOL" in _failure_text(result), initial


def test_a_state_without_an_initial_value_is_still_underdetermined(tmp_path):
    result = _run(c.ABSORBER_PROMPT, c.absorber_form(drop_v1_initial=True), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION"
    assert "E_UNDERDETERMINED_SYSTEM" in _failure_text(result)


# ---------------------------------------------------------------------------------------------------------------------
# The exact lift that lets a peak of a linear combination of states (a relative displacement) be certified
# ---------------------------------------------------------------------------------------------------------------------

def _core(target_rhs, *, guard="", ic="0.0"):
    from hypo_verify.nl.core_schema import CoreEquation, CoreFunctional, CoreQuantity, IntentCore
    fields = IntentCore.model_fields
    assert {"quantities", "equations", "functionals"} <= set(fields)
    q = lambda name, role, value="": CoreQuantity.model_construct(name=name, role=role, value_expr=value)
    eq = lambda name, form, lhs, rhs, guard="": CoreEquation.model_construct(
        name=name, form=form, lhs=lhs, rhs=rhs, solve_for="", guard=guard, origin="user_explicit")
    return IntentCore.model_construct(
        quantities=[q("x1", "state", ic), q("x2", "state", "0.0"), q("D", "derived")],
        equations=[eq("r1", "ode", "d(x1)/dt", "-x1"), eq("r2", "ode", "d(x2)/dt", "-2*x2", guard),
                   eq("d", "algebraic_explicit", "D", target_rhs)],
        functionals=[CoreFunctional.model_construct(name="peak", op="abs_max", target="D")])


def test_a_linear_combination_of_states_is_lifted_exactly():
    from hypo_verify.nl.assemble import _lift_linear_trajectory_targets
    notes = []
    lifted = _lift_linear_trajectory_targets(_core("x2 - x1", ic="1.0"), notes)
    roles = {q.name: (q.role, q.value_expr) for q in lifted.quantities}
    assert roles["D"] == ("state", "-1.0")                     # D(0) = x2(0) - x1(0)
    rates = [e for e in lifted.equations if e.form == "ode" and e.lhs == "d(D)/dt"]
    assert len(rates) == 1 and "-2*x2" in rates[0].rhs and "-x1" in rates[0].rhs
    assert not any(e.form == "algebraic_explicit" for e in lifted.equations)
    assert notes and notes[0].startswith("linear_trajectory_target_lifted_to_state:D")


@pytest.mark.parametrize("rhs, guard, ic", [
    ("x2 * x1", "", "0.0"),            # a product of two states is not linear
    ("x2**2 - x1", "", "0.0"),         # nonlinear
    ("x2 - x1", "x1 > 0", "0.0"),      # a guarded rate is piecewise
    ("x2 - x1", "", "v0"),             # a symbolic initial value is not a plain number
])
def test_a_nonlinear_guarded_or_symbolic_target_is_left_unchanged(rhs, guard, ic):
    from hypo_verify.nl.assemble import _lift_linear_trajectory_targets
    core = _core(rhs, guard=guard, ic=ic)
    notes = []
    assert _lift_linear_trajectory_targets(core, notes) is core and notes == []


# ---------------------------------------------------------------------------------------------------------------------
# The Python healing check mirrors the native rule: a constant negative power needs a strictly positive base
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("low, high, ok", [(0.5, 2.0, True), (0.0, 2.0, False), (-1.0, 2.0, False), (-2.0, -1.0, False)])
def test_a_negative_fractional_power_is_domain_valid_only_on_a_strictly_positive_base(low, high, ok):
    from hypo_verify.research import meaningfulness as m
    for text in ("x**(-3.5)", "x**(-(7.0/2.0))", "(1.0 + 0.2*x)**(-3.5)" if low > 0 else "x**(-0.5)"):
        assert m._native_equation_domain_valid(m._parse(text), {"x": (low, high)}) is ok, (text, low, high)


def test_a_peak_of_an_intermediate_absolute_value_of_a_relative_displacement_is_certified(tmp_path):
    # the shape a live model draw produced: `abs_Delta_x = abs(Delta_x)`, `Delta_x = x2 - x1`, `max` over time of `abs_Delta_x`
    result = _run(c.ABSORBER_PROMPT, c.absorber_core(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"


def test_the_live_shaped_absorber_still_fails_closed_on_a_bad_initial_value(tmp_path):
    result = _run(c.ABSORBER_PROMPT, c.absorber_core(v1_initial="undeclared_var"), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION"
    assert "E_UNDEFINED_SYMBOL" in _failure_text(result)


def test_a_clock_that_overshoots_its_horizon_by_rounding_is_snapped_but_a_real_overshoot_is_not():
    from hypo_verify.research.default_verification import _snap_to_omega
    omega = {"t": (0.0, 10.0), "x": (0.0, 1.0)}
    snapped = _snap_to_omega(omega, {"t": 10.00000000000022, "x": 0.5, "extra": 7.0})
    assert snapped == {"t": 10.0, "x": 0.5, "extra": 7.0}
    assert _snap_to_omega(omega, {"t": 10.001, "x": -0.001})["t"] == 10.001      # a genuine overshoot stays outside Omega
