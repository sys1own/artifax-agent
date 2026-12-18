"""Plateau accounting: a PROPOSAL_UNTRANSLATABLE cycle reached neither Falsum nor the simulator, so it is not an
observation of the hypervolume plateau; and every cycle announces EVALUATE_TERMINATION exactly once."""
from __future__ import annotations

import json
import re

import pytest

from artifax_agent import cli
from artifax_agent.control.fsm import ArtifaxFSM, CycleRecord
from artifax_agent.storage.state_db import utc_now
from tests.artifax import synth
from tests.artifax.campaign import ScriptedLLM, setup_campaign
from tests.artifax.helpers import make_governor
from tests.artifax.test_e2e_ramjet import DRAFT, GOAL, SCRIPT
from tests.artifax.test_live_qa_regressions import _init_run_row



class GarbageAfterScript(ScriptedLLM):
    """Serves the scripted proposals, then a translator that never produces a valid HypothesisProposal."""

    def __call__(self, body):
        if body["model"] != "mock-pro":
            user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
            if re.search(r"TARGET SCHEMA HypothesisProposal", user) and not self.script:
                self.steps.append("HypothesisProposal")
                return json.dumps({"nonsense": 1})
        return super().__call__(body)


def _events(ws):
    return [json.loads(ln) for ln in (ws / ".artifax" / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln]


@pytest.mark.cargo
@pytest.mark.xdist_group(name="e2e_ramjet")
def test_untranslatable_cycles_still_hit_the_caps_and_evaluate_is_announced_once(
        tmp_path, monkeypatch, capsys, sim_target_dir):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, SCRIPT[:4], DRAFT)  # inlet, rayleigh(refuted), combustor, perf
    mock.responder = llm = GarbageAfterScript(SCRIPT[:4], DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", GOAL, "--max-cycles", "6", "--max-cost-usd", "0.50",
                     "--cargo-target-dir", str(sim_target_dir)])
    summary = json.loads(capsys.readouterr().out)
    assert code in (3, 4), summary  # the cycle cap / stall breaker still ends a run that can no longer translate
    assert summary["verdict"] in ("BUDGET_EXHAUSTED_CHECKPOINTED", "STALLED_CIRCUIT_BREAKER"), summary
    assert "plateau" not in json.dumps(summary).lower()

    assert cli.main(["status", "-w", str(ws)]) == 0
    st = json.loads(capsys.readouterr().out)
    outcomes = {c["cycle_id"]: c["outcome"] for c in st["cycles"]}
    untranslatable = [c for c, o in outcomes.items() if o == "PROPOSAL_UNTRANSLATABLE"]
    assert len(untranslatable) >= 2, outcomes

    states = [(e["cycle"], e["state"]) for e in _events(ws) if e["kind"] == "STATE"]
    for cycle in outcomes:
        assert states.count((cycle, "EVALUATE_TERMINATION")) == 1, (cycle, states)


def _closed_fsm(tmp_path):
    """An FSM over a fully closed model whose optimizer reports a constant hypervolume (no verifier or LLM involved)."""
    ir = synth.coupled_system()
    task = synth.task({"x": (0.0, 2.0)}, {"settle": ("plant.s_out", "MAXIMIZE", 0.0)}, {"q_cap": ("dae_ode.q_out", "<=", 8.0)})
    gov = make_governor(tmp_path, run_id="r_plateau")
    _init_run_row(gov, "r_plateau")
    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_plateau", agent=None, falsum=None)
    fsm.active_ir = lambda: ir
    fsm._bottlenecks = lambda _ir: []  # isolate the termination accounting from bottleneck ranking
    fsm.ctx["last_opt"] = {"hypervolume": 2.5, "pareto": [{"objectives": {"settle": 3.0}, "slacks": {}, "min_margin": 1.0}]}
    return fsm


def _evaluate_cycle(fsm, cycle, outcome):
    fsm.ctx.update(cycle_id=cycle, cycle_progress=False)
    fsm.record = CycleRecord(cycle_id=cycle, started_utc=utc_now(), outcome=outcome)
    return fsm._evaluate()


def test_untranslatable_cycles_do_not_count_as_hypervolume_plateau_observations(tmp_path):
    fsm = _closed_fsm(tmp_path)
    assert _evaluate_cycle(fsm, 1, "COMMITTED") == "DIAGNOSE_SIM_BOTTLENECK"
    assert _evaluate_cycle(fsm, 2, "PROPOSAL_UNTRANSLATABLE") == "DIAGNOSE_SIM_BOTTLENECK"
    assert _evaluate_cycle(fsm, 3, "PROPOSAL_UNTRANSLATABLE") == "DIAGNOSE_SIM_BOTTLENECK"  # v1.3: PARETO_CONVERGED here
    assert fsm.ctx["hv_history"] == [2.5] and fsm.ctx["untranslatable_cycles"] == 2
    assert fsm.ctx["no_progress"] == 3  # still zero-progress cycles for the stall breaker


def test_evaluated_cycles_still_converge_on_a_real_hypervolume_plateau(tmp_path):
    fsm = _closed_fsm(tmp_path)
    assert _evaluate_cycle(fsm, 1, "COMMITTED") == "DIAGNOSE_SIM_BOTTLENECK"
    assert _evaluate_cycle(fsm, 2, "REFUTATION_RECORDED") == "DIAGNOSE_SIM_BOTTLENECK"
    assert _evaluate_cycle(fsm, 3, "REFUTATION_RECORDED") == "PARETO_CONVERGED_CERTIFIED"
    assert "hypervolume plateau over 3 cycles" in fsm.ctx["terminal_reason"]
