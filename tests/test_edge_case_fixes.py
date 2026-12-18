"""Offline regression and anti-gaming tests (0 LLM calls) for three edge-case defects:

1. LaTeX-subscripted domains read as unstated, and a null baseline asked for where the model is undefined.
2. A boundary-discovery question routed away from ``FIXED_POINT_BOUNDARY``; math placeholders shown to the user.
3. Parameter-free ODE trajectory claims that the Vault could not classify.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import re
import tempfile
from unittest import mock

import pytest

from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.fidelity import asks_boundary_discovery, check_fidelity
from hypo_verify.nl.target_schemas import classify_target
from hypo_verify.research import meaningfulness as m
from hypo_verify.research import uniqueness as u
from hypo_verify.research.claim_ledger import extract_claim_ledger, latex_identifier_view
from hypo_verify.research.feasibility import evaluate_research_feasibility
from hypo_verify.research.pipeline import HypothesisPipeline
from tests.audit.authored import _call, claim, core, eq, q
from tests.audit.harness import ReplayCaller

PROVIDER_ENV = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY",
                "HYPO_API_KEY", "INVAR_API_KEY")


def _run(prompt: str, form: dict, root: pathlib.Path):
    calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", form)]
    calls += [_call("nl_stage2_core_sample", form), _call("nl_stage2_core_sample", form)]
    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core", "HYPO_NL_SAMPLE_N": "3"}):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(root, workspace_root=root, nl_caller=ReplayCaller({"calls": calls}))
        return asyncio.run(pipe.plan_and_run(prompt))


def _outcome(result):
    certificate = result.meaningfulness_certificate
    return certificate.model_dump(mode="json"), m.meaningfulness_gates(certificate)


def _given(name, unit, value, sign="positive"):
    return dict(name=name, unit=unit, value=value, sign=sign, origin="user_explicit")


def _swept(name, unit, low, high):
    return dict(name=name, unit=unit, low=low, high=high, sign="positive")


def _formula(name, unit, expr):
    return dict(name=name, unit=unit, expr=expr, origin="user_explicit")


def _head(version, domain="PHYSICS_THERMO"):
    return dict(schema_version=version, reasoning_notes="", verdict="FORMALISED", note="", problem_summary="replay",
                scientific_domain=domain)


# ---------------------------------------------------------------------------------------------------------------------
# Fix 1: LaTeX-aware domain grounding and the null baseline
# ---------------------------------------------------------------------------------------------------------------------

HEAT_PROMPT = (
    r"Consider transient 1D heat diffusion into a semi-infinite ceramic heat shield initially at uniform temperature "
    r"$T_i = 300.0\ \text{K}$ exposed to a constant surface temperature $T_s = 1200.0\ \text{K}$, with thermal diffusivity "
    r"$\alpha = 1.0 \times 10^{-6}\ \text{m}^2/\text{s}$. At interior depth $x \in [0.02, 0.05]\ \text{m}$ and exposure "
    r"duration $t_{\text{exp}} \in [10.0, 100.0]\ \text{s}$, the dimensionless similarity variable is "
    r"$\eta = x / (2.0 \sqrt{\alpha t_{\text{exp}}})$ and the interior temperature is $T = T_i + (T_s - T_i) "
    r"\operatorname{erfc}(\eta)$. Does the interior temperature satisfy $T \le 460.0\ \text{K}$ for all depths "
    r"$x \in [0.02, 0.05]\ \text{m}$ and all exposure durations $t_{\text{exp}} \in [10.0, 100.0]\ \text{s}$?"
)
HEAT_PROMPT_NO_DURATION = HEAT_PROMPT.replace(r" \in [10.0, 100.0]\ \text{s}", "")

HEAT_FORM = dict(
    _head("invar.form.sweep.v1"), quantifier="forall_domain",
    parameters=[_given("T_i", "K", "300.0"), _given("T_s", "K", "1200.0"), _given("alpha", "m^2/s", "1.0e-6")],
    searched=[_swept("x", "m", "0.02", "0.05"), _swept("t_exp", "s", "10.0", "100.0")],
    formulas=[_formula("eta", "1", "x / (2.0 * sqrt(alpha * t_exp))"), _formula("T", "K", "T_i + (T_s - T_i) * erfc(eta)")],
    extrema=[], conditions=[dict(lhs="T", op="<=", rhs="460.0")], claim_unit="K",
    source_quote=r"Does the interior temperature satisfy $T \le 460.0\ \text{K}$ for all depths $x \in [0.02, 0.05]\ \text{m}$")


@pytest.mark.parametrize("text, name", [
    (r"$t_{\text{exp}} \in [10.0, 100.0]\ \text{s}$", "t_exp"),
    (r"$t_\mathrm{exp} \in [10, 100]$", "t_exp"),
    (r"$t_{exp} \in \left[10, 100\right]$", "t_exp"),
    (r"$V_{\mathrm{th}} \in\, [10, 100]$", "V_th"),
    (r"$\theta_{\max} \in [10, 100]$", "theta_max"),
    (r"$\alpha \in [10, 100]$", "alpha"),
])
def test_latex_identifiers_in_stated_domains_are_read(text, name):
    assert extract_claim_ledger(text).intervals == {name: (10.0, 100.0)}


def test_latex_view_is_read_only_for_pinned_literals_and_claims():
    text = r"$K_{\text{eq}} = 3.0$ and $t_{\text{exp}} \le 5.0$"
    ledger = extract_claim_ledger(text)
    assert latex_identifier_view(text) != text
    for item in (*ledger.pinned_literals, *ledger.claim_clauses):
        assert text[item.span[0]:item.span[1]]  # spans stay anchored on the prompt itself
    assert ledger.intervals == {}


def test_stated_latex_domain_certifies_the_two_input_sweep(tmp_path):
    result = _run(HEAT_PROMPT, HEAT_FORM, tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    assert certificate["positive_certificate"]["mode"] == "DUAL_MODE2B_UNIVERSAL_INTERVAL"
    assert not [r for r in (result.blueprint.assumptions_ledger or []) if r.source == "LLM_DOMAIN_DEFAULT"]
    # zeroing t_exp would divide by zero: the null baseline holds it at its stated lower end and says so
    baseline = m.synthesize_null_baseline({}, result.ihcg, 1)
    assert baseline.parameter_overrides == {"x": 0.0, "t_exp": 10.0}
    assert "t_exp=10.0 held" in baseline.description


def test_omitted_domain_stays_assumed_and_blocks_certification(tmp_path):
    result = _run(HEAT_PROMPT_NO_DURATION, HEAT_FORM, tmp_path)
    certificate, gates = _outcome(result)
    assert [r.symbol_or_field for r in result.blueprint.assumptions_ledger if r.source == "LLM_DOMAIN_DEFAULT"] == ["t_exp"]
    assert certificate["epistemic_verdict"] == "INCONCLUSIVE_UNVERIFIED"
    assert not all(gates.values())
    assert not (certificate.get("positive_certificate") or {}).get("passed")
    # with a range nobody stated, the null request is unchanged and fidelity still fails closed on it
    assert m.synthesize_null_baseline({}, result.ihcg, 1).parameter_overrides == {"x": 0.0, "t_exp": 0.0}


def test_swept_inputs_written_as_fixed_parameters_without_a_value_are_swept(tmp_path):
    # seen live: on the full contract the two swept inputs came back as `parameter` with a range and no value
    payload = core(
        archetype_hint="PARAM_SWEEP",
        quantities=[q("T_i", "K", "parameter", "300.0"), q("T_s", "K", "parameter", "1200.0"),
                    q("alpha", "m^2/s", "parameter", "1.0e-6"), q("x", "m", "parameter", low="0.02", high="0.05"),
                    q("t_exp", "s", "parameter", low="10.0", high="100.0"), q("eta", "1", "observable"),
                    q("T", "K", "observable")],
        equations=[eq("eta", "algebraic_explicit", "eta", "x / (2.0 * sqrt(alpha * t_exp))"),
                   eq("T", "algebraic_explicit", "T", "T_i + (T_s - T_i) * erfc(eta)")],
        claims=[claim("T", "<=", "460.0", r"Does the interior temperature satisfy $T \le 460.0\ \text{K}$ for all depths "
                      r"$x \in [0.02, 0.05]\ \text{m}$", "K", time_scope="none")])
    # Stage 1 named no target the wording confirms: force the full contract
    with mock.patch("hypo_verify.nl.frontend_core.classify_target", return_value=None):
        certificate, gates = _outcome(_run(HEAT_PROMPT, payload, tmp_path))
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"


# ---------------------------------------------------------------------------------------------------------------------
# Fix 2: boundary discovery
# ---------------------------------------------------------------------------------------------------------------------

CABLE_PROMPT = (
    r"Consider a suspended elastic mooring cable spanning half-width $L = 50.0\ \text{m}$ with linear weight density "
    r"$w = 25.0\ \text{N/m}$, axial stiffness $K_a = 5.0 \times 10^{4}\ \text{N}$, and variable horizontal tension "
    r"$H \in [800.0, 2800.0]\ \text{N}$. The dimensionless catenary ratio is $\xi = w L / H$, the unstretched arc "
    r"length is $L_{\text{arc}} = 2.0 (H / w) \sinh(\xi)$, the maximum anchor tension is $T_{\max} = H \cosh(\xi)$, "
    r"and the stretched cable length is $L_{\text{eff}} = L_{\text{arc}} (1.0 + 0.5 (H + T_{\max}) / K_a)$. Locate "
    r"the critical horizontal tension boundary $H_{\text{crit}} \in [800.0, 2800.0]\ \text{N}$ separating feasible "
    r"cable length ($L_{\text{eff}} \le 115.0\ \text{m}$) from excess length ($L_{\text{eff}} > 115.0\ \text{m}$)."
)

CABLE_FORM = dict(
    _head("invar.form.boundary.v1", "ENGINEERING_CTRL"), swept=_swept("H", "N", "800.0", "2800.0"),
    parameters=[_given("L", "m", "50.0"), _given("w", "N/m", "25.0"), _given("K_a", "N", "5.0e4")],
    formulas=[_formula("xi", "1", "w * L / H"), _formula("L_arc", "m", "2.0 * (H / w) * sinh(xi)"),
              _formula("T_max", "N", "H * cosh(xi)"), _formula("L_eff", "m", "L_arc * (1.0 + 0.5 * (H + T_max) / K_a)")],
    requirement=dict(lhs="L_eff", op="<=", rhs="115.0"), claim_unit="m",
    source_quote=r"feasible cable length ($L_{\text{eff}} \le 115.0\ \text{m}$) from excess length ($L_{\text{eff}} > 115.0\ \text{m}$)",
    report=[dict(quantity="H", source_quote="Locate the critical horizontal tension boundary")])


@pytest.mark.parametrize("suggested", [None, "PARAM_SWEEP_UNIVERSAL", "FIXED_POINT_STABILITY", "FIXED_POINT_BOUNDARY"])
def test_boundary_wording_decides_the_target(suggested):
    assert classify_target(CABLE_PROMPT, suggested=suggested) == "FIXED_POINT_BOUNDARY"
    assert classify_target(CABLE_PROMPT.replace("Locate the", "Find the"), suggested=suggested) == "FIXED_POINT_BOUNDARY"


@pytest.mark.parametrize("prompt", [
    HEAT_PROMPT,
    "Locate the maximum of y = x^2 for x in [0, 1].",
    "Find the critical gain k in [0, 1] separating decay from growth of dx/dt = (k - 0.5) x.",
])
def test_other_questions_are_not_boundary_discovery(prompt):
    assert not asks_boundary_discovery(prompt)


def test_feasibility_names_the_boundary_target():
    async def model_reply(_):
        return json.dumps({"verdict": "OPTIMAL_DIRECT", "rationale": "fine", "matched_target_id": None})

    offline = asyncio.run(evaluate_research_feasibility(CABLE_PROMPT, use_llm=False))
    routed = asyncio.run(evaluate_research_feasibility(CABLE_PROMPT, llm_complete=model_reply))
    assert offline.matched_target_id == routed.matched_target_id == "FIXED_POINT_BOUNDARY"


def test_a_boundary_question_never_compiles_without_its_claim():
    payload = core(
        question_kind="COMPUTE", archetype_hint="ALGEBRAIC_CLOSURE",
        quantities=[q("H", "N", "sweep_param", "", low="800.0", high="2800.0"), q("w", "N/m", "parameter", "25.0"),
                    q("xi", "1", "observable")],
        equations=[eq("xi", "algebraic_explicit", "xi", "w * 50.0 / H")],
        claims=[claim("xi", "<=", "115.0", r"excess length ($L_{\text{eff}} > 115.0\ \text{m}$)", "m",
                      role="REQUESTED_QUANTITY", quantifier="point_eval", time_scope="none")])
    assembled = assemble_blueprint(IntentCore.model_validate(payload), user_prompt=CABLE_PROMPT)
    fidelity = check_fidelity(assembled.blueprint, user_prompt=CABLE_PROMPT, mode="research")
    assert not fidelity.ok
    assert any("boundary_threshold" in d.math_explanation for d in fidelity.diagnostics)


def test_cable_boundary_is_certified_without_placeholders(tmp_path):
    result = _run(CABLE_PROMPT, CABLE_FORM, tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_BOUNDARY_DISCOVERY"
    boundary = certificate["boundary_certificate"]
    ends = sorted(boundary[side]["H"] for side in ("valid_witness_theta", "falsified_witness_theta"))
    assert 1567.0 < ends[0] <= ends[1] < 1568.0 and ends[1] - ends[0] < 1e-2
    assert result.blueprint.falsifiable_hypothesis == "L_eff <= 115.0"
    assert not re.search(r"\bM\d+\b", result.blueprint.falsifiable_hypothesis)


def test_a_threshold_written_as_a_named_constant_is_read_not_computed(tmp_path):
    # seen live: `L_threshold = 115` is read only by the claim, so the kernel never writes its slot
    form = copy.deepcopy(CABLE_FORM)
    form["parameters"].append(_given("L_threshold", "m", "115.0"))
    form["requirement"] = dict(lhs="L_eff", op="<=", rhs="L_threshold")
    result = _run(CABLE_PROMPT, form, tmp_path)
    certificate, gates = _outcome(result)
    assert result.blueprint.slot_roles == {"L_threshold": "read_only_parameter"}
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_BOUNDARY_DISCOVERY"




# ---------------------------------------------------------------------------------------------------------------------
# Fix 3: parameter-free ODE trajectory claims
# ---------------------------------------------------------------------------------------------------------------------

SAG_PROMPT = (
    r"Consider a coupled nonlinear microbial oxygen-sag ODE system for organic substrate concentration $L(t)$ and "
    r"dissolved oxygen concentration $O(t)$ (both in $\text{mol/m}^3$) over $t \in [0.0, 15.0]\ \text{s}$: "
    r"$dL/dt = -k_d L O / (K_O + O)$ and $dO/dt = k_r (O_{\text{sat}} - O) - k_d L O / (K_O + O)$, with uptake rate "
    r"$k_d = 1.2\ \text{s}^{-1}$, reaeration rate $k_r = 0.35\ \text{s}^{-1}$, half-saturation constant "
    r"$K_O = 1.0\ \text{mol/m}^3$, saturation oxygen concentration $O_{\text{sat}} = 8.0\ \text{mol/m}^3$, and initial "
    r"conditions $L(0) = 8.0\ \text{mol/m}^3$ and $O(0) = 6.0\ \text{mol/m}^3$. Does the dissolved oxygen "
    r"concentration satisfy $\min O(t) \ge 3.5\ \text{mol/m}^3$ over $t \in [0.0, 15.0]\ \text{s}$?"
)


def _sag(substrate="L", oxygen="O", *, replace=(), k_d="1.2", k_r="0.35", t_end="15.0", time_unit="s"):
    """The oxygen-sag question and its form with the states renamed and/or numbers restated."""
    names = {"L": substrate, "O": oxygen}

    def rename(text):
        return re.sub(r"\b([LO])(?=\(|\b)(?!_)", lambda x: names[x.group(1)], text)

    prompt = SAG_PROMPT
    for old, new in replace:
        assert old in prompt, old
        prompt = prompt.replace(old, new)
    prompt = rename(prompt)
    quote = prompt[prompt.index("Does the dissolved"):].rstrip("?")
    form = dict(
        _head("invar.form.ode.v1", "BIOCHEM_SYSTEMS"), time_name="t", time_unit=time_unit, t_start="0.0", t_end=t_end,
        parameters=[_given("k_d", f"1/{time_unit}", k_d), _given("k_r", f"1/{time_unit}", k_r),
                    _given("K_O", "mol/m^3", "1.0"), _given("O_sat", "mol/m^3", "8.0")],
        searched=[],
        states=[dict(name=substrate, unit="mol/m^3", initial="8.0", sign="nonnegative"),
                dict(name=oxygen, unit="mol/m^3", initial="6.0", sign="nonnegative")],
        rates=[dict(state=substrate, expr=rename("-k_d * L * O / (K_O + O)"), guard=""),
               dict(state=oxygen, expr=rename("k_r * (O_sat - O) - k_d * L * O / (K_O + O)"), guard="")],
        formulas=[], functionals=[dict(name=f"{oxygen}_min", op="min", of=oxygen, window_low="", window_high="")],
        quantifier="forall_domain", conditions=[dict(lhs=f"{oxygen}_min", op=">=", rhs="3.5")], claim_unit="mol/m^3",
        source_quote=quote)
    return prompt, form


def test_trajectory_claims_are_classified_and_duplicates_still_rejected(tmp_path):
    def run(*args, **kwargs):
        certificate, gates = _outcome(_run(*_sag(*args, **kwargs), tmp_path))
        audit = certificate["uniqueness_audit"]
        return certificate["epistemic_verdict"], audit["vault_class"], gates

    verdict, vault_class, gates = run()
    assert (verdict, vault_class) == ("VERIFIED_FALSIFICATION", "NOVEL_FIRST_IN_VAULT") and all(gates.values()), gates

    minutes = dict(
        k_d="72.0", k_r="21.0", t_end="0.25", time_unit="min",
        replace=[(r"1.2\ \text{s}^{-1}", r"72.0\ \text{min}^{-1}"), (r"0.35\ \text{s}^{-1}", r"21.0\ \text{min}^{-1}"),
                 (r"[0.0, 15.0]\ \text{s}", r"[0.0, 0.25]\ \text{min}")])
    for restated in (run("S", "C"), run(**minutes)):
        verdict, vault_class, gates = restated
        assert (verdict, vault_class) == ("INCONCLUSIVE_UNVERIFIED", "EXACT_ALGEBRAIC_DUPLICATE")
        assert not gates["phi_novel"]

    for changed in (dict(k_d="1.5", replace=[("k_d = 1.2", "k_d = 1.5")]),
                    dict(t_end="12.0", replace=[("[0.0, 15.0]", "[0.0, 12.0]")])):
        verdict, vault_class, gates = run(**changed)
        assert (verdict, vault_class) == ("VERIFIED_FALSIFICATION", "NOVEL_INDEPENDENT") and all(gates.values()), gates


def _problem(rates, initial, scales, *, horizon=15.0, threshold=0.5, op=">=", functional="min", observable=None,
             constants=None, scale=None):
    states = tuple(rates)
    watched = observable or states[0]
    return u.TrajectoryProblem(
        states=states, rates=rates, constants=constants or {}, initial=initial, scales=scales, clock="t", t0=0.0,
        horizon=horizon, claims=(u.TrajectoryClaim(
            functional=functional, fold_abs=False, observable=watched, scale=scale or scales[watched], window=None,
            comparator=op, threshold=threshold),))


def test_trajectory_problem_comparison_is_name_and_rewrite_free():
    base = _problem({"x": "k*x/(K+x) - a*x*y", "y": "a*x*y - y"}, {"x": 2.0, "y": 1.0}, {"x": 2.0, "y": 1.0},
                    constants={"k": 1.0, "K": 3.0, "a": 0.5})
    # other names, reordered terms, another state order
    renamed = _problem({"p": "b*p*s - p", "s": "-b*p*s + s*g/(s+H)"}, {"s": 2.0, "p": 1.0}, {"s": 2.0, "p": 1.0},
                       constants={"g": 1.0, "H": 3.0, "b": 0.5}, observable="s")
    assert u.same_trajectory_problem(base, renamed) is True
    assert u.same_trajectory_problem(base, base.model_copy(update={"constants": {"k": 1.1, "K": 3.0, "a": 0.5}})) is False
    assert u.same_trajectory_problem(base, base.model_copy(update={"horizon": 12.0})) is False
    for change in (dict(threshold=0.4), dict(comparator="<="), dict(functional="max")):
        claim_ = base.claims[0].model_copy(update=change)
        assert u.same_trajectory_problem(base, base.model_copy(update={"claims": (claim_,)})) is False
    # thresholds closer than the certified uncertainty are one claim
    near = base.claims[0].model_copy(update={"threshold": 0.5 + 1e-5})
    nearby = base.model_copy(update={"claims": (near,)})
    assert u.same_trajectory_problem(base, nearby) is False
    assert u.same_trajectory_problem(base, nearby, epsilon=1e-5) is True


def test_trajectory_problem_ignores_units_and_sign_of_the_states():
    decay = _problem({"x": "-k*x*x"}, {"x": 4.0}, {"x": 4.0}, constants={"k": 0.25}, horizon=2.0)
    milli = _problem({"z": "-r*z*z"}, {"z": 4000.0}, {"z": 4000.0}, constants={"r": 0.00025}, horizon=2.0)
    negated = _problem({"z": "r*z*z"}, {"z": -4.0}, {"z": -4.0}, constants={"r": 0.25}, horizon=2.0)
    assert u.same_trajectory_problem(decay, milli) is True
    assert u.same_trajectory_problem(decay, negated) is True
