"""Certification truth: a proof that rests on something the user never stated is disclosed, never called definitive; only a
design certification opens the simulator export gate; units alone never join two quantities. Zero network, zero LLM."""
from __future__ import annotations

from pathlib import Path

import pytest

from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.consistency.infeasibility import prove_infeasibility, verify_certificate
from artifax_agent.consistency.premises import analyse_premises
from artifax_agent.control.direct_definition import may_wire
from artifax_agent.control.fsm import DISPUTE_SEARCH_CYCLES, ArtifaxFSM
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.errors import DESIGN_CERTIFIED_VERDICTS, INFEASIBILITY_VERDICTS, TERMINAL_VERDICT_EXIT
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.schemas.task_spec import (DesignVariableSpec, GoverningEquationSpec, ObjectiveSpec,
                                             SystemConstraintSpec)
from tests.artifax import synth
from tests.artifax.synth import Z7, q7
from tests.artifax.test_v16_widened_recertification_and_pinned_infeasibility import _NoCallAgent, _init_ws

K7, W7 = q7("K"), q7("W")
UNITS = {"Q_in": ("W", W7), "T_H": ("K", K7), "T_C": ("K", K7), "eta": ("1", Z7), "W_net": ("W", W7)}


def _engine_task(eta_min: float = 0.47, w_min: float = 1000.0, equations=()):
    """600 K / 300 K engine. eta >= 0.47 and W_net >= 1000 W are below the Carnot ceiling of 0.5: the request is feasible."""
    return lock_task_spec(
        task_id="engine", raw_goal_text="engine between 600 K and 300 K", physical_regime="0D cycle",
        required_subsystems=("engine",), global_constants={"T_H": (600.0, "K", K7), "T_C": (300.0, "K", K7)},
        design_variables=(DesignVariableSpec(name="Q_in", unit_expr="W", si_dim_q7=W7, lo=10000.0, hi=100000.0),),
        objectives=(ObjectiveSpec(objective_id="power", metric_port="W_net", direction="MAXIMIZE", unit_expr="W",
                                  hypervolume_ref=0.0),),
        constraints=(SystemConstraintSpec(constraint_id="eta_min", description="efficiency", metric_port="eta",
                                          comparator=">=", threshold=eta_min, unit_expr="1", si_dim_q7=Z7),
                     SystemConstraintSpec(constraint_id="w_min", description="power", metric_port="W_net",
                                          comparator=">=", threshold=w_min, unit_expr="W", si_dim_q7=W7)),
        governing_equations=tuple(equations))


def _engine_ir(task, law: str, cid: str = "eta_model", seq: int = 0):
    c = synth.comp(cid, inputs={"Q_in": (10000.0, 100000.0)}, outputs={"eta": law, "W_net": "eta*Q_in"},
                   consts={"T_H": 600.0, "T_C": 300.0}, units=UNITS)
    wires = [synth.wire(DESIGN_VAR, "Q_in", cid, "Q_in"), synth.wire(cid, "W_net", OBJECTIVE, "power"),
             synth.wire(cid, "eta", CONSTRAINT, "eta_min"), synth.wire(cid, "W_net", CONSTRAINT, "w_min")]
    return synth.system(task, [c], wires, seq=seq)


INVENTED = "1 - (T_C/T_H)*(1 + Q_in/100000)"
STATED = GoverningEquationSpec(equation_id="eta_law", lhs_expr="eta", rhs_expr=INVENTED, unit_expr="1", si_dim_q7=Z7)


def _fsm(tmp_path: Path, task, sim_target_dir: Path):
    ws = tmp_path / "ws"
    db, _, gov = _init_ws(ws, task, "run_m1", BudgetLimits(max_cycles=12, max_cost_usd=1.0))
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id="run_m1", agent=_NoCallAgent(),
                     falsum=FalsumSeam(ws / ".artifax" / "falsum", budget_hook=gov), cargo_target_dir=sim_target_dir)
    return fsm, db


def _verdict(fsm) -> str | None:
    return evaluate_termination(TerminationState(task=fsm.task, closure_complete=False,
        infeasibility_certificate=fsm.ctx.get("infeasibility_cert"),
        infeasibility_assumed=tuple(fsm.ctx.get("infeasibility_assumed") or ())))[0]


def test_an_invented_law_is_named_as_an_assumed_premise():
    task = _engine_task()
    ir = _engine_ir(task, INVENTED)
    cert = prove_infeasibility(ir, task)
    assert cert is not None
    found = analyse_premises(cert, ir, task)
    assert found.invented == ("eta_model",)
    assert any(a.startswith("law eta_model: eta =") for a in found.assumed)
    cert.disclose(found.assumed)
    assert verify_certificate(cert) and cert.payload()["assumed_premises"] == list(found.assumed)


def test_a_law_the_user_stated_is_still_definitive():
    task = _engine_task(equations=(STATED,))
    ir = _engine_ir(task, INVENTED)
    cert = prove_infeasibility(ir, task)
    assert cert is not None
    assert analyse_premises(cert, ir, task).assumed == ()
    record = {"laws": [{"symbol": "eta", "source": "assumed"}]}     # the same law, chosen by the AI at lock time
    found = analyse_premises(cert, ir, task, record)
    assert found.invented == () and found.assumed and found.assumed[0].startswith("law eta = ")


def test_an_invented_law_never_becomes_a_definitive_verdict(tmp_path, sim_target_dir):
    task = _engine_task()
    fsm, db = _fsm(tmp_path, task, sim_target_dir)
    ir = _engine_ir(task, INVENTED)
    fsm.ctx["cycle_id"] = 1
    assert fsm._check_infeasibility(ir) is False                    # first sight: ask for an independent model
    assert fsm.ctx["disputed_infeasibility"]["components"] == ["eta_model"]
    assert _verdict(fsm) is None and fsm._settle_disputed(ir, final=False) is False
    fsm.ctx["cycle_id"] = 1 + DISPUTE_SEARCH_CYCLES
    assert fsm._settle_disputed(ir, final=False) is True            # search budget spent: conditional, never definitive
    assert _verdict(fsm) == "CONDITIONAL_INFEASIBILITY_CERTIFIED"
    assert fsm.ctx["infeasibility_assumed"]
    db.close()


def test_a_run_about_to_end_settles_the_dispute_as_conditional(tmp_path, sim_target_dir):
    task = _engine_task()
    fsm, db = _fsm(tmp_path, task, sim_target_dir)
    ir = _engine_ir(task, INVENTED)
    assert fsm._check_infeasibility(ir) is False
    assert fsm._settle_disputed(ir, final=True) is True
    assert _verdict(fsm) == "CONDITIONAL_INFEASIBILITY_CERTIFIED"
    db.close()


def test_a_replacement_model_that_is_feasible_dissolves_the_dispute(tmp_path, sim_target_dir):
    task = _engine_task()
    fsm, db = _fsm(tmp_path, task, sim_target_dir)
    assert fsm._check_infeasibility(_engine_ir(task, INVENTED)) is False
    better = _engine_ir(task, "1 - T_C/T_H - 0.02", cid="carnot_model", seq=1)
    assert fsm._check_infeasibility(better) is False
    assert fsm._settle_disputed(better, final=True) is False
    assert "disputed_infeasibility" not in fsm.ctx and _verdict(fsm) is None
    db.close()


def test_only_exit_zero_verdicts_certify_a_design():
    assert DESIGN_CERTIFIED_VERDICTS == {"GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED",
                                         "FRONTIER_EXHAUSTED_CERTIFIED"}
    assert not DESIGN_CERTIFIED_VERDICTS & INFEASIBILITY_VERDICTS
    assert {TERMINAL_VERDICT_EXIT[v] for v in INFEASIBILITY_VERDICTS} == {2}


def _exchanger_task():
    return lock_task_spec(
        task_id="exchanger", raw_goal_text="x", physical_regime="0D", required_subsystems=("hx",),
        global_constants={"cp": (4180.0, "J/(kg*K)", q7("J/(kg*K)"))},
        design_variables=(DesignVariableSpec(name="D_i", unit_expr="m", si_dim_q7=q7("m"), lo=0.01, hi=0.03),),
        objectives=(ObjectiveSpec(objective_id="pump", metric_port="P_pump", direction="MINIMIZE", unit_expr="W",
                                  hypervolume_ref=1000.0, definition_expr="2*D_i*1000"),),
        constraints=(SystemConstraintSpec(constraint_id="duty", description="duty", metric_port="Q_dot",
                                          comparator=">=", threshold=1000.0, unit_expr="W", si_dim_q7=W7),))


@pytest.mark.parametrize("source,port,allowed", [
    ("P_pump", "Q", False), ("P_pump", "Q_dot", False), ("P_pump", "P_in", False), ("Q_dot", "P_pump", False),
    ("P_pump", "P_pump", True), ("Q_dot", "Q", True), ("Q", "Q_dot", True), ("D_i", "D", True),
    ("dT_lm", "LMTD", True),
])
def test_units_alone_never_join_two_quantities(source, port, allowed):
    assert may_wire(_exchanger_task(), source, port) is allowed
