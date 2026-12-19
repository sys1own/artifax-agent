"""Zero-cost Level-1 pinned-parameter preflight: an unbound pinned parameter is caught BEFORE Falsum is invoked."""
from __future__ import annotations

import json

import pytest

from artifax_agent.control.form_projection import binding_from_inventory, preflight_form, render_repair_feedback
from tests.artifax.campaign import sweep

LOCKED = {"locked_constant_values": {"T0": [216.65, "K"], "dT": [2776.0, "K"]}, "design_variables": {"phi": [0.35, 0.8, "1"]},
          "active_ports": ["inlet.pid"], "epistemic_scope": "STANDARD_PHYSICS"}


def form(t0="216.65", extra=()):
    return sweep("combustor exit temperature", [("T0", "K", t0), ("dT", "K", "2776"), *extra], [("phi", "1", "0.35", "0.8")],
                 [("T4", "K", "T0 + phi*dT*(1 - 0.12*phi)")], [("T4", "<=", "3200")], "K")


def test_bound_parameters_pass_and_unbound_ones_are_named_with_the_valid_inventory():
    b = binding_from_inventory(LOCKED)
    assert preflight_form(form(), target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b) is None
    # the same physics with an invented wall temperature pinned as a fixed number (the live L1 failure shape)
    bad = sweep("combustor exit temperature", [("T_w", "K", "216.65"), ("dT", "K", "2776")], [("phi", "1", "0.35", "0.8")],
                [("T4", "K", "T_w + phi*dT*(1 - 0.12*phi)")], [("T4", "<=", "3200")], "K")
    # by-value licence: 216.65 K equals the locked T0 (same dimension, same value), so renaming is not a free quantity
    assert preflight_form(bad, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b) is None
    bad["parameters"][0]["value"] = "500"
    diag = preflight_form(bad, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b)
    assert diag is not None
    assert diag.code == "L1_UNBOUND_PINNED_PARAMETER" and "T_w" in diag.field and "T_w=500" in diag.expression
    fb = render_repair_feedback(diag)
    assert "T_w" in fb and "T0 = 216.65 K" in fb and "dT = 2776 K" in fb and "phi" in fb and "inlet.pid" in fb
    assert "locked constant" in fb and "searched" in fb          # the three legal repairs are spelled out
    assert len(fb) <= 1400


def test_without_a_stated_locked_set_nothing_is_judged_unbound():
    assert binding_from_inventory({"design_variables": {}}) == {}
    assert preflight_form(form("999"), target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding={}) is None


def test_dimensionless_universal_and_design_variable_parameters_are_licensed():
    b = binding_from_inventory(LOCKED)
    f = form(extra=[("eps", "1", "0.85"), ("sigma", "W/(m^2*K^4)", "5.670374419e-8")])
    assert preflight_form(f, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b) is None


def test_a_falsified_claim_is_negative_evidence_not_a_component_so_it_still_reaches_the_ledger():
    b = binding_from_inventory(LOCKED)
    f = sweep("combustor exit temperature", [("T_x", "K", "500"), ("dT", "K", "2776")], [("phi", "1", "0.35", "0.8")],
              [("T4", "K", "T_x + phi*dT")], [("T4", "<=", "2000")], "K")    # false at phi = 0.8 (2720.8 K)
    assert preflight_form(f, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, refutation_ok=True, binding=b) is None
    f["parameters"][0]["name"] = "T0"
    f["parameters"][0]["value"] = "216.65"
    f["formulas"][0]["expr"] = "T0 + phi*dT"
    assert "FALSIFIED" in str(preflight_form(f, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b))
    json.dumps(LOCKED)


def test_unbound_pins_are_rejected_before_running_the_local_verifier(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("the fast path must not run for an unbound pin in a constructive proposal")

    monkeypatch.setattr("artifax_agent.control.form_projection.run_structured_fastpath", unexpected)
    b = binding_from_inventory(LOCKED)
    bad = form(extra=[("T_w", "K", "500"), ("T_guard", "K", "600")])
    diag = preflight_form(bad, target_id="PARAM_SWEEP_UNIVERSAL", deep=True, binding=b)
    assert diag.symbols == ("T_w", "T_guard")


# ------------------------------------------------------------------------------------- the Call 2 retry (agent level)
from tests.artifax.test_mode_b_two_stage_projection import _agent, env, proposal  # noqa: E402,F401  (fixture reuse)


def test_unbound_pin_is_repaired_in_call_2_at_zero_verifier_cost(env, monkeypatch):
    unbound = form(t0="500")                    # T0 = 500 K contradicts the locked T0 = 216.65 K and matches no locked value
    unbound["parameters"][0]["name"] = "T_wall"
    unbound["formulas"][0]["expr"] = "T_wall + phi*dT*(1 - 0.12*phi)"
    agent, flash, mock, diags, _ = _agent(env, monkeypatch, [proposal(), unbound, form()])
    inv = {"bottleneck_ids": ["B1:pid"], "subsystems": ["combustor"], **LOCKED}
    out = agent.propose_hypothesis("## brief", inv, cycle_id=2)
    assert flash.schemas[0] == "HypothesisProposal" and flash.schemas[1:] == ["invar.form.sweep.v1"] * 2
    assert "L1_UNBOUND_PINNED_PARAMETER" in flash.users[2] and "T_wall" in flash.users[2]   # exact symbol fed back
    assert "T0 = 216.65 K" in flash.users[2]                                               # and the valid bound symbols
    assert out.structured_target_form["parameters"][0]["name"] == "T0"
    rejected = [p for k, p in diags if k == "TARGET_FORM_PREFLIGHT_REJECTED"]
    assert rejected and rejected[0]["code"] == "L1_UNBOUND_PINNED_PARAMETER"
    assert [r["model"] for r in mock.requests].count("mock-flash") == 3
