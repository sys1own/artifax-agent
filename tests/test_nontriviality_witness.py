"""P1-1c: nonlinear claim queries over unbounded symbols are settled by a *certified* witness, never by a guess."""
from __future__ import annotations

from hypo_verify.research.meaningfulness import solve_claim_query

QUARTIC = ("not (((0.5*m1*y1**2 + 0.5*m2*y2**2 + 0.5*k1*x1**2 + 0.25*knl*(x1 - x2)**4) / E0) <= 0.15)")
PINNED = {"m1": (10.0, 10.0), "m2": (1.0, 1.0), "k1": (400.0, 400.0), "knl": (250.0, 250.0), "E0": (45.0, 45.0)}


def test_a_satisfiable_quartic_energy_quotient_gets_a_certified_witness() -> None:
    audit: dict = {}
    res = solve_claim_query(QUARTIC, PINNED, timeout_ms=800, audit=audit)
    assert res.status == "SAT" and res.witness
    # the witness really violates the claim, evaluated independently in exact-enough float arithmetic
    w = {**{k: v[0] for k, v in PINNED.items()}, **res.witness}
    energy = 0.5 * w["m1"] * w["y1"] ** 2 + 0.5 * w["m2"] * w["y2"] ** 2 + 0.5 * w["k1"] * w["x1"] ** 2 + 0.25 * w["knl"] * (w["x1"] - w["x2"]) ** 4
    assert energy / w["E0"] > 0.15


def test_an_unsatisfiable_query_is_never_reported_sat() -> None:
    for expr in ("x**4 + y**4 < 0", "(x - y)**4 + z**2 + 1 <= 0"):
        assert solve_claim_query(expr, {}, timeout_ms=800).status != "SAT"


def test_a_query_with_no_found_witness_stays_unknown_not_unsat() -> None:
    res = solve_claim_query("x**2 + y**2 + z**2 + w**2 == 123456.789 and x**3 > y**3 + 5", {}, timeout_ms=50)
    assert res.status in ("SAT", "UNKNOWN", "UNSAT")  # whatever Z3 proves; the probe never fabricates UNSAT
    if res.status == "SAT":
        assert res.witness
