"""Offline tests (0 LLM calls): `global_min(...)` / `global_max(...)` written in equations folds into functionals.

The fold restructures what the model wrote and nothing else: claims, the Claim Lock and the fidelity checks are untouched,
no box is invented, and every ambiguity (nested extremum, conflicting definition, no stated box) fails closed.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

import hypo_verify.research.global_opt  # noqa: F401  (registers the certified extremum oracle)
from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.extremum_fold import ExtremumFoldError, fold_extremum_equations
from hypo_verify.research import meaningfulness as m
from tests.audit.authored import eq, q
from tests.test_homogeneous_minmax_and_extremum_log import COAX_PROMPT, _coax, _frontend, _pipeline

BOX = [dict(symbol="r", low="1.5", high="12.0")]


def _with_equation(rhs: str, lhs: str = "L_min", *, declare: bool = True, functional: dict | None = None,
                   sweep_domain: bool = True) -> dict:
    """The coaxial model with the extremum written as an equation instead of a functional."""
    form = _coax()
    form["functionals"] = [functional] if functional else []
    if declare:
        form["quantities"].append(q(lhs, "1", "derived"))
    form["equations"].append(eq("extremum", "algebraic_explicit", lhs, rhs))
    if not sweep_domain:
        form["quantities"][0] = q("r", "1", "sweep_param")
    return form


@pytest.mark.parametrize("rhs", [
    "global_min(L_loss, r in [1.5, 12.0])",
    "global_min(L_loss, r, 1.5, 12.0)",
    "global_min(L_loss)",  # no box in the call: the model's own stated sweep range
    "  global_min( L_loss , r in [ 1.5 , 12.0 ] ) ",
])
def test_top_level_global_min_equation_becomes_the_functional(rhs):
    core = IntentCore.model_validate(_with_equation(rhs))
    assert [(f.name, f.op, f.target, [(b.symbol, b.low, b.high) for b in f.box]) for f in core.functionals] == [
        ("L_min", "global_min", "L_loss", [("r", "1.5", "12.0")])]
    assert "L_min" not in {e.lhs for e in core.equations} and "L_min" not in {x.name for x in core.quantities}
    # and the folded model binds the certified extremum like a hand-written functional
    blueprint = assemble_blueprint(core, user_prompt=COAX_PROMPT).blueprint
    constant = next(s for s in blueprint.symbols if s.name == "L_min")
    assert constant.role == "constant" and abs(float(constant.value_expr) - 12.0339641) < 1e-5


def test_top_level_global_max_equation_becomes_the_functional():
    form = _with_equation("global_max(L_loss, r in [1.5, 12.0])", "L_max")
    core = IntentCore.model_validate(form)
    assert [(f.name, f.op, f.target) for f in core.functionals] == [("L_max", "global_max", "L_loss")]
    assert "L_max" not in {e.lhs for e in core.equations}


def test_embedded_extremum_is_hoisted_and_substituted():
    form = _with_equation("L_loss / global_min(L_loss, r in [1.5, 12.0])", "ratio")
    core = IntentCore.model_validate(form)
    functional = next(f for f in core.functionals)
    assert (functional.op, functional.target, functional.name) == ("global_min", "L_loss", "L_loss_global_min")
    assert next(e for e in core.equations if e.lhs == "ratio").rhs == "L_loss / L_loss_global_min"
    # two reads of the same extremum share one synthetic functional
    twice = IntentCore.model_validate(_with_equation("global_min(L_loss) * 2 - global_min(L_loss, r in [1.5, 12.0])", "ratio"))
    assert [f.name for f in twice.functionals] == ["L_loss_global_min"]
    assert next(e for e in twice.equations if e.lhs == "ratio").rhs == "L_loss_global_min * 2 - L_loss_global_min"
    # the certified extremum may only be read by claims: a ratio equation is refused by name, never decided on a guess
    with pytest.raises(AssemblyError, match="an equation reads the extremum"):
        assemble_blueprint(core, user_prompt=COAX_PROMPT)


def test_a_duplicate_functional_with_the_same_definition_is_not_a_conflict():
    form = _with_equation("global_min(L_loss, r in [1.5, 12.0])",
                          functional=dict(name="L_min", op="global_min", target="L_loss", window_low="", window_high="",
                                          box=BOX, level=""))
    core = IntentCore.model_validate(form)
    assert [f.name for f in core.functionals] == ["L_min"]
    assert "L_min" not in {e.lhs for e in core.equations}


def test_claims_are_never_touched():
    form = _with_equation("global_min(L_loss, r in [1.5, 12.0])")
    expected = IntentCore.model_validate(_coax()).claims
    assert IntentCore.model_validate(form).claims == expected


def test_a_payload_without_an_extremum_call_is_returned_as_is():
    form = _coax()
    assert fold_extremum_equations(form) is form


# ---- fail-closed guards -------------------------------------------------------------------------------------------

def test_a_nested_extremum_is_rejected():
    with pytest.raises(ValidationError, match="E_NESTED_EXTREMUM"):
        IntentCore.model_validate(_with_equation("global_min(global_max(L_loss, r in [1.5, 12.0]), r in [1.5, 12.0])"))
    with pytest.raises(ExtremumFoldError, match="E_NESTED_EXTREMUM"):
        fold_extremum_equations(_with_equation("2 * global_max(global_min(L_loss))"))


def test_a_conflicting_existing_functional_is_never_overwritten():
    other = dict(name="L_min", op="global_min", target="L_loss", window_low="", window_high="",
                 box=[dict(symbol="r", low="1.5", high="8.0")], level="")
    with pytest.raises(ValidationError, match="E_CONFLICTING_EXTREMUM"):
        IntentCore.model_validate(_with_equation("global_min(L_loss, r in [1.5, 12.0])", functional=other))
    flipped = dict(other, op="global_max", box=BOX)
    with pytest.raises(ValidationError, match="E_CONFLICTING_EXTREMUM"):
        IntentCore.model_validate(_with_equation("global_min(L_loss, r in [1.5, 12.0])", functional=flipped))


def test_a_missing_sweep_domain_is_never_invented():
    form = _with_equation("global_min(L_loss)", sweep_domain=False)
    folded = fold_extremum_equations(form)
    assert folded is form  # nothing folded: the equation stays as written ...
    fe = _frontend(COAX_PROMPT, form)
    assert not fe.ok  # ... and is rejected, never given a guessed box


@pytest.mark.parametrize("rhs", [
    "global_min(L_loss + 1, r in [1.5, 12.0])",       # a target that is not a declared quantity
    "global_min(L_loss, r in [1.5, x])",              # a bound that is not an exact numeral
    "global_min(L_loss, q in [1.5, 12.0])",           # a box symbol that is not declared
    "global_min(L_loss, r in [12.0, 1.5])",           # an empty box
])
def test_unreadable_calls_are_left_as_written(rhs):
    form = _with_equation(rhs)
    assert fold_extremum_equations(form) is form


# ---- end to end -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("rhs, functional", [
    ("global_min(L_loss, r in [1.5, 12.0])", None),
    ("global_min(L_loss, r, 1.5, 12.0)", dict(name="L_min", op="global_min", target="L_loss", window_low="", window_high="",
                                              box=BOX, level="")),
])
def test_coaxial_line_written_with_an_extremum_equation_is_falsified(tmp_path, rhs, functional):
    result = _pipeline(COAX_PROMPT, _with_equation(rhs, functional=functional), tmp_path)
    certificate = result.meaningfulness_certificate
    gates = m.meaningfulness_gates(certificate)
    assert all(gates.values()), gates
    assert str(result.epistemic_verdict) == "VERIFIED_FALSIFICATION"
