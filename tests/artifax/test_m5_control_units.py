"""M5 unit tests: fixed-token Cycle Brief, refutation-ledger anti-loop guards, termination predicate order."""
from __future__ import annotations

import pytest

from artifax_agent.control.bottleneck import Bottleneck
from artifax_agent.control.cycle_brief import BLOCK_CAPS, MAX_BRIEF_TOKENS, build_brief, estimate_tokens
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.governance.refutation_ledger import RefutationLedger, claim_family, proposal_fingerprint
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import HypothesisProposal
from artifax_agent.storage.state_db import StateDB
from tests.artifax.campaign import sweep
from tests.artifax.synth import task as synth_task

TASK = synth_task({"x": (0.0, 1.0)}, {"obj": ("y", "MAXIMIZE", 0.0)}, {"cap": ("y", "<=", 0.9)})
FORM = sweep("c", [("k", "1", "2")], [("phi", "1", "0.55", "0.8")], [("T4", "1", "k*phi")], [("T4", "<=", "1.2")], "1")


def _prop(form=FORM, cid="comb"):
    return HypothesisProposal(target_subsystem="combustor", candidate_component_id=cid,
                              hypothesis_intent="NEW_SUBSYSTEM_MODEL", falsum_mode="MODE_B_STRUCTURED",
                              falsum_target_id="PARAM_SWEEP_UNIVERSAL", structured_target_form=form,
                              addresses_bottleneck_id="B1:obj", engineering_rationale="r")


def test_brief_is_capped_and_pins_the_locked_spine_verbatim():
    huge = [Bottleneck(f"B1:m{i}", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "x" * 400, {}) for i in range(200)]
    brief = build_brief(TASK, None, front=[], bottlenecks=huge, refutations=[], phase="EXPLORE_SUBSYSTEM",
                        directive="d" * 20_000, l3_notes=["n" * 5000] * 20)
    assert brief.tokens <= MAX_BRIEF_TOKENS
    for k, cap in BLOCK_CAPS.items():
        assert estimate_tokens(brief.blocks[k]) <= cap + 8, k
    assert "cap" in brief.blocks["A"] and "y <= 0.9" in brief.blocks["A"]  # hard constraint pinned verbatim
    assert '"properties"' not in brief.text  # no schema ever reaches the reasoning tier


def test_oversized_pinned_spine_fails_closed():
    big = synth_task({f"x{i}": (0.0, 1.0) for i in range(400)}, {"obj": ("y", "MAXIMIZE", 0.0)})
    with pytest.raises(ConfigError) as err:
        build_brief(big, None, front=[], bottlenecks=[], refutations=[], phase="p", directive="d")
    assert err.value.code == "PINNED_SPINE_OVER_CAP"


def test_refutation_ledger_blocks_duplicates_and_witness_boxes(tmp_path):
    db = StateDB(tmp_path / "s.sqlite")
    led = RefutationLedger(db, "r")
    p = _prop()
    fp = proposal_fingerprint(p)
    assert led.screen(p, [fp]).code == "DUPLICATE_PROPOSAL_FINGERPRINT"
    # a cosmetically different id or rationale does not dodge the structural fingerprint
    assert proposal_fingerprint(_prop(cid="comb_b")) == fp or led.screen(_prop(cid="comb_b"), [fp]) is not None
    led.record(cycle_id=1, vault_run_id="v1", vault_manifest_hash="m" * 64, subsystem_tag="combustor",
               claim_expression="T4 <= 1.2", family=claim_family("combustor", FORM), witness={"phi": 0.7, "T4": 1.4},
               mus_core=(), domain_box={"phi": (0.55, 0.8)}, proposal_fp=fp)
    assert led.verify()
    # same law family on a box that still contains the certified counterexample -> blocked
    widened = sweep("c", [("k", "1", "2")], [("phi", "1", "0.5", "0.9")], [("T4", "1", "k*phi")], [("T4", "<=", "1.2")], "1")
    blocked = led.screen(_prop(widened), [])
    assert blocked is not None and blocked.code == "BLOCKED_BY_REFUTATION_WITNESS"
    # shrinking the box below the witness is a genuinely new claim
    shrunk = sweep("c", [("k", "1", "2")], [("phi", "1", "0.3", "0.6")], [("T4", "1", "k*phi")], [("T4", "<=", "1.2")], "1")
    assert led.screen(_prop(shrunk), []) is None
    # tampering with a stored entry breaks its 0x15 seal
    with db.begin_immediate() as cur:
        cur.execute("UPDATE refutations SET claim_expression='T4 <= 9'")
    assert not led.verify()


def _state(**kw):
    base = dict(task=TASK, closure_complete=True, front=[{"objectives": {"obj": 0.5}}], dominating_alerts=0,
                unresolved_contradictions=0, tier4_pending=False, certified_bounds={}, hv_history=[],
                infeasibility_certificate=None, no_progress_streak=0, duplicate_cycles=[], current_cycle=4)
    base.update(kw)
    return TerminationState(**base)


def test_termination_predicates_and_priority():
    assert evaluate_termination(_state())[0] is None
    assert evaluate_termination(_state(certified_bounds={"obj": 0.505}))[0] == "PARETO_CONVERGED_CERTIFIED"
    assert evaluate_termination(_state(certified_bounds={"obj": 0.6}))[0] is None  # gap 16.7 % > 2 %
    assert evaluate_termination(_state(certified_bounds={"obj": 0.49}))[0] is None  # inconsistent bound never certifies
    assert evaluate_termination(_state(hv_history=[0.5, 0.501, 0.5012]))[0] == "PARETO_CONVERGED_CERTIFIED"
    assert evaluate_termination(_state(hv_history=[0.5, 0.501, 0.5012], tier4_pending=True))[0] is None
    assert evaluate_termination(_state(certified_bounds={"obj": 0.505}, dominating_alerts=1))[0] is None
    assert evaluate_termination(_state(no_progress_streak=5))[0] == "STALLED_CIRCUIT_BREAKER"
    assert evaluate_termination(_state(duplicate_cycles=[2, 3, 4]))[0] == "STALLED_CIRCUIT_BREAKER"
    # the infeasibility certificate outranks everything
    assert evaluate_termination(_state(infeasibility_certificate="c" * 64, certified_bounds={"obj": 0.505}))[0] \
        == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
