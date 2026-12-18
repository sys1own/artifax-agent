"""Report content, literature wiring, stage telemetry, exact-rational SMT and identifiability semantics.

Offline regressions for the live WPT findings: an empty-looking executive summary, literature dropped between
Stage 1 and the report, opaque ``state[i]`` claims, stale legacy wording, missing stage telemetry, bogus
time-stepping metadata on static models, and binary64 drift in the proof."""
from __future__ import annotations

import json
import math
import re
from types import SimpleNamespace

import pytest

from hypo_verify.research import meaningfulness as m
from hypo_verify.research.epistemic import ExecutionEvidence, parse_run_certificate
from hypo_verify.research.falsification import WitnessEvaluation, run_mode1_deductive_falsification
from hypo_verify.research.pipeline import HypothesisPipeline, code_hash
from hypo_verify.research.report import concise_title, render_meaningfulness_certificate
from hypo_verify.research.reporter import _ReportContext, _verdict_summary, generate_comprehensive_research_report
from hypo_verify.research.vault import ResearchVaultManager
from hypo_verify.schemas.research import ResearchBlueprint

from tests.test_claim_box import _wpt_like_graph
from tests.test_falsification_uniqueness_core import fidelity as _mode1_fidelity

CLAIM = "(eta >= 0.8) and ((p / pmax) >= 0.8)"
LONG_TITLE = ("Determine whether there exists a pair (X, R) within the given domains such that transfer efficiency "
              "is at least 0.80 and load power is at least 0.80 times the maximum achievable load power over R")
LITERATURE = [
    {"source": "arxiv", "title": "Design of Transmitter Coil Antennas for Inductive Resonant Power Transfer", "year": 2018,
     "url": "https://arxiv.org/abs/1801.00001"},
    {"source": "openalex", "title": "Maximum efficiency of resonant wireless power links", "year": 2014, "url": "https://openalex.org/W1"},
    {"source": "semanticscholar", "title": "Load-independent operation of inductive links", "year": 2020, "url": ""},
    {"source": "arxiv", "title": "Coupled-mode theory of wireless energy transfer", "year": 2010, "url": "https://arxiv.org/abs/1002.00002"},
]


def _wpt_blueprint(archetype: str = "PARAM_SWEEP", *, title: str = LONG_TITLE) -> ResearchBlueprint:
    graph = _wpt_like_graph(CLAIM)
    evidence = dict(
        slots=[dict(slot_idx=s.slot_idx, symbol=s.symbol, si_dim=list(s.si_dim), role=s.role) for s in graph.slots],
        equations={k: dict(kind=e.kind, expression=e.expression, si_dim=list(e.si_dim)) for k, e in graph.equations.items()},
        environmental_assumptions=list(graph.environmental_assumptions),
        obligations=[dict(id="o1", expression=CLAIM, obligation_class="HYPOTHESIS_TARGET", prompt_quote=CLAIM,
                          prompt_span=[0, len(CLAIM)], provenance=dict(origin="USER_PROMPT", span=[0, len(CLAIM)], quote=CLAIM))],
        quantifier_mode="EXISTS", mechanism_parameters=[], control_values={}, claim_bounds={"X": [2.0, 20.0], "R": [0.1, 1000.0]})
    domain = {k: list(v) for k, v in graph.omega.items()}
    return ResearchBlueprint(
        blueprint_id="wpt_report_test", title=title, falsifiable_hypothesis=CLAIM, research_prompt=CLAIM, search_queries=[],
        code_template="def simulation_step(buf, dt):\n    buf.data[2] = buf.data[2]\n",
        variable_map={"X": 0, "R": 1, "eta": 2, "pmax": 3, "p": 4},
        feasibility=dict(verdict="OPTIMAL_DIRECT", rationale="Algebraic existence question."),
        contracts=[dict(contract_id="c1_sciir_derived", target_backend="cpp", initial_state=[11.0, 500.05, 0.0, 0.2, 0.0], dt=0.05, steps=200,
                        invariants=[dict(variable_name="claim_1_1", assertion="state[2] >= 0.8"),
                                    dict(variable_name="claim_1_2", assertion="(state[4] / state[3]) >= 0.8")])],
        max_feedback_rounds=1, ihcg_evidence=dict(evidence=evidence, domain=domain, archetype=archetype))


def _evidence(code: str, blueprint: ResearchBlueprint) -> ExecutionEvidence:
    equations = {k: e["expression"] for k, e in blueprint.ihcg_evidence["evidence"]["equations"].items()}
    return ExecutionEvidence(
        executable_digest=code_hash(code), formal_uast={"equations": equations, "equation_form": "residual"},
        fidelity=_mode1_fidelity(), purity=m.PurityAudit(static_purity_passed=True, domain_tag="stage1/default", total_steps=800,
                                                          preserved_steps=800),
        identifiability=m.IdentifiabilityAudit(coupling_passed=False), evaluation=WitnessEvaluation(signed_margin=-0.5, epsilon_total=0.0))


async def _run(tmp_path, *, literature=None, archetype="PARAM_SWEEP", title=LONG_TITLE):
    events = []

    async def emit(channel, payload):
        events.append((channel, payload))

    blueprint = _wpt_blueprint(archetype, title=title)
    machine = HypothesisPipeline(tmp_path, workspace_root=tmp_path, progress_cb=emit,
                                 verification_runner=lambda **kw: _evidence(kw["code"], blueprint))
    if literature is not None:
        machine._preretrieved_literature = list(literature)
    state = await machine.run(blueprint)
    return machine, state, events


@pytest.mark.asyncio
async def test_mode1_report_is_readable_verdict_aware_and_free_of_legacy_wording(tmp_path):
    _machine, state, _events = await _run(tmp_path, literature=LITERATURE)
    assert state.epistemic_verdict == "VERIFIED_FALSIFICATION", state.report
    report = state.report
    # 1/3: the deductive proof leads the executive summary; the variable_map is not "empty"
    assert "variable_map` empty" not in report and "No named observables" not in report
    assert "Falsified deductively" in report and "Minimal unsatisfiable core" in report
    assert "Proof digest" in report and "solver calls" in report and "z3_quickxplain" in report
    assert "(hypothesis)" in report and "(model)" in report
    # 3: symbols, not slot indices
    assert "state[" not in report.split("## Epistemic Meaningfulness Certificate")[0]
    assert "| `eta` | derived observable | n/a | derived (defined by the sealed equations) |" in report
    assert "| `R` | control param | n/a | in [0.1, 1000] |" in report
    assert "`claim_1_1`: `eta >= 0.8`" in report and "`claim_1_2`: `(p / pmax) >= 0.8`" in report
    assert "`X` in [2, 20]" in report.replace(".0", "") or "`X` in [2, 20]" in report
    # 4: no stale invar-agent/sandbox phrasing
    for stale in ("Target backend(s)", "`cpp`", "accretion step", "0 stage(s) with invariants held", "Sandbox execution",
                  "air-gapped", "C++20", "Reflex_Heal"):
        assert stale not in report, stale
    assert "`z3_qf_nra`" in report and "deductive proof closed the claim" in report
    # 6: static model => no time stepping metadata
    assert "dt = 0.05" not in report and "dt=0.05" not in report and "steps = 200" not in report
    assert "static algebraic evaluation" in report
    # 7: enum value and a title that does not end mid-token
    assert "`OPTIMAL_DIRECT`" in report and "FeasibilityVerdict." not in report
    heading = report.splitlines()[0]
    assert heading.endswith("...") and not re.search(r"\b(and|or|the|least)\.\.\.$", heading) and heading.count("(") == heading.count(")")


@pytest.mark.asyncio
async def test_temporal_archetype_keeps_dt_and_steps(tmp_path):
    bp = _wpt_blueprint("ODE_PDE")
    report = generate_comprehensive_research_report(bp, {}, [], status="VERIFIED")
    assert "dt=0.05, steps=200" in report and "dt = 0.05 s, steps = 200" in report
    assert "time-integrated" in report


@pytest.mark.asyncio
async def test_stage1_literature_reaches_report_and_vault(tmp_path):
    _machine, state, _events = await _run(tmp_path, literature=LITERATURE)
    section = state.report.split("## 3. Literature Ingest")[1].split("## 4.")[0]
    assert "4 sources retrieved" in section and "No literature hits retrieved" not in state.report
    for item in LITERATURE:
        assert item["title"] in section
    assert "(2018)" in section and "https://arxiv.org/abs/1801.00001" in section
    meta = json.loads((ResearchVaultManager(tmp_path).run_dir("wpt_report_test") / "metadata.json").read_text(encoding="utf-8"))
    assert meta["literature_count"] == 4 and len(meta["literature"]) == 4 and meta["literature"][0]["title"]
    assert meta["target_backend"].startswith("z3_")


@pytest.mark.asyncio
async def test_genuinely_empty_literature_is_stated_honestly(tmp_path):
    _machine, state, _events = await _run(tmp_path, literature=[])
    assert "No literature hits retrieved" in state.report


@pytest.mark.asyncio
async def test_pipeline_emits_ordered_stage_telemetry(tmp_path):
    events: list = []

    async def emit(channel, payload):
        events.append((channel, payload))

    blueprint = _wpt_blueprint()
    machine = HypothesisPipeline(tmp_path, workspace_root=tmp_path, progress_cb=emit,
                                 verification_runner=lambda **kw: _evidence(kw["code"], blueprint))
    planned = {"blueprint": blueprint, "feasibility": blueprint.feasibility,
               "sci_ir": {"archetype": "ALGEBRAIC_CLOSURE"}}
    await machine._emit_compile_summary(planned)
    await machine.run(blueprint)
    stages = [p["stage"] for ch, p in events if ch == "activity_log" and p.get("event") == "activity"]
    ordered = [s for i, s in enumerate(stages) if s not in stages[:i]]
    assert ordered == ["FEASIBILITY", "COMPILE", "SMT", "EXECUTE", "AUDIT", "REPORT", "VAULT"], stages
    by_stage = {p["stage"]: p["message"] for ch, p in events if ch == "activity_log" and p.get("event") == "activity"}
    assert "archetype ALGEBRAIC_CLOSURE" in by_stage["COMPILE"] and "5 symbols" in by_stage["COMPILE"]
    assert "deductive proof refuted" in by_stage["SMT"] and "QF_NRA" in by_stage["SMT"]
    assert "skipped" in by_stage["EXECUTE"]
    assert "8/8 epistemic gates passed" in by_stage["AUDIT"] and "VERIFIED_FALSIFICATION" in by_stage["AUDIT"]
    assert len([s for s in stages if s == "SMT"]) == 1  # no duplicate lines




def test_proof_uses_exact_decimal_rationals_and_declares_its_logic():
    cert = run_mode1_deductive_falsification(_wpt_like_graph(CLAIM), fidelity=_mode1_fidelity())
    assert cert.passed, cert.failure_reason
    smt2 = cert.proof_smt2
    assert smt2.startswith("(set-logic QF_NRA)\n")
    assert "(/ 4.0 5.0)" in smt2, smt2
    assert "3602879701896397" not in smt2 and "4503599627370496" not in smt2
    # decimal literals are read as the rationals they were written as; certified interval endpoints stay exact binary
    assert str(m._q(m._exact_literal(0.1))) == "1/10" and str(m._q(m._exact_literal(0.8))) == "4/5"
    assert m._exact_literal(0.1) * 10 == 1 and m._exact_literal(3) == 3
    assert str(m._q(0.1)) == "3602879701896397/36028797018963968"
    import z3
    solver = z3.Solver()
    solver.from_string(smt2)
    assert solver.check() == z3.unsat


@pytest.mark.asyncio
async def test_identifiability_is_not_applicable_on_deductive_closure(tmp_path):
    _machine, state, _events = await _run(tmp_path, literature=LITERATURE)
    cert = parse_run_certificate(state.meaningfulness_certificate)
    assert cert.identifiability_audit.status == "NOT_APPLICABLE_DEDUCTIVE_CLOSURE"
    assert json.loads(cert.model_dump_json())["identifiability_audit"]["status"] == "NOT_APPLICABLE_DEDUCTIVE_CLOSURE"
    assert "Identifiability audit:** not applicable" in render_meaningfulness_certificate(cert)
    # additive schema: an audit without a status serializes exactly as before
    assert "status" not in json.loads(m.IdentifiabilityAudit(coupling_passed=False).model_dump_json())
    # a static model's purity table is labelled as evaluations, not a trajectory
    assert "static model: repeated algebraic evaluations" in render_meaningfulness_certificate(cert)


def _ctx(certificate=None):
    return _ReportContext.build(_wpt_blueprint(), certificate=certificate)


def test_boundary_discovery_summary_renders_bracket_and_witnesses():
    boundary = SimpleNamespace(boundary_parameter="I", valid_witness_theta={"I": 12.0}, falsified_witness_theta={"I": 12.004},
                               valid_margin_lower=0.5, falsified_margin_upper=-0.25, bracket_width=0.004, target_tolerance=0.01,
                               epsilon_total=1e-9, evaluations=11)
    cert = SimpleNamespace(boundary_certificate=boundary, domain_compression_bits=7.5, falsification_certificate=None,
                           ihcg_anchor=SimpleNamespace(archetype="FIXED_POINT"), epistemic_verdict="VERIFIED_BOUNDARY_DISCOVERY")
    text = "\n".join(_verdict_summary(_ctx(cert), "VERIFIED_BOUNDARY_DISCOVERY"))
    assert "Critical boundary located" in text and "`I`" in text and "[12, 12.004]" in text
    assert "Valid-side witness" in text and "Falsified-side witness" in text and "Separation margin" in text
    assert "Domain compression" in text and "7.5" in text


def test_discovery_and_mode2_summaries_render_certified_numbers():
    sig = SimpleNamespace(method="ODE_GCI_SEPARATION", effect_size_estimate=3.2, relative_effect_size=0.4, certified_lower_margin=0.01,
                          confidence_level=0.95, win_rate_interval=None)
    fid = SimpleNamespace(epsilon_total=2e-9, epsilon_disc=1e-9, gci_fine_abs=5e-10)
    cert = SimpleNamespace(significance_audit=sig, fidelity_audit=fid, falsification_certificate=None, boundary_certificate=None)
    text = "\n".join(_verdict_summary(_ctx(cert), "VERIFIED_DISCOVERY"))
    assert "Verified discovery" in text and "ODE_GCI_SEPARATION" in text and "Confidence level" in text and "GCI" in text

    witness = SimpleNamespace(mode="MODE2A_NUMERICAL_COUNTEREXAMPLE", counterexample_theta={"X": 3.0}, signed_margin_at_witness=-0.2,
                              epsilon_total=1e-9)
    cert2 = SimpleNamespace(falsification_certificate=witness, z3_tier_used=None, epistemic_verdict="VERIFIED_FALSIFICATION")
    text2 = "\n".join(_verdict_summary(_ReportContext.build(_wpt_blueprint(), certificate=cert2), "VERIFIED_FALSIFICATION"))
    assert "certified counterexample" in text2 and "`X` = 3" in text2 and "Signed margin" in text2
    enclosure = SimpleNamespace(mode="MODE2B_EXHAUSTIVE_ENCLOSURE", certified_sup_upper_bound=-0.1, boxes_evaluated=64,
                                certified_subbox_count=64, certified_refuted_volume_fraction=1.0, epsilon_total=1e-9,
                                enclosure_method="NATIVE_STRICT_F64_THRESHOLD")
    cert3 = SimpleNamespace(falsification_certificate=enclosure, z3_tier_used=None, epistemic_verdict="VERIFIED_FALSIFICATION")
    text3 = "\n".join(_verdict_summary(_ReportContext.build(_wpt_blueprint(), certificate=cert3), "VERIFIED_FALSIFICATION"))
    assert "exhaustive enclosure" in text3 and "Boxes evaluated" in text3 and "NATIVE_STRICT_F64_THRESHOLD" in text3


@pytest.mark.parametrize("raw", [LONG_TITLE, "A resonant link satisfies efficiency eta >= 0.8 and load power P_L >= $0.8 P_{max}$ everywhere in the box", "x" * 140])
def test_concise_title_never_cuts_mid_formula_or_on_a_connector(raw):
    title = concise_title(raw, 100)
    assert len(title) <= 100 and title.endswith("...")
    body = title[:-3]
    assert body.count("(") == body.count(")") and body.count("$") % 2 == 0
    assert not re.search(r"(?:\b(?:and|or|the|of|at|least|with)|[>=<+*/-])$", body)
    assert raw.startswith(body[:20])


def test_concise_title_keeps_short_titles_verbatim():
    assert concise_title("Resonant WPT efficiency bound") == "Resonant WPT efficiency bound"


def test_units_and_roles_come_from_the_sealed_sciir_when_available():
    sci_ir = {"archetype": "ALGEBRAIC_CLOSURE", "symbols": [
        {"name": "X", "role": "CONTROL_PARAM", "dimension": {"unit_label": "Ohm"}},
        {"name": "R", "role": "CONTROL_PARAM", "dimension": {"unit_label": "Ohm"}},
        {"name": "eta", "role": "DERIVED_OBSERVABLE", "dimension": {"unit_label": "1"}}]}
    report = generate_comprehensive_research_report(_wpt_blueprint(), {}, [], status="VERIFIED", sci_ir=sci_ir)
    assert "`X` in [2, 20] [Ohm]" in report and "`eta` derived (defined by the sealed equations) [1]" in report
    assert "`ALGEBRAIC_CLOSURE`" in report and "dt = 0.05" not in report


@pytest.mark.asyncio
async def test_planner_result_reaches_the_run_report_and_vault(tmp_path):
    """The run pipeline is a fresh instance; the sealed SciIR from planning must be handed over (units, archived sci_ir.json)."""
    sci_ir = {"archetype": "ALGEBRAIC_CLOSURE", "symbols": [
        {"name": "X", "role": "CONTROL_PARAM", "dimension": {"unit_label": "Ohm"}}]}
    blueprint = _wpt_blueprint()
    machine = HypothesisPipeline(tmp_path, workspace_root=tmp_path, verification_runner=lambda **kw: _evidence(kw["code"], blueprint))
    machine.planner_result = {"sci_ir": sci_ir}
    state = await machine.run(blueprint)
    assert "`X` in [2, 20] [Ohm]" in state.report
    assert (ResearchVaultManager(tmp_path).run_dir("wpt_report_test") / "sci_ir.json").is_file()


def test_request_plan_hands_the_planner_result_to_the_run(tmp_path):
    from hypo_verify.research import broadcaster as b

    manager = b.ResearchRunManager(tmp_path, b.ResearchEventBroadcaster(), llm_planner=None)
    manager.request_plan(_wpt_blueprint(), planner_result={"sci_ir": {"archetype": "PARAM_SWEEP"}}, literature=LITERATURE)
    assert manager._pending_planner_result == {"sci_ir": {"archetype": "PARAM_SWEEP"}}
    assert len(manager._pending_literature) == 4
    manager.request_plan(_wpt_blueprint())  # a later plan without one must not inherit the previous sealed SciIR
    assert manager._pending_planner_result is None


def test_real_boundary_certificate_renders_bracket_without_a_slot_index():
    """A BoundaryCertificate produced by the real certifier (not a stand-in) renders its bracket, witnesses and margins."""
    from hypo_verify.research import falsification as f
    from tests.test_falsification_uniqueness_core import graph

    g = graph("x >= 0.5", mode="BOUNDARY", domain={"x": [0, 1]}, roles={"x": "CONTROL_PARAM"})
    boundary = f.certify_phase_boundary(g, lambda p: f.WitnessEvaluation(signed_margin=p["x"] - 0.5, epsilon_total=1e-6), 1e-3,
                                        fidelity=_mode1_fidelity())
    assert boundary.passed
    cert = SimpleNamespace(boundary_certificate=boundary, domain_compression_bits=None, falsification_certificate=None,
                           ihcg_anchor=SimpleNamespace(archetype="PARAM_SWEEP"))
    text = "\n".join(_verdict_summary(_ctx(cert), "VERIFIED_BOUNDARY_DISCOVERY"))
    assert "Critical boundary located" in text and "state[" not in text
    lo, hi = sorted((next(iter(boundary.valid_witness_theta.values())), next(iter(boundary.falsified_witness_theta.values()))))
    assert 0.499 <= lo <= hi <= 0.501 and "Separation margin" in text and "Valid-side witness" in text


def test_transcendental_claim_with_pinned_constants_is_nontrivial_not_undecided():
    """Live finding (thermal runaway): `exp(gamma*(T-T_a))` over pinned constants made nontriviality UNKNOWN because only an UNSAT
    answer of the pinned-constant query was adopted; a violating witness under the pinned constants is just as decisive."""
    from hypo_verify.research.claim_ledger import extract_claim_ledger, verify_claim_fidelity

    prompt = "Claim: P_net >= 0 for some T in [300, 550] K."
    ledger = extract_claim_ledger(prompt)
    equations = {"P_net": {"kind": "ALGEBRAIC", "expression": "(T - T_a)/R_th - I**2*R0*exp(gamma*(T - T_a))"}}
    obligations = [{"id": "o1", "expression": "P_net >= 0.0", "obligation_class": "HYPOTHESIS_TARGET"}]
    domain = {"T": [300.0, 550.0], "I": [8.0, 22.0]}
    pinned = {"T_a": 300.0, "R_th": 6.0, "R0": 0.05, "gamma": 0.012}
    codes = [v.code for v in verify_claim_fidelity(ledger, obligations, [], domain, equations=equations, locked_constants=pinned)]
    assert "NONTRIVIALITY_UNDECIDED" not in codes and "TAUTOLOGICAL_TARGET" not in codes, codes
    # a claim the pinned constants make a tautology is still rejected
    always = [{"id": "o2", "expression": "T >= 0.0", "obligation_class": "HYPOTHESIS_TARGET"}]
    assert any(v.code == "TAUTOLOGICAL_TARGET" for v in verify_claim_fidelity(ledger, always, [], domain, equations={}, locked_constants=pinned))


@pytest.mark.asyncio
async def test_transcendental_boundary_claim_passes_planning_under_pinned_constants(tmp_path):
    """The first-pass classifier boxes pinned constants at +-1e6, so `exp(gamma*(T-T_a))` was UNDECIDED and aborted planning even
    though the pinned-constant fidelity check had already proved the claim nontrivial. The planner must now reach execution."""
    import json

    from hypo_verify.llm.structured import StructuredResult
    from tests.fixtures.nl.golden_blueprints import asm, claim, doc, eq, sym

    prompt = ("A die at T = 400 K with current I in [8, 22] A has margin Phi = (T - 300)/6 - I^2*R0*exp(gamma*(T - 300)), "
              "R0 = 0.05 ohm, gamma = 0.012 1/K. Locate the critical current where Phi >= 0 stops holding.")
    blueprint = doc(
        "EXISTENTIAL", "PHYSICS_THERMO", "critical current boundary",
        [sym("I", "parameter", "A", "", "8.0", "22.0"), sym("T", "constant", "K", "400"), sym("T_a", "constant", "K", "300"),
         sym("R0", "constant", "ohm", "0.05"), sym("gamma", "constant", "1/K", "0.012"), sym("R_th", "constant", "K/W", "6.0"),
         sym("Phi", "output_metric", "W", prov="derived")],
        [eq("eq_phi", "algebraic_explicit", "Phi", "(T - T_a)/R_th - I^2*R0*exp(gamma*(T - T_a))", "derived")],
        items=[claim("claim_1", "HYPOTHESIS_CLAIM", "Phi >= 0", "Phi >= 0 stops holding", "boundary_threshold")],
        ledger=[asm(f"asm_{n}", n, "derived quantity", "defined by equations") for n in ("Phi", "eq_phi")])

    async def caller(stage, messages, schema):
        if stage == "nl_stage1":
            return StructuredResult(ok=True, raw_text="## 1. Problem Summary\nstub", tier_used="stub")
        return StructuredResult(ok=True, raw_text=json.dumps(blueprint), parsed=blueprint, tier_used="stub")

    result = await HypothesisPipeline(tmp_path, workspace_root=tmp_path, nl_caller=caller).plan_and_run(prompt)
    codes = json.dumps(getattr(getattr(result, "meaningfulness_certificate", None), "diagnostics", {}) or {}, default=str)
    assert type(result).__name__ != "ResearchPlanningFailure" and "NONTRIVIALITY_UNDECIDED" not in codes, codes[:600]
    # ...and the boundary is certified: the bracket straddles the analytic critical current sqrt((100/6)/(R0*exp(1.2)))
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY", result.report[:600]
    boundary = parse_run_certificate(result.meaningfulness_certificate).boundary_certificate
    critical = math.sqrt((100 / 6) / (0.05 * math.exp(1.2)))
    low, high = sorted((boundary.valid_witness_theta["I"], boundary.falsified_witness_theta["I"]))
    assert low <= critical <= high and boundary.bracket_width <= 1e-3, (critical, low, high)


def test_outer_relaxation_is_not_spuriously_unsat_for_pinned_decimal_constants():
    """Regression: the outer (McCormick) relaxation brackets binary64 arithmetic, so it must read literals as the same doubles.
    Reading `0.05`/`0.012` as exact decimals made this satisfiable box UNSAT (a relaxation may never refute a feasible point)."""
    I = 10.019912719726562
    box = {"T": (400.0, 400.0), "T_a": (300.0, 300.0), "R_th": (6.0, 6.0), "R0": (0.05, 0.05), "gamma": (0.012, 0.012),
           "I": (I, I), "Phi": (-1.0, 1.0)}
    expression = "(Phi) == ((T - T_a) / R_th) - (((I ** 2) * R0) * exp(gamma * (T - T_a)))"
    assert m.solve_query(expression, box, witness=True).status == "SAT"
    # the exact (non-outer) translation still reads the decimal the author wrote
    assert m.solve_query("x == 0.1 and x * 10 == 1", {"x": (0.0, 1.0)}).status == "SAT"


def test_pointwise_certification_accepts_only_consistent_algebraic_witnesses():
    from hypo_verify.research import falsification as f
    from tests.test_falsification_uniqueness_core import graph

    g = graph("y >= 0.5", mode="BOUNDARY", equations={"y": "2 * x"}, domain={"x": [0, 1], "y": [0, 2]},
              roles={"x": "CONTROL_PARAM", "y": "DERIVED_OBSERVABLE"}, archetype="PARAM_SWEEP")
    assert f._pointwise_model_certified(g, {"x": (0.5, 0.5), "y": (1.0, 1.0)})
    assert not f._pointwise_model_certified(g, {"x": (0.5, 0.5), "y": (1.5, 1.5)}), "a derived value the definition cannot produce"
    assert not f._pointwise_model_certified(g, {"x": (0.25, 0.75), "y": (1.0, 1.0)}), "a non-degenerate independent symbol needs the solver"
    assert f._model_feasibility(g, {"x": (0.5, 0.5), "y": (1.5, 1.5)}) == "UNSAT"


@pytest.mark.asyncio
async def test_static_stability_boundary_of_thermal_runaway_matches_the_analytic_saddle_node(tmp_path):
    """A stable equilibrium needs dP_out/dT - gamma*P_out > 0 (P_in' = gamma*P_in = gamma*P_out at equilibrium). The one-parameter
    boundary in T is the saddle-node (403.513 K); the equilibrium current there is the critical current (14.2173 A)."""
    import json

    from hypo_verify.llm.structured import StructuredResult
    from tests.fixtures.nl.golden_blueprints import asm, claim, doc, eq, sym

    prompt = ("Equilibrium temperature T in [300, 550] K. P_out = (T - T_a)/R_th + eps*sigma*A*(T^4 - T_a^4) with T_a = 300 K, R_th = 6.0 K/W, "
              "eps = 0.85, A = 0.02 m^2, sigma = 5.670374419e-8 W/(m^2*K^4), R0 = 0.05 ohm, gamma = 0.012 1/K. The equilibrium is locally stable "
              "when the margin S exceeds zero, with S = dP_out/dT - gamma*P_out. Locate the temperature where S(T) > 0 stops holding and report "
              "the squared equilibrium current I_eq_sq there.")
    blueprint = doc(
        "EXISTENTIAL", "PHYSICS_THERMO", "equilibrium stability boundary",
        [sym("T", "parameter", "K", "", "300", "550"), sym("T_a", "constant", "K", "300"), sym("R0", "constant", "ohm", "0.05"),
         sym("gamma", "constant", "1/K", "0.012"), sym("R_th", "constant", "K/W", "6.0"), sym("eps", "constant", "1", "0.85"),
         sym("A_rad", "constant", "m^2", "0.02"), sym("sigma_SB", "constant", "W/(m^2*K^4)", "5.670374419e-8"),
         sym("P_out", "auxiliary", "W", prov="derived"), sym("dP_out", "auxiliary", "W/K", prov="derived"),
         sym("S", "output_metric", "W/K", prov="derived"), sym("I_eq_sq", "output_metric", "A^2", prov="derived")],
        [eq("eq_pout", "algebraic_explicit", "P_out", "(T - T_a) / R_th + eps * sigma_SB * A_rad * (T^4 - T_a^4)", "derived"),
         eq("eq_dpout", "algebraic_explicit", "dP_out", "1 / R_th + 4 * eps * sigma_SB * A_rad * T^3", "derived"),
         eq("eq_S", "algebraic_explicit", "S", "dP_out - gamma * P_out", "derived"),
         eq("eq_Ieq", "algebraic_explicit", "I_eq_sq", "P_out / (R0 * exp(gamma * (T - T_a)))", "derived")],
        items=[claim("claim_1", "HYPOTHESIS_CLAIM", "S > 0", "S(T) > 0 stops holding", "boundary_threshold", "none", "W/K"),
               claim("req_I", "REQUESTED_QUANTITY", "I_eq_sq", "report the squared equilibrium current", "none")],
        ledger=[asm(f"asm_{n}", n, "derived quantity", "defined by equations")
                for n in ("P_out", "dP_out", "S", "I_eq_sq", "eq_pout", "eq_dpout", "eq_S", "eq_Ieq")])

    async def caller(stage, messages, schema):
        if stage == "nl_stage1":
            return StructuredResult(ok=True, raw_text="## 1. Problem Summary\nstub", tier_used="stub")
        return StructuredResult(ok=True, raw_text=json.dumps(blueprint), parsed=blueprint, tier_used="stub")

    result = await HypothesisPipeline(tmp_path, workspace_root=tmp_path, nl_caller=caller).plan_and_run(prompt)
    assert result.epistemic_verdict == "VERIFIED_BOUNDARY_DISCOVERY", result.report[:600]
    boundary = parse_run_certificate(result.meaningfulness_certificate).boundary_certificate
    low, high = sorted((boundary.valid_witness_theta["T"], boundary.falsified_witness_theta["T"]))
    gamma, ta, rth, k = 0.012, 300.0, 6.0, 0.85 * 5.670374419e-8 * 0.02
    margin = lambda t: (1 / rth + 4 * k * t**3) - gamma * ((t - ta) / rth + k * (t**4 - ta**4))
    a, b = 300.0, 550.0
    for _ in range(80):  # bisection for the analytic saddle-node temperature
        mid = (a + b) / 2
        a, b = (mid, b) if margin(mid) > 0 else (a, mid)
    assert low - 1e-6 <= a <= high + 1e-6 and boundary.bracket_width <= 1e-5, (a, low, high)
    assert abs(math.sqrt(boundary.valid_witness_theta["I_eq_sq"]) - 14.2173) < 1e-3
    # the report reads as a boundary result: distinguishable bracket edges, sealed units, no time-stepping leftovers
    edges = re.search(r"certified bracket \[(\S+), (\S+)\]", result.report)
    assert edges and edges.group(1) != edges.group(2) and 403.5134 <= float(edges.group(1)) <= float(edges.group(2)) <= 403.5135
    assert "NOMINAL_POINT" in result.report and "not the certified witnesses" in result.report
    assert "| `P_out` | **" in result.report and " | W | `NOMINAL_POINT`" in result.report
    assert "dt=0.05" not in result.report and "steps=200" not in result.report and "purity_total_steps" not in result.report
