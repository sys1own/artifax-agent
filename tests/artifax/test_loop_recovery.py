"""Loop detector and multi-rung progress-recovery controller (offline, zero tokens, zero verifier work)."""
from __future__ import annotations

import pytest

from artifax_agent.control.bottleneck import Bottleneck
from artifax_agent.control.cycle_brief import MAX_BRIEF_TOKENS
from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
from artifax_agent.control.loop_recovery import INFEASIBILITY_INTENT, LoopController, RecoveryPlan, halt_reason
from artifax_agent.storage.state_db import utc_now
from tests.artifax.test_p3_plateau_and_state_events import _closed_fsm

L1 = "REJECTED_L1_UNBOUND_PINNED_PARAMETER"
SYMS = {"constants": ["T0=216.65 K"], "design_variables": ["x"], "outputs": ["plant.s_out"]}


def rec(c: LoopController, cycle: int, bn: str, outcome: str, *, progress: bool = False, detail: str = "", key=(1, 0),
        open_=("B1_a", "B1_b")):
    return c.record(cycle=cycle, bottleneck_id=bn, action="NEW_SUBSYSTEM_MODEL", mode="MODE_B_STRUCTURED", outcome=outcome,
                    detail=detail, progress=progress, graph_key=key, open_bottlenecks=list(open_))


# ------------------------------------------------------------------------------------------------ rung 1
def test_gate_rejection_gets_an_exact_symbol_remediation_for_the_very_next_cycle():
    c = LoopController()
    sig, plan = rec(c, 1, "B1_a", L1, detail=f"{L1} symbols: wall.T_w wall.T_w = 500 K is pinned")
    assert sig is not None and sig.kind == "GATE_REJECTION" and plan.rung == 1 and plan.pivot == "REMEDIATE"
    text = c.render(plan, bound_symbols=SYMS)
    assert "wall.T_w" in text and "DO NOT REPEAT" in text and "T0=216.65 K" in text and "plant.s_out" in text
    assert c.plan == plan                       # steers exactly the next cycle ...
    rec(c, 2, "B1_a", "COMMITTED", progress=True)
    assert c.plan is None                       # ... and is consumed by a progress cycle


def test_the_same_failure_class_twice_inside_the_window_escalates_even_with_a_progress_cycle_between():
    """The observed run: L1 reject, infeasibility detour, commit, L1 reject again (cycle 4 repeated cycle 1)."""
    c = LoopController()
    rec(c, 1, "B1_a", L1, detail="p1")
    rec(c, 2, "B1_a", "INFEASIBILITY_NOT_PROVEN")
    rec(c, 3, "B1_a", "COMMITTED", progress=True)
    sig, plan = rec(c, 4, "B1_a", L1, detail="p1")
    assert sig.kind == "FAILURE_CLASS" and sig.cycles == (1, 4)
    assert plan.rung >= 2 and plan.pivot in ("DECOMPOSE", "REMEDIATE")


# ------------------------------------------------------------------------------------------------ rung 2
def test_unproven_infeasibility_enters_cooldown_until_the_constraint_graph_changes():
    c = LoopController()
    assert c.infeasibility_allowed(has_constraints=True, evidence=True, graph_key=(1, 0))[0]
    sig, plan = rec(c, 2, "B1_a", "INFEASIBILITY_NOT_PROVEN", key=(1, 0))
    assert sig.kind == "SPURIOUS_INFEASIBILITY" and plan.pivot == "COOLDOWN_INFEASIBILITY" and plan.rung == 2
    ok, why = c.infeasibility_allowed(has_constraints=True, evidence=True, graph_key=(1, 0))
    assert not ok and "constraint graph" in why
    assert c.infeasibility_allowed(has_constraints=True, evidence=True, graph_key=(2, 0))[0]      # a new component lifts it
    assert c.infeasibility_allowed(has_constraints=True, evidence=True, graph_key=(1, 1))[0]      # so does a refutation
    assert not c.infeasibility_allowed(has_constraints=False, evidence=True, graph_key=(9, 9))[0]  # nothing can conflict
    assert not c.infeasibility_allowed(has_constraints=True, evidence=False, graph_key=(9, 9))[0]  # no evidence of conflict
    text = c.render(plan, bound_symbols=SYMS)
    assert "cooldown" in text and "DO NOT choose" in text and "NEW_SUBSYSTEM_MODEL" in text


def test_a_cooled_down_infeasibility_bottleneck_is_relabelled_constructive():
    c = LoopController()
    b3 = Bottleneck("B3:feasible_set", 3, 70.0, INFEASIBILITY_INTENT, "certified feasible set is empty")
    b1 = Bottleneck("B1:m", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "open")
    out = c.adjust([b1, b3], cycle=2, infeasibility_ok=False)
    assert [b.intent for b in out] == ["NEW_SUBSYSTEM_MODEL", "NEW_SUBSYSTEM_MODEL"]
    assert c.adjust([b1, b3], cycle=2, infeasibility_ok=True)[1].intent == INFEASIBILITY_INTENT


# ------------------------------------------------------------------------------------------------ rung 3
def test_a_stalled_bottleneck_rotates_to_a_sibling_then_returns():
    c = LoopController()
    a = Bottleneck("B1_a", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "a")
    b = Bottleneck("B1_b", 1, 90.0, "NEW_SUBSYSTEM_MODEL", "b")
    s1, p1 = rec(c, 1, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    assert s1 is None
    s2, p2 = rec(c, 2, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    assert p2.rung == 1
    s3, p3 = rec(c, 3, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    assert p3.rung == 2
    s4, p4 = rec(c, 4, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    assert p4.rung == 3 and p4.pivot == "ROTATE" and p4.focus_bottleneck_id == "B1_b"
    assert [x.bottleneck_id for x in c.adjust([a, b], cycle=5, infeasibility_ok=True)] == ["B1_b", "B1_a"]
    assert "B1_b" in c.render(p4, bound_symbols=SYMS)
    rec(c, 5, "B1_b", "COMMITTED", progress=True, open_=("B1_a",))     # the sibling commits real progress
    # still deprioritised for a bounded number of cycles, then back in score order
    assert [x.bottleneck_id for x in c.adjust([a, b], cycle=6, infeasibility_ok=True)] == ["B1_b", "B1_a"]
    assert [x.bottleneck_id for x in c.adjust([a, b], cycle=9, infeasibility_ok=True)] == ["B1_a", "B1_b"]


# ------------------------------------------------------------------------------------------------ rung 4
def test_unrecoverable_dead_end_halts_cleanly_in_bounded_cycles_with_an_accurate_reason():
    c = LoopController()
    rungs = []
    for cyc in range(1, 12):
        _s, plan = rec(c, cyc, "B1_a", "FALSUM_VERIFIED_FALSIFICATION" if False else "FALSUM_INCONCLUSIVE_UNVERIFIED",
                       open_=("B1_a",))
        if plan is not None:
            rungs.append(plan.rung)
        if c.halt:
            break
    assert c.halt and cyc <= 6, (cyc, rungs)
    assert rungs[-1] == 4 and "physics stagnation" in c.halt


def test_projection_exhaustion_is_reported_as_such_not_as_physics():
    c = LoopController()
    for cyc in range(1, 8):
        rec(c, cyc, "B1_a", "PROPOSAL_UNTRANSLATABLE", open_=("B1_a",))
        if c.halt:
            break
    assert c.halt and "schema/projection exhaustion" in c.halt and "not a physics dead end" in c.halt


def test_progress_resets_the_escalation_of_its_own_bottleneck():
    c = LoopController()
    rec(c, 1, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    rec(c, 2, "B1_a", "FALSUM_INCONCLUSIVE_UNVERIFIED")
    rec(c, 3, "B1_a", "COMMITTED", progress=True)
    rec(c, 4, "B1_a", "FALSUM_CYCLE_TOKEN_CAP")
    _s, plan = rec(c, 5, "B1_a", "FALSUM_CYCLE_TOKEN_CAP")      # a different class after real progress starts at rung 1
    assert plan.rung == 1 and not c.halt


@pytest.mark.parametrize(("rung", "pivot"), [(1, "REMEDIATE"), (2, "DECOMPOSE")])
def test_mode_a_token_cap_recovery_rungs_direct_to_mode_b(rung, pivot):
    plan = RecoveryPlan(rung=rung, pivot=pivot, bottleneck_id="B1_a", focus_bottleneck_id=None,
                        failure_class="FALSUM_CYCLE_TOKEN_CAP", detail="tokens_per_falsum_run",
                        created_cycle=3)
    text = LoopController.render(plan, bound_symbols=SYMS)
    assert "DO NOT choose MODE_A_NL" in text and "MODE_B_STRUCTURED" in text
    assert "Valid bound symbols" in text
    if pivot == "DECOMPOSE":
        assert "ONE simpler intermediate quantity" in text


def test_halt_reason_distinguishes_verification_stalls_from_physics_stagnation():
    projection_mix = [{"progress": False, "outcome": "FALSUM_CYCLE_TOKEN_CAP"},
                      {"progress": False, "outcome": "PROPOSAL_UNTRANSLATABLE"}]
    assert "verification/projection stall" in halt_reason(projection_mix, [])
    physics_mix = projection_mix + [{"progress": False, "outcome": "FALSUM_INCONCLUSIVE_UNVERIFIED"}]
    assert "physics stagnation" in halt_reason(physics_mix, [])


def test_fsm_preserves_verification_stall_reason_for_terminal_consumers(tmp_path):
    from artifax_agent.control.bottleneck import Bottleneck
    from tests.artifax.test_p3_plateau_and_state_events import _closed_fsm

    fsm = _closed_fsm(tmp_path)
    fsm.ctx["last_opt"] = None
    bn = Bottleneck("B1:stress", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "stress", {})
    fsm._bottlenecks = lambda _ir: [bn]
    outcomes = ("FALSUM_CYCLE_TOKEN_CAP", "PROPOSAL_UNTRANSLATABLE") * 5
    for cycle, outcome in enumerate(outcomes, start=1):
        verdict = _end_cycle(fsm, cycle, outcome, bn=bn.bottleneck_id)
        if verdict != "DIAGNOSE_SIM_BOTTLENECK":
            break
    assert verdict == "STALLED_CIRCUIT_BREAKER"
    assert "verification/projection stall" in fsm.ctx["terminal_reason"]


# ------------------------------------------------------------------------------------------------ FSM wiring
def _end_cycle(fsm, cycle, outcome, *, bn="B1:settle", progress=False, symbols=(), detail=""):
    fsm.ctx.update(cycle_id=cycle, cycle_progress=progress)
    fsm.record = CycleRecord(cycle_id=cycle, started_utc=utc_now(), outcome=outcome, top_bottleneck=bn)
    if outcome.startswith("REJECTED_") or outcome.endswith("NOT_PROVEN"):
        fsm._remember(outcome, detail, symbols=symbols)
    return fsm._evaluate()


def test_fsm_injects_the_exact_unbound_symbol_into_the_next_cycles_brief_within_the_token_cap(tmp_path):
    fsm = _closed_fsm(tmp_path)
    _end_cycle(fsm, 1, L1, symbols=("wall.T_w",), detail="wall.T_w = 500 K is pinned inside the component")
    events = []
    ir = fsm.active_ir()
    brief = fsm._brief(ir, [Bottleneck("B1:settle", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "x", {})], "EXPLORE_SUBSYSTEM", "dir")
    assert "RECOVERY DIRECTIVE (rung 1/4" in brief.blocks["C"] and "wall.T_w" in brief.blocks["C"]
    assert "DO NOT REPEAT" in brief.blocks["C"] and brief.tokens <= MAX_BRIEF_TOKENS
    assert fsm.ctx["last_failure"]["symbols"] == ["wall.T_w"] and fsm.ctx["last_failure"]["code"] == L1
    assert events == []


def test_fsm_suppresses_a_spurious_infeasibility_detour_and_pivots_constructive(tmp_path):
    fsm = _closed_fsm(tmp_path)
    ir = fsm.active_ir()
    b1 = Bottleneck("B1:settle", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "x", {})
    validate = fsm._validate_proposal(ir, [b1])

    class P:  # the engineer proposes the detour on an open B1 task: no empty feasible set, no refutation
        addresses_bottleneck_id = "B1:settle"
        hypothesis_intent = INFEASIBILITY_INTENT
        shbt_law_id = None

    class P3(P):
        addresses_bottleneck_id = "B3:feasible_set"

    msg = validate(P())
    assert msg and "not available now" in msg and "no empty feasible set" in msg
    # the unproven attempt (evidence present via an empty-feasible-set B3) puts the detour on cooldown
    b3 = Bottleneck("B3:feasible_set", 3, 70.0, INFEASIBILITY_INTENT, "empty")
    assert fsm._validate_proposal(ir, [b3])(P3()) is None
    _end_cycle(fsm, 1, "INFEASIBILITY_NOT_PROVEN", bn="B3:feasible_set")
    assert fsm.loop.plan.pivot == "COOLDOWN_INFEASIBILITY"
    assert "constraint graph" in fsm._validate_proposal(ir, [b3])(P3())
    relabelled = fsm.loop.adjust([b3], cycle=2, infeasibility_ok=fsm._infeasibility_gate(ir, [b3])[0])
    assert relabelled[0].intent == "NEW_SUBSYSTEM_MODEL"


def test_fsm_fails_closed_through_the_circuit_breaker_with_the_loop_reason(tmp_path):
    fsm = _closed_fsm(tmp_path)
    fsm.ctx["last_opt"] = None      # no certified front: a closed but unconverged model, so only the stall logic can end it
    verdict = None
    for cyc in range(1, 8):
        verdict = _end_cycle(fsm, cyc, "FALSUM_INCONCLUSIVE_UNVERIFIED", bn="B1:settle")
        if verdict != "DIAGNOSE_SIM_BOTTLENECK":
            break
    assert verdict == "STALLED_CIRCUIT_BREAKER" and cyc <= 5
    assert "stagnation" in fsm.ctx["terminal_reason"] or "consecutive cycles" in fsm.ctx["terminal_reason"]


def test_fsm_rotates_to_other_open_work_before_stopping_and_returns_after_progress(tmp_path, monkeypatch):
    fsm = _closed_fsm(tmp_path)
    fsm.ctx["last_opt"] = None
    a = Bottleneck("B1_a", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "a")
    b = Bottleneck("B1_b", 1, 90.0, "NEW_SUBSYSTEM_MODEL", "b")
    ranked = [a, b]
    monkeypatch.setattr(fsm, "_ranked_bottlenecks", lambda ir: ranked)
    monkeypatch.setattr(fsm, "_bottlenecks", lambda ir: ArtifaxFSM._bottlenecks(fsm, ir))
    for cycle in range(1, 5):
        assert _end_cycle(fsm, cycle, "FALSUM_INCONCLUSIVE_UNVERIFIED", bn=a.bottleneck_id) == "DIAGNOSE_SIM_BOTTLENECK"
    assert fsm.loop.plan.focus_bottleneck_id == b.bottleneck_id
    fsm.ctx["cycle_id"] = 5
    assert fsm._bottlenecks(fsm.active_ir())[0] == b
    assert "B1_b" in fsm._recovery_block(fsm.active_ir())

    previous = {"open": ["b"], "best": {}}
    monkeypatch.setattr(fsm, "_progress_snapshot", lambda ir: {"open": [], "best": {"mass": -1}})
    fsm.ctx["progress_before"] = previous
    ranked.remove(b)
    assert _end_cycle(fsm, 5, "COMMITTED", bn=b.bottleneck_id, progress=True) == "DIAGNOSE_SIM_BOTTLENECK"
    assert fsm.loop.history[-1]["model_progress_delta"] == {"closed": ["b"], "objectives": ["mass"]}
    fsm.ctx["cycle_id"] = 6
    assert fsm._bottlenecks(fsm.active_ir())[0] == a


def test_a_converging_closed_model_is_never_treated_as_a_loop(tmp_path):
    fsm = _closed_fsm(tmp_path)
    _end_cycle(fsm, 1, "NO_BOTTLENECK")
    _end_cycle(fsm, 2, "NO_BOTTLENECK")
    assert fsm.loop.history == [] and fsm.loop.plan is None
