"""Passes 3–5 structural analysis tests (Section 5.3–5.5, 9.2)."""
from __future__ import annotations

import copy

import pytest

from hypo_verify.nl.contracts import blueprint_from_wire
from hypo_verify.nl.structure import analyze_structure
from tests.fixtures.nl.golden_blueprints import TRACE1, TRACE2, TRACE3B, doc, eq, sym


def test_under_and_over_determined_systems() -> None:
    under = copy.deepcopy(TRACE1)
    under["equations"] = under["equations"][:-1]  # drops net_drive_half equation
    under["assumptions_ledger"] = [a for a in under["assumptions_ledger"] if a["symbol_or_eq_ref"] != "eq_drive"]
    bp_u = blueprint_from_wire(under, mode="research")
    res_u = analyze_structure(bp_u, mode="research")
    assert not res_u.ok
    assert any(d.error_code == "E_UNDERDETERMINED_SYSTEM" and d.offending_id == "net_drive_half" for d in res_u.diagnostics)

    over = copy.deepcopy(TRACE1)
    over["equations"].append(eq("eq_dup", "algebraic_explicit", "net_drive_half", "1.0"))
    bp_o = blueprint_from_wire(over, mode="research")
    res_o = analyze_structure(bp_o, mode="research")
    assert not res_o.ok
    assert any(d.error_code == "E_OVERDETERMINED_SYSTEM" for d in res_o.diagnostics)


def test_algebraic_loop_detected() -> None:
    cyc = doc(
        "COMPUTE", "PHYSICS_THERMO", "Cyclic algebraic definitions.",
        [sym("a", "auxiliary", "1", prov="derived"), sym("b", "auxiliary", "1", prov="derived")],
        [eq("eq_a", "algebraic_explicit", "a", "b + 1"), eq("eq_b", "algebraic_explicit", "b", "a + 1")],
    )
    res = analyze_structure(blueprint_from_wire(cyc, mode="research"), mode="research")
    assert not res.ok
    assert any(d.error_code == "E_ALGEBRAIC_LOOP" for d in res.diagnostics)


def test_regime_gap_and_overlap_detected() -> None:
    gap = copy.deepcopy(TRACE2)
    gap["equations"] = [e for e in gap["equations"] if e["id"] != "eq_u2"]
    res_gap = analyze_structure(blueprint_from_wire(gap, mode="research"), mode="research")
    assert not res_gap.ok
    assert any(d.error_code == "E_REGIME_GAP" for d in res_gap.diagnostics)

    ov = copy.deepcopy(TRACE2)
    for e in ov["equations"]:
        if e["id"] == "eq_u1":
            e["regime_condition"] = "t <= 15"
    res_ov = analyze_structure(blueprint_from_wire(ov, mode="research"), mode="research")
    assert not res_ov.ok
    assert any(d.error_code == "E_REGIME_OVERLAP" for d in res_ov.diagnostics)


def test_conservation_pool_mismatch_detected() -> None:
    bad_init = copy.deepcopy(TRACE2)
    bad_init["conservation_pools"][0]["total_expr"] = "12.0"
    res1 = analyze_structure(blueprint_from_wire(bad_init, mode="research"), mode="research")
    assert not res1.ok
    assert any(d.error_code == "E_CONSERVATION_MISMATCH" for d in res1.diagnostics)

    bad_deriv = copy.deepcopy(TRACE2)
    for e in bad_deriv["equations"]:
        if e["id"] == "eq_dD":
            e["rhs"] = "-v_syn + 2 * v_hyd"
    res2 = analyze_structure(blueprint_from_wire(bad_deriv, mode="research"), mode="research")
    assert not res2.ok
    assert any(d.error_code == "E_CONSERVATION_MISMATCH" for d in res2.diagnostics)


def test_archetype_and_program_kind_routing() -> None:
    r1 = analyze_structure(blueprint_from_wire(TRACE1, mode="research"), mode="research")
    assert r1.ok and r1.research_archetype == "ALGEBRAIC_CLOSURE"

    r2 = analyze_structure(blueprint_from_wire(TRACE2, mode="research"), mode="research")
    assert r2.ok and r2.research_archetype == "ODE_PDE"

    # Recurrence refused in Research mode
    r3b_res = analyze_structure(blueprint_from_wire(TRACE3B, mode="research"), mode="research")
    assert not r3b_res.ok and any(d.error_code == "E_UNSUPPORTED_ARCHETYPE" for d in r3b_res.diagnostics)


def test_alias_collision_dangling_and_family_budget() -> None:
    col = doc(
        "COMPUTE", "PHYSICS_THERMO", "Case collision.",
        [sym("X", "constant", "1", "1"), sym("x", "output_metric", "1", prov="derived")],
        [eq("eq_x", "algebraic_explicit", "x", "X")],
    )
    r_col = analyze_structure(blueprint_from_wire(col, mode="research"), mode="research")
    assert any(d.error_code == "E_ALIAS_COLLISION" for d in r_col.diagnostics)

    dang = copy.deepcopy(TRACE1)
    dang["assumptions_ledger"].append(
        dict(id="asm_bad", symbol_or_eq_ref="nonexistent_sym", assumption_text="x", justification="y")
    )
    r_dang = analyze_structure(blueprint_from_wire(dang, mode="research"), mode="research")
    assert any(d.error_code == "E_DANGLING_REFERENCE" for d in r_dang.diagnostics)

    fam_bp = doc(
        "COMPUTE", "PHYSICS_THERMO", "Big PDE family.",
        [sym("t", "independent", "s", "0"), sym("L", "constant", "m", "1.0"), sym("u", "state", "1", "0.0")],
        [],
        indep="t", lo="0", hi="1",
    )
    fam_bp["families"] = [
        dict(
            id="fam_u",
            state_name="u",
            rhs_expr="lap(u)",
            axes=[dict(length_symbol="L", coordinate_symbol="x", grid_points=40,
                       bc_low_kind="dirichlet", bc_low_value="0", bc_high_kind="dirichlet", bc_high_value="0")],
        )
    ]
    r_fam = analyze_structure(blueprint_from_wire(fam_bp, mode="research"), mode="research")
    assert any(d.error_code == "E_STATE_FAMILY_BUDGET" for d in r_fam.diagnostics)


def test_live_regression_normalizations_and_repair_assumptions_add() -> None:
    """Offline regression lock for Sprint 4a live discoveries."""
    from hypo_verify.nl import compile_blueprint
    from hypo_verify.nl.contracts import BlueprintPatch, PatchOp
    from hypo_verify.nl.repair import apply_blueprint_patch
    from tests.fixtures.nl.golden_blueprints import TRACE2_PROMPT

    # 1. One-sided domain_low="0", domain_high="" on state/output + full-horizon functional window + pool ref in ledger
    bp2 = copy.deepcopy(TRACE2)
    for s in bp2["symbols"]:
        if s["name"] in ("A", "D"):
            s["domain_low"] = "0"
            s["domain_high"] = ""
    bp2["functionals"][0]["window_low"] = "0"
    bp2["functionals"][0]["window_high"] = "60"
    pool_id = bp2["conservation_pools"][0]["id"]
    bp2["assumptions_ledger"].append(
        dict(id="asm_pool_ref", symbol_or_eq_ref=pool_id, assumption_text="conserved", justification="prompt")
    )
    res2 = compile_blueprint(bp2, user_prompt=TRACE2_PROMPT, mode="research")
    assert res2.ok, f"Expected clean compile, got {res2.diagnostics}"

    # 2. Repair patch `add` on assumptions_ledger scoped by symbol_or_eq_ref
    base = blueprint_from_wire(TRACE1, mode="research")
    patch = BlueprintPatch(
        patch_version="invar.patch.v1",
        operations=[
            PatchOp(
                op="add",
                collection="assumptions_ledger",
                target_id="asm_new_ref",
                field="",
                value_json='{"id":"asm_new_ref","symbol_or_eq_ref":"T","assumption_text":"310 K","justification":"physiological"}',
            )
        ],
        residual_clarification=[],
    )
    applied = apply_blueprint_patch(base, patch, allowed_targets=["assumptions_ledger:T"], mode="research")
    assert applied.ok, applied.error
    assert any(a.id == "asm_new_ref" for a in applied.blueprint.assumptions_ledger)


def test_live_regression_round2_universal_fixes() -> None:
    """Offline regression lock for Sprint 4a live discoveries (batch 2)."""
    from hypo_verify.nl import compile_blueprint
    from hypo_verify.nl.contracts import DiagnosticItem
    from hypo_verify.nl.normalize import pre_normalize_raw_blueprint
    from hypo_verify.nl.repair import build_diagnostic_slice
    from tests.fixtures.nl.golden_blueprints import TRACE1_PROMPT

    # 1. pre_normalize_raw_blueprint drops built-in constant 'pi' and disambiguates duplicate eq ids
    raw1 = copy.deepcopy(TRACE1)
    raw1["symbols"].append(sym("pi", "constant", "1", "3.141592653589793"))
    raw1["assumptions_ledger"].append(
        dict(id="asm_pi", symbol_or_eq_ref="pi", assumption_text="pi", justification="math")
    )
    cleaned1 = pre_normalize_raw_blueprint(raw1)
    assert all(s["name"] != "pi" for s in cleaned1["symbols"])
    assert all(a["symbol_or_eq_ref"] != "pi" for a in cleaned1["assumptions_ledger"])
    res1 = compile_blueprint(cleaned1, user_prompt=TRACE1_PROMPT, mode="research")
    assert res1.ok, res1.diagnostics

    raw_dup = copy.deepcopy(TRACE1)
    raw_dup["equations"][1]["id"] = raw_dup["equations"][0]["id"]
    cleaned_dup = pre_normalize_raw_blueprint(raw_dup)
    assert len({e["id"] for e in cleaned_dup["equations"]}) == len(cleaned_dup["equations"])

    # 2. Comma-separated assumptions_ledger refs + independent 't' vs state 'T' + redundant analytic duplicate
    cool = doc(
        "COMPUTE",
        "PHYSICS_THERMO",
        "Linear cooling.",
        [
            sym("t", "independent", "s", "0"),
            sym("T", "state", "K", "350"),
            sym("T_env", "constant", "K", "300"),
            sym("k", "constant", "1/s", "0.2"),
        ],
        [
            eq("eq_T", "ode", "d(T)/dt", "-k * (T - T_env)"),
            eq("eq_T_analytic", "algebraic_explicit", "T", "T_env + (350 - T_env) * exp(-k * t)"),
        ],
        indep="t",
        lo="0",
        hi="10",
    )
    cool["assumptions_ledger"].append(
        dict(id="asm_multi", symbol_or_eq_ref="T_env, k", assumption_text="given", justification="prompt")
    )
    res_cool = compile_blueprint(cool, user_prompt="Model linear cooling d(T)/dt = -k * (T - T_env) with T(0) = 350 K, T_env = 300 K, k = 0.2 1/s over t in [0, 10] s.", mode="research")
    assert res_cool.ok, res_cool.diagnostics
    assert len([e for e in res_cool.blueprint.equations if e.lhs in ("T", "d(T)/dt")]) == 1

    # 4. build_diagnostic_slice exposes symbols:<missing> on E_UNDEFINED_SYMBOL
    bp1 = blueprint_from_wire(TRACE1, mode="research")
    slc = build_diagnostic_slice(
        bp1,
        [
            DiagnosticItem(
                error_code="E_UNDEFINED_SYMBOL",
                offending_collection="equations",
                offending_id=bp1.equations[0].id,
                math_explanation="Undefined symbol 'J_max' in expression.",
                valid_options=[],
            ),
        ],
        attempt_number=1,
    )
    assert "symbols:J_max" in slc.allowed_patch_targets

    # 5. Purely algebraic model with stray trajectory functional (e.g. eta_min) elides it cleanly
    from tests.fixtures.nl.golden_blueprints import claim
    carnot = doc(
        "UNIVERSAL",
        "PHYSICS_THERMO",
        "Carnot efficiency.",
        [
            sym("T_c", "parameter", "K", "300", low="300", high="350"),
            sym("T_h", "parameter", "K", "600", low="600", high="800"),
            sym("eta", "output_metric", "1", prov="derived"),
        ],
        [eq("eq_eta", "algebraic_explicit", "eta", "1 - T_c / T_h")],
        items=[
            claim(
                "c1",
                "HYPOTHESIS_CLAIM",
                "eta_min >= 0.40",
                "Claim: eta >= 0.40 for all T_c in [300.0, 350.0] K and T_h in [600.0, 800.0] K.",
                quant="forall_domain",
                scope="none",
                unit="1",
            )
        ],
        functionals=[dict(id="eta_min", op="min", target="eta", window_low="", window_high="")],
    )
    carnot["feasibility_verdict"] = "NEEDS_CLARIFICATION"
    carnot["clarification_needed"] = ["Confirm ideal Carnot assumption."]
    res_carnot = compile_blueprint(
        carnot,
        user_prompt="Model Carnot efficiency eta = 1 - T_c / T_h with T_c in [300.0, 350.0] K and T_h in [600.0, 800.0] K. Claim: eta >= 0.40 for all T_c in [300.0, 350.0] K and T_h in [600.0, 800.0] K.",
        mode="research",
    )
    assert res_carnot.ok, res_carnot.diagnostics
    assert res_carnot.early_verdict is None
    assert not res_carnot.blueprint.functionals
    assert res_carnot.blueprint.intent_items[0].predicate_expr == "eta >= 0.40"




@pytest.mark.parametrize("ref,expected", [
    ("T_env, k", ["T_env", "k"]),
    ("eq_P_L; eq_P_Lmax; eq_eta", ["eq_P_L", "eq_P_Lmax", "eq_eta"]),  # live DeepSeek output for the WPT prompt
    ("R_1; R_2", ["R_1", "R_2"]),
    ("R_1 and R_2", ["R_1", "R_2"]),
    ("a | b / c & d", ["a", "b", "c", "d"]),
    ("eq_single", ["eq_single"]),
    ("", []),
])
def test_multi_target_assumption_refs_are_split_on_every_common_separator(ref, expected):
    from hypo_verify.nl.normalize import _split_multi_refs

    assert _split_multi_refs(ref) == expected


def test_semicolon_separated_assumption_ref_no_longer_dangles():
    from hypo_verify.nl import compile_blueprint

    cool = doc(
        "COMPUTE",
        "PHYSICS_THERMO",
        "Linear cooling.",
        [
            sym("t", "independent", "s", "0"),
            sym("T", "state", "K", "350"),
            sym("T_env", "constant", "K", "300"),
            sym("k", "constant", "1/s", "0.2"),
        ],
        [
            eq("eq_T", "ode", "d(T)/dt", "-k * (T - T_env)"),
            eq("eq_T_analytic", "algebraic_explicit", "T", "T_env + (350 - T_env) * exp(-k * t)"),
        ],
        indep="t",
        lo="0",
        hi="10",
    )
    cool["assumptions_ledger"].append(
        dict(id="asm_semi", symbol_or_eq_ref="T_env; k", assumption_text="given", justification="prompt"))
    res = compile_blueprint(cool, user_prompt="Model linear cooling d(T)/dt = -k * (T - T_env) with T(0) = 350 K, T_env = 300 K, k = 0.2 1/s over t in [0, 10] s.", mode="research")
    assert res.ok, res.diagnostics
    refs = {a.symbol_or_eq_ref for a in res.blueprint.assumptions_ledger}
    assert {"T_env", "k"} <= refs and not any(";" in r for r in refs)


@pytest.mark.parametrize("ref,expected", [
    ("all equations", ["eq1", "eq2"]),
    ("All governing equations", ["eq1", "eq2"]),
    ("every parameter", ["a", "b"]),
    ("eq1", ["eq1"]),
    ("", []),
])
def test_collective_assumption_refs_expand_to_concrete_ids(ref, expected):
    from hypo_verify.nl.normalize import _expand_collective_ref

    assert _expand_collective_ref(ref, ["eq1", "eq2"], ["a", "b"]) == expected


def test_all_equations_assumption_ref_no_longer_dangles():
    from hypo_verify.nl import compile_blueprint

    cool = doc(
        "COMPUTE", "PHYSICS_THERMO", "Linear cooling.",
        [sym("t", "independent", "s", "0"), sym("T", "state", "K", "350"),
         sym("T_env", "constant", "K", "300"), sym("k", "constant", "1/s", "0.2")],
        [eq("eq_T", "ode", "d(T)/dt", "-k * (T - T_env)"),
         eq("eq_T_analytic", "algebraic_explicit", "T", "T_env + (350 - T_env) * exp(-k * t)")],
        indep="t", lo="0", hi="10",
    )
    cool["assumptions_ledger"].append(
        dict(id="asm_all", symbol_or_eq_ref="all equations", assumption_text="resonance", justification="prompt"))
    res = compile_blueprint(cool, user_prompt="Model linear cooling d(T)/dt = -k * (T - T_env) with T(0) = 350 K, T_env = 300 K, k = 0.2 1/s over t in [0, 10] s.", mode="research")
    assert res.ok, res.diagnostics
    assert not any(a.symbol_or_eq_ref == "all equations" for a in res.blueprint.assumptions_ledger)


@pytest.mark.parametrize("text,flagged", [
    ("eta >= 0.80 and PL >= 0.80 * PLmax", False),   # live regression: "0.80 and" is not "0.80 a..."
    ("x >= 1 or y < 2 and not z", False),
    ("1e-3 * k", False),
    ("2x + 1", True),
    ("2 x + 1", True),
    ("0.5 android", True),                          # an identifier that merely starts with a keyword is still a name
    ("3 order_term", True),
])
def test_implicit_multiplication_detector_ignores_boolean_keywords(text, flagged):
    from hypo_verify.nl.expressions import _IMPLICIT_MUL_RE

    assert bool(_IMPLICIT_MUL_RE.search(text)) is flagged


def test_claim_unit_does_not_apply_to_a_symbolic_right_hand_side():
    """Live regression: `eta >= 0.8 and P_L >= 0.8 * P_Lmax` (unit "1") was rejected because P_L is in watts."""
    from hypo_verify.nl import compile_blueprint
    from tests.fixtures.nl.golden_blueprints import claim

    def build(predicate, quote):
        return doc(
            "UNIVERSAL", "PHYSICS_THERMO", "Efficiency and power thresholds.",
            [
                sym("T_c", "parameter", "K", "300", low="300", high="350"),
                sym("T_h", "parameter", "K", "600", low="600", high="800"),
                sym("eta", "output_metric", "1", prov="derived"),
                sym("P_out", "output_metric", "W", prov="derived"),
                sym("P_ref", "output_metric", "W", prov="derived"),
            ],
            [
                eq("eq_eta", "algebraic_explicit", "eta", "1 - T_c / T_h"),
                eq("eq_P", "algebraic_explicit", "P_out", "100 * (1 - T_c / T_h)"),
                eq("eq_Pref", "algebraic_explicit", "P_ref", "100 * (1 - 350 / 600)"),
            ],
            items=[claim("c1", "HYPOTHESIS_CLAIM", predicate, quote, quant="forall_domain", unit="1")],
            functionals=[
                dict(id="eta_min", op="min", target="eta", window_low="", window_high=""),
                dict(id="P_min", op="min", target="P_out", window_low="", window_high=""),
                dict(id="Pref_min", op="min", target="P_ref", window_low="", window_high=""),
            ],
        )

    quote = "Claim: eta >= 0.40 and P_out >= 0.40 * P_ref for T_c in [300.0, 350.0] K and T_h in [600.0, 800.0] K."
    prompt = "Model Carnot output with T_c in [300.0, 350.0] K and T_h in [600.0, 800.0] K. " + quote
    ok = compile_blueprint(build("eta_min >= 0.40 and P_min >= 0.40 * Pref_min", quote), user_prompt=prompt, mode="research")
    assert not any(d.error_code == "E_CLAIM_UNIT_MISMATCH" for d in ok.diagnostics), ok.diagnostics
    # a threshold literal in the wrong unit is still rejected
    bad = compile_blueprint(build("P_min >= 0.40", quote), user_prompt=prompt, mode="research")
    assert any(d.error_code == "E_CLAIM_UNIT_MISMATCH" for d in bad.diagnostics), bad.diagnostics


def test_pinned_input_signal_without_equation_is_a_prescribed_constant_not_an_unknown():
    """Live regression: a fixed source voltage declared as role `input_signal` (value 10 V, no defining equation)
    was counted as an unknown with no equation, so the plan failed with E_UNDERDETERMINED_SYSTEM."""
    from hypo_verify.nl import compile_blueprint

    algebra = doc(
        "COMPUTE", "PHYSICS_THERMO", "Power of a fixed source into a swept load.",
        [sym("V_s", "input_signal", "V", "10"), sym("R", "parameter", "ohm", "5", low="1", high="20"),
         sym("P", "output_metric", "W", "")],
        [eq("eq_P", "algebraic_explicit", "P", "V_s ** 2 / R")],
        indep="", lo="", hi="",
    )
    res = compile_blueprint(algebra, user_prompt="A fixed source V_s = 10 V drives a load R in [1, 20] ohm; compute P = V_s^2 / R.", mode="research")
    codes = [d.error_code for d in res.diagnostics]
    assert "E_UNDERDETERMINED_SYSTEM" not in codes, res.diagnostics


def test_stage2_prompt_requires_declared_equation_targets_and_single_definitions():
    from pathlib import Path
    import hypo_verify.nl.prompts as prompts

    text = (Path(prompts.__file__).parent / "stage2_project.txt").read_text(encoding="utf-8")
    assert "Every equation target" in text and "also a declared symbol" in text and "exactly one defining equation" in text
    assert "boundary_threshold" in text and "never from the \"locate\" sentence" in text
