"""NF-09: IhcgGraph.claim_bounds splitting Ω_claim vs Ω_cert with zero-drift serialization."""
from __future__ import annotations

import json

import pytest

from hypo_verify.research import meaningfulness as m


def _base_ihcg(claim_bounds=None):
    return m.IhcgGraph(
        slots=(
            m.SlotSpec(symbol="x", slot_idx=0, role="DYNAMIC_STATE", si_dim=(0, 0, 0, 0, 0, 0, 0)),
        ),
        equations={
            "x": m.EquationSpec(
                kind="ODE_RHS",
                state_symbol="x",
                expression="-0.5 * x",
                si_dim=(0, 0, 0, 0, 0, 0, 0),
            ),
        },
        environmental_assumptions=(),
        obligations=(
            m.Obligation(
                id="ob1",
                obligation_class="HYPOTHESIS_TARGET",
                expression="x <= 10.0",
            ),
        ),
        omega={"x": (0.0, 2.0)},  # Tight certified box Ω_cert where x <= 10 is trivially true
        claim_bounds=claim_bounds,
        quantifier_mode="FORALL",
        archetype="ODE_PDE",
    )


def test_nf09_claim_bounds_omitted_when_none_zero_drift():
    g = _base_ihcg(claim_bounds=None)
    raw = json.loads(g.model_dump_json())
    assert "claim_bounds" not in raw
    assert "forcing_schedule" not in raw
    assert "claimless" not in raw


def test_nf09_claim_box_prevents_false_tautology_when_omega_cert_is_tight():
    # Without claim_bounds, Ω_cert=[0, 2] makes `x <= 10.0` TAUTOLOGICAL
    g_no_cb = _base_ihcg(claim_bounds=None)
    audit_taut = m._classify(g_no_cb, ("x <= 10.0",), None)
    assert audit_taut.classification == "TAUTOLOGICAL"

    # With claim_bounds Ω_claim=[0, 20], `x <= 10.0` is CONSTRAINING!
    g_with_cb = _base_ihcg(claim_bounds={"x": (0.0, 20.0)})
    audit_con = m._classify(g_with_cb, ("x <= 10.0",), None)
    assert audit_con.classification == "CONSTRAINING"
    assert g_with_cb.omega == {"x": (0.0, 2.0)}  # Ω_cert untouched


def _wpt_like_graph(claims_expr: str):
    """Sealed existence-claim graph over a search box; the claim names derived (algebraic) observables."""
    zero = [0] * 7
    equations = {
        "eta": dict(kind="ALGEBRAIC", expression="(X * R) / ((1 + R) * ((1 + R) + X * X))", si_dim=zero),
        "pmax": dict(kind="ALGEBRAIC", expression="(X * X) / (4 * (1 + X * X))", si_dim=zero),
        "p": dict(kind="ALGEBRAIC", expression="(X * X * R) / (((1 + R) + X * X) ** 2)", si_dim=zero),
    }
    roles = (("X", "CONTROL_PARAM"), ("R", "CONTROL_PARAM"), ("eta", "DERIVED_OBSERVABLE"),
             ("pmax", "DERIVED_OBSERVABLE"), ("p", "DERIVED_OBSERVABLE"))
    evidence = dict(
        slots=[dict(slot_idx=i, symbol=s, si_dim=zero, role=role) for i, (s, role) in enumerate(roles)],
        equations=equations,
        environmental_assumptions=["X >= 2.0 and X <= 20.0", "R >= 0.1 and R <= 1000.0"],
        obligations=[dict(id="o1", expression=claims_expr, obligation_class="HYPOTHESIS_TARGET", prompt_quote=claims_expr,
                          prompt_span=[0, len(claims_expr)],
                          provenance=dict(origin="USER_PROMPT", span=[0, len(claims_expr)], quote=claims_expr))],
        quantifier_mode="EXISTS", mechanism_parameters=[], control_values={},
        claim_bounds={"X": [2.0, 20.0], "R": [0.1, 1000.0]},
    )
    domain = {"X": [2.0, 20.0], "R": [0.1, 1000.0], "eta": [0.0, 1.0], "pmax": [0.2, 0.25], "p": [0.0, 0.25]}
    return m.IhcgCompiler().compile_from_prompt(claims_expr, evidence, domain, "PARAM_SWEEP")


def test_claim_over_derived_observables_is_decided_not_unbounded():
    """Regression: `(p / pmax) >= 0.8` divided by a free derived symbol, so Z3 answered UNBOUNDED_CLAIM_QUERY_UNDECIDED."""
    from hypo_verify.research.falsification import _model_constraints

    claim = "(eta >= 0.8) and ((p / pmax) >= 0.8)"
    graph = _wpt_like_graph(claim)
    audit = m.classify_contract_vacuity(graph, list(_model_constraints(graph).values()))
    assert all(q.status != "UNKNOWN" for q in audit.queries.values()), {k: (v.status, v.reason) for k, v in audit.queries.items()}
    # Satisfiable against the environment alone, but the model refutes it everywhere in the box: the deductive
    # falsification route (INFEASIBLE_UNDER_MODEL), not an ill-posed contract (INFEASIBLE).
    assert audit.classification == "INFEASIBLE_UNDER_MODEL", audit.classification


@pytest.mark.serial
@pytest.mark.xdist_group("serial")
def test_mode1_deductive_refutation_of_the_derived_claim_and_its_configurable_budget(monkeypatch):
    """The nonlinear refutation must be certified at the default budget; a starved budget is inconclusive, never a verdict."""
    from hypo_verify.research.falsification import run_mode1_deductive_falsification
    from tests.test_falsification_uniqueness_core import fidelity

    graph = _wpt_like_graph("(eta >= 0.8) and ((p / pmax) >= 0.8)")
    # Work is bounded by the Z3 rlimit and a 64-call cap; the wall-clock allowance only guards a hang, so a loaded CI host
    # cannot turn a certifiable refutation into a timeout.
    monkeypatch.setenv("HYPO_MODE1_CALL_MS", "30000")
    monkeypatch.setenv("HYPO_MODE1_BUDGET_S", "120")
    cert = run_mode1_deductive_falsification(graph, fidelity=fidelity())
    assert cert.passed and cert.epistemic_verdict == m.EpistemicVerdict.VERIFIED_FALSIFICATION and cert.core_minimal

    monkeypatch.setenv("HYPO_MODE1_CALL_MS", "1")
    monkeypatch.setenv("HYPO_MODE1_BUDGET_S", "8")
    starved = run_mode1_deductive_falsification(graph, fidelity=fidelity())
    # Whether Z3 beats a 1 ms call allowance is timing, not logic (about 3 runs in 8 certify anyway). The invariant is that a
    # starved run either stops with an inconclusive reason or still returns the same certified, minimal refutation; it never
    # returns any other verdict.
    if starved.passed:
        assert starved.epistemic_verdict == m.EpistemicVerdict.VERIFIED_FALSIFICATION and starved.core_minimal
    else:
        assert starved.failure_reason in {"SOLVER_UNKNOWN", "BUDGET_EXHAUSTED"}
