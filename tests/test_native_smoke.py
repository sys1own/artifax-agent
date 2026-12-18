"""Smoke tests for the Rust `_native` extension: symbol manifest plus one behavioural check per subsystem.

The manifest pins exactly the 34 functions and 2 classes the Python layers call (spec section 2.8); a missing or
extra symbol means the crate and the Python call sites have drifted apart.
"""
from __future__ import annotations

import inspect
import json

import pytest

native = pytest.importorskip("hypo_verify._native")

EXPECTED_CLASSES = {"PyAdjointHin", "PyHolographicHin"}
EXPECTED_FUNCTIONS = {
    "evaluate_interval_f64", "py_branch_and_bound_refute", "py_canonicalize_csel_expr", "py_certified_global_max", "py_certify_interval_stability",
    "py_certify_krawczyk_fixed_point", "py_certify_lyapunov_stability", "py_check_algebraic_equivalence",
    "py_clopper_pearson_ci", "py_compute_alpha_canonical_system", "py_compute_cds_digests",
    "py_compute_certificate_receipt", "py_compute_diagonal_scales", "py_compute_ift_equilibrium_sensitivity",
    "py_compute_ihcg_digest", "py_compute_ihcg_stage_chain", "py_compute_sensitivity_svd", "py_domain_commit_json",
    "py_domain_commit_raw", "py_expr_canonicalize", "py_expr_parse", "py_expr_render", "py_function_registry_spec",
    "py_jcs_canonicalize", "py_parse_sci_expr", "py_scope_check_sci_ir", "py_solve_sciir_fixed_point",
    "py_solve_sciir_mc", "py_solve_sciir_ode", "py_solve_sciir_sweep", "py_validate_mprk22_alpha",
    "py_verify_observational_purity", "py_windowed_trajectory_peak", "seal_sciir_ihcg",
}


def _public():
    return {n for n in dir(native) if not n.startswith("_")}


def test_symbol_manifest_is_exact():
    names = _public()
    classes = {n for n in names if inspect.isclass(getattr(native, n))}
    functions = names - classes
    assert classes == EXPECTED_CLASSES
    assert functions == EXPECTED_FUNCTIONS
    assert len(functions) == 34 and len(classes) == 2
    assert all(callable(getattr(native, n)) for n in names)


def test_dropped_kernel_classes_are_gone():
    for dropped in ("PyGoiSolver", "PyHinEngine", "PyDeterministicHealer", "PyHisRegister"):
        assert not hasattr(native, dropped), f"{dropped} belongs to the dropped coding-agent kernel"


def test_jcs_is_canonical_and_domain_commit_is_deterministic():
    assert native.py_jcs_canonicalize('{"b":1,"a":[2,1]}') == '{"a":[2,1],"b":1}'
    one = native.py_domain_commit_json(7, '{"a":1,"b":2}')
    two = native.py_domain_commit_json(7, '{"b":2,"a":1}')
    assert one == two and len(one) == 64
    assert native.py_domain_commit_json(8, '{"a":1,"b":2}') != one  # domain separation


def test_expression_parser_and_function_registry():
    tree = json.loads(native.py_parse_sci_expr("x + 2*y"))
    assert tree["kind"] == "binary" and tree["op"] == "add"
    registry = json.loads(native.py_function_registry_spec())
    names = {row["parse_name"] for row in registry}
    assert {"exp", "sin", "sqrt"} <= names


def test_egraph_equivalence_and_canonicalization():
    verdict = json.loads(native.py_check_algebraic_equivalence("(+ x y)", "(+ y x)"))
    assert verdict["equivalent"] is True
    assert native.py_canonicalize_csel_expr("(+ y x)") == native.py_canonicalize_csel_expr("(+ x y)")


def test_clopper_pearson_interval_contains_the_point_estimate():
    lo, hi = native.py_clopper_pearson_ci(3, 10, 0.05)
    assert 0.0 <= lo < 0.3 < hi <= 1.0


def test_mprk22_rejects_non_unit_alpha():
    with pytest.raises(ValueError, match="MPRK22_INVALID_ALPHA"):
        native.py_validate_mprk22_alpha(0.5)


def test_arena_derived_purity_and_default_compatible_constructor():
    quantities = [
        dict(symbol=s, si_dimension=[0] * 7, interval=[0, 1], is_state_variable=s == "x")
        for s in ("x", "y")
    ]
    equations = json.dumps({"y": {"kind": "symbol", "name": "x"}})
    arena = native.PyHolographicHin(json.dumps(quantities))
    assert json.loads(arena.verify_observational_purity(equations))["valid"]
    assert json.loads(arena.verify_observational_purity("{}"))["checked_writes"] == 0
    metadata = {
        "x": dict(purity="PROJECTED", instrumented=True, has_conservation_guard=True),
        "y": dict(role="DERIVED_OBSERVABLE", is_falsification_target=True),
    }
    arena = native.PyHolographicHin(json.dumps(quantities), json.dumps(metadata))
    report = json.loads(arena.verify_observational_purity(equations))
    assert not report["valid"]
    assert {v["rule"] for v in report["violations"]} == {"T-OBSERVABLE-PURE"}
    with pytest.raises(ValueError, match="undeclared"):
        native.PyHolographicHin(json.dumps(quantities), '{"unknown": {}}')
    with pytest.raises(ValueError, match="unbound"):
        arena.verify_observational_purity('{"y": {"kind": "symbol", "name": "missing"}}')


def test_dimensional_signature_unit_conversion_and_error_paths():
    def signature(x, reference, scale, cubic=False):
        symbols = {
            x: dict(role="DYNAMIC_STATE", si_dim=[0, 1, 0, 0, 0, 0, 0], semantic_tag=0, unit_scale=[scale, 1]),
            reference: dict(role="CONTROL_PARAM", si_dim=[0, 1, 0, 0, 0, 0, 0], semantic_tag=0,
                            unit_scale=[scale, 1], positive=True),
        }
        expression = f"(- {x} {reference})"
        if cubic:
            expression = f"(- (/ (* {x} (* {x} {x})) (* {reference} {reference})) {reference})"
        return json.loads(native.py_compute_alpha_canonical_system(
            json.dumps([dict(expr=expression, symbols=symbols)])))["canonical_system"]

    assert signature("x", "L", 1) == signature("distance", "scale", 1000)
    assert signature("x", "L", 1) != signature("x", "L", 1, cubic=True)
    assert json.loads(native.py_compute_alpha_canonical_system("[]"))["saturated"]
    with pytest.raises(ValueError, match="budget"):
        native.py_compute_alpha_canonical_system("[]", max_aut_branches=0)


def test_bauer_fike_binding_certifies_non_gershgorin_matrix():
    matrix = [[dict(lo=-i - 1.0 if i == j else 0.0, hi=-i - 1.0 if i == j else 0.0)
               for j in range(5)] for i in range(5)]
    matrix[0][1] = dict(lo=1.19999, hi=1.20001)
    report = json.loads(native.py_certify_interval_stability(json.dumps(matrix)))
    assert report["certified"] and report["method"] == "INTERVAL_BAUER_FIKE"
    assert report["bauer_fike"]["spectral_abscissa_upper"] < 0
    with pytest.raises(ValueError, match="matrix"):
        native.py_certify_interval_stability("[]")
