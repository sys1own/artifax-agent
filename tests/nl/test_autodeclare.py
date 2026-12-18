"""Equation targets the model defined but never declared are declared deterministically, or the usual diagnostic stands."""
from __future__ import annotations

from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.autodeclare import autodeclare_equation_targets, unit_label
from hypo_verify.nl.contracts import blueprint_from_wire
from hypo_verify.nl.normalize import normalize_blueprint
from tests.fixtures.nl.golden_blueprints import claim, doc, eq, sym

PROMPT = "Report the net power Phi of a die at T = 400 K carrying I = 12 A with R0 = 0.05 ohm, gamma = 0.012 1/K and R_th = 6.0 K/W."


def _blueprint(symbols, equations, items=None):
    items = items or [claim("req_phi", "REQUESTED_QUANTITY", "Phi", "Report the net power Phi", prov="derived_from_user")]
    return doc("COMPUTE", "PHYSICS_THERMO", "net power", symbols, equations, items=items)


BASE = [sym("T", "constant", "K", "400"), sym("T_a", "constant", "K", "300"), sym("I", "constant", "A", "12"),
        sym("R0", "constant", "ohm", "0.05"), sym("gamma", "constant", "1/K", "0.012"), sym("R_th", "constant", "K/W", "6.0")]


def test_undeclared_chain_of_targets_is_declared_with_inferred_units_and_compiles():
    # P_in, P_out and Phi are never declared; Phi depends on the two before it
    wire = _blueprint(BASE, [
        eq("eq_pin", "algebraic_explicit", "P_in", "I^2 * R0 * exp(gamma * (T - T_a))", "derived"),
        eq("eq_pout", "algebraic_explicit", "P_out", "(T - T_a) / R_th", "derived"),
        eq("eq_phi", "algebraic_explicit", "Phi", "P_out - P_in", "derived")])
    result = normalize_blueprint(blueprint_from_wire(wire, mode="research"), user_prompt=PROMPT)
    declared = {s.name: s for s in result.blueprint.symbols}
    assert declared["P_in"].unit == "W" and declared["Phi"].unit == "W"
    assert declared["P_out"].unit == "kg*m^2*s^-3" or declared["P_out"].unit == "W"
    assert all(declared[n].role == "auxiliary" and declared[n].provenance == "derived" for n in ("P_in", "P_out", "Phi"))
    assert {a.symbol_or_eq_ref for a in result.blueprint.assumptions_ledger} >= {"P_in", "P_out", "Phi"}
    assert any(note.startswith("autodeclared_equation_target:Phi[") for note in result.ledger_notes)
    compiled = compile_blueprint(wire, mode="research", user_prompt=PROMPT)
    assert compiled.ok, [d.model_dump() for d in compiled.diagnostics]


def test_a_single_undeclared_target_is_declared_and_noted():
    wire = _blueprint(BASE, [eq("eq_pin", "algebraic_explicit", "P_in", "I^2 * R0", "derived")])
    bp = blueprint_from_wire(wire, mode="research")
    symbols, _, notes = autodeclare_equation_targets(bp.symbols, bp.equations, bp.assumptions_ledger)
    assert "P_in" in {s.name for s in symbols} and notes


def test_fail_closed_when_the_unit_cannot_be_proved_or_the_definition_is_not_plain():
    bp = blueprint_from_wire(_blueprint(
        [*BASE, sym("V_m", "constant", "mV", "5")],
        [eq("eq_dim", "algebraic_explicit", "bad_sum", "T + I", "derived"),                       # K + A: incoherent
         eq("eq_scaled", "algebraic_explicit", "scaled", "2 * V_m", "derived"),                  # mV is not SI-coherent
         eq("eq_undef", "algebraic_explicit", "needs_ghost", "ghost * 2", "derived"),            # RHS symbol never declared
         eq("eq_ode", "ode", "d(x)/dt", "T", "derived"),                                          # states need initial conditions
         eq("eq_g1", "algebraic_explicit", "guarded", "T", "derived", regime="T < 5"),            # piecewise: author's call
         eq("eq_g2", "algebraic_explicit", "guarded", "I", "derived", regime="T >= 5")]), mode="research")
    symbols, ledger, notes = autodeclare_equation_targets(bp.symbols, bp.equations, bp.assumptions_ledger, independent_var="t")
    assert {s.name for s in symbols} == {s.name for s in bp.symbols}, notes
    assert notes == [] and len(ledger) == len(bp.assumptions_ledger)
    compiled = compile_blueprint(_blueprint([*BASE, sym("V_m", "constant", "mV", "5")],
                                            [eq("eq_undef", "algebraic_explicit", "needs_ghost", "ghost * 2", "derived")]),
                                 mode="research", user_prompt=PROMPT)
    assert not compiled.ok and any(d.error_code == "E_UNDEFINED_SYMBOL" for d in compiled.diagnostics)


def test_unit_label_round_trips_and_prefers_named_units():
    from hypo_verify.ir.unit_algebra import NodeUnit, parse_unit_checked

    for label, expected in (("W", "W"), ("A^2*ohm", "W"), ("V*A", "W"), ("J/mol", "kg*m^2*s^-2*mol^-1"), ("1", "1")):
        up = parse_unit_checked(label)
        rendered = unit_label(NodeUnit(up.dim, up.scale, up.offset, up.kind))
        assert rendered == expected
        back = parse_unit_checked(rendered)
        assert back.dim == up.dim and back.scale == up.scale
    up = parse_unit_checked("mV")
    assert unit_label(NodeUnit(up.dim, up.scale, up.offset, up.kind)) is None
