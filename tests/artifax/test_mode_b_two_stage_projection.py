"""v1.1 Workstream A: first-class two-stage Mode B target-form synthesis.

Call 1 (reasoning tier) writes prose; the proposal translation leaves `structured_target_form` null for MODE_B_STRUCTURED;
a dedicated fast-tier projection then encodes the derivation into the target-conditioned `invar.form.*.v1` micro-schema,
every attempt gated by a zero-token deterministic dry compile (the same pipeline Mode B runs). All offline.
"""
from __future__ import annotations

import copy
import json
import re

import pytest

from artifax_agent.control.form_projection import form_guidance, preflight_form
from artifax_agent.control.llm_agent import MAX_PROJECTION_ATTEMPTS, OuterLLMAgent, TranslationFailed, resolve_tier_config
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.storage.state_db import utc_now
from artifax_agent.control.sound_bounds import with_canonical_quote
from tests.artifax.campaign import sweep
from tests.artifax.helpers import MockProvider, make_governor

PROSE = ("The inlet recovery follows the military-specification correlation pi_d = 1 - 0.075*(M_0 - 1)^1.35, which stays "
         "above 0.6 over Mach 2.5 to 4.0.")

SWEEP_OK = sweep("inlet total pressure recovery (fractional exponent)", [("a", "1", "0.075")], [("M0", "1", "2.5", "4.0")],
                 [("pid", "1", "1 - a*(M0 - 1)^1.35")], [("pid", ">=", "0.6")], "1")

FIXED_POINT_OK = {
    "schema_version": "invar.form.fixed_point.v1", "scientific_domain": "PHYSICS_THERMO",
    "problem_summary": "surface temperature of a heat sink from a radiative-convective balance",
    "parameters": [{"name": "h", "unit": "W/(m^2*K)", "value": "15"}, {"name": "A", "unit": "m^2", "value": "0.05"},
                   {"name": "eps", "unit": "1", "value": "0.85"},
                   {"name": "sigma", "unit": "W/(m^2*K^4)", "value": "5.670374419e-8"},
                   {"name": "T_a", "unit": "K", "value": "300"}, {"name": "Q", "unit": "W", "value": "40"}],
    "searched": [], "unknowns": [{"name": "T_s", "unit": "K", "low": "300", "high": "700"}],
    "balances": [{"unknown": "T_s", "kind": "zero_balance",
                  "expr": "Q/(h*A) - (T_s - T_a) - eps*sigma*(T_s^4 - T_a^4)/h"}],
    "formulas": [], "conditions": [{"lhs": "T_s", "op": "<=", "rhs": "420"}], "claim_unit": "K",
    "source_quote": "There is a stable equilibrium T_s in [300, 700] K with T_s <= 420 K"}


# the swept-input variant used for a design variable Q (the live L1 shape): a stable equilibrium exists for EVERY Q
FIXED_POINT_SWEPT = copy.deepcopy(FIXED_POINT_OK)
FIXED_POINT_SWEPT["parameters"] = [p for p in FIXED_POINT_SWEPT["parameters"] if p["name"] != "Q"]
FIXED_POINT_SWEPT["searched"] = [{"name": "Q", "unit": "W", "low": "20", "high": "60"}]
FIXED_POINT_SWEPT["source_quote"] = ("For every Q in [20, 60] W there is a stable equilibrium T_s in [300, 700] K "
                                     "with T_s <= 420 K")


def proposal(target="PARAM_SWEEP_UNIVERSAL", form=None, mode="MODE_B_STRUCTURED", brief=None):
    return {"target_subsystem": "inlet", "candidate_component_id": "inlet", "hypothesis_intent": "NEW_SUBSYSTEM_MODEL",
            "falsum_mode": mode, "falsum_target_id": target, "fidelity_tier": 2, "nl_hypothesis_brief": brief,
            "structured_target_form": form, "addresses_bottleneck_id": "B1:pid", "engineering_rationale": "scripted"}


def _bad_unit(form):
    bad = copy.deepcopy(form)
    bad["formulas"][0]["unit"] = "K"  # claims kelvin for a dimensionless recovery: the lowering pass must reject it
    return bad


class Flash:
    """Fast tier: pops one scripted answer per call and records the schema each call was asked for."""

    def __init__(self, answers):
        self.answers, self.users, self.schemas = list(answers), [], []

    def __call__(self, body):
        if body["model"] == "mock-pro":
            return PROSE
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        self.users.append(user)
        self.schemas.append(re.search(r"TARGET SCHEMA (\S+)", user).group(1))
        return json.dumps(self.answers.pop(0))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k in ("ARTIFAX_LLM_TIER_REASONING", "ARTIFAX_LLM_TIER_FAST", "HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "mock-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "mock-flash")
    gov = make_governor(tmp_path, run_id="r_proj")
    with gov.db.begin_immediate() as cur:
        cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                    ("r_proj", "0" * 64, "{}", "{}", "INIT", utc_now(), utc_now()))
    return tmp_path, gov


def _agent(env, monkeypatch, answers):
    root, gov = env
    flash = Flash(answers)
    mock = MockProvider(flash, prompt_tokens=1200, completion_tokens=400)
    mock.install(monkeypatch)
    diags: list = []
    agent = OuterLLMAgent(resolve_tier_config(), gov, diagnostics=lambda k, p: diags.append((k, p)))
    return agent, flash, mock, diags, root


INV = {"bottleneck_ids": ["B1:pid"], "subsystems": ["inlet"]}


# ------------------------------------------------------------------------------------------------ the dry compile
def test_preflight_accepts_valid_forms_and_names_compiler_errors():
    assert preflight_form(SWEEP_OK, target_id="PARAM_SWEEP_UNIVERSAL") is None
    assert preflight_form(FIXED_POINT_OK, target_id="FIXED_POINT_STABILITY") is None
    msg = preflight_form(_bad_unit(SWEEP_OK), target_id="PARAM_SWEEP_UNIVERSAL")
    assert msg and "E_DIMENSIONAL_MISMATCH" in msg
    assert "schema_version" in preflight_form(SWEEP_OK, target_id="FIXED_POINT_STABILITY")
    assert preflight_form({"foo": 1}) and preflight_form("nope")  # type: ignore[arg-type]


def test_guidance_is_concise_and_target_conditioned():
    g = form_guidance("PARAM_SWEEP_UNIVERSAL")
    assert "invar.form.sweep.v1" in g and "^" in g and len(g) < 2900
    assert "invar.form.fixed_point.v1" in form_guidance("FIXED_POINT_STABILITY")


# --------------------------------------------------------------------------------------------- the projection loop
def test_null_form_is_projected_after_zero_token_preflight_repair(env, monkeypatch):
    agent, flash, mock, diags, _ = _agent(env, monkeypatch,
                                          [proposal(), _bad_unit(SWEEP_OK), SWEEP_OK])
    out = agent.propose_hypothesis("## brief", INV, cycle_id=2)
    # Call 1 prose, Call 2a proposal translation, Call 2b projection (first attempt rejected by the dry compile, repaired)
    assert [r["model"] for r in mock.requests] == ["mock-pro", "mock-flash", "mock-flash", "mock-flash"]
    assert flash.schemas[0] == "HypothesisProposal" and flash.schemas[1:] == ["invar.form.sweep.v1"] * 2
    assert "E_DIMENSIONAL_MISMATCH" in flash.users[2] and "DRY COMPILE" in flash.users[2]  # exact diagnostics fed back
    assert out.falsum_mode == "MODE_B_STRUCTURED" and out.structured_target_form["schema_version"] == "invar.form.sweep.v1"
    assert preflight_form(out.structured_target_form, target_id=out.falsum_target_id) is None
    kinds = [k for k, _ in diags]
    assert "TARGET_FORM_PREFLIGHT_REJECTED" in kinds and "TARGET_FORM_PROJECTED" in kinds
    # the reasoning call stays unconstrained prose
    pro = mock.requests[0]
    assert "response_format" not in pro and "tools" not in pro


def test_a_form_that_already_dry_compiles_costs_no_extra_call(env, monkeypatch):
    agent, flash, mock, _, _ = _agent(env, monkeypatch, [proposal(form=SWEEP_OK)])
    out = agent.propose_hypothesis("## brief", INV, cycle_id=2)
    # the model's law and claim are kept; the prompt sentence is rendered from the form itself, never taken from model prose
    assert len(mock.requests) == 2 and out.structured_target_form == with_canonical_quote(SWEEP_OK)


def test_final_projected_form_is_revalidated_before_verification(env, monkeypatch):
    def validate(prop):
        return "archived classical re-proof" if prop.structured_target_form is not None else None

    agent, flash, mock, _, _ = _agent(env, monkeypatch, [proposal(), SWEEP_OK])
    with pytest.raises(TranslationFailed) as err:
        agent.propose_hypothesis("## brief", INV, cycle_id=2, validate=validate)
    assert err.value.step == "HYPOTHESIS_VALIDATE" and "archived classical re-proof" in err.value.error


def test_fixed_point_target_projects_into_its_own_micro_schema(env, monkeypatch):
    agent, flash, mock, _, _ = _agent(env, monkeypatch, [proposal(target="FIXED_POINT_STABILITY"), FIXED_POINT_OK])
    out = agent.propose_hypothesis("## brief", INV, cycle_id=2)
    assert flash.schemas == ["HypothesisProposal", "invar.form.fixed_point.v1"]
    assert out.structured_target_form["unknowns"][0]["name"] == "T_s"


def test_prose_fallback_only_after_a_second_failed_projection_of_the_same_claim(env, monkeypatch):
    bad = _bad_unit(SWEEP_OK)
    brief = "For every M0 in [2.5, 4.0], pid >= 0.6"
    # the identical compiler diagnostic twice in a row means the repair is not converging: the loop stops after attempt 2
    # (TARGET_FORM_REPAIR_STALLED) instead of spending the remaining attempts
    stalled = 2
    agent, flash, mock, diags, _ = _agent(env, monkeypatch, [proposal(brief=brief)] + [bad] * stalled
                                          + [proposal(brief=brief)] + [bad] * stalled)
    with pytest.raises(TranslationFailed):  # first failure: cheap, the cycle ends and the diagnostics steer the next one
        agent.propose_hypothesis("## brief", INV, cycle_id=2)
    out = agent.propose_hypothesis("## brief", INV, cycle_id=3)  # second failure of the same component: prose route
    assert out.falsum_mode == "MODE_A_NL" and out.structured_target_form is None
    assert any(k == "MODE_B_FALLBACK_MODE_A" for k, _ in diags)
    # the second cycle stops on the first exact cross-cycle repeat (one projection call, not two)
    assert len(mock.requests) == 2 * (2 + stalled) - 1  # bounded: never an unbounded repair loop
    assert any(k == "TARGET_FORM_REPAIR_STALLED" for k, _ in diags)


def test_exhausted_projection_without_a_brief_is_untranslatable(env, monkeypatch):
    agent, *_ = _agent(env, monkeypatch, [proposal()] + [_bad_unit(SWEEP_OK)] * MAX_PROJECTION_ATTEMPTS)
    with pytest.raises(TranslationFailed):
        agent.propose_hypothesis("## brief", INV, cycle_id=3)


def test_formless_intents_skip_projection(env, monkeypatch):
    p = proposal()
    p["hypothesis_intent"] = "CERTIFY_PHYSICAL_UPPER_BOUND"
    agent, flash, mock, _, _ = _agent(env, monkeypatch, [p])
    out = agent.propose_hypothesis("## brief", INV, cycle_id=2)
    assert len(mock.requests) == 2 and out.structured_target_form is None


# --------------------------------------------------------------------------------- Mode B costs zero Falsum tokens
@pytest.mark.parametrize("form", [SWEEP_OK, FIXED_POINT_OK, FIXED_POINT_SWEPT], ids=["sweep", "fixed_point", "fixed_point_swept"])
def test_preflighted_form_certifies_with_zero_falsum_llm_tokens(tmp_path, form):
    assert preflight_form(form) is None
    env = FalsumSeam(tmp_path).invoke(mode="MODE_B_STRUCTURED", target_form=copy.deepcopy(form))
    assert env.llm_telemetry.call_count == 0 and env.llm_telemetry.input_tokens == 0
    assert env.verdict.value == "VERIFIED_DISCOVERY"


def test_wrongly_dimensioned_balance_is_a_zero_token_finding_not_a_wasted_verifier_run(tmp_path):
    """The implicit-balance trap seen live: a power balance (W) for a temperature unknown dry-compiles but cannot be
    certified (ORACLE_DIMENSION_MISMATCH). The guidance tells the projector the required unit convention."""
    assert "unknown's own unit" in form_guidance("FIXED_POINT_STABILITY")
    wrong = copy.deepcopy(FIXED_POINT_OK)
    wrong["balances"][0]["expr"] = "Q - h*A*(T_s - T_a) - eps*sigma*A*(T_s^4 - T_a^4)"
    env = FalsumSeam(tmp_path).invoke(mode="MODE_B_STRUCTURED", target_form=wrong)
    assert env.verdict.value == "INCONCLUSIVE_UNVERIFIED" and env.llm_telemetry.call_count == 0


def test_prose_proposal_on_a_formable_target_is_verified_structured_when_the_projection_compiles(env, monkeypatch):
    """Live L1 shape: the translator picked MODE_A_NL for an implicit balance. Every TargetId has a structured form,
    so the dry-compile-gated projection runs first and Mode A remains only the fallback."""
    prose = proposal(target="FIXED_POINT_STABILITY", mode="MODE_A_NL", brief="There is a stable equilibrium T_s <= 420 K")
    agent, flash, mock, _, _ = _agent(env, monkeypatch, [prose, FIXED_POINT_SWEPT])
    out = agent.propose_hypothesis("## brief", INV, cycle_id=2)
    assert out.falsum_mode == "MODE_B_STRUCTURED" and out.structured_target_form["searched"][0]["name"] == "Q"
    assert flash.schemas[-1] == "invar.form.fixed_point.v1"


def test_deep_preflight_catches_a_claim_already_entailed_by_the_bracket_at_zero_tokens():
    """Live L1 finding: bracket [300, 420] K with the claim T_s <= 420 K is TAUTOLOGICAL_TARGET; it passes the lifters but
    the real fast path refuses to plan it. The deep dry run reports the refusal so the cheap model can repair it."""
    tautology = copy.deepcopy(FIXED_POINT_SWEPT)
    tautology["unknowns"][0]["high"] = "420"
    tautology["source_quote"] = tautology["source_quote"].replace("[300, 700]", "[300, 420]")
    assert preflight_form(tautology, target_id="FIXED_POINT_STABILITY") is None          # shallow: compiles
    deep = preflight_form(tautology, target_id="FIXED_POINT_STABILITY", deep=True)
    assert deep and "TAUTOLOGICAL_TARGET" in deep
    assert preflight_form(FIXED_POINT_SWEPT, target_id="FIXED_POINT_STABILITY", deep=True) is None


def test_guidance_examples_are_themselves_certifiable_and_retries_carry_the_previous_attempt(env, monkeypatch):
    from artifax_agent.control.form_projection import _EXAMPLES
    for version, text in _EXAMPLES.items():  # a worked example that does not compile would teach the wrong shape
        assert preflight_form(json.loads(text.split("  (")[0]), deep=True) is None, version
    agent, flash, mock, _, _ = _agent(env, monkeypatch, [proposal(), _bad_unit(SWEEP_OK), SWEEP_OK])
    agent.propose_hypothesis("## brief", INV, cycle_id=2)
    retry = flash.users[2]
    assert "YOUR PREVIOUS ATTEMPT" in retry and '"unit":"K"' in retry  # the rejected payload is shown for incremental repair


def test_deep_preflight_turns_a_falsified_claim_into_repair_feedback_not_a_wasted_cycle():
    """Live L2 finding: the engineer claimed d_total <= 0.085 m over a box whose corner reaches 0.12 m (the hard design
    limit, not a true envelope). The zero-token dry run reports the falsification so the projection restates a true bound."""
    false_claim = sweep("total thickness", [], [("d1", "m", "0.005", "0.06"), ("d2", "m", "0.005", "0.06")],
                        [("d_tot", "m", "d1 + d2")], [("d_tot", "<=", "0.085")], "m")
    msg = preflight_form(false_claim, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)
    assert msg and "FALSIFIED" in msg and "WHOLE box" in msg
    true_claim = sweep("total thickness", [], [("d1", "m", "0.005", "0.06"), ("d2", "m", "0.005", "0.06")],
                       [("d_tot", "m", "d1 + d2")], [("d_tot", "<=", "0.12")], "m")
    assert preflight_form(true_claim, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


def _closed_form_sweep(searched, bound, quote):
    return {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
            "problem_summary": "inlet recovery correlation", "quantifier": "forall_domain",
            "parameters": [{"name": "a", "unit": "1", "value": "0.075"}], "searched": searched,
            "formulas": [{"name": "pi_d", "unit": "1", "expr": "1 - a*(M_0 - 1)^1.35"}], "extrema": [],
            "conditions": [{"lhs": "pi_d", "op": ">=", "rhs": bound}], "claim_unit": "1", "source_quote": quote}


def test_unused_searched_input_gets_actionable_identifiability_feedback():
    """A searched input the claim never exercises used to come back as a bare IDENTIFIABILITY_FAILED; the preflight
    now tells the cheap model to keep only the inputs the claimed quantity depends on. A fractional-exponent closed
    form with one searched input certifies with zero Falsum tokens."""
    from artifax_agent.control.form_projection import preflight_form
    mach = {"name": "M_0", "unit": "1", "low": "2.5", "high": "4.0"}
    phi = {"name": "phi", "unit": "1", "low": "0.35", "high": "0.8"}
    assert preflight_form(_closed_form_sweep([mach], "0.6", "For every M_0 in [2.5, 4.0], pi_d >= 0.6"), deep=True) is None
    bad = preflight_form(_closed_form_sweep([mach, phi], "0.6", "For every M_0 in [2.5, 4.0] and phi in [0.35, 0.8], pi_d >= 0.6"),
                         deep=True)
    assert bad and "IDENTIFIABILITY_FAILED" in bad and "ONLY the inputs" in bad


def test_named_fractional_exponent_gets_literal_exponent_feedback():
    """`x^n` with n a named parameter cannot be certified (dimensional power needs an exact rational exponent); the
    preflight says to write the decimal literal, which does certify."""
    from artifax_agent.control.form_projection import preflight_form
    form = _closed_form_sweep([{"name": "M_0", "unit": "1", "low": "2.5", "high": "4.0"}], "0.6",
                              "For every M_0 in [2.5, 4.0], pi_d >= 0.6")
    form["parameters"].append({"name": "n", "unit": "1", "value": "1.35"})
    form["formulas"][0]["expr"] = "1 - a*(M_0 - 1)^n"
    msg = preflight_form(form, deep=True)
    assert msg and "literal decimal" in msg
