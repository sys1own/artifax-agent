"""Spacecraft die thermal-runaway fold ("Prompt 2"): the NL front end must compile, seal and certify it, and every
compile failure must be visible with its exact ErrorCodes instead of an opaque "could not lower request cleanly"."""
from __future__ import annotations

import json
import math
import pathlib
import re

import pytest

from hypo_verify.ir.unit_algebra import parse_unit_checked
from hypo_verify.llm.structured import StructuredResult
from hypo_verify.nl.frontend import run_frontend
from hypo_verify.nl.quote_anchor import reanchor_quote
from hypo_verify.research.claim_ledger import extract_claim_ledger
from hypo_verify.research.epistemic import parse_run_certificate
from hypo_verify.research.formalization import FormalizationError
from hypo_verify.research.pipeline import HypothesisPipeline

_FIXTURES = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "nl"

PROMPT2 = (
    r"A spacecraft power semiconductor die at temperature $T$ (in K) carries constant current "
    r"$I \in [8.0, 22.0]\ \text{A}$ with temperature-dependent Joule heating "
    r"$P_{\text{in}}(T) = I^2 R_0 \exp(\gamma (T - T_a))$, where $R_0 = 0.05\ \Omega$, "
    r"$\gamma = 0.012\ \text{K}^{-1}$, and ambient sink temperature $T_a = 300\ \text{K}$. It rejects heat via both "
    r"conduction and thermal radiation: $P_{\text{out}}(T) = (T - T_a)/R_{\text{th}} + \epsilon \sigma A (T^4 - T_a^4)$, "
    r"with $R_{\text{th}} = 6.0\ \text{K/W}$, emissivity $\epsilon = 0.85$, radiating area $A = 0.02\ \text{m}^2$, and "
    r"$\sigma = 5.670374419 \times 10^{-8}\ \text{W/(m}^2\cdot\text{K}^4)$. Locate the exact critical current boundary "
    r"$I_{\text{crit}} \in [8.0, 22.0]\ \text{A}$ separating the regime that admits a locally stable thermal equilibrium "
    r"($P_{\text{in}}(T) = P_{\text{out}}(T)$ with $d(P_{\text{out}} - P_{\text{in}})/dT > 0$ and "
    r"$T \in [300, 550]\ \text{K}$) from thermal runaway."
)


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def _caller(stage2: dict, repairs: list[dict] | None = None):
    """Mocked LLM: stub Stage 1, the given Stage 2 payload, then the scripted repair patches (empty patches afterwards)."""
    queue = list(repairs or [])

    async def caller(stage, messages, schema):
        if stage == "nl_stage1":
            return StructuredResult(ok=True, raw_text="## 1. Problem Summary\nstub", tier_used="stub")
        if stage.startswith("nl_repair"):
            patch = queue.pop(0) if queue else {"patch_version": "invar.patch.v1", "operations": [], "residual_clarification": []}
            return StructuredResult(ok=True, raw_text=json.dumps(patch), parsed=patch, tier_used="stub")
        return StructuredResult(ok=True, raw_text=json.dumps(stage2), parsed=stage2, tier_used="stub")

    return caller


# -- units ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "compound, flat",
    [
        ("W/(m^2*K^4)", "W*m^-2*K^-4"),
        ("K/W", "K*W^-1"),
        ("K^-1", "1/K"),
        ("ohm", "V/A"),
    ],
)
def test_compound_si_units_reduce_to_the_same_dimension_and_scale(compound, flat):
    a, b = parse_unit_checked(compound), parse_unit_checked(flat)
    assert a.dim == b.dim and a.scale == b.scale


def test_thermal_resistance_times_power_is_a_temperature():
    k_per_w, watt, kelvin = (parse_unit_checked(u) for u in ("K/W", "W", "K"))
    assert tuple(x + y for x, y in zip(k_per_w.dim, watt.dim)) == tuple(kelvin.dim)
    gamma_t = tuple(x + y for x, y in zip(parse_unit_checked("K^-1").dim, kelvin.dim))
    assert all(x == 0 for x in gamma_t), "gamma * (T - T_a) must be dimensionless"


def test_stefan_boltzmann_constant_keeps_its_scientific_notation_tail():
    ledger = extract_claim_ledger(PROMPT2)
    sigma = [p for p in ledger.pinned_literals if p.symbol.lower() in ("sigma", r"\sigma")]
    assert sigma and sigma[0].si_value == pytest.approx(5.670374419e-8, rel=1e-12), [(p.symbol, p.si_value) for p in ledger.pinned_literals]


# -- quote anchoring --------------------------------------------------------------------------------------------------


def test_paraphrased_latex_quotes_are_reanchored_to_the_verbatim_prompt_text():
    quote = r"d(P_out - P_in)/dT > 0"
    anchored = reanchor_quote(PROMPT2, quote)
    assert anchored is not None and anchored in PROMPT2 and "dT > 0" in anchored
    assert reanchor_quote(PROMPT2, "the die is made of unobtainium") is None


# -- the compile path -------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fold_formulation_compiles_without_repairs_or_unresolved_frontend():
    result = await run_frontend(PROMPT2, mode="research", llm_caller=_caller(_fixture("prompt2_fold_stage2.json")))
    assert result.ok, result.failure_summary()
    assert result.compile_repair_count == 0 and result.early_verdict is None
    assert result.reason_code.value != "NL_FRONTEND_UNRESOLVED"
    assert any("square root of the reported value" in a for a in result.advisories), "the dimensional root must be reported as its radicand"


@pytest.mark.serial
@pytest.mark.xdist_group("serial")
@pytest.mark.asyncio
async def test_fold_formulation_seals_and_certifies_the_analytic_saddle_node(tmp_path):
    caller = _caller(_fixture("prompt2_fold_stage2.json"))
    result = await HypothesisPipeline(tmp_path, workspace_root=tmp_path, nl_caller=caller).plan_and_run(PROMPT2)
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY", result.report[:800]
    boundary = parse_run_certificate(result.meaningfulness_certificate).boundary_certificate
    low, high = sorted((boundary.valid_witness_theta["T"], boundary.falsified_witness_theta["T"]))
    assert 403.5134 <= low <= high <= 403.5135 and boundary.bracket_width <= 1e-5
    assert abs(math.sqrt(boundary.valid_witness_theta["I_sq"]) - 14.2173) < 1e-3
    assert "NL_FRONTEND_UNRESOLVED" not in result.report and "FORMAL_EVIDENCE_UNVERIFIED" not in result.report


# -- diagnostics are never opaque -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unresolved_compile_names_every_error_code_pass_and_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")  # the scripted replies are legacy-format blueprints
    events: list[tuple[str, dict]] = []

    async def emit(channel, payload):
        events.append((channel, payload))

    broken = _fixture("prompt2_original_stage2.json")
    # the original live failure: an equation whose solve_for target (I_crit) is never declared, and a repair LLM that cannot fix it
    machine = HypothesisPipeline(tmp_path, workspace_root=tmp_path, progress_cb=emit, nl_caller=_caller(broken))
    with pytest.raises(FormalizationError) as caught:
        await machine.compile_stage(PROMPT2, assume_feasible=True)
    message = str(caught.value)
    assert "could not lower request cleanly" not in message, message
    assert "E_UNDEFINED_SYMBOL@equations:eq_critical_slope" in message and "halted:" in message, message
    assert re.search(r"E_[A-Z_]+@[a-z_]+:\S+", message), message
    assert re.search(r"attempt 1 \[(schema|structure|fidelity|lowering|internal)\]", message), message
    detail = caught.value.structured_detail()
    assert detail["attempts"][0]["compile_attempts"], detail

    compile_lines = [p for ch, p in events if ch == "activity_log" and p.get("stage") == "COMPILE"]
    failed = [p for p in compile_lines if p.get("step") == "compile_attempt_failed"]
    assert failed, [p.get("step") for p in compile_lines]
    assert all(re.search(r"attempt \d+ \[\w+\]: E_[A-Z_]+@", p["message"]) for p in failed), [p["message"] for p in failed]
    terminal = [p for p in compile_lines if p.get("step") == "compile_failed"]
    assert terminal and re.search(r"E_[A-Z_]+@", terminal[0]["message"]), terminal


# -- deterministic normalisations that the fold shape relies on -------------------------------------------------------


@pytest.mark.asyncio
async def test_boundary_value_symbol_nobody_defines_is_dropped_but_other_orphans_still_fail():
    stage2 = _fixture("prompt2_fold_stage2.json")
    stage2["symbols"].append(dict(stage2["symbols"][-1], name="T_crit", role="output_metric", unit="K", description="boundary"))
    ok = await run_frontend(PROMPT2, mode="research", llm_caller=_caller(stage2))
    assert ok.ok, ok.failure_summary()

    no_claim = _fixture("prompt2_fold_stage2.json")
    no_claim["intent_items"] = [i for i in no_claim["intent_items"] if i["role"] != "HYPOTHESIS_CLAIM"]
    no_claim["symbols"].append(dict(no_claim["symbols"][-1], name="T_crit", role="output_metric", unit="K", description="boundary"))
    no_claim["intent_items"].append(dict(next(i for i in _fixture("prompt2_fold_stage2.json")["intent_items"] if i["role"] == "REQUESTED_QUANTITY"),
                                         id="request_T", predicate_expr="T_crit"))
    bad = await run_frontend(PROMPT2, mode="research", llm_caller=_caller(no_claim))
    assert "E_UNDERDETERMINED_SYSTEM" in bad.failure_summary() or not bad.ok or bad.early_verdict is not None


def test_stage2_prompt_teaches_the_fold_shape_and_forbids_dimensional_roots():
    from hypo_verify.nl.frontend import load_prompt_text
    text = load_prompt_text("stage2_project.txt")
    assert "Shape of a fold question" in text and "boundary_threshold" in text and "radicals of" in text


@pytest.mark.asyncio
async def test_implicit_equilibrium_residual_lowers_with_its_own_unit_and_a_fixed_point_config():
    """A residual in W solving for a temperature in K is dimensionally valid, and every FIXED_POINT blueprint must lower
    (the lowering once passed a rejected config field and the scope check compared the residual's unit with the unknown's)."""
    from tests.fixtures.nl.golden_blueprints import asm, claim, doc, eq, sym

    blueprint = doc(
        "COMPUTE", "PHYSICS_THERMO", "equilibrium temperature of a die",
        [sym("I", "parameter", "A", "", "8", "22"), sym("T", "state", "K", "350", "300", "550"), sym("T_a", "constant", "K", "300"),
         sym("R_0", "constant", "ohm", "0.05"), sym("gamma", "constant", "K^-1", "0.012"), sym("R_th", "constant", "K/W", "6.0"),
         sym("P_in", "auxiliary", "W", prov="derived"), sym("P_out", "auxiliary", "W", prov="derived")],
        [eq("eq_pin", "algebraic_explicit", "P_in", "I^2 * R_0 * exp(gamma * (T - T_a))", "derived"),
         eq("eq_pout", "algebraic_explicit", "P_out", "(T - T_a) / R_th", "derived"),
         eq("eq_eq", "implicit_residual", "0", "P_in - P_out", "derived", solve="T")],
        items=[claim("req_T", "REQUESTED_QUANTITY", "T", "equilibrium temperature", prov="derived_from_user")],
        ledger=[asm(f"asm_{n}", n, "derived quantity", "defined by equations") for n in ("P_in", "P_out", "eq_pin", "eq_pout", "eq_eq")],
        indep="I")
    result = await run_frontend("Find the equilibrium temperature T of the die for I in [8, 22] A.", mode="research",
                                llm_caller=_caller(blueprint))
    assert result.ok and result.compile_repair_count == 0, result.failure_summary()


@pytest.mark.asyncio
async def test_two_swept_parameters_in_a_boundary_claim_are_diagnosed_before_sealing():
    """Live model output kept both T and the control I as ranged parameters; that used to seal and then end inconclusive
    ("select one boundary parameter"). It is now a repairable structural diagnostic that names the control to eliminate."""
    result = await run_frontend(PROMPT2, mode="research", llm_caller=_caller(_fixture("prompt2_two_parameters_stage2.json")))
    summary = result.failure_summary()
    assert not result.ok and "E_UNDERDETERMINED_SYSTEM@symbols:I" in summary, summary


def test_restated_positivity_over_a_zero_based_domain_is_an_operating_domain_not_a_claim():
    from hypo_verify.research.claim_ledger import ClaimClause, clause_implied_by_domain

    clause = ClaimClause(raw_text="R_L > 0", comparator=">", threshold=0.0, symbol_hint="R_L", span=(0, 7))
    assert clause_implied_by_domain(clause, {"R_L": (0.0, 1000.0)})
    assert not clause_implied_by_domain(clause, {"R_L": (-1.0, 1000.0)})
