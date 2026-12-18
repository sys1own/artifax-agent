"""Offline regression and anti-gaming tests (0 LLM calls) for four engine gaps seen in an edge-case sweep.

1. A symbol the request defines as the global maximum of an expression over one or MORE bounded swept quantities is derived by
   the engine, never a missing input; a threshold typeset as ``5.5 \\times 10^{-6}`` grounds the claim ``A <= 5.5e-06``.
2. ``abs(...)`` has an exact outward-rounded interval extension, so a universal claim through ``|V_L - V_R|`` certifies.
3. A root whose Hurwitz determinant is strictly negative over the whole certified box is unstable (a falsification);
   one that straddles zero is not decided.
4. A claim interval on the ODE clock is a window of the claim, not where the integration starts.
"""
from __future__ import annotations

import asyncio
import json
import os
from unittest import mock

import pytest

from hypo_verify import _native
from hypo_verify.ir.provenance import bind_obligation_provenance
from hypo_verify.research import equilibria
from hypo_verify.research.expert_prompt import _generate_expert_research_prompt
from hypo_verify.research.feasibility import derived_extremum_symbols, evaluate_research_feasibility
from tests import edge6_cases as c
from tests.test_edge_case_fixes import _outcome, _run


def _reason(result) -> str:
    return str(getattr(result.meaningfulness_certificate, "failure_reason", "") or "")


def _swap(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new)


# ---------------------------------------------------------------------------------------------------------------------
# Fix 1: a derived global extremum over several swept quantities is never a missing input
# ---------------------------------------------------------------------------------------------------------------------

def _clarification(missing, *, target="PARAM_SWEEP_GLOBAL_EXTREMUM", questions=()):
    return json.dumps({"verdict": "NEEDS_CLARIFICATION", "rationale": "The prompt does not state a maximum value for P_net.",
                       "matched_target_id": target, "missing_required_inputs": list(missing), "questions": list(questions)})


def _feasibility(prompt: str, reply: str):
    async def model(_):
        return reply

    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
        return asyncio.run(evaluate_research_feasibility(prompt, llm_complete=model))


def test_the_extremum_the_request_defines_over_two_swept_quantities_is_recognised():
    assert derived_extremum_symbols(c.DETECTOR_PROMPT) == [(r"$P_{\text{net},\max}$", "global_max", r"$P_{\text{net}}$")]


@pytest.mark.parametrize("missing", [
    ["P_net_max"], [r"P_{\text{net},\max}"], ["numerical value of P_{net,max}"], ["maximum value of P_net"],
])
def test_a_derived_extremum_is_not_a_missing_input(missing):
    out = _feasibility(c.DETECTOR_PROMPT, _clarification(
        missing, questions=["Please provide the numerical value of the maximum, or confirm it is computed over the domain."]))
    assert out.verdict.value == "OPTIMAL_DIRECT"
    assert out.matched_target_id == "PARAM_SWEEP_GLOBAL_EXTREMUM"
    assert out.missing_required_inputs == []


def test_a_genuinely_missing_constant_still_needs_clarification():
    prompt = _swap(c.DETECTOR_PROMPT, r", with detector thermal power penalty per unit area $c_A = 2.5 \times 10^{5}\ \text{W/m}^2$", "")
    out = _feasibility(prompt, _clarification(["c_A"]))
    assert out.verdict.value == "NEEDS_CLARIFICATION" and out.missing_required_inputs == ["c_A"]


def test_only_the_derived_item_is_cleared_when_a_real_input_is_also_missing():
    out = _feasibility(c.DETECTOR_PROMPT, _clarification(["P_net_max", "c_A"]))
    assert out.verdict.value == "NEEDS_CLARIFICATION" and out.missing_required_inputs == ["c_A"]


def test_an_extremum_over_no_stated_finite_box_is_not_derivable():
    prompt = _swap(c.DETECTOR_PROMPT,
                   r"over $w_x \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$ and $w_y \in [5.0 \times 10^{-4}, "
                   r"2.5 \times 10^{-3}]\ \text{m}$. Does there",
                   r"over all positive half-widths. Does there")
    assert derived_extremum_symbols(prompt) == []
    out = _feasibility(prompt, _clarification(["P_net_max"]))
    assert out.verdict.value == "NEEDS_CLARIFICATION"


def test_an_extremum_of_a_different_quantity_does_not_clear_an_unrelated_missing_value():
    out = _feasibility(c.DETECTOR_PROMPT, _clarification(["threshold for the thermal conductivity"]))
    assert out.verdict.value == "NEEDS_CLARIFICATION"


def test_the_planner_asks_for_the_brief_once_when_the_extremum_is_derived():
    replies = [json.dumps({"feasibility": json.loads(_clarification(["P_net_max"])), "expert_prompt": ""}),
               json.dumps({"expert_prompt": "Target: PARAM_SWEEP_GLOBAL_EXTREMUM\n\n## Objective & Quantitative Targets\nDetector."})]
    calls = []

    async def planner(prompt):
        calls.append(prompt)
        return replies[len(calls) - 1]

    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
        out = asyncio.run(_generate_expert_research_prompt(c.DETECTOR_PROMPT, planner))
    assert len(calls) >= 2 and "derived by the engine" in calls[1]
    assert out["feasibility"].verdict.value == "OPTIMAL_DIRECT" and out["expert_prompt"].startswith("Target: PARAM_SWEEP_GLOBAL_EXTREMUM")


def test_the_planner_keeps_the_clarification_when_no_brief_can_be_produced():
    replies = [json.dumps({"feasibility": json.loads(_clarification(["P_net_max"])), "expert_prompt": ""}), json.dumps({"expert_prompt": ""})]
    calls = []

    async def planner(prompt):
        calls.append(prompt)
        return replies[min(len(calls), 2) - 1]

    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
        out = asyncio.run(_generate_expert_research_prompt(c.DETECTOR_PROMPT, planner))
    assert out["feasibility"].verdict.value == "NEEDS_CLARIFICATION" and out["expert_prompt"] == ""


def test_a_threshold_typeset_as_a_product_grounds_its_claim_and_only_its_exact_value():
    quote = r"achieves $A \le 5.5 \times 10^{-6}\ \text{m}^2$"
    prompt = "Does there exist a pair that " + quote + "?"

    def bound(expression):
        return bind_obligation_provenance(prompt, {"id": "c", "expression": expression,
                                                   "provenance": {"origin": "USER_PROMPT", "quote": quote, "thresholds": []}},
                                          question_kind="EXISTENTIAL")["obligation_class"]

    assert bound("A <= 5.5e-06") == "HYPOTHESIS_TARGET"
    assert bound("A <= 5.5e-05") == "AUXILIARY" and bound("A <= 5.5e-07") == "AUXILIARY" and bound("A <= 5.5e-06 + 1.0e-06") == "AUXILIARY"


def test_two_dimensional_global_max_with_erf_certifies_with_all_eight_gates(tmp_path):
    result = _run(c.DETECTOR_PROMPT, c.detector_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    assert certificate["positive_certificate"]["mode"] == "DUAL_MODE2A_EXISTENCE_WITNESS"
    box = certificate["positive_certificate"]["domain"]
    assert box["w_x"] == [5.0e-4, 2.5e-3] and box["w_y"] == [5.0e-4, 2.5e-3]


def test_a_changed_threshold_that_the_quote_does_not_state_is_refused_at_grounding(tmp_path):
    result = _run(c.DETECTOR_PROMPT, c.detector_form(area="5.5e-5"), tmp_path)
    assert result.epistemic_verdict != "VERIFIED_DISCOVERY" and "PLANNING_VALIDATION_FAILED" in _reason(result)


def test_an_unreachable_area_is_never_certified(tmp_path):
    old, new = r"5.5 \times 10^{-6}", r"1.0 \times 10^{-7}"
    form = dict(c.detector_form(area="1.0e-7"), source_quote=c.DETECTOR_QUOTE.replace(old, new))
    result = _run(c.DETECTOR_PROMPT.replace(old, new), form, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_DISCOVERY"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 2: the interval extension of abs
# ---------------------------------------------------------------------------------------------------------------------

def _abs_range(lo: float, hi: float, func: str = "abs") -> tuple[float, float]:
    x = {"kind": "symbol", "name": "x"}
    return _native.evaluate_interval_f64(json.dumps({"kind": "call", "func": func, "args": [x]}), {"x": (lo, hi)})


@pytest.mark.parametrize("lo, hi, expected", [(2.0, 5.0, (2.0, 5.0)), (-5.0, -2.0, (2.0, 5.0)), (-3.0, 7.0, (0.0, 7.0)),
                                              (-9.0, 4.0, (0.0, 9.0)), (0.0, 3.0, (0.0, 3.0)), (-3.0, 0.0, (0.0, 3.0))])
def test_the_interval_of_abs_is_exact(lo, hi, expected):
    assert _abs_range(lo, hi) == expected == _abs_range(lo, hi, "fabs")


def test_absolute_bridge_imbalance_certifies_through_the_universal_interval_proof(tmp_path):
    result = _run(c.BRIDGE_PROMPT, c.bridge_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    positive = certificate["positive_certificate"]
    assert positive["mode"] == "DUAL_MODE2B_UNIVERSAL_INTERVAL" and "NATIVE_INTERVAL_EXTENSION_UNSUPPORTED" not in str(certificate)
    assert 0.0 < positive["certified_margin_lower_bound"] <= 0.5 - 0.4538   # the true worst case is 0.4538 V


@pytest.mark.parametrize("limit, verdict", [("0.46", "VERIFIED_DISCOVERY"), ("0.45", "VERIFIED_FALSIFICATION"),
                                            ("0.40", "VERIFIED_FALSIFICATION")])
def test_the_bridge_bound_is_sharp_on_both_sides_of_the_true_worst_case(tmp_path, limit, verdict):
    form = dict(c.bridge_form(limit), source_quote=c.BRIDGE_QUOTE.replace("0.50", limit))
    result = _run(c.BRIDGE_PROMPT.replace("0.50", limit), form, tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()) and certificate["epistemic_verdict"] == verdict


# ---------------------------------------------------------------------------------------------------------------------
# Fix 3: certified Routh-Hurwitz instability of a 3x3 equilibrium
# ---------------------------------------------------------------------------------------------------------------------

def _jacobian(a1_a2_a3):
    """A companion-form interval Jacobian whose characteristic polynomial is x^3 + a1 x^2 + a2 x + a3 (each coefficient an interval)."""
    (a1l, a1h), (a2l, a2h), (a3l, a3h) = a1_a2_a3
    iv = lambda lo, hi=None: {"lo": lo, "hi": lo if hi is None else hi}  # noqa: E731
    return [[iv(0.0), iv(1.0), iv(0.0)], [iv(0.0), iv(0.0), iv(1.0)], [iv(-a3h, -a3l), iv(-a2h, -a2l), iv(-a1h, -a1l)]]


@pytest.mark.parametrize("coefficients, verdict, method", [
    (((3.0, 3.0), (3.0, 3.0), (10.99, 10.99)), "UNSTABLE", "INTERVAL_ROUTH_HURWITZ_UNSTABLE"),    # a1 a2 - a3 = -1.99 < 0
    (((3.0, 3.0), (3.0, 3.0), (8.9, 9.1)), "UNKNOWN", "INTERVAL_UNDECIDED"),                       # a1 a2 - a3 straddles zero
    (((3.0, 3.0), (3.0, 3.0), (1.0, 1.0)), "STABLE", "INTERVAL_ROUTH_HURWITZ"),
])
def test_the_hurwitz_determinant_decides_instability_only_when_it_is_strictly_negative(coefficients, verdict, method):
    got, how, _ = equilibria._stability({"interval_jacobian": _jacobian(coefficients)}, is_map=False)
    assert (got, how) == (verdict, method)


def test_goodwin_hopf_focus_is_falsified_with_the_certified_unstable_root(tmp_path):
    result = _run(c.GOODWIN_PROMPT, c.goodwin_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates       # phi_nonvac holds: the certified root, not a diverging nominal run, witnesses the model
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"
    assert certificate["falsification_certificate"]["mode"] == "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"
    (root,) = certificate["falsification_certificate"]["equilibria"]
    assert root["stability"] == "UNSTABLE" and root["method"] == "INTERVAL_ROUTH_HURWITZ_UNSTABLE"
    assert all(abs(b - 2.0) < 1e-6 for b in (root["box"]["x_1"][0], root["box"]["x_2"][1], root["box"]["x_3"][0]))


def test_a_goodwin_system_exactly_on_the_hopf_boundary_is_never_decided(tmp_path):
    # V1 = 5 * 4^(1/10) puts the root at x = 4^(1/10), where a1 a2 - a3 = 0: the enclosure straddles zero
    v1, box = repr(5 * 4 ** 0.1), ("1.0", "1.3")
    form = dict(c.goodwin_form(v1, box), source_quote=c.GOODWIN_QUOTE.replace("[1.5, 2.4]", "[1.0, 1.3]"))
    result = _run(c.GOODWIN_PROMPT.replace("2050.0", v1).replace("[1.5, 2.4]", "[1.0, 1.3]"), form, tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert _outcome(result)[0]["positive_certificate"]["failure_reason"] == "NO_CERTIFIED_STABLE_EQUILIBRIUM_AND_ABSENCE_NOT_PROVEN"


def test_a_stable_goodwin_system_is_still_certified_stable(tmp_path):
    form = dict(c.goodwin_form("5.0", ("0.9", "1.4")), source_quote=c.GOODWIN_QUOTE.replace("[1.5, 2.4]", "[0.9, 1.4]"))
    result = _run(c.GOODWIN_PROMPT.replace("2050.0", "5.0").replace("[1.5, 2.4]", "[0.9, 1.4]"), form, tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()) and certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 4: a claim window on the clock does not move the integration start
# ---------------------------------------------------------------------------------------------------------------------

def test_the_clock_starts_at_the_declared_start_not_at_the_edge_of_the_claim_window(tmp_path, monkeypatch):
    from hypo_verify.research import pilot_domain

    seen = []
    original = pilot_domain.propose_domains

    def spy(kernel_code, ir, contract, *args, **kwargs):
        seen.append((dict(zip([s.name for s in sorted(ir.symbols, key=lambda s: (s.slot_index, s.name))], contract.initial_state)),
                     kwargs["user_domains"]))
        return original(kernel_code, ir, contract, *args, **kwargs)

    monkeypatch.setattr(pilot_domain, "propose_domains", spy)
    _run(c.OSCILLATOR_PROMPT, c.oscillator_form(), tmp_path)
    initial, domains = seen[0]
    assert initial["t"] == 0.0 and initial["x"] == 2.0
    assert domains["t"][0] <= 0.0 and domains["t"][1] >= 10.0 - 1e-9


def test_the_post_transient_window_halving_converges_and_a_true_bound_is_never_falsified(tmp_path):
    result = _run(c.OSCILLATOR_PROMPT, c.oscillator_form(), tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "RESOLUTION_UNRESOLVED" not in _reason(result) and "PLANNING_VALIDATION_FAILED" not in _reason(result)
    assert "FORMAL_EVIDENCE_UNVERIFIED" in _reason(result)


def test_a_bound_violated_inside_the_window_is_falsified_by_the_in_window_peak(tmp_path):
    result = _run(c.OSCILLATOR_PROMPT.replace("0.50", "0.10"), c.oscillator_form("0.10"), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"
    peak = certificate["falsification_certificate"]["counterexample_theta"]["x_peak"]
    assert 0.27 < peak < 0.2725            # the peak of |x| over [5, 10] s, not the 2.0 m of the transient before the window


@pytest.mark.parametrize("limit, verdict", [("0.28", "INCONCLUSIVE_UNVERIFIED"), ("0.27", "VERIFIED_FALSIFICATION")])
def test_the_window_bound_is_sharp_around_the_true_post_transient_peak(tmp_path, limit, verdict):
    result = _run(c.OSCILLATOR_PROMPT.replace("0.50", limit), c.oscillator_form(limit), tmp_path)
    assert str(result.epistemic_verdict) == verdict


# ---------------------------------------------------------------------------------------------------------------------
# Fix 4 (second half): the peak of an `abs(state)` observable is the peak magnitude of the state
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("shape", ["A", "B"])
def test_a_windowed_peak_of_an_abs_observable_plans_and_never_certifies_a_true_bound(tmp_path, shape):
    result = _run(c.OSCILLATOR_PROMPT, c.oscillator_core(shape), tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "PLANNING_VALIDATION_FAILED" not in _reason(result) and "ALGEBRAIC_EXECUTABLE_MISMATCH" not in _reason(result)
    assert "FORMAL_EVIDENCE_UNVERIFIED" in _reason(result)


@pytest.mark.parametrize("limit, verdict", [("0.28", "INCONCLUSIVE_UNVERIFIED"), ("0.27", "VERIFIED_FALSIFICATION"),
                                            ("0.10", "VERIFIED_FALSIFICATION")])
def test_the_abs_observable_shape_is_sharp_around_the_in_window_peak(tmp_path, limit, verdict):
    result = _run(c.OSCILLATOR_PROMPT.replace("0.50", limit), c.oscillator_core("A", limit), tmp_path)
    assert str(result.epistemic_verdict) == verdict
    if verdict == "VERIFIED_FALSIFICATION":
        certificate, gates = _outcome(result)
        assert all(gates.values()), gates
        assert 0.27 < certificate["falsification_certificate"]["counterexample_theta"]["x_abs_max_window"] < 0.2725


def test_an_abs_observable_that_something_else_reads_is_kept():
    from hypo_verify.nl.assemble import _lift_linear_trajectory_targets
    from hypo_verify.nl.core_schema import IntentCore
    from tests.audit.authored import eq, fn, q

    payload = c.oscillator_core("A")
    payload["quantities"].append(q("x_twice", "m", "observable"))
    payload["equations"].append(eq("twice", "algebraic_explicit", "x_twice", "2 * x_abs"))
    payload["functionals"].append(fn("twice_peak", "max", "x_twice", "5.0", "10.0"))
    notes: list[str] = []
    out = _lift_linear_trajectory_targets(IntentCore.model_validate(payload), notes)
    assert "x_abs" in {x.name for x in out.quantities} and any(e.lhs == "x_abs" for e in out.equations)
    assert next(f for f in out.functionals if f.name == "x_abs_max_window").op == "abs_max"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 4 (third part): a unit-bearing quantity defined only by a bare number is a fixed parameter, not a mixed-unit equation
# ---------------------------------------------------------------------------------------------------------------------

def _with_window_marks(limit: str = "0.50", marks: tuple[tuple[str, str], ...] = (("t_start", "5.0"), ("t_end", "10.0"))):
    from tests.audit.authored import eq, q

    payload = c.oscillator_core("A", limit)
    for name, number in marks:
        payload["quantities"].append(q(name, "s", "observable"))
        payload["equations"].append(eq(f"set_{name}", "algebraic_explicit", name, number))
    return payload


def test_window_marks_defined_by_bare_numbers_no_longer_fail_the_dimension_check(tmp_path):
    result = _run(c.OSCILLATOR_PROMPT, _with_window_marks(), tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "inhomogeneous" not in _reason(result) and "PLANNING_VALIDATION_FAILED" not in _reason(result)
    assert "RESOLUTION_UNRESOLVED" not in _reason(result)


def test_window_marks_do_not_stop_a_violated_window_bound_from_being_falsified(tmp_path):
    result = _run(c.OSCILLATOR_PROMPT.replace("0.50", "0.10"), _with_window_marks("0.10"), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"


def test_a_literal_assignment_is_a_parameter_only_when_it_is_the_whole_definition():
    from hypo_verify.nl.assemble import _literal_assignments_to_parameters
    from hypo_verify.nl.core_schema import IntentCore
    from tests.audit.authored import eq, q

    def run(extra_q=(), extra_e=(), role="observable", value="", rhs="5.0", form="algebraic_explicit", guard="", unit="s"):
        payload = c.oscillator_core("A")
        payload["quantities"] += [q("t_start", unit, role, value=value), *extra_q]
        payload["equations"] += [dict(eq("set", form, "t_start", rhs), guard=guard), *extra_e]
        notes: list[str] = []
        core = _literal_assignments_to_parameters(IntentCore.model_validate(payload), notes)
        return core, notes

    core, notes = run()
    moved = next(x for x in core.quantities if x.name == "t_start")
    assert (moved.role, moved.value_expr, moved.unit) == ("parameter", "5.0", "s")
    assert not any(e.lhs == "t_start" for e in core.equations) and notes == ["literal_assignment_is_parameter:t_start"]
    # anything that is not a bare number, or not the only definition, is left exactly as written
    for kwargs in (dict(rhs="5.0 * x"), dict(rhs="t"), dict(guard="x > 0"), dict(value="5.0"), dict(role="state"),
                   dict(unit="1"), dict(unit="unknown"), dict(extra_e=[eq("again", "algebraic_explicit", "t_start", "6.0")])):
        core, notes = run(**kwargs)
        assert notes == [] and any(e.lhs == "t_start" for e in core.equations)


def test_a_literal_assignment_is_treated_exactly_like_a_declared_parameter(tmp_path):
    # the conversion adds no leniency: the same quantity declared directly as a parameter gets the same verdict and reason
    from tests.audit.authored import q

    declared = c.oscillator_core("A")
    declared["quantities"] += [q("t_start", "s", "parameter", value="5.0"), q("t_end", "s", "parameter", value="10.0")]
    a = _run(c.OSCILLATOR_PROMPT, declared, tmp_path / "declared")
    b = _run(c.OSCILLATOR_PROMPT, _with_window_marks(), tmp_path / "assigned")
    assert (str(a.epistemic_verdict), _reason(a)) == (str(b.epistemic_verdict), _reason(b))
