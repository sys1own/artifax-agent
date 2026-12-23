"""Auto-fill and yield: planner replies with stray keys, unit faults before any feasibility search, identifiers the
verifier can read, locked-box pole steering, operand-order search and self-consistent assumption cards. Zero live tokens."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from artifax_agent.control.bound_claim import operand_orders
from artifax_agent.control.failure_hints import TABLE
from artifax_agent.control.form_projection import preflight_form
from artifax_agent.control.loop_recovery import halt_reason
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, ObjectiveDraft,
                                          GoverningEquationDraft, TaskSpecDraft)
from artifax_agent.service.engine_preflight import run_engine_preflight
from artifax_agent.service.lock import draft_to_task_spec, drop_redundant_definitions
from artifax_agent.control.sound_bounds import drop_unused_inputs
from artifax_agent.web.physics_stage import PhysicsAuditFinding, audit_messages, disputes_units
from artifax_agent.service.lock_domain import shorten_long_symbols
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.web.planner import (PlannerDirectiveLLM, _card_assumptions, _coefficient_assumptions, _kept_wording, _revision_message,
                                       _rests_on, _without_dead_laws)
from artifax_agent.web.provenance import classify_provenance
from artifax_agent.web.revision_scope import unrequested_additions
from tests.artifax.test_p2_planner_and_web_polish import _app, _directive, _reply
from tests.artifax.web.conftest import sample_task_draft
from tests.artifax.web.test_planner_auto_complete import _valid_payload

# ------------------------------------------------------------------------------------------------ stray keys (P1-5)


def test_an_unknown_planner_key_is_dropped_and_listed_not_fatal(tmp_path):
    draft = sample_task_draft()
    queue = [_reply(_directive(draft, regime_notes="extra"))]
    with TestClient(_app(tmp_path, queue, []), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"})
    assert r.status_code == 200, r.text
    assert any("directive.regime_notes" in x for x in r.json()["proposal"]["repairs_applied"])


def test_an_unreadable_auto_fill_reply_returns_guidance_not_a_422(tmp_path):
    bad = json.dumps({"kind": "directive", "message_md": "x" * 5000, "questions": [], "directive": None})
    with TestClient(_app(tmp_path, [bad, bad, bad, bad], []), base_url="http://127.0.0.1:8000") as c:
        r = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall", "auto_complete": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["auto_completed"] is False and body["message_md"].startswith("Auto-fill launched nothing")
    assert "Retry" in body["message_md"] and "validation error" not in r.text


# ----------------------------------------------------------------------------------------- unit faults first (P1-6)

def _rotor(power_unit: str) -> PlannerDirectiveLLM:
    return PlannerDirectiveLLM.model_validate(_valid_payload(
        design_variables=[{"name": "F", "unit_expr": "N", "lo": 1.0, "hi": 10.0},
                          {"name": "v", "unit_expr": "m/s", "lo": 1.0, "hi": 10.0}],
        constants=[],
        objectives=[{"objective_id": "power", "metric_port": "P", "direction": "MINIMIZE", "unit_expr": power_unit}],
        constraints=[{"constraint_id": "cap", "description": "cap", "metric_port": "P", "comparator": "<=",
                      "threshold": 0.5, "unit_expr": power_unit}],
        governing_equations=[{"equation_id": "rotor_power", "lhs_expr": "P", "rhs_expr": "F*v",
                              "unit_expr": power_unit}]))


class _Violated:
    violated = ("cap",)


def test_a_box_failure_computed_from_a_wrongly_dimensioned_law_is_not_reported():
    fault = ["L1_UNIT_DIMENSION_MISMATCH: governing equation rotor_power: kg*m/s^3 declared as W"]
    assert _rests_on(_rotor("W"), _Violated(), fault)
    other = ["L1_UNIT_DIMENSION_MISMATCH: constraint unrelated_limit: K vs m"]
    assert _rests_on(_rotor("W"), _Violated(), other)          # an unresolvable name fails closed


# ------------------------------------------------------------------------------- identifiers the verifier reads (P1-7)

LONG = "target_usable_depth_of_discharge"


def _pack_draft(name: str = LONG) -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="pack", physical_regime="0D pack energy", required_subsystems=("pack",),
        design_variables=(DesignVariableDraft(name="E_rated", unit_expr="J", lo=99900.0, hi=1065600.0),
                          DesignVariableDraft(name=name, unit_expr="1", lo=0.5, hi=0.9)),
        objectives=(ObjectiveDraft(objective_id="usable", metric_port="E_usable", direction="MAXIMIZE", unit_expr="J",
                                   definition_expr=f"E_rated*{name}"),),
        constraints=(ConstraintDraft(constraint_id="floor", description="floor", metric_port="E_usable", comparator=">=",
                                     threshold=50000.0, unit_expr="J"),))


def test_the_lock_refuses_a_name_the_verifier_cannot_read():
    with pytest.raises(ConfigError) as refused:
        draft_to_task_spec(_pack_draft(), "maximise usable energy")
    assert refused.value.code == "TASK_SYMBOL_TOO_LONG" and LONG in refused.value.message


def test_an_ai_chosen_long_name_is_abbreviated_everywhere_and_a_user_written_one_is_not():
    short, mapping = shorten_long_symbols(_pack_draft(), 25)
    new = mapping[LONG]
    assert len(new) <= 25 and short.design_variables[1].name == new
    assert short.objectives[0].definition_expr == f"E_rated*{new}"
    assert shorten_long_symbols(_pack_draft(), 25, stated=f"choose {LONG} freely")[1] == {}


def test_engine_preflight_hands_on_the_abbreviated_draft():
    text = "Maximise E_usable. E_rated in [99900, 1065600] J, depth in [0.5, 0.9], E_usable >= 50000 J."
    run = run_engine_preflight(_pack_draft(), text, user_goal="maximise usable energy", infeasibility_ms=None)
    assert run.shortened and LONG not in run.draft.model_dump_json()
    assert not any(f.code == "TASK_SYMBOL_TOO_LONG" for f in run.blocks)


def _sweep(name: str) -> dict:
    return {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
            "problem_summary": "Locked definition of E_usable", "quantifier": "forall_domain", "parameters": [],
            "searched": [{"name": name, "unit": "1", "low": "0.5", "high": "0.9"},
                         {"name": "E_rated", "unit": "J", "low": "99900", "high": "1065600"}],
            "formulas": [{"name": "E_usable", "unit": "J", "expr": f"E_rated*{name}"}], "extrema": [],
            "conditions": [{"lhs": "E_usable", "op": "<=", "rhs": "1.19976e+06"}], "claim_unit": "J",
            "source_quote": f"For every {name} in [0.5, 0.9] 1, E_rated in [99900, 1065600] J, E_usable <= 1.19976e+06 J"}


def test_the_abbreviated_product_law_is_certifiable_where_the_long_name_was_refused():
    assert "SIGNIFICANCE_UNCERTIFIED" in str(preflight_form(_sweep(LONG), target_id="PARAM_SWEEP_UNIVERSAL", deep=True))
    short = shorten_long_symbols(_pack_draft(), 25)[1][LONG]
    assert preflight_form(_sweep(short), target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


# ------------------------------------------------------------------------------------------ pole steering (P2-1)

def test_pole_guidance_says_the_box_is_locked():
    text = TABLE["DENOMINATOR_POLE"].template if hasattr(TABLE["DENOMINATOR_POLE"], "template") else str(
        TABLE["DENOMINATOR_POLE"])
    assert "box is locked" in text and "restrict the searched box" not in text


# ----------------------------------------------------------------------------------------- operand order (P2-2)

def _beam_bound() -> dict:
    searched = [{"name": "b", "unit": "1", "low": "0.03", "high": "0.12"},
                {"name": "h", "unit": "1", "low": "0.04", "high": "0.2"}]
    parts = [("g_m", "(J_m - 12.75)"), ("v_s", "6*800*2/(b*h^2) - 175000000"),
             ("v_d", "4*800*8/(69000000000*b*h^3) - 0.025")]
    return {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
            "problem_summary": "certified floor of mass over the feasible designs", "quantifier": "forall_domain",
            "parameters": [], "searched": searched,
            "formulas": [{"name": "J_m", "unit": "1", "expr": "2700*b*h*2"},
                         *[{"name": n, "unit": "1", "expr": e, "origin": "user_explicit"} for n, e in parts],
                         {"name": "W_m", "unit": "1", "expr": "max(g_m, max(v_s, v_d))", "origin": "user_explicit"}],
            "extrema": [], "conditions": [{"lhs": "W_m", "op": ">=", "rhs": "0"}], "claim_unit": "1",
            "source_quote": "For every b in [0.03, 0.12], h in [0.04, 0.2], W_m >= 0"}


def test_another_operand_order_of_the_same_bound_claim_passes_the_local_dry_run():
    form = _beam_bound()
    assert "ALGEBRAIC_EXECUTABLE_MISMATCH" in str(preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True))
    variants = list(operand_orders(form))
    assert 0 < len(variants) <= 11 and all(v["formulas"][-1]["expr"] != form["formulas"][-1]["expr"] for v in variants)
    assert any(preflight_form(v, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None for v in variants)


# -------------------------------------------------------------------------------- assumption cards (P2-8, P2-9)

def test_an_assumption_never_claims_a_value_the_parent_restoration_refused():
    restored = ["b lower bound: 0.03 -> 0.02 m"]
    card = _card_assumptions(["b lower bound 0.02 m allows lighter beams", "titanium density"], [], restored)
    assert "kept 0.03" in card[0] and "0.02 m allows" not in card[0] and card[1] == "titanium density"
    assert _kept_wording(restored[0]) == "b lower bound: kept 0.03; ignored proposed 0.02 m"
    both = "b lower bound relaxed to 0.020 m while keeping the parent optimum at b = 0.03 m inside the box"
    assert "relaxed" not in _card_assumptions([both], [], restored)[0]
    for claim in ("mass floor kept for comparison; relaxed box permits further reduction", "widened the b range"):
        line = claim.replace("kept", "retained")
        assert "parent's value" in _card_assumptions([line], [], restored)[0], line
    said = _revision_message("An expanded lower-width envelope is added.", restored, ["added constraint x <= 1"])
    assert "envelope" not in said and "added constraint x <= 1" in said
    assert _revision_message("plain", [], []) == "plain"


def _child_with_new_objective():
    parent = sample_task_draft()
    child = parent.model_copy(update={"objectives": (*parent.objectives, ObjectiveDraft(
        objective_id="rot", metric_port="theta_tip", direction="MINIMIZE", unit_expr="1"))})
    return parent, child


def test_a_new_objective_nobody_asked_for_is_flagged_even_when_a_limit_was_added():
    parent, child = _child_with_new_objective()
    assert unrequested_additions(parent, child, ["Also enforce a maximum tip rotation limit."])
    assert not unrequested_additions(parent, child, ["Also minimise the tip rotation."])


def test_coefficients_are_listed_and_a_law_that_feeds_nothing_is_dropped():
    cand = PlannerDirectiveLLM.model_validate(_valid_payload(
        design_variables=[{"name": "r", "unit_expr": "1", "lo": 0.1, "hi": 1.0}], constants=[],
        objectives=[{"objective_id": "eff", "metric_port": "eta", "direction": "MAXIMIZE", "unit_expr": "1"}],
        constraints=[],
        governing_equations=[{"equation_id": "eta_law", "lhs_expr": "eta", "rhs_expr": "1 - r^2", "unit_expr": "1"},
                             {"equation_id": "pen", "lhs_expr": "penalty_factor",
                              "rhs_expr": "0.2 + 0.8*r^2/(r^2 + 0.01)", "unit_expr": "1"}]))
    prov = classify_provenance(cand, "make it efficient")
    kept = _without_dead_laws(cand, prov, "make it efficient")
    assert [e.equation_id for e in kept.governing_equations] == ["eta_law"]
    lines = _coefficient_assumptions(cand, ["penalty_factor = 0.2 + 0.8*r^2/(r^2 + 0.01)"], "make it efficient")
    assert [x.split()[1] for x in lines] == ["0.2", "0.8", "0.01"]


def test_only_a_swept_name_is_held_to_the_claim_limit():
    draft = _pack_draft("depth")
    long_constant = draft.model_copy(update={"global_constants": (
        ConstantDraft(name="assumed_material_property_0", value=1.0, unit_expr="1"),)})
    assert draft_to_task_spec(long_constant, "maximise usable energy")


def test_a_refused_form_is_not_reported_as_physics_stagnation():
    refused = [{"progress": False, "outcome": "FALSUM_INCONCLUSIVE", "fp": "c1: SIGNIFICANCE_UNCERTIFIED refused"}] * 3
    assert halt_reason(refused, []).startswith("verification/projection stall")
    unsettled = [{"progress": False, "outcome": "FALSUM_INCONCLUSIVE", "fp": "c1: solver could not decide"}] * 3
    assert halt_reason(unsettled, []).startswith("physics stagnation")


def test_an_unreadable_law_is_a_clean_refusal_not_a_crash():
    draft = _pack_draft("depth")
    bad = draft.model_copy(update={
        "governing_equations": (GoverningEquationDraft(equation_id="bad", lhs_expr="E_usable",
                                                       rhs_expr="d(E_rated)/dt [", unit_expr="J"),)})
    assert drop_redundant_definitions(bad)[0] is not None
    with pytest.raises(ConfigError):
        draft_to_task_spec(bad, "maximise usable energy")


def test_an_input_no_formula_uses_is_not_declared_to_the_verifier():
    form = {"schema_version": "invar.form.sweep.v1", "quantifier": "forall_domain",
            "searched": [{"name": n, "unit": "m", "low": "1", "high": "2"} for n in ("L", "D", "N_t")],
            "parameters": [{"name": "k", "unit": "1", "value": "2"}, {"name": "unused_k", "unit": "1", "value": "3"}],
            "formulas": [{"name": "A", "expr": "k*L*D", "unit": "m^2", "origin": "derived"}],
            "conditions": [{"lhs": "A", "op": "<=", "rhs": "8"}], "claim_unit": "m^2",
            "source_quote": "For every L, D, N_t, A <= 8 m^2", "extrema": []}
    out, notes = drop_unused_inputs(form)
    assert [x["name"] for x in out["searched"]] == ["L", "D"] and [x["name"] for x in out["parameters"]] == ["k"]
    assert "N_t" not in out["source_quote"] and len(notes) == 2
    assert drop_unused_inputs(out) == (out, [])


def test_a_rejection_that_rests_on_units_is_recognised_and_the_proof_is_put_to_the_reviewer():
    wrong = PhysicsAuditFinding(law_symbol="dT", reason="the expression is dimensionally inconsistent (units 1/K)")
    physical = PhysicsAuditFinding(law_symbol="Q", reason="the sign of the loss term is wrong for a dimensionless ratio")
    assert disputes_units([wrong]) and not disputes_units([physical])
    args = dict(goal="g", assumed=[], user_laws=[], constants=[], variables=[], limits=[], points=[])
    assert "VERIFIED" not in audit_messages(**args)[1]["content"]
    assert "Do not reject a law on units" in audit_messages(**args, units_checked=True)[1]["content"]
