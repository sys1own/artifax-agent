"""Sweep-8 regressions and anti-gaming controls (zero LLM calls)."""
from __future__ import annotations

import asyncio
import json
import math
import os
import pathlib
from fractions import Fraction
from unittest import mock

import pytest

from hypo_verify.cli import main as cli_main
from hypo_verify.ir.schema import reserved_alias
from hypo_verify.nl.contracts import IntentClaim
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.fidelity import _check_comparator_polarity
from hypo_verify.nl.frontend import may_clarify
from hypo_verify.nl.target_schemas import target_form_to_intent_core, threshold_core
from hypo_verify.research import falsification as f
from hypo_verify.research import meaningfulness as m
from hypo_verify.research.claim_ledger import extract_claim_ledger, verify_claim_fidelity
from hypo_verify.research.pipeline import HypothesisPipeline
from hypo_verify.research.report import proof_lines
from hypo_verify.research.reporter import _plain_markdown, display_names
from tests import sweep8_cases as c
from tests.audit.authored import _call
from tests.audit.harness import ReplayCaller
from tests.test_edge_case_fixes import PROVIDER_ENV, _formula, _given, _head, _outcome, _run, _swept
from tests.test_falsification_uniqueness_core import fidelity, graph


def _gates_passed(result) -> int:
    return sum(_outcome(result)[1].values())


def _archived(root: pathlib.Path, name: str) -> str:
    return next(root.rglob(name)).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------------- B1
def _boundary(claim, low, high, margin):
    g = graph(claim, mode="BOUNDARY", domain={"x": [low, high]}, roles={"x": "CONTROL_PARAM"})
    evaluate = lambda point: f.WitnessEvaluation(signed_margin=margin(point["x"]), epsilon_total=1e-9)
    return f.certify_phase_boundary(g, evaluate, 1e-6, fidelity=fidelity(1e-9))


RANGE = "40.774719673802245*sin(2.0*x) >= 30.0"


def _range_margin(x):
    return 40.774719673802245 * math.sin(2 * x) - 30


@pytest.mark.parametrize("claim,low,high,margin", [
    (RANGE, 0.10, 3.80, _range_margin),  # three crossings
    ("(x-1.0)*(x-1.7)*(x-3.0) >= 0", 0.5, 3.5, lambda x: (x - 1) * (x - 1.7) * (x - 3)),
    ("(x-1.0)**2*(x-3.0) >= 0", 0.0, 4.0, lambda x: (x - 1) ** 2 * (x - 3)),  # a tangent root outside the bracket
])
def test_a_boundary_with_another_transition_outside_the_bracket_is_not_certified(claim, low, high, margin):
    certificate = _boundary(claim, low, high, margin)
    assert certificate.epistemic_verdict.value == "INCONCLUSIVE_UNVERIFIED"
    assert certificate.failure_reason == "BOUNDARY_UNIQUENESS_UNPROVEN"


@pytest.mark.parametrize("low,high", [(0.10, 0.78), (0.78, 1.45)])
def test_a_single_crossing_is_still_certified_end_to_end(tmp_path, low, high):
    result = _run(c.projectile_prompt(f"{low:.2f}", f"{high:.2f}"), c.projectile_form(f"{low:.2f}", f"{high:.2f}"), tmp_path)
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY" and _gates_passed(result) == 8


@pytest.mark.parametrize("high,reason", [("3.80", "BOUNDARY_UNIQUENESS_UNPROVEN"),
                                         ("1.45", "OPPOSING_CERTIFIED_WITNESSES_REQUIRED")])
def test_a_boundary_trap_stays_open_and_names_why(tmp_path, high, reason):
    result = _run(c.projectile_prompt("0.10", high), c.projectile_form("0.10", high), tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert _outcome(result)[0]["failure_reason"] == reason
    assert f"(`{reason}`)" in result.report and "Critical boundary located" not in result.report


def _named_threshold_form(high):
    base = c.projectile_form("0.10", high)
    prompt = c.projectile_prompt("0.10", high)
    return prompt, dict(base, parameters=base["parameters"] + [_given("R_min", "m", "30.0")],
                        requirement=dict(lhs="R", op=">=", rhs="R_min"), source_quote=prompt[prompt.index("Locate"):])


@pytest.mark.parametrize("high,verdict", [("0.78", "VERIFIED_BOUNDARY_DISCOVERY"), ("3.80", "INCONCLUSIVE_UNVERIFIED")])
def test_a_threshold_the_model_states_by_name_covers_the_prompt_clause(tmp_path, high, verdict):
    prompt, form = _named_threshold_form(high)
    result = _run(prompt, form, tmp_path)
    assert result.epistemic_verdict == verdict
    if verdict == "INCONCLUSIVE_UNVERIFIED":
        assert _outcome(result)[0]["boundary_certificate"]["failure_reason"] == "BOUNDARY_UNIQUENESS_UNPROVEN"


@pytest.mark.parametrize("locked,covered", [
    ({"R_min": 30.0}, True),
    ({"R_min": 25.0}, False),  # the named threshold has another value
    ({"R_min": 25.0, "g": 30.0}, False),  # a matching number the claim never refers to
    ({}, False),
])
def test_only_the_value_of_a_constant_the_claim_names_covers_a_threshold(locked, covered):
    ledger = extract_claim_ledger(r"Does the range satisfy $R \ge 30.0$ m?")
    violations = verify_claim_fidelity(
        ledger, [dict(id="h", expression="R >= R_min", obligation_class="HYPOTHESIS_TARGET")], [],
        {"R": (0.0, 50.0), "R_min": (locked.get("R_min", 0.0), locked.get("R_min", 50.0))}, locked_constants=locked)
    assert ("CLAIM_UNCOVERED" not in {v.code for v in violations}) is covered


def _margin_form(high, expr="R - 30.0", quote=None, requirement=None):
    base = c.projectile_form("0.10", high)
    prompt = c.projectile_prompt("0.10", high)
    return prompt, dict(base, formulas=base["formulas"] + [_formula("S", "m", expr)],
                        requirement=requirement or dict(lhs="S", op=">=", rhs="0"),
                        source_quote=quote or prompt[prompt.index("Locate"):])


@pytest.mark.parametrize("high,verdict", [("0.78", "VERIFIED_BOUNDARY_DISCOVERY"), ("3.80", "INCONCLUSIVE_UNVERIFIED")])
def test_a_margin_draft_is_judged_as_the_threshold_it_equals(tmp_path, high, verdict):
    prompt, form = _margin_form(high)
    result = _run(prompt, form, tmp_path)
    assert result.epistemic_verdict == verdict
    if verdict == "VERIFIED_BOUNDARY_DISCOVERY":
        assert _gates_passed(result) == 8 and "R \\ge 30.0" in result.report
    else:
        assert _outcome(result)[0]["boundary_certificate"]["failure_reason"] == "BOUNDARY_UNIQUENESS_UNPROVEN"


@pytest.mark.parametrize("expr,quote", [
    ("R - 25.0", None),  # not the threshold the question states
    ("30.0 - R", r"($R \ge 30.0\ \text{m}$)"),  # the opposite side of the quoted requirement
    ("R - 30.0", "Locate the critical launch angle boundary"),  # a quote that states no threshold
    ("R / 30.0 - 1.0", None),
])
def test_a_margin_draft_that_does_not_say_what_was_asked_stays_refused(tmp_path, expr, quote):
    prompt, form = _margin_form("0.78", expr, quote)
    assert _run(prompt, form, tmp_path).epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"


def _restated(expr, op, quote, rhs="0"):
    prompt, form = _margin_form("0.78", expr, quote, dict(lhs="S", op=op, rhs=rhs))
    core = target_form_to_intent_core(form, prompt=prompt, notes=[])
    claim = threshold_core(IntentCore.model_validate(core.model_dump()), prompt)[0].claims[0]
    return claim.lhs, claim.op, claim.rhs


def test_the_margin_restatement_is_exact_and_leaves_margin_questions_alone():
    quote = "R at least 30.0 m"
    assert _restated("R - 30.0", ">=", quote) == ("R", ">=", "30.0")
    assert _restated("30.0 - R", "<=", quote) == ("R", ">=", "30.0")
    assert _restated("(v0**2 / g) * sin(2.0 * theta) - 30", ">", quote) == ("(v0**2 / g) * sin(2.0 * theta)", ">", "30")
    # the question itself compares a margin with zero: nothing to restate
    assert _restated("R - 30.0", ">", r"$S = R - 30.0$ and $S \gt 0$ fails") == ("S", ">", "0")
    assert _restated("R - 30.0", ">=", "where R - 30.0 >= 0 stops holding") == ("S", ">=", "0")
    assert _restated("R + 30.0", ">=", quote) == ("S", ">=", "0")


def _margin_sweep(limit, margins, quantifier="forall_domain"):
    """The gap question drafted with margins: ``margins`` is ``(name, expression, comparator)`` against 0."""
    form = c.gap_form("g_p", limit)
    form = dict(form, quantifier=quantifier, formulas=form["formulas"] + [_formula(n, "V/m", e) for n, e, _ in margins],
                conditions=[dict(lhs=n, op=op, rhs="0") for n, _, op in margins])
    return c.gap_prompt("g_p", limit), form


@pytest.mark.parametrize("limit,verdict", [("6000.0", "VERIFIED_DISCOVERY"), ("1000.0", "VERIFIED_FALSIFICATION")])
@pytest.mark.parametrize("expression,op", [("E - {}", "<="), ("{} - E", ">=")])
def test_a_margin_sweep_gets_the_verdict_of_the_threshold_it_equals(tmp_path, limit, verdict, expression, op):
    prompt, form = _margin_sweep(limit, [("M", expression.format(limit), op)])
    result = _run(prompt, form, tmp_path)
    assert result.epistemic_verdict == verdict and _gates_passed(result) == 8


@pytest.mark.parametrize("margins", [
    [("M", "6000.0 - E", "<=")],  # the opposite side of what was asked
    [("M", "E - 10.0", "<=")],  # another threshold
    [("M", "E - 6000.0", "<="), ("N", "6000.0 - E", "<=")],  # a second condition nobody asked for
])
def test_a_margin_sweep_that_does_not_say_what_was_asked_stays_refused(tmp_path, margins):
    prompt, form = _margin_sweep("6000.0", margins)
    assert _run(prompt, form, tmp_path).epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"


def test_only_boundary_and_static_sweep_claims_are_restated():
    prompt, form = _margin_sweep("6000.0", [("M", "E - 6000.0", "<=")])
    core = IntentCore.model_validate(target_form_to_intent_core(form, prompt=prompt, notes=[]).model_dump())
    claim = threshold_core(core, prompt)[0].claims[0]
    assert (claim.lhs, claim.op, claim.rhs) == ("E", "<=", "6000.0")
    trajectory = core.model_copy(update={"claims": [core.claims[0].model_copy(update={"time_scope": "always"})]})
    other = core.model_copy(update={"archetype_hint": "FIXED_POINT"})
    assert threshold_core(trajectory, prompt)[1] == () and threshold_core(other, prompt)[1] == ()


# ------------------------------------------------------------------------------- direction of every compound condition
ONE_WAY = r"Does $E \le 6000.0$ V/m hold"
TWO_WAYS = r"Does $E \le 6000.0$ V/m and $G \ge 500.0$ V/m hold"


def _agrees(predicate, quote, **ranges):
    claim = IntentClaim.model_construct(predicate_expr=predicate, source_quote=quote)
    return _check_comparator_polarity(
        claim, {name: (Fraction(str(low)), Fraction(str(high))) for name, (low, high) in ranges.items()})


@pytest.mark.parametrize("predicate,quote", [
    ("(E <= 6000.0) and (E >= 6000.0)", ONE_WAY),
    ("(E >= 6000.0) and (E <= 6000.0)", ONE_WAY),
    ("E <= 6000.0 and 6000.0 <= E", ONE_WAY),
    ("(E <= 6000.0) and (G >= 500.0) and (E >= 6000.0)", TWO_WAYS),  # a question with both directions
    ("(E >= 6000.0) and (G >= 500.0)", TWO_WAYS),
    ("(E <= 6000.0) and (x >= 1.5)", ONE_WAY),  # the other side, and narrower than the declared range of x
])
def test_a_condition_on_the_wrong_side_is_drift_wherever_it_stands(predicate, quote):
    assert not _agrees(predicate, quote, x=(1, 2))


@pytest.mark.parametrize("predicate,quote", [
    ("E <= 6000.0", ONE_WAY),
    ("(E <= 6000.0) and (G >= 500.0)", TWO_WAYS),
    ("(6000.0 >= E) and (500.0 <= G)", TWO_WAYS),
    ("(x_1 >= 2) and (y >= 1)", "with x_1 >= 2 and y >= 1"),  # the digit of a name is not a threshold
    ("(y >= 1.5) and (x <= 2)", "a point with y >= 1.5"),  # repeats the declared range of x
    ("(y >= 1) and (y <= 2)", "a point with y in [1, 2]"),  # the quote states no direction
])
def test_compound_claims_that_say_what_was_asked_still_pass(predicate, quote):
    assert _agrees(predicate, quote, x=(1, 2))


@pytest.mark.parametrize("conditions", [[("E", "<=", "6000.0"), ("E", ">=", "6000.0")],
                                        [("E", ">=", "6000.0"), ("E", "<=", "6000.0")]])
def test_an_unasked_condition_cannot_falsify_a_true_claim(tmp_path, conditions):
    form = dict(c.gap_form("g_p", "6000.0"), conditions=[dict(lhs=a, op=op, rhs=r) for a, op, r in conditions])
    result = _run(c.gap_prompt("g_p", "6000.0"), form, tmp_path)
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "E_PREDICATE_DRIFT" in json.dumps(result.meaningfulness_certificate.model_dump(mode="json"))


# ---------------------------------------------------------------------------------------------------- E1 + E2 + C1
@pytest.mark.parametrize("limit,verdict", [
    ("5000.0", "VERIFIED_DISCOVERY"), ("4668.0", "VERIFIED_DISCOVERY"),
    ("4667.0", "VERIFIED_FALSIFICATION"), ("4000.0", "VERIFIED_FALSIFICATION"),
])
def test_child_langmuir_with_small_physical_constants(tmp_path, limit, verdict):
    result = _run(c.cl_prompt(limit), c.cl_form(limit), tmp_path)
    assert result.epistemic_verdict == verdict and _gates_passed(result) == 8
    assert not [a for a in result.blueprint.assumptions_ledger or [] if a.source == "LLM_DOMAIN_DEFAULT"]
    assert "d_q" not in result.report and "e_q" not in result.report


def test_a_wrong_unit_in_the_formula_is_still_rejected(tmp_path):
    form = c.cl_form(current="(4.0 / 9.0) * eps0 * sqrt(2.0 * e) / m_e * V**1.5 / d**2")
    assert _run(c.cl_prompt(), form, tmp_path).epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"


@pytest.mark.parametrize("name,constant", [("m_e", 9.1e-31), ("k_B", 1.38e-23), ("h", 6.6e-34), ("e", -1.6e-19)])
def test_a_tiny_nonzero_constant_is_a_valid_divisor(name, constant):
    box = {"x": (1.0, 2.0), name: (constant, constant)}
    assert m._native_equation_domain_valid(m._parse(f"x / {name}"), box, frozenset({name}))


@pytest.mark.parametrize("expression,box,constants", [
    ("x / (V - V)", {"x": (1.0, 2.0), "V": (100.0, 400.0)}, frozenset()),
    ("1 / d", {"d": (0.0, 1.0)}, frozenset()),
    ("x / k", {"x": (1.0, 2.0), "k": (0.0, 0.0)}, frozenset({"k"})),
    ("x / w", {"x": (1.0, 2.0), "w": (1e-20, 1e-20)}, frozenset()),  # tiny, but not a sealed constant
])
def test_a_divisor_that_can_be_clamped_or_is_zero_stays_refused(expression, box, constants):
    assert not m._native_equation_domain_valid(m._parse(expression), box, constants)


@pytest.mark.parametrize("name", ["d", "g_p"])
@pytest.mark.parametrize("limit,verdict", [("6000.0", "VERIFIED_DISCOVERY"), ("1000.0", "VERIFIED_FALSIFICATION")])
def test_a_reserved_name_keeps_its_stated_range_and_its_name(tmp_path, name, limit, verdict):
    result = _run(c.gap_prompt(name, limit), c.gap_form(name, limit), tmp_path)
    assert result.epistemic_verdict == verdict and _gates_passed(result) == 8
    assert not [a for a in result.blueprint.assumptions_ledger or [] if a.source == "LLM_DOMAIN_DEFAULT"]
    assert f"`{name}` in [0.002, 0.01]" in result.report and "d_q" not in result.report


def test_reserved_aliases_and_display_names():
    assert [reserved_alias(name) for name in ("d", "e", "d2", "g_p")] == ["d_q", "e_q", "d_2", None]
    sci_ir = {"symbols": [{"name": "d_q", "display_symbol": "d"}]}
    assert display_names(r"`d_q` $d_{q}$ d\_q obs_d_q d_q_max rd_q", sci_ir) == "`d` $d$ d obs_d d_q_max rd_q"


# ----------------------------------------------------------------------------------------------------------- E4, E5
@pytest.mark.parametrize("limit,verdict", [
    ("0.45", "VERIFIED_FALSIFICATION"),  # needs both rate constants at a corner together
    ("0.15", "VERIFIED_FALSIFICATION"),
    ("0.56", "INCONCLUSIVE_UNVERIFIED"),  # true universal ODE claims are still not provable
])
def test_two_parameter_trajectory_counterexamples(tmp_path, limit, verdict):
    result = _run(c.reactor_prompt(limit), c.reactor_form(limit), tmp_path)
    assert result.epistemic_verdict == verdict
    if verdict == "VERIFIED_FALSIFICATION":
        assert _gates_passed(result) == 8


@pytest.mark.parametrize("limit,verdict", [
    ("1.000001", "VERIFIED_FALSIFICATION"), ("1.001", "VERIFIED_FALSIFICATION"), ("1.2", "VERIFIED_FALSIFICATION"),
    ("1.0", "INCONCLUSIVE_UNVERIFIED"),  # the maximum is exactly 1: no margin either way
])
def test_transcendental_existence_claims_above_the_maximum(tmp_path, limit, verdict):
    result = _run(c.filter_prompt(limit), c.filter_form(limit), tmp_path)
    assert result.epistemic_verdict == verdict
    if verdict == "VERIFIED_FALSIFICATION":
        assert _outcome(result)[0]["falsification_certificate"]["mode"] == "MODE2B_EXHAUSTIVE_ENCLOSURE"


def test_feasibility_probes_past_a_midpoint_the_environment_excludes():
    g = graph("y >= 0", equations={"y": "exp(x)"}, domain={"x": [0, 2], "y": [0, 10]},
              roles={"y": "DERIVED_OBSERVABLE"}, environment=("x >= 1.9",), archetype="PARAM_SWEEP")
    box = {name: tuple(bounds) for name, bounds in g.omega.items()}
    probes = list(f._probe_boxes(g, box))
    assert not f._pointwise_model_certified(g, probes[0])
    assert any(f._pointwise_model_certified(g, probe) for probe in probes)
    assert f._model_feasibility(g, box) == "SAT"


# ------------------------------------------------------------------------------------------------------------ N1, N2
def _run_with_repair(prompt, form, root, questions=()):
    repair = {"schema_version": "invar.edit_script.v1", "edits": [], "residual_clarification": list(questions)}
    calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", form)]
    calls += [_call("nl_stage2_core_sample", form)] * 2
    calls += [_call("nl_repair_1", repair), _call("nl_repair_2", repair)]
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3"}):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(root, workspace_root=root, nl_caller=ReplayCaller({"calls": calls}))
        return asyncio.run(pipe.plan_and_run(prompt))


def test_a_repair_that_gives_up_does_not_turn_a_gamed_claim_into_a_question(tmp_path):
    form = dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="forall_domain",
        parameters=[_given("v0", "m/s", "20.0"), _given("g", "m/s^2", "9.81")],
        searched=[_swept("theta", "1", "0.10", "1.45")], formulas=[_formula("R", "m", "(v0**2 / g) * sin(2.0 * theta)")],
        extrema=[], conditions=[dict(lhs="R", op=">=", rhs="30.0")], claim_unit="m",
        source_quote=r"($R \ge 30.0\ \text{m}$)")
    result = _run_with_repair(c.projectile_prompt("0.10", "1.45"), form, tmp_path,
                              ["No threshold over the angle domain is specified."])
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "E_GAMED_CLAIM_DEMOTION" in json.dumps(result.meaningfulness_certificate.model_dump(mode="json"))


def test_only_something_the_user_can_supply_is_asked():
    class Diagnostic:
        def __init__(self, code):
            self.error_code = code

    assert may_clarify([Diagnostic("E_UNDERDETERMINED_SYSTEM")], ["What is v0?"])
    assert may_clarify([], ["What is v0?"])
    assert not may_clarify([Diagnostic("E_UNDERDETERMINED_SYSTEM"), Diagnostic("E_GAMED_CLAIM_DEMOTION")], ["What is v0?"])
    assert not may_clarify([Diagnostic("E_UNDERDETERMINED_SYSTEM")], [])


def test_a_clarification_run_is_archived_and_verifies_as_not_admissible(tmp_path, capsys):
    prompt = c.projectile_prompt("0.10", "0.78").replace(r" with initial speed $v_0 = 20.0\ \text{m/s}$", "")
    form = dict(c.projectile_form("0.10", "0.78"), verdict="NEEDS_CLARIFICATION", note="The launch speed v0 is not given.")
    result = _run_with_repair(prompt, form, tmp_path)
    assert result.epistemic_verdict == "NEEDS_CLARIFICATION"
    assert "Violated Boundary:" not in result.report
    capsys.readouterr()
    cli_main(["--workspace", str(tmp_path), "vault", "verify", result.run_id])
    assert "manifest ok; not admissible" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------------------ R1-R13
@pytest.fixture(scope="module")
def cascade(tmp_path_factory):
    root = tmp_path_factory.mktemp("cascade")
    return _run(c.CASCADE_PROMPT, c.cascade_form(), root), root


def test_balance_residuals_are_never_shown_as_concentrations(cascade):
    result, _ = cascade
    assert result.epistemic_verdict == "VERIFIED_DISCOVERY" and _gates_passed(result) == 8
    assert "residual of each balance equation" in result.report
    assert "-0.269231" not in result.report and "| `x_1` |" not in result.report and "obs_x_1" not in result.report


def test_report_lists_equations_property_parameters_and_original_names(cascade):
    report = cascade[0].report
    assert "claim_1_1` |" not in report and "obs_claim_" not in report
    assert "(balance of `x_1`)" in report and "`0 = ((a * x_1) - (d * x_2))`" in report
    assert "unique, locally asymptotically stable equilibrium" in report.split("**Claim as asked:**")[0]
    assert "d_q" not in report
    parameters = report.split("**Parameters used in the sealed model:**")[1].split("**State variables**")[0]
    assert "`V` = 4" in parameters and "`x_1`" not in parameters
    assert "energy_drift" not in report and "max_abs_change" not in report
    assert "stage1/static/" in report and "rk4_ode" not in report


def test_the_archived_compile_report_names_the_compiled_target(cascade):
    assert json.loads(_archived(cascade[1], "nl_compile_report.json"))["matched_target_id"]


def test_trajectory_reports_separate_states_and_clock_from_parameters(tmp_path):
    report = _run(c.reactor_prompt(), c.reactor_form(), tmp_path).report
    assert "maximum of `C_B` over t in [0, 20]" in report
    parameters = report.split("**Parameters used in the sealed model:**")[1].split("**Quantities the model computes**")[0]
    assert "`k_1`" in parameters and "`C_A`" not in parameters
    assert "initial value 0.95" in report and "obs_t=" not in report and "| `t` |" not in report
    assert "`d(C_A)/dt = " in report


def test_coverage_and_prose_formatting():
    class Positive:
        mode, passed, certified_margin_lower_bound, domain_coverage = "DUAL_MODE2B_UNIVERSAL_INTERVAL", True, 1.0, 1.0
        domain, boxes_evaluated, certified_subbox_count = {"x": (0.0, 1.0)}, 1, 1

    class Certificate:
        positive_certificate, falsification_certificate = Positive(), None

    text = "\n".join(proof_lines(Certificate()))
    assert "**Domain coverage:** 100% of the domain" in text and "1 of" not in text
    assert _plain_markdown("max C_B <= 0.45 mol/m^3, see `C_B` and $x_1$") == r"max C\_B <= 0.45 mol/m\^3, see `C_B` and $x_1$"
