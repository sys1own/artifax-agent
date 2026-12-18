"""Capability contract: the manifest is the single source of truth and every claim it makes is executable (zero LLM tokens).

Four groups: (1) manifest-to-code parity, (2) a 1:1 execution matrix (one fixture per declared target, plus a true-claim control
that must never be falsified), (3) feasibility / plan-mode / API alignment with mocked models, (4) report polish regressions.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import tempfile
from unittest import mock

import pytest

from hypo_verify import _native
from hypo_verify.ir.capabilities import (
    GLOBAL_FUNCTIONAL_OPS,
    QUANTIFIER_MODES,
    SUPPORTED_TARGETS,
    TRAJECTORY_FUNCTIONAL_OPS,
    UNSUPPORTED_CLASSES,
    UNSUPPORTED_FUNCTIONAL_OPS,
    get_manifest,
    infer_target_id,
    manifest_to_public_dict,
    render_manifest_for_prompt,
)
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY, formal_gate_arities, prompt_function_vocabulary
from hypo_verify.ir.schema import Archetype
from hypo_verify.nl import expressions
from hypo_verify.nl.assemble import _FUNCTIONAL_OP_MAP, AssemblyError, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.extrema import GLOBAL_OPS
from hypo_verify.nl.frontend import _parse_stage1_capability, load_prompt_text, run_frontend
from hypo_verify.nl.functional_spec import check_functional
from tests.audit.authored import _call, claim, core, eq, fn, q
from tests.audit.authored_cores import p1_core
from tests.audit.harness import ReplayCaller
from tests.nl.core_fixtures import ScriptedCaller, ok

MANIFEST = get_manifest()
PROVIDER_ENV = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY", "HYPO_API_KEY")


# ---------------------------------------------------------------------------------------------------------------------
# 1. Manifest-to-code parity
# ---------------------------------------------------------------------------------------------------------------------
def test_target_and_class_ids_are_unique_and_cross_references_resolve():
    ids = [t.target_id for t in SUPPORTED_TARGETS]
    assert len(ids) == len(set(ids)) and len({u.class_id for u in UNSUPPORTED_CLASSES}) == len(UNSUPPORTED_CLASSES)
    assert not set(ids) & {u.class_id for u in UNSUPPORTED_CLASSES}
    for u in UNSUPPORTED_CLASSES:
        assert u.nearest_supported_target_id is None or u.nearest_supported_target_id in ids, u.class_id
    archetypes = {a.value for a in Archetype}
    for t in SUPPORTED_TARGETS:
        assert t.archetype in archetypes and set(t.quantifier_modes) <= set(QUANTIFIER_MODES), t.target_id
        assert t.required_inputs and t.certifier_summary and t.example_prompt_pattern


def test_every_manifest_function_is_in_the_registry_the_native_table_and_parses():
    native = {f["parse_name"]: f for f in json.loads(_native.py_function_registry_spec())}
    arities = formal_gate_arities()
    assert set(MANIFEST.functions) <= set(prompt_function_vocabulary())
    assert not any(FUNCTION_REGISTRY[n].is_stochastic for n in MANIFEST.functions)
    for name in MANIFEST.functions:
        spec = FUNCTION_REGISTRY[name]
        assert spec.formal_supported and spec.prompt_advertised, name
        # a desugaring alias (clamp -> min/max, ...) is checked through the parse below; every other name is a native function
        if spec.alias_of is None or spec.alias_of in FUNCTION_REGISTRY:
            assert (spec.alias_of or name) in native, f"{name} is advertised but unknown to the native parser table"
        lo, _hi = arities[name]
        call = f"{name}({', '.join(['x'] * max(1, lo))})"
        parsed, diags = expressions.parse_and_validate_expr(call, declared_symbols=frozenset({"x"}), independent_var="t")
        assert parsed is not None and not diags, (call, [d.error_code for d in diags])


def test_functional_ops_match_what_assembly_and_lowering_carry():
    assert set(TRAJECTORY_FUNCTIONAL_OPS) <= set(_FUNCTIONAL_OP_MAP)
    assert tuple(GLOBAL_FUNCTIONAL_OPS) == tuple(sorted(GLOBAL_OPS)) or set(GLOBAL_FUNCTIONAL_OPS) == set(GLOBAL_OPS)
    base = core(
        scientific_domain="MATHEMATICS", problem_summary="op probe", independent_var="t", horizon_low="0", horizon_high="1",
        archetype_hint="ODE_PDE", quantities=[q("t", "s", "independent_var", "0"), q("y", "1", "state", "1"), q("k", "1/s", "parameter", "1")],
        equations=[eq("d", "ode", "d(y)/dt", "-k * y")], claims=[])
    for op in UNSUPPORTED_FUNCTIONAL_OPS:
        if op == "period":  # carried by the wire, refused by lowering (a capability boundary, not a repairable edit)
            problem = check_functional(
                type("F", (), {"id": "f", "op": "period", "window_low": "", "window_high": "", "target": "y"})(), (0.0, 1.0), "t")
            assert problem is not None and problem.code == "E_UNSUPPORTED_FUNCTIONAL"
            continue
        data = dict(base, functionals=[fn("f", op, "y")])
        with pytest.raises(AssemblyError):
            assemble_blueprint(IntentCore.model_validate(data))


def test_prompts_advertise_only_what_the_engine_carries():
    stage2 = load_prompt_text("stage2_core.txt")
    stage1 = load_prompt_text("stage1_research.txt")
    # the standard-function sentence of the Stage 2 prompt is a subset of the registry
    sentence = re.search(r"Standard\s+functions:\s*(.+?)\.\s", " ".join(stage2.split()))
    assert sentence, "Stage 2 prompt lost its function sentence"
    named = {n for n in re.findall(r"[a-z_0-9]+", sentence.group(1).split("(")[0]) if n}
    assert named <= set(FUNCTION_REGISTRY) | {"and"}, named - set(FUNCTION_REGISTRY)
    # Stage 2 functional ops: everything it spells is carried; nothing unsupported is advertised
    ops_text = " ".join(stage2.split())
    for op in UNSUPPORTED_FUNCTIONAL_OPS:
        assert f"op {op}" not in ops_text and f"`{op}`" not in ops_text
    for op in ("max", "min", "final", "abs_max", "global_max", "global_min"):
        assert op in ops_text
    # no advertised recurrence / grid-PDE syntax (Research Mode refuses recurrences; grid PDEs are not certified)
    assert "recurrence index" not in stage2 and "y[n] = ... y[n-1]" not in stage1 and "lap(u)" not in stage1


def test_rendered_blocks_are_deterministic_frugal_and_generated_from_the_registry():
    for mode in ("planner", "feasibility", "compiler"):
        text = render_manifest_for_prompt(mode)
        assert text == render_manifest_for_prompt(mode)
        assert all(fn_name in text for fn_name in MANIFEST.functions)
        assert all(op in text for op in (*TRAJECTORY_FUNCTIONAL_OPS, *GLOBAL_FUNCTIONAL_OPS))
        assert len(text) // 4 <= (1560 if mode != "compiler" else 370), (mode, len(text) // 4)
    full = render_manifest_for_prompt("planner")
    assert all(t.target_id in full for t in SUPPORTED_TARGETS) and all(u.class_id in full for u in UNSUPPORTED_CLASSES)
    one = render_manifest_for_prompt("compiler", "ODE_TRAJECTORY_CLAIM")
    assert "Target ODE_TRAJECTORY_CLAIM" in one and "initial value of every state" in one


def test_a_target_the_legacy_compiler_cannot_express_is_withheld_from_legacy_prompts_only():
    by_id = {t.target_id: t for t in SUPPORTED_TARGETS}
    assert by_id["PARAM_SWEEP_GLOBAL_EXTREMUM"].nl_paths == ("core",)
    core_only = {"PARAM_SWEEP_GLOBAL_EXTREMUM", "FIXED_POINT_STABILITY"}
    assert all(t.nl_paths == (("core",) if t.target_id in core_only else ("core", "legacy")) for t in SUPPORTED_TARGETS)
    legacy = render_manifest_for_prompt("planner", nl_path="legacy")
    assert "PARAM_SWEEP_GLOBAL_EXTREMUM: NOT available" in legacy and "global_max" not in legacy
    core_text = render_manifest_for_prompt("planner", nl_path="core")
    assert "NOT available" not in core_text and "global_max" in core_text
    assert manifest_to_public_dict("legacy")["available_target_ids"] == [t for t in MANIFEST.target_ids if t not in core_only]
    # the legacy IntentBlueprint wire really has no global op (the reason the target is core-only)
    from hypo_verify.nl.contracts import IntentFunctional

    assert not {"global_max", "global_min"} & set(IntentFunctional.model_fields["op"].annotation.__args__)


def test_infer_target_id_covers_every_declared_target_and_refuses_the_rest():
    cases = {
        "PARAM_SWEEP_EXISTENCE": dict(archetype="PARAM_SWEEP", has_claim=True, quantifiers=("exists_domain",)),
        "PARAM_SWEEP_UNIVERSAL": dict(archetype="PARAM_SWEEP", has_claim=True, quantifiers=("forall_domain",)),
        "PARAM_SWEEP_GLOBAL_EXTREMUM": dict(archetype="PARAM_SWEEP", has_claim=True, quantifiers=("exists_domain",), has_global_extremum=True),
        "ODE_TRAJECTORY_CLAIM": dict(archetype="ODE_PDE", has_claim=True, quantifiers=("forall_domain",)),
        "ODE_PARAM_THRESHOLD": dict(archetype="ODE_PDE", has_claim=True, quantifiers=("forall_domain",), searched_params=1),
        "FIXED_POINT_STABILITY": dict(archetype="FIXED_POINT", has_claim=True, quantifiers=("exists_domain",)),
        "FIXED_POINT_BOUNDARY": dict(archetype="FIXED_POINT", has_claim=True, quantifiers=("boundary_threshold",)),
        "COMPUTE_ONLY": dict(archetype="ALGEBRAIC_CLOSURE", has_claim=False),
    }
    assert set(cases) == set(MANIFEST.target_ids)
    for target, kw in cases.items():
        assert infer_target_id(**kw) == target
    assert infer_target_id(archetype="MONTE_CARLO", has_claim=True, quantifiers=("forall_domain",)) is None
    assert infer_target_id(archetype="FIXED_POINT", has_claim=True, quantifiers=("at_steady_state",)) is None
    assert infer_target_id(archetype="PARAM_SWEEP", has_claim=True, quantifiers=("boundary_threshold",)) == "FIXED_POINT_BOUNDARY"


# ---------------------------------------------------------------------------------------------------------------------
# 2. 1:1 target execution matrix (compile -> seal -> execute -> 8-gate verdict), zero tokens
# ---------------------------------------------------------------------------------------------------------------------
async def _plan_only(prompt: str, calls: list[dict], stage2: str = "core") -> dict:
    """Compile and seal only (no execution): the planner dict that carries `feasibility` and `matched_target_id`."""
    from hypo_verify.research.nl_plan import plan_with_nl_frontend

    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": stage2, "HYPO_NL_SAMPLE_N": "3"}):
        return await plan_with_nl_frontend(prompt, nl_caller=ReplayCaller({"calls": calls}))


async def _run_result(prompt: str, calls: list[dict]):
    """Run the whole pipeline offline and return its raw result (a run state, or a planning refusal)."""
    from hypo_verify.research.pipeline import HypothesisPipeline

    env = {"HYPO_NL_STAGE2": "core", "HYPO_MODE2B_BUDGET_MS": "30000", "HYPO_MODE1_BUDGET_S": "120", "HYPO_MODE1_CALL_MS": "30000"}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp), nl_caller=ReplayCaller({"calls": calls}))
        return await pipe.plan_and_run(prompt)


def _result_verdict(result) -> str:
    """The epistemic verdict of a run state, or of the certificate carried by a planning refusal."""
    verdict = getattr(result, "epistemic_verdict", None) or result.meaningfulness_certificate.epistemic_verdict
    return str(getattr(verdict, "value", verdict))


async def _run(prompt: str, calls: list[dict]) -> tuple[str, dict]:
    from hypo_verify.research.pipeline import HypothesisPipeline

    env = {"HYPO_NL_STAGE2": "core", "HYPO_MODE2B_BUDGET_MS": "30000", "HYPO_MODE1_BUDGET_S": "120", "HYPO_MODE1_CALL_MS": "30000"}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
        for key in PROVIDER_ENV:
            os.environ.pop(key, None)
        pipe = HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp), nl_caller=ReplayCaller({"calls": calls}))
        result = await pipe.plan_and_run(prompt)
    return str(result.epistemic_verdict), await _plan_only(prompt, calls)


def _core_calls(resp: dict) -> list[dict]:
    return [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", resp)]


def _exist(thr: str) -> tuple[str, dict]:
    quote = f"Does there exist x in [0, 2] and z in [1, 3] with y = x*z/(1+x) >= {thr}"
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="two-quantity existence", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", "", low="0", high="2"), q("z", "1", "sweep_param", "", low="1", high="3"), q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", "x * z / (1 + x)")],
        claims=[claim(f"y >= {thr}", "", "", quote, "1", quantifier="exists_domain", time_scope="none")])


def _universal(thr: str) -> tuple[str, dict]:
    quote = f"For every x in [0, 2], y = x^2 <= {thr}"
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="universal over a box", archetype_hint="PARAM_SWEEP",
        quantities=[q("x", "1", "sweep_param", "", low="0", high="2"), q("y", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "y", "x^2")],
        claims=[claim(f"y <= {thr}", "", "", quote, "1", quantifier="forall_domain", time_scope="none")])


def _extremum(eta: str) -> tuple[str, dict]:
    from tests.test_global_extremum_pipeline import P1_PROMPT

    return P1_PROMPT.format(eta=eta), p1_core(eta)


def _ode(thr: str) -> tuple[str, dict]:
    quote = f"C stays at least {thr} mg/L for all t in [0, 6] h"
    return quote, core(
        scientific_domain="BIOCHEM_SYSTEMS", problem_summary="decay", independent_var="t", horizon_low="0", horizon_high="6",
        archetype_hint="ODE_PDE",
        quantities=[q("t", "h", "independent_var", "0"), q("C", "mg/L", "state", "8.0", sign="nonnegative"), q("k", "1/h", "parameter", "0.25", sign="positive")],
        equations=[eq("d", "ode", "d(C)/dt", "-k * C")], functionals=[fn("C_min", "min", "C")],
        claims=[claim(f"C_min >= {thr}", "", "", quote, "mg/L")])


def _ode_param(thr: str) -> tuple[str, dict]:
    quote = f"For every k in [0.2, 0.5] 1/h, C at t = 6 h is at least {thr} mg/L"
    return quote, core(
        scientific_domain="BIOCHEM_SYSTEMS", problem_summary="decay over a rate box", independent_var="t", horizon_low="0", horizon_high="6",
        archetype_hint="ODE_PDE",
        quantities=[q("t", "h", "independent_var", "0"), q("C", "mg/L", "state", "8.0", sign="nonnegative"), q("k", "1/h", "sweep_param", "", low="0.2", high="0.5")],
        equations=[eq("d", "ode", "d(C)/dt", "-k * C")], functionals=[fn("C_fin", "final", "C")],
        claims=[claim(f"C_fin >= {thr}", "", "", quote, "mg/L")])


def _compute() -> tuple[str, dict]:
    quote = "Compute y = x^2 for x = 3"
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="compute", question_kind="COMPUTE", archetype_hint="ALGEBRAIC_CLOSURE",
        quantities=[q("x", "1", "parameter", "3"), q("y", "1", "observable")], equations=[eq("f", "algebraic_explicit", "y", "x^2")],
        claims=[claim("y", "", "", quote, "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")])


def _fixed_point(rhs: str, thr: str, parameters: tuple, low: str = "0", high: str = "1") -> tuple[str, dict]:
    quote = f"Does there exist a stable equilibrium x in [{low}, {high}] with x >= {thr} of 0 = {rhs}"
    quantities = [q("x", "1", "state", str((float(low) + float(high)) / 2), low=low, high=high)]
    quantities += [q(name, "1", "parameter", value) for name, value in parameters]
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="stable equilibrium", archetype_hint="FIXED_POINT",
        quantities=quantities, equations=[eq("f", "implicit_residual", "0", rhs, solve_for="x")],
        claims=[claim(f"x >= {thr}", "", "", quote, "1", quantifier="exists_domain", time_scope="none")])


def _replicator(thr: str) -> tuple[str, dict]:
    """Replicator-mutator dynamics: one stable equilibrium, x = 0.6296..."""
    return _fixed_point("x*(1 - x)*(s - c*x) + mu*(1 - 2*x)", thr, (("s", "1.0"), ("c", "1.5"), ("mu", "0.05")))


def _pv(op: str, thr: str, quantifier: str) -> tuple[str, dict]:
    """PV cell output power with a diode term; its maximum over V is 0.5511 W."""
    lead = "For every" if quantifier == "forall_domain" else "There exists"
    quote = f"{lead} V in [0, 0.55], the PV cell output power P = V*(1.25 - 1e-9*(exp(V/0.02585) - 1)) satisfies P {op} {thr}"
    return quote, core(
        scientific_domain="MATHEMATICS", problem_summary="PV cell power", archetype_hint="PARAM_SWEEP",
        quantities=[q("V", "1", "sweep_param", "", low="0", high="0.55"), q("P", "1", "observable")],
        equations=[eq("f", "algebraic_explicit", "P", "V * (1.25 - 1e-9 * (exp(V / 0.02585) - 1))")],
        claims=[claim(f"P {op} {thr}", "", "", quote, "1", quantifier=quantifier, time_scope="none")])


def _rlc(limit: str) -> tuple[str, dict]:
    """Series RLC current amplitude; it peaks at 2 A at resonance. The denominator is sqrt(R^2 + reactance^2)."""
    quote = f"For every angular frequency w in [100, 1000] 1/s, I <= {limit} A"
    return quote, core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="series resonance", archetype_hint="PARAM_SWEEP",
        quantities=[q("w", "1/s", "sweep_param", "", low="100", high="1000"), q("V0", "V", "parameter", "10"),
                    q("R", "ohm", "parameter", "5"), q("L", "H", "parameter", "0.1"), q("Cap", "F", "parameter", "0.0001"),
                    q("I", "A", "observable")],
        equations=[eq("f", "algebraic_explicit", "I", "V0 / sqrt(R^2 + (w * L - 1 / (w * Cap))^2)")],
        claims=[claim("I", "<=", limit, quote, "A", quantifier="forall_domain", time_scope="none")])


def _fixed_value() -> tuple[str, dict]:
    quote = "Is y at least 5"
    return "A gain a = 2 and b = 3 give y = a * b. Is y at least 5?", core(
        scientific_domain="MATHEMATICS", problem_summary="fixed value", question_kind="POLAR", archetype_hint="ALGEBRAIC_CLOSURE",
        quantities=[q("a", "1", "parameter", "2"), q("b", "1", "parameter", "3"), q("y", "1", "observable")],
        equations=[eq("e", "algebraic_explicit", "y", "a * b")],
        claims=[claim("y", ">=", "5", quote, "1", quantifier="point_eval", time_scope="none")])


# target id -> (false-claim builder, expected verdict for it, true-claim control builder or None)
MATRIX = {
    "PARAM_SWEEP_EXISTENCE": (lambda: _exist("5"), "VERIFIED_FALSIFICATION", lambda: _exist("1.5")),
    "PARAM_SWEEP_UNIVERSAL": (lambda: _universal("3"), "VERIFIED_FALSIFICATION", lambda: _universal("5")),
    "PARAM_SWEEP_GLOBAL_EXTREMUM": (lambda: _extremum("0.70"), "VERIFIED_FALSIFICATION", lambda: _extremum("0.60")),
    "ODE_TRAJECTORY_CLAIM": (lambda: _ode("2.0"), "VERIFIED_FALSIFICATION", lambda: _ode("1.0")),
    "ODE_PARAM_THRESHOLD": (lambda: _ode_param("1.0"), "VERIFIED_FALSIFICATION", lambda: _ode_param("0.3")),
    "FIXED_POINT_STABILITY": (lambda: _replicator("0.9"), "VERIFIED_FALSIFICATION", lambda: _replicator("0.5")),
    "COMPUTE_ONLY": (_compute, "COMPUTED_NO_CLAIM", None),
}


def test_matrix_covers_every_declared_target_exactly_once():
    assert set(MATRIX) | {"FIXED_POINT_BOUNDARY"} == set(MANIFEST.target_ids)
    for spec in SUPPORTED_TARGETS:
        expected = MATRIX[spec.target_id][1] if spec.target_id in MATRIX else "VERIFIED_BOUNDARY_DISCOVERY"
        assert spec.expected_verdict_false_claim == expected, spec.target_id
    proven = {t.target_id for t in SUPPORTED_TARGETS if t.expected_verdict_true_claim == "VERIFIED_DISCOVERY"}
    assert proven == {target for target, _ in PROVEN.values()}
    for spec in SUPPORTED_TARGETS:
        modes = {mode for name, (target, mode) in PROVEN.items() if target == spec.target_id}
        assert set(spec.proof_modes) == modes, spec.target_id


# --- positive verification matrix --------------------------------------------------------------------------------------
# true claim -> (target id, the proof mode that must close it)
PROVEN = {
    "universal_polynomial": ("PARAM_SWEEP_UNIVERSAL", "DUAL_MODE1_UNIVERSAL_UNSAT"),
    "universal_transcendental": ("PARAM_SWEEP_UNIVERSAL", "DUAL_MODE2B_UNIVERSAL_INTERVAL"),
    "universal_radical_denominator": ("PARAM_SWEEP_UNIVERSAL", "DUAL_MODE2B_UNIVERSAL_INTERVAL"),
    "existence_transcendental": ("PARAM_SWEEP_EXISTENCE", "DUAL_MODE2A_EXISTENCE_WITNESS"),
    "extremum_trade_off": ("PARAM_SWEEP_GLOBAL_EXTREMUM", "DUAL_MODE2A_EXISTENCE_WITNESS"),
    "stable_equilibrium": ("FIXED_POINT_STABILITY", "FIXED_POINT_KRAWCZYK_HURWITZ"),
}
_PROVEN_CASES = {
    "universal_polynomial": lambda: _universal("5"),
    "universal_transcendental": lambda: _pv("<=", "0.56", "forall_domain"),
    "universal_radical_denominator": lambda: _rlc("2.5"),
    "existence_transcendental": lambda: _pv(">=", "0.50", "exists_domain"),
    "extremum_trade_off": lambda: _extremum("0.60"),
    "stable_equilibrium": lambda: _replicator("0.5"),
}


def _certificate(case: tuple[str, dict]):
    result = asyncio.run(_run_result(case[0], _core_calls(case[1])))
    return result, result.meaningfulness_certificate


@pytest.mark.serial
@pytest.mark.parametrize("name", sorted(PROVEN))
def test_a_true_claim_is_verified_by_its_proof_mode_and_passes_all_eight_gates(name):
    from hypo_verify.research.meaningfulness import meaningfulness_gates, verify_certificate_receipt

    result, certificate = _certificate(_PROVEN_CASES[name]())
    assert result.epistemic_verdict == "VERIFIED_DISCOVERY", (name, certificate.failure_reason)
    gates = meaningfulness_gates(certificate)
    assert len(gates) == 8 and all(gates.values()), gates
    proof = certificate.positive_certificate
    assert proof.mode == PROVEN[name][1] and proof.passed and proof.certification_basis == "DETERMINISTIC_FORMAL"
    assert proof.ihcg_digest == certificate.ihcg_anchor.ihcg_digest and verify_certificate_receipt(certificate)
    assert f"**Proof mode:** `{proof.mode}`" in result.report and "Statistical Certification" not in result.report


@pytest.mark.serial
@pytest.mark.parametrize("case, mode", [
    (lambda: _pv("<=", "0.45", "forall_domain"), "MODE2A_COUNTEREXAMPLE"),
    (lambda: _rlc("1.5"), "MODE2A_COUNTEREXAMPLE"),
    (lambda: _exist("5"), None),
    (lambda: _replicator("0.9"), "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"),
    (lambda: _fixed_point("r*(x - a)", "0.1", (("r", "2.0"), ("a", "0.5"))), "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"),  # unstable
    (lambda: _fixed_point("x^2 - x + k", "0.1", (("k", "1.0"),)), "FIXED_POINT_EXHAUSTIVE_ENCLOSURE"),  # no equilibrium
])
def test_a_false_claim_is_falsified_with_a_closed_certificate(case, mode):
    result, certificate = _certificate(case())
    assert result.epistemic_verdict == "VERIFIED_FALSIFICATION", certificate.failure_reason
    refutation = certificate.falsification_certificate
    assert refutation.passed and (mode is None or refutation.mode == mode)
    assert certificate.positive_certificate is None


@pytest.mark.serial
@pytest.mark.parametrize("flag, delta, verdict", [
    ("1", "0.5", "VERIFIED_DISCOVERY"),
    ("1", "0.7", "VERIFIED_FALSIFICATION"),
    ("1", "0.6317", "INCONCLUSIVE_UNVERIFIED"),  # inside the Monte Carlo resolution of the true difference
    ("0", "0.5", "COMPUTED_NO_CLAIM"),
])
def test_statistical_certification_is_opt_in_and_labelled(flag, delta, verdict, monkeypatch):
    from hypo_verify.research.meaningfulness import meaningfulness_gates
    from tests.test_trap_positive_verification import _contrast

    monkeypatch.setenv("HYPO_MC_STATISTICAL_CERTIFICATION", flag)
    result, certificate = _certificate(_contrast(delta))
    assert result.epistemic_verdict == verdict
    if flag == "0":
        assert "## Statistical evidence (advisory, not a verdict)" in result.report
        return
    proof = certificate.positive_certificate or certificate.falsification_certificate
    assert proof.mode == "MC_CLOPPER_PEARSON"
    assert "Statistical Certification (Finite-Sample Clopper-Pearson)" in result.report
    assert "## Statistical evidence (advisory" not in result.report
    if verdict == "VERIFIED_DISCOVERY":
        assert all(meaningfulness_gates(certificate).values())
        assert proof.certification_basis == "STATISTICAL_CLOPPER_PEARSON" and proof.confidence_level == 0.99
        lo, hi = proof.clopper_pearson_interval
        assert 0.5 < lo < hi and proof.sample_count > 0




@pytest.mark.serial
@pytest.mark.parametrize("case, verdict", [
    (lambda: _ode("1.0"), "INCONCLUSIVE_UNVERIFIED"),       # a sampled trajectory is not a whole-domain proof
    (lambda: _ode_param("0.3"), "INCONCLUSIVE_UNVERIFIED"),
    (_fixed_value, "INCONCLUSIVE_UNVERIFIED"),
    (_compute, "COMPUTED_NO_CLAIM"),
])
def test_targets_without_a_positive_proof_stay_fail_closed(case, verdict):
    prompt, resp = case()
    result = asyncio.run(_run_result(prompt, _core_calls(resp)))
    assert _result_verdict(result) == verdict


@pytest.mark.serial
@pytest.mark.parametrize("target_id", sorted(MATRIX))
def test_every_target_reaches_its_certified_verdict_and_a_true_claim_is_never_falsified(target_id):
    false_builder, expected, true_builder = MATRIX[target_id]
    prompt, resp = false_builder()
    verdict, planned = asyncio.run(_run(prompt, _core_calls(resp)))
    assert verdict == expected, (target_id, verdict)
    assert planned.get("matched_target_id") == target_id, (target_id, planned.get("matched_target_id"))
    if true_builder is not None:
        from hypo_verify.research.formalization import FormalizationError

        prompt_t, resp_t = true_builder()
        try:
            verdict_t, _ = asyncio.run(_run(prompt_t, _core_calls(resp_t)))
        except FormalizationError as exc:  # a universal claim the domain already entails is refused as tautological: fail closed
            assert "TAUTOLOGICAL_TARGET" in str(exc), exc
            verdict_t = "REFUSED_TAUTOLOGY"
        assert verdict_t != "VERIFIED_FALSIFICATION", f"false verdict on a true claim for {target_id}"


@pytest.mark.serial
def test_fixed_point_boundary_target_reaches_a_verified_boundary_discovery():
    from tests.audit.harness import corpus_by_id, load_fixtures, replay_fixture

    fx = next(f for f in load_fixtures() if f["id"] == "P2_fold_runaway")
    rec = asyncio.run(replay_fixture(fx, downstream=True))
    assert rec.downstream == "VERIFIED_BOUNDARY_DISCOVERY", rec.summary
    planned = asyncio.run(_plan_only(corpus_by_id()["P2_fold_runaway"].prompt, list(fx["calls"]), fx.get("stage2_mode", "legacy")))
    assert planned["matched_target_id"] == "FIXED_POINT_BOUNDARY"


@pytest.mark.serial
def test_a_model_matching_no_target_is_flagged_instead_of_silently_accepted():
    """A Monte Carlo claim seals and runs, but it is not a certified target: the plan says so up front."""
    quote = "The mean of Y = X^2 for standard normal X is >= 1.5"
    resp = core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="mc mean", archetype_hint="MONTE_CARLO",
        quantities=[q("X", "1", "random_var", "", low="-8", high="8", dist="Normal(0, 1)"), q("Y", "1", "observable", "", low="0", high="64")],
        equations=[eq("sq", "algebraic_explicit", "Y", "X^2")],
        claims=[claim("Y >= 1.5", "", "", quote, "1", quantifier="point_eval", time_scope="none")])
    # The sampler is now lowered into the sealed model (it used to be dropped, leaving a draw-free kernel). A sampled claim is
    # refused at planning (fail closed) rather than being judged on a single draw; it never reaches a falsification.
    result = asyncio.run(_run_result(quote, _core_calls(resp)))
    assert _result_verdict(result) == "INCONCLUSIVE_UNVERIFIED"
    assert type(result).__name__ == "ResearchPlanningFailure"  # fail closed: the typed refusal reaches the re-ask, never a verdict
    assert "STATISTICAL_MONTE_CARLO_CLAIM" in get_manifest().unsupported_ids


# ---------------------------------------------------------------------------------------------------------------------
# 3. Feasibility, plan mode, direct-run gate and API alignment (mocked models)
# ---------------------------------------------------------------------------------------------------------------------
NS_PROMPT = ("Solve the 2D unsteady incompressible Navier-Stokes PDE around a NACA 0012 airfoil at Re=10^6 "
             "and verify lift-to-drag ratio > 40.")


def _llm(payload: dict):
    seen: list[str] = []

    async def complete(prompt: str) -> str:
        seen.append(prompt)
        return json.dumps(payload)

    complete.seen = seen  # type: ignore[attr-defined]
    return complete


def test_feasibility_prompt_carries_the_manifest_and_routes_a_complete_supported_request():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    llm = _llm({"verdict": "OPTIMAL_DIRECT", "rationale": "ode decay", "matched_target_id": "ODE_TRAJECTORY_CLAIM"})
    out = asyncio.run(evaluate_research_feasibility("C decays with k = 0.25 1/h from 8 mg/L; claim C >= 1 mg/L on [0, 6] h", llm))
    assert out.verdict.value == "OPTIMAL_DIRECT" and out.matched_target_id == "ODE_TRAJECTORY_CLAIM"
    sent = llm.seen[0]
    assert "CAPABILITY CONTRACT" in sent and all(t.target_id in sent for t in SUPPORTED_TARGETS)
    assert all(name in sent for name in MANIFEST.functions)


def test_missing_required_inputs_route_to_needs_clarification_even_if_the_model_said_direct():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    llm = _llm({"verdict": "OPTIMAL_DIRECT", "rationale": "ode", "matched_target_id": "ODE_PARAM_THRESHOLD",
                "missing_required_inputs": ["finite [low, high] for k", "time horizon"]})
    out = asyncio.run(evaluate_research_feasibility("decay with a rate k > 0", llm))
    assert out.verdict.value == "NEEDS_CLARIFICATION"
    assert out.missing_required_inputs == ["finite [low, high] for k", "time horizon"]
    assert out.matched_target_id == "ODE_PARAM_THRESHOLD" and out.questions


def test_unsupported_class_is_refused_with_the_nearest_target_and_never_rescued_as_a_surrogate():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    # "pde" and "simulat" are benchmark words that used to rescue any refusal into REFORMULATED_SURROGATE
    llm = _llm({"verdict": "OPTIMAL_DIRECT", "rationale": "pde", "unsupported_class": "SPATIAL_PDE_FEM",
                "matched_target_id": "ODE_TRAJECTORY_CLAIM"})
    out = asyncio.run(evaluate_research_feasibility("simulate a 2D PDE heat plate and claim T_max < 400 K", llm))
    assert out.verdict.value == "REFUSED_UNSUITABLE" and out.unsupported_class == "SPATIAL_PDE_FEM"
    assert out.matched_target_id is None and "ODE_TRAJECTORY_CLAIM" in (out.reformulation or "")


def test_unknown_ids_from_a_model_are_dropped_not_trusted():
    from hypo_verify.research.feasibility import evaluate_research_feasibility

    llm = _llm({"verdict": "OPTIMAL_DIRECT", "rationale": "x", "matched_target_id": "MADE_UP", "unsupported_class": "ALSO_MADE_UP"})
    out = asyncio.run(evaluate_research_feasibility("a plain quantitative question about decay", llm))
    assert out.verdict.value == "OPTIMAL_DIRECT" and out.matched_target_id is None and out.unsupported_class is None


def test_offline_precheck_names_the_class_for_navier_stokes_and_recurrences():
    from hypo_verify.research.feasibility import _heuristic_verdict, detect_unsupported_class

    out = _heuristic_verdict(NS_PROMPT)
    assert out.verdict.value == "REFUSED_UNSUITABLE" and out.unsupported_class == "SPATIAL_PDE_FEM"
    assert detect_unsupported_class("Iterate the logistic map x[n+1] = r x[n] (1 - x[n]) and show chaos") == "DISCRETE_RECURRENCE_MAP"
    assert detect_unsupported_class("Does a damped pendulum of length 1 m lose 90% of its energy within 60 s?") is None


def test_direct_run_refuses_an_unsupported_class_with_zero_llm_calls():
    from hypo_verify.research.nl_plan import plan_with_nl_frontend

    caller = ScriptedCaller({})
    out = asyncio.run(plan_with_nl_frontend(NS_PROMPT, nl_caller=caller))
    assert caller.calls == []
    assert out["blueprint"] is None and out["feasibility"].unsupported_class == "SPATIAL_PDE_FEM"
    assert out["feasibility"].verdict.value == "REFUSED_UNSUITABLE"


def test_a_stage1_capability_refusal_stops_before_stage2_and_repair():
    stage1 = ("## 6. Feasibility\nREFUSED_UNSUITABLE: a spatial field.\nMatched target: NONE\n"
              "Unsupported class: SPATIAL_PDE_FEM\n")
    assert _parse_stage1_capability(stage1) == ("REFUSED_UNSUITABLE", "SPATIAL_PDE_FEM", None)
    assert _parse_stage1_capability("## 6. Feasibility\nREFUSED_UNSUITABLE: opinion.\nUnsupported class: NOT_A_CLASS") == (None, None, None)
    caller = ScriptedCaller({"nl_stage1": [ok(None, text=stage1)]})
    fe = asyncio.run(run_frontend("a vague spatial question", mode="research", llm_caller=caller))
    assert fe.early_verdict == "REFUSED_UNSUITABLE" and fe.unsupported_class == "SPATIAL_PDE_FEM"
    assert caller.calls == ["nl_stage1"]


def test_stage_prompts_receive_the_generated_contract_and_the_matched_target():
    seen: list[str] = []

    class Recorder:
        async def __call__(self, stage, messages, schema):
            seen.append(f"{stage}\n{messages[0]['content']}")
            return ok(None, text="## 6. Feasibility\nOPTIMAL_DIRECT\nMatched target: ODE_TRAJECTORY_CLAIM\nUnsupported class: NONE\n") \
                if stage == "nl_stage1" else ok(None)

    with mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
        asyncio.run(run_frontend("decay question", mode="research", llm_caller=Recorder(), matched_target_id="ODE_TRAJECTORY_CLAIM"))
    assert seen and all("CAPABILITY CONTRACT" in s for s in seen)
    assert all("Target ODE_TRAJECTORY_CLAIM" in s for s in seen)


















# ---------------------------------------------------------------------------------------------------------------------
# 4. Report polish regressions (deductive Mode 1 falsification)
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mode1_deductive_report_has_truthful_status_and_purity_wording(tmp_path):
    from tests.trap_control_cases import blueprint, run_case

    equations = dict(W="Qin*(1-Tc/Th)", Qout="Qin-W", eta="W/Qin", first_law="Qin == W+Qout", second_law="Qout/Tc >= Qin/Th",
                     auxiliary_a="a >= 0", auxiliary_b="b >= 0", auxiliary_c="c >= 0")
    bp = blueprint("cap_polish_carnot", equations,
                   dict(Tc=[300, 300], Th=[600, 600], Qin=[1, 200], a=[0, 10], b=[0, 10], c=[0, 10], W=[0, 200], Qout=[0, 200], eta=[0, 1]),
                   [300, 600, 100, 1, 2, 3, 0, 0, 0], "eta >= 0.65", controls=("Tc", "Th", "Qin", "a", "b", "c"), mode="FORALL")
    state, certificate, _ = await run_case(tmp_path, bp, "VERIFIED_FALSIFICATION")
    assert certificate.falsification_certificate.mode.startswith("MODE1")
    report = state.report
    assert "no pinned layers" not in report
    assert "`VERIFIED_FALSIFICATION` (deductively closed)" in report
    if "| Stage/domain |" in report:  # a purity table is only allowed together with its explanation
        assert "do not enter the verdict" in report


def test_readme_table_lists_exactly_the_manifest():
    readme = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    for target_id in MANIFEST.target_ids:
        assert f"`{target_id}`" in readme, target_id
    for class_id in MANIFEST.unsupported_ids:
        assert f"`{class_id}`" in readme, class_id
    listed = set(re.findall(r"^\| `([A-Z_]+)` \| (?:PARAM_SWEEP|ODE_PDE|FIXED_POINT|ALGEBRAIC_CLOSURE|MONTE_CARLO) \|", readme, re.M))
    assert listed == set(MANIFEST.target_ids)
    assert not re.search(r"[^\x00-⿿]", readme.split("## Supported targets", 1)[1].split("## Layout", 1)[0])  # no emoji


# --- unsupported expression forms (found live: a binomial-count prompt compiled LaTeX sums) ----------------------------------
def test_indexed_sums_are_a_declared_unsupported_class_and_prompts_say_so() -> None:
    from hypo_verify.ir.capabilities import get_manifest, nearest_target_for, render_manifest_for_prompt

    assert "INDEXED_SUMS_OR_COMBINATORICS" in get_manifest().unsupported_ids
    assert nearest_target_for("INDEXED_SUMS_OR_COMBINATORICS") == "COMPUTE_ONLY"
    for mode in ("planner", "feasibility", "compiler"):
        assert "INDEXED_SUMS_OR_COMBINATORICS" in render_manifest_for_prompt(mode)


def test_probability_primitives_are_advertised_from_the_registry_not_a_copy() -> None:
    from hypo_verify.ir.capabilities import get_manifest

    fns = set(get_manifest().functions)
    assert {"erf", "erfc", "normal_cdf", "norm_cdf"} <= fns


def test_stage1_surrogate_verdict_naming_an_unsupported_class_is_a_refusal_not_a_silent_swap() -> None:
    from hypo_verify.nl.frontend import _parse_stage1_capability

    named = ("## 6. Feasibility\nREFORMULATED_SURROGATE. needs indexed sums.\n\nMatched target: COMPUTE_ONLY\n"
             "Unsupported class: INDEXED_SUMS_OR_COMBINATORICS\n")
    assert _parse_stage1_capability(named) == ("REFUSED_UNSUITABLE", "INDEXED_SUMS_OR_COMBINATORICS", "COMPUTE_ONLY")
    plain = "## 6. Feasibility\nREFORMULATED_SURROGATE. ok.\n\nMatched target: ODE_TRAJECTORY_CLAIM\nUnsupported class: NONE\n"
    assert _parse_stage1_capability(plain) == (None, None, "ODE_TRAJECTORY_CLAIM")


def test_the_planner_gets_the_probability_estimand_rules_and_the_other_surfaces_do_not():
    """The planner's brief for the advisory target states each estimand as P(expression > level) per setting and writes the
    contrast as one claim (found live: a separate 'contrast estimand' left Stage 2 with estimands and no claim). Replicate
    counts and confidence levels are no longer forbidden in prose: `nl/brief_lint.py` removes them."""
    planner = render_manifest_for_prompt("planner")
    for must in ("P(expression > level)", "one per setting", "P_a - P_b >= d", "d verbatim"):
        assert must in planner, must
    assert "Never mention trial or replicate counts" not in planner
    assert "FOR MONTE_CARLO_PROBABILITY_CONTRAST" not in render_manifest_for_prompt("feasibility")


def test_the_planner_forbids_a_closed_form_pmf_sum_and_the_size_ceiling_is_in_the_public_manifest():
    """Found live (several draws): Stage 2 and the brief prefer an exact pmf convolution, which at 16 trials expands to ~8000
    characters and is refused by design. The planner is told to describe the draws instead (and the Monte Carlo target form
    refuses a hand-written pmf); the ceiling is stated honestly."""
    planner = render_manifest_for_prompt("planner")
    assert "give no formula for a probability" in planner and "the engine samples it" in planner
    assert "give no formula for a probability" not in render_manifest_for_prompt("feasibility")
    public = manifest_to_public_dict()
    guidance = next(u["refusal_guidance"] for u in public["unsupported_classes"] if u["class_id"] == "INDEXED_SUMS_OR_COMBINATORICS")
    assert "about 11 trials per array" in guidance and "Binomial(n, p)" in guidance


def test_a_closed_form_probability_is_not_routed_to_the_monte_carlo_advisory_target():
    """Regression found in the live sweep: a Gaussian tail claim ("P(Z > 3.0) is below 0.03", sigma stated) was sent to the advisory
    target at plan time and answered NEEDS_CLARIFICATION for a second estimand, although it is a closed-form fixed-value claim that
    the direct run seals and evaluates. Both prompts now say a closed-form probability is not that target."""
    for mode in ("planner", "feasibility"):
        text = render_manifest_for_prompt(mode)
        assert "NOT for a probability with a closed form" in text and "normal_cdf((x - mu)/sigma)" in text and "never ask for a second estimand" in text
    assert "NOT for a probability with a closed form" not in render_manifest_for_prompt("compiler")
