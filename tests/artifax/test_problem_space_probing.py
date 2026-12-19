"""Problem-space probing (M2/M3): the deterministic map, limit promotion, formulation friction vs physics, gain accounting,
the FRONTIER_EXHAUSTED_CERTIFIED verdict, Block P and the audit pointers. Zero tokens: no LLM, no Falsum, no network."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from artifax_agent.control import failure_hints as fh
from artifax_agent.control.bottleneck import Bottleneck, rank_bottlenecks
from artifax_agent.control.cycle_brief import BLOCK_CAPS, MAX_BRIEF_TOKENS, build_brief, estimate_tokens
from artifax_agent.control.llm_agent import REASONING_SYSTEM
from artifax_agent.control.problem_space import ProblemSpace
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.schemas.errors import TERMINAL_VERDICT_EXIT, ExitCode
from artifax_agent.schemas.problem_space import (
    BottleneckStatus as S, FailureKind, GainKind, LimitProvenance, RefutedRegion, Stage, StructuredFailureHint,
)
from tests.artifax import synth

LOCK = "ab" * 32
ROOT = Path(__file__).resolve().parents[2] / "artifax_agent"


def bn(bid: str, score: float = 50.0, tier: int = 2, intent: str = "EXTEND_VALIDITY_DOMAIN", **detail) -> Bottleneck:
    return Bottleneck(bid, tier, score, intent, f"summary {bid}", dict(detail))


def new_ps(*bids: str) -> ProblemSpace:
    ps = ProblemSpace({}, LOCK)
    ps.sync([bn(b, objective_id=b.split(":")[-1]) for b in bids], 1)
    return ps


def limit(**kw) -> LimitProvenance:
    base = dict(kind="TARGET_ATTAINABILITY_CERTIFIED", scope="CERTIFIED_LAWS", cycle_id=3, vault_run_id="vault_run_1",
                proof_mode="DUAL_MODE1_Z3_UNSAT", target=0.9, model_blake3="c" * 64, component_ids=("comp_a", "comp_b"))
    base.update(kw)
    return LimitProvenance(**base)


def region(i: int, family: str = "fam", witness=None) -> RefutedRegion:
    return RefutedRegion(entry_blake3=f"{i:064x}", cycle_id=i, claim_family=family, witness=witness or {"x": float(i)},
                         proof_mode="MODE2A_REFUTATION_WITNESS")


def hint(kind: str, *, bid: str, code: str, family: str, transition: str = "NONE", cycle: int = 1) -> StructuredFailureHint:
    return StructuredFailureHint(hint_id=fh.hint_id(kind, code, bid, "fp"), cycle_id=cycle, bottleneck_id=bid,
                                 kind=FailureKind(kind), family=family, code=code, stage=Stage.PROJECTION,
                                 directive="reformulate the same law", transition=transition)


# T1 --------------------------------------------------------------------------------------------------------------------
def test_mus_refutation_promotes_limit_and_pivots():
    ps = new_ps("B6:pwr", "B2:x", "B5:eff")
    epoch = ps.epoch
    assert ps.promote("B6:pwr", limit(), cycle_id=3, dependants=["B5:eff"])
    assert ps.state("B6:pwr").status == S.PHYSICAL_LIMIT_CERTIFIED and ps.state("B6:pwr").limit.vault_run_id == "vault_run_1"
    assert ps.state("B5:eff").status == S.RESOLVED and ps.state("B5:eff").resolved_by == "B6:pwr"
    ranked = ps.filter_ranked([bn("B6:pwr", 22.0), bn("B5:eff", 20.0), bn("B2:x", 80.0)])
    assert [b.bottleneck_id for b in ranked] == ["B2:x"]
    assert ps.epoch > epoch


# T2 --------------------------------------------------------------------------------------------------------------------
def test_mode2a_witness_never_promotes():
    ps = new_ps("B2:x")
    fresh = [ps.record_region("B2:x", region(i, witness={"x": 2.1, "T": 800.0})) for i in range(5)]
    assert fresh == [True, False, False, False, False]          # the identical witness is a repeat, not new information
    assert ps.state("B2:x").status == S.PARTIALLY_BOUNDED and ps.state("B2:x").limit is None
    assert len(ps.state("B2:x").refuted_regions) == 1
    gains = [ps.score_cycle(delta={}, new_region=f, fault_removed=False, limit_certified=False, contracted=False, cycle_id=i)
             for i, f in enumerate(fresh)]
    assert [g.kind for g in gains] == [GainKind.REGION_NARROWED] + [GainKind.NONE] * 4


# T3 --------------------------------------------------------------------------------------------------------------------
def test_point_counterexample_prunes_and_injects_witness():
    ps = new_ps("B2:x")
    ps.record_region("B2:x", RefutedRegion(entry_blake3="1" * 64, cycle_id=1, claim_family="famA", witness={"x": 2.1, "T": 800.0},
                                           proof_mode="MODE2A_REFUTATION_WITNESS", law_range=(0.2, 0.7)))
    ranked = ps.filter_ranked([bn("B2:x", 80.0)])
    assert ranked[0].detail["refuted_regions"][0]["witness"] == {"x": 2.1, "T": 800.0}
    block = ps.render_block_p(ranked)
    assert "FORBIDDEN" in block and "famA" in block and "NEXT MOVE: B2:x" in block


# T4 --------------------------------------------------------------------------------------------------------------------
def test_interval_wrapping_is_friction_not_physics():
    ps = new_ps("B1:m")
    h = hint("INTERVAL_DEPENDENCY", bid="B1:m", code="DERIVED_DOMAIN_UNBOUNDED", family="MECHANICAL",
             transition="TO_BLOCKED_FORMULATION")
    assert ps.apply_hint(h, cycle_id=1) == "NONE"
    assert ps.apply_hint(h, cycle_id=2) == "TO_BLOCKED_FORMULATION"      # the 2nd identical fingerprint blocks
    st = ps.state("B1:m")
    assert st.status == S.BLOCKED_FORMULATION and not st.refuted_regions and st.limit is None
    ranked = ps.filter_ranked([bn("B1:m", 100.0, 1, "NEW_SUBSYSTEM_MODEL")])
    assert ranked[0].score == 85.0 and "BLOCKED_FORMULATION" in ranked[0].summary     # kept, demoted, never dropped
    assert ps.note_progress_past_friction("B1:m", Stage.FALSUM_VERDICT, cycle_id=3)   # reformulated law reached the verifier
    assert ps.state("B1:m").status == S.OPEN and not ps.state("B1:m").friction
    assert ps.score_cycle(delta={}, new_region=False, fault_removed=True, limit_certified=False, contracted=False,
                          cycle_id=3).kind == GainKind.FORMULATION_FAULT_REMOVED


# T5 --------------------------------------------------------------------------------------------------------------------
def test_pole_in_locked_box_is_region_not_limit():
    exc = SimpleNamespace(error="DENOMINATOR_POLE", fingerprint="DENOMINATOR_POLE d=0 in box", step="projection",
                          diagnostic_payload={"diagnosis": "DENOMINATOR_POLE"}, code="")
    h = fh.from_projection_failure(exc, cycle_id=2, bottleneck_id="B1:m", expression="1/(a-b)")
    assert h.kind == FailureKind.DOMAIN_POLE and h.transition != "TO_PHYSICAL_LIMIT_CERTIFIED"
    ps = new_ps("B1:m")
    ps.apply_hint(h, cycle_id=2)
    assert ps.state("B1:m").limit is None and ps.state("B1:m").status != S.PHYSICAL_LIMIT_CERTIFIED


# T6 --------------------------------------------------------------------------------------------------------------------
def test_failure_code_table_is_total():
    codes: set[str] = set()
    for sub in ("consistency", "composition", "extensions"):
        for f in (ROOT / sub).rglob("*.py"):
            codes |= set(re.findall(r"""["'](L[1-4]_[A-Z0-9_]+)["']""", f.read_text(encoding="utf-8")))
    assert len(codes) >= 10
    for c in sorted(codes):
        h = fh.from_outcome_code(c, "detail", cycle_id=1, bottleneck_id="B1:m")
        assert 0 < len(h.directive) <= fh.DIRECTIVE_MAX, c
        assert h.transition in StructuredFailureHint.model_fields["transition"].annotation.__args__, c
    unknown = fh.from_outcome_code("TOTALLY_NEW_CODE", "x", cycle_id=1, bottleneck_id="B1:m")
    assert unknown.kind == FailureKind.SOLVER_OR_BUDGET_LIMIT and unknown.family == "MECHANICAL"
    outcomes = set(re.findall(r'outcome = "([A-Z_0-9]+)"', (ROOT / "control" / "fsm.py").read_text(encoding="utf-8")))
    for o in sorted(outcomes):
        assert fh.from_outcome_code(o, "", cycle_id=1, bottleneck_id="B1:m").directive


# T7 --------------------------------------------------------------------------------------------------------------------
def test_gain_potential_strictly_increases():
    ps = new_ps("B2:x")
    prev = ps.potential()
    steps = [("region", 1), ("region", 2), ("repeat", 2), ("region", 3), ("repeat", 3)]
    for i, (kind, n) in enumerate(steps):
        fresh = ps.record_region("B2:x", region(n)) if kind == "region" else False
        if kind == "repeat":
            ps.record_region("B2:x", region(n))
        gain = ps.score_cycle(delta={}, new_region=fresh, fault_removed=False, limit_certified=False, contracted=False, cycle_id=i)
        cur = ps.potential()
        assert cur >= prev
        if gain.kind != GainKind.NONE:
            assert cur > prev
        prev = cur


# T8 + Refinement 2 ---------------------------------------------------------------------------------------------------------
def _termination(ps: ProblemSpace, live: list[Bottleneck], **kw) -> TerminationState:
    task, _ = _mixed_si_model(target=9e5)
    ok, note = ps.frontier_exhausted(live)
    base = dict(task=task, closure_complete=True, front=[{"objectives": {"pwr": 5e5}}], coverage_ok=True,
                limits_certified=ps.limits_certified(), frontier_open=len(live), frontier_all_terminal=ok, frontier_note=note)
    base.update(kw)
    return TerminationState(**base)


def test_frontier_exhausted_terminates_cleanly():
    ps = new_ps("B6:pwr", "B2:x")
    ps.promote("B6:pwr", limit(), cycle_id=3)
    assert evaluate_termination(_termination(ps, [bn("B2:x")]))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"   # an open bottleneck
    ps.sync([bn("B6:pwr")], 4)                                          # B2:x left the ranking: resolved
    verdict, reason = evaluate_termination(_termination(ps, []))
    assert verdict == "FRONTIER_EXHAUSTED_CERTIFIED" and "DUAL_MODE1_Z3_UNSAT" in reason and "vault_run_1" in reason
    assert TERMINAL_VERDICT_EXIT["FRONTIER_EXHAUSTED_CERTIFIED"] == ExitCode.EXIT_CERTIFIED_SUCCESS
    assert evaluate_termination(_termination(ps, [], closure_complete=False))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"
    assert evaluate_termination(_termination(ps, [], unresolved_contradictions=1))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"
    assert evaluate_termination(_termination(ps, [], coverage_ok=False))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"
    no_limit = new_ps("B2:x")
    no_limit.sync([], 2)
    assert evaluate_termination(_termination(no_limit, []))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"     # needs >= 1 proven limit


def test_frontier_exhausted_requires_empty_live_rank():
    ps = new_ps("B6:pwr")
    ps.promote("B6:pwr", limit(), cycle_id=3)
    # every MAPPED bottleneck is terminal, but the live filtered ranking still offers a brand-new open bottleneck
    live = [bn("B2:new", 80.0)]
    assert ps.frontier_exhausted(live) == (False, "")
    assert evaluate_termination(_termination(ps, live))[0] != "FRONTIER_EXHAUSTED_CERTIFIED"
    assert ps.frontier_exhausted([])[0] is True


# T9 --------------------------------------------------------------------------------------------------------------------
def test_b5_refuted_ceiling_tightens_monotonically():
    ps = new_ps("B5:eff")
    for i in range(3):
        assert ps.record_region("B5:eff", RefutedRegion(entry_blake3=f"{i + 1:064x}", cycle_id=i, claim_family=f"ceil{i}",
                                                         witness={"x": float(i)}, tight_bound=1.0 + i,
                                                         proof_mode="MODE2A_REFUTATION_WITNESS"))
    bounds = [r.tight_bound for r in ps.state("B5:eff").refuted_regions]
    assert bounds == sorted(bounds) and len(set(bounds)) == 3
    assert ps.escalation_evidence("eff")      # >= 3 refuted regions escalate to the attainability probe (B6)


# T10 -------------------------------------------------------------------------------------------------------------------
def test_brief_total_le_6000_with_system_prompt():
    task = synth.task({"x": (0.0, 2.0)}, {"eff": ("y", "MAXIMIZE", 0.9)})
    huge = [bn(f"B1:m{i}", 100.0 - i * 0.01, 1, "NEW_SUBSYSTEM_MODEL", metric_id=f"m{i}") for i in range(200)]
    ps = new_ps(*[b.bottleneck_id for b in huge[:40]])
    for i in range(40):
        ps.record_region(huge[i].bottleneck_id, region(i + 1, family=f"family{i}"))
    block = ps.render_block_p(huge, max_chars=60_000, memory=["m" * 4000] * 4, recovery="r" * 5000)
    brief = build_brief(task, None, front=[], bottlenecks=huge, refutations=[], phase="EXPLORE_SUBSYSTEM",
                        directive="d" * 20_000, l3_notes=["n" * 5000] * 20, rejections=["x" * 3000] * 8,
                        recovery="y" * 5000, problem_space_block=block)
    assert brief.tokens + estimate_tokens(REASONING_SYSTEM) + 16 <= 6000 and brief.tokens <= MAX_BRIEF_TOKENS
    for k, cap in BLOCK_CAPS.items():
        assert estimate_tokens(brief.blocks[k]) <= cap + 8, k
    assert BLOCK_CAPS["E"] >= 1000 and "PROBING PROTOCOL" in brief.blocks["E"]


# T11 -------------------------------------------------------------------------------------------------------------------
def test_problem_space_resume_and_legacy():
    ctx: dict = {}
    ps = ProblemSpace(ctx, LOCK)
    ps.sync([bn("B6:pwr"), bn("B2:x")], 1)
    ps.promote("B6:pwr", limit(), cycle_id=2)
    ps.save()
    again = ProblemSpace(__import__("json").loads(__import__("json").dumps(ctx)), LOCK)          # a --resume round trip
    assert again.map == ps.map
    legacy = ProblemSpace.rebuild({}, LOCK, refutations=[SimpleNamespace(cycle_id=4, entry_blake3="9" * 64, claim_family="old",
                                                                          witness={"x": 1.0}, domain_box={"x": (0.0, 1.0)})],
                                  bottleneck_ids_by_cycle={4: "B2:x"})
    st = legacy.state("B2:x")
    assert st.evidence_quality == "LEGACY_NO_PROOF_MODE" and st.status == S.PARTIALLY_BOUNDED
    assert legacy.promote("B2:x", limit(), cycle_id=5) is False and legacy.state("B2:x").limit is None


# T12 -------------------------------------------------------------------------------------------------------------------
def test_audit_problem_space_pointers_check_is_present_and_additive():
    src = (ROOT / "service" / "readonly.py").read_text(encoding="utf-8")
    assert 'checks["problem_space_pointers"]' in src and "ps_ok = True" in src      # True when no limits are recorded
    assert 'lim["vault_run_id"] in vault_runs' in src                              # a tampered pointer fails the audit


# T13 -------------------------------------------------------------------------------------------------------------------
def test_zero_epistemic_weakening():
    ps = new_ps("B6:pwr")
    ps.promote("B6:pwr", limit(target=9e5), cycle_id=2)
    task, _ = _mixed_si_model(target=9e5)
    digest = task.task_lock_blake3
    assert task.objectives[0].target_value == 9e5 and ps.state("B6:pwr").limit.target == 9e5   # the target is never rewritten
    assert task.task_lock_blake3 == digest
    for src in (ROOT / "control" / "problem_space.py", ROOT / "control" / "limit_probe.py"):
        text = src.read_text(encoding="utf-8")
        assert "target_value =" not in text and "model_copy(update={\"target_value\"" not in text
    gate_codes = set(fh.TABLE)
    assert {"L1_UNIT_MISMATCH"} <= {c for c in gate_codes} or len(gate_codes) > 40       # no gate code was removed


# T14 -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["schemas/problem_space.py", "schemas/engine_contract.py", "control/problem_space.py",
                                  "control/failure_hints.py", "control/limit_probe.py", "composition/engine_contract_build.py",
                                  "service/engine_preflight.py"])
def test_no_exec_eval_sympify_in_new_modules(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    bad = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
           and n.func.id in {"exec", "eval", "compile", "sympify"}}
    attr = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in {"sympify", "eval", "exec"}}
    assert not bad and not attr


# Refinement 3 ----------------------------------------------------------------------------------------------------------
def test_certified_laws_limit_reopens_on_supersession():
    ps = new_ps("B6:pwr", "B5:eff")
    ps.promote("B6:pwr", limit(), cycle_id=3, dependants=["B5:eff"])
    assert ps.on_supersession(["unrelated"], cycle_id=4) == []
    assert ps.state("B6:pwr").status == S.PHYSICAL_LIMIT_CERTIFIED
    assert ps.on_supersession(["comp_b"], cycle_id=5) == ["B6:pwr"]
    st = ps.state("B6:pwr")
    assert st.status == S.PARTIALLY_BOUNDED and st.limit is None and st.superseded_limits[0].vault_run_id == "vault_run_1"
    assert ps.state("B5:eff").status == S.OPEN                         # its dependant is attackable again
    # a TASKSPEC_ONLY / 0x17 limit is permanently absorbing
    ps2 = new_ps("B3:feasible_set")
    ps2.promote("B3:feasible_set", limit(kind="INFEASIBILITY_0X17", scope="TASKSPEC_ONLY", certificate_blake3="d" * 64),
                cycle_id=2)
    assert ps2.on_supersession(["comp_a", "comp_b"], cycle_id=3) == []
    assert ps2.state("B3:feasible_set").status == S.PHYSICAL_LIMIT_CERTIFIED


# Refinement 1 ---------------------------------------------------------------------------------------------------------
def _mixed_si_model(target: float = 5.5e5):
    """Objective: output power in W (target in W); hard constraint in Pa; design variables in K and Pa (all fidelity 2).
    Unconstrained the target is reachable (max 6e5 W); the pressure cap p_out <= 1.5e5 Pa limits the power to 5e5 W."""
    from artifax_agent.composition.system_ir import build_system_ir, lock_task_spec
    from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE, FidelityTier
    from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec

    eng = synth.comp("eng", inputs={"Tg": (300.0, 600.0), "pg": (1.0e5, 2.0e5)},
                     outputs={"P_out": "(Tg - 300)*pg/100", "p_out": "pg*0.9"},
                     tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
                     units={"Tg": ("K", synth.q7("K")), "pg": ("Pa", synth.q7("Pa")), "P_out": ("W", synth.q7("W")),
                            "p_out": ("Pa", synth.q7("Pa"))})
    task = lock_task_spec(
        task_id="mixed_si", raw_goal_text="mixed SI units", physical_regime="0D", required_subsystems=("eng",),
        global_constants={},
        design_variables=(DesignVariableSpec(name="Tg", unit_expr="K", si_dim_q7=synth.q7("K"), lo=300.0, hi=600.0),
                          DesignVariableSpec(name="pg", unit_expr="Pa", si_dim_q7=synth.q7("Pa"), lo=1.0e5, hi=2.0e5)),
        objectives=(ObjectiveSpec(objective_id="pwr", metric_port="eng.P_out", direction="MAXIMIZE", unit_expr="W",
                                  target_value=target, hypervolume_ref=0.0),),
        constraints=(SystemConstraintSpec(constraint_id="p_cap", description="p", metric_port="eng.p_out", comparator="<=",
                                          threshold=1.5e5, unit_expr="Pa", si_dim_q7=synth.q7("Pa")),))
    wires = [synth.wire(DESIGN_VAR, "Tg", "eng", "Tg"), synth.wire(DESIGN_VAR, "pg", "eng", "pg"),
             synth.wire("eng", "P_out", OBJECTIVE, "pwr"), synth.wire("eng", "p_out", CONSTRAINT, "p_cap")]
    return task, build_system_ir(task, [eng], wires, snapshot_seq=0, parent_digest=None)


def test_b6_attainability_mixed_si_units():
    from artifax_agent.control.form_projection import preflight_form
    from artifax_agent.control.limit_probe import build_objective_only_form, explain_attainability

    task, ir = _mixed_si_model()
    obj = task.objectives[0]
    form, why = explain_attainability(task, ir, obj, coverage_ok=True)
    assert form is not None, why
    # one dimensionless claim: W = max((T-J)/sJ, (-slack_i)/s_i) for an objective, K / Pa / m constraints, all in unit "1"
    assert all(f["unit"] == "1" for f in form["formulas"]) and form["claim_unit"] == "1"
    assert "max(" in form["formulas"][-1]["expr"]
    assert preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None      # no E_DIMENSIONAL_MISMATCH
    # a target far beyond reach makes max(...) dominated by the objective gap: the verifier cannot identify the constraint
    # inputs, and the stronger objective-only claim is the sound fallback
    far, far_ir = _mixed_si_model(target=9e5)
    alt = build_objective_only_form(far, far_ir, far.objectives[0])
    assert alt is not None and [x["name"] for x in alt["searched"]] == ["Tg", "pg"]
    assert preflight_form(alt, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None
    # soundness gates
    assert explain_attainability(task, ir, obj, coverage_ok=False)[1] == "COVERAGE_INCOMPLETE"
    assert explain_attainability(task, None, obj, coverage_ok=True)[1] == "NO_CLOSED_MODEL"
    no_target, ir2 = _mixed_si_model(target=9e5)
    from artifax_agent.schemas.task_spec import ObjectiveSpec
    loose = ObjectiveSpec(objective_id="pwr", metric_port="eng.P_out", direction="MAXIMIZE", unit_expr="W", hypervolume_ref=0.0)
    assert explain_attainability(task, ir, loose, coverage_ok=True)[1] == "NO_LOCKED_TARGET"


# FSM wiring (no LLM, no Falsum, no simulator): B6 -> deterministic claim -> promotion -> the next ranking skips the limit --------
def _b6_fsm(tmp_path):
    from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
    from artifax_agent.storage.state_db import utc_now
    from tests.artifax.helpers import make_governor
    from tests.artifax.test_live_qa_regressions import _init_run_row

    task, ir = _mixed_si_model()
    gov = make_governor(tmp_path, run_id="r_b6")
    _init_run_row(gov, "r_b6")
    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_b6", agent=None, falsum=None)
    fsm.active_ir = lambda: ir
    fsm._coverage = lambda _ir, binary=None: None
    fsm.ctx["last_opt"] = {"hypervolume": 1.0, "pareto": [{"design": {"Tg": 550.0, "pg": 1.6e5}, "objectives": {"pwr": 4.0e5},
                                                           "slacks": {"p_cap": 5e3}, "min_margin": 1.0}]}
    fsm.ctx["cycle_id"] = 1
    fsm.record = CycleRecord(cycle_id=1, started_utc=utc_now())
    return fsm, task, ir


def _discovery(proof_mode="DUAL_MODE1_Z3_UNSAT", basis="FORMAL_DETERMINISTIC", verdict="VERIFIED_DISCOVERY"):
    from artifax_agent.schemas.falsum_envelope import FalsumVerdict, ProofMode

    return SimpleNamespace(verdict=FalsumVerdict(verdict), certification_basis=basis, proof_mode=ProofMode(proof_mode),
                           vault_run_id="vault_run_b6", vault_manifest_blake3="a" * 64)


def test_fsm_b6_probe_promotes_limit_and_next_rank_skips_it(tmp_path):
    fsm, task, ir = _b6_fsm(tmp_path)
    ranked = fsm._ranked_bottlenecks(ir)
    assert [b.bottleneck_id for b in ranked][0] == "B6:pwr" and ranked[0].intent == "CERTIFY_TARGET_ATTAINABILITY"
    prop = fsm._try_deterministic_proposal(ir, ranked)
    assert prop is not None and prop.addresses_bottleneck_id == "B6:pwr" and prop.falsum_target_id == "PARAM_SWEEP_UNIVERSAL"
    assert fsm.ctx["attainability_claim"]["target"] == 5.5e5
    fsm._attainability_outcome(_discovery(), fsm.ctx["attainability_claim"])
    st = fsm._ps().state("B6:pwr")
    assert st.status == S.PHYSICAL_LIMIT_CERTIFIED and st.limit.vault_run_id == "vault_run_b6"
    assert st.limit.proof_mode == "DUAL_MODE1_Z3_UNSAT" and st.limit.component_ids == ("eng",)
    assert all(b.bottleneck_id != "B6:pwr" for b in fsm._ranked_bottlenecks(ir))        # the limit is never re-attacked
    assert fsm.record.outcome == "TARGET_UNATTAINABLE_CERTIFIED"


@pytest.mark.parametrize("env_kwargs", [dict(proof_mode="MODE2A_REFUTATION_WITNESS"), dict(basis="ADVISORY_ONLY"),
                                        dict(proof_mode="DUAL_MODE2A_INTERVAL_WITNESS"), dict(verdict="VERIFIED_FALSIFICATION")])
def test_fsm_weak_evidence_never_promotes(tmp_path, env_kwargs):
    fsm, task, ir = _b6_fsm(tmp_path)
    fsm._ranked_bottlenecks(ir)
    fsm._attainability_outcome(_discovery(**env_kwargs), {"objective_id": "pwr", "target": 5.5e5, "model_blake3": ir.model_blake3,
                                                          "component_ids": ["eng"]})
    assert fsm._ps().state("B6:pwr").status != S.PHYSICAL_LIMIT_CERTIFIED and fsm._ps().limits_certified() == 0
    assert fsm._ps().b6_attempted("pwr", ir.model_blake3)          # an attempted model digest is never probed twice


def test_fsm_b5_ceiling_below_target_promotes_pl1(tmp_path):
    fsm, task, ir = _b6_fsm(tmp_path)
    fsm._ranked_bottlenecks(ir)
    fsm._ps().sync([bn("B5:pwr", 20.0, 5, "CERTIFY_PHYSICAL_UPPER_BOUND", objective_id="pwr")], 1)
    fsm._promote_bound_below_target(_discovery("DUAL_MODE2B_INTERVAL_BB"), {"objective_id": "pwr", "bound": 5.0e5})
    st = fsm._ps().state("B5:pwr")
    assert st.status == S.PHYSICAL_LIMIT_CERTIFIED and st.limit.kind == "CERTIFIED_BOUND_BELOW_TARGET"
    fsm2, _, _ = _b6_fsm(tmp_path / "b")
    fsm2._ranked_bottlenecks(fsm2.active_ir())
    fsm2._promote_bound_below_target(_discovery("DUAL_MODE2B_INTERVAL_BB"), {"objective_id": "pwr", "bound": 6.0e5})  # above target
    assert fsm2._ps().limits_certified() == 0


# live-run regression (L1): verifier projection codes must map to their own formulation directive ----------------------------------
@pytest.mark.parametrize("code", ["E_GAMED_CLAIM_DEMOTION", "E_NUMERIC_LITERAL_LOST", "PLANNING_VALIDATION_FAILED", "TAUTOLOGICAL_TARGET"])
def test_projection_codes_get_specific_formulation_directives(code):
    exc = SimpleNamespace(error=f"PROJECT_TARGET_FORM [{code} root[0]]", fingerprint=f"PROJECT_TARGET_FORM [{code} root[0]]",
                          step="PROJECT_TARGET_FORM", diagnostic_payload={"error_code": code}, code=code)
    h = fh.from_projection_failure(exc, cycle_id=2, bottleneck_id="B1:m")
    assert h.family == "MECHANICAL" and h.code == code and "20 symbols" not in h.directive
    inc = fh.from_outcome_code("FALSUM_INCONCLUSIVE", f"x_bound: {code}", cycle_id=2, bottleneck_id="B1:m") \
        if code in ("PLANNING_VALIDATION_FAILED", "TAUTOLOGICAL_TARGET") else None
    if inc is not None:
        assert inc.family == "MECHANICAL" and inc.code == code      # a structural rejection is friction, never a physics verdict


def test_jcs_integer_range_is_a_formulation_hint():
    h = fh.from_outcome_code("FALSUM_INPUT_REJECTED", "RFC 8785 JCS error: integer 10000000000000000 outside exact IEEE-754 safe range",
                             cycle_id=5, bottleneck_id="B1:m")
    assert h.code == "JCS_INTEGER_RANGE" and h.family == "MECHANICAL" and "scientific notation" in h.directive


def test_formal_division_refusal_is_interval_dependency_friction():
    msg = ("PROJECT_TARGET_FORM: VERIFIER DIAGNOSTIC: the verifier could not certify this form (FORMAL_EVIDENCE_UNVERIFIED: "
           "formal division requires a domain-proven nonzero denominator)")
    exc = SimpleNamespace(error=msg, fingerprint=msg, step="PROJECT_TARGET_FORM", diagnostic_payload={}, code="")
    h = fh.from_projection_failure(exc, cycle_id=1, bottleneck_id="B1:m")
    assert h.kind == FailureKind.INTERVAL_DEPENDENCY and h.family == "MECHANICAL"
    other = SimpleNamespace(error="PROJECT_TARGET_FORM: boom", fingerprint="", step="PROJECT_TARGET_FORM", diagnostic_payload={}, code="")
    assert fh.from_projection_failure(other, cycle_id=1, bottleneck_id="B1:m").code == "MODE_B_PROJECTION_FAILED"
    from artifax_agent.control.fsm import ArtifaxFSM
    memo = ArtifaxFSM._projection_failure_memo(SimpleNamespace(step="PROJECT_TARGET_FORM", fingerprint=msg, error=msg,
                                                               diagnostic_payload={}))
    assert "strictly positive terms" in memo
