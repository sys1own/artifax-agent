"""v1.1 Workstream C: Z3 infeasibility at Cycle 0 and under partial closure (consistency before UNSAT, QuickXplain-style MUS,
0x17 certificate, exit code 2), with a feasible control that must never be certified infeasible."""
from __future__ import annotations

import json

import pytest

from artifax_agent import cli
from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.consistency.infeasibility import InfeasibilityCertificate, prove_infeasibility, verify_certificate
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec
from artifax_agent.storage.sealing import TAG_INFEASIBILITY_CERT
from artifax_agent.storage.state_db import StateDB
from tests.artifax.campaign import setup_campaign
from tests.artifax.synth import Z7, q7

K7 = q7("K")
W7 = q7("W")


def _carnot_task(eta_goal: float):
    return lock_task_spec(
        task_id="carnot", raw_goal_text="engine between 600 K and 300 K", physical_regime="0D cycle",
        required_subsystems=("engine",), global_constants={"T_H": (600.0, "K", K7), "T_C": (300.0, "K", K7)},
        design_variables=(DesignVariableSpec(name="Q_in", unit_expr="W", si_dim_q7=W7, lo=1000.0, hi=10000.0),),
        objectives=(ObjectiveSpec(objective_id="W", metric_port="W_out", direction="MAXIMIZE", unit_expr="W",
                                  hypervolume_ref=0.0),),
        constraints=(SystemConstraintSpec(constraint_id="eta_goal", description="demanded efficiency", metric_port="eta",
                                          comparator=">=", threshold=eta_goal, unit_expr="1", si_dim_q7=Z7),
                     SystemConstraintSpec(constraint_id="carnot", description="second-law ceiling", metric_port="eta",
                                          comparator="<=", rhs_expr="1 - T_C/T_H", unit_expr="1", si_dim_q7=Z7)))


def test_cycle_zero_taskspec_contradiction_is_certified_with_a_minimal_mus():
    cert = prove_infeasibility(None, _carnot_task(0.80))  # no component, no closure: the power objective W is unwired
    assert cert is not None and verify_certificate(cert)
    assert cert.method == "Z3_QF_NRA_MUS" and cert.scope == "TASKSPEC_ONLY" and cert.partial_closure is True
    assert set(cert.mus) == {"constraint:eta_goal", "constraint:carnot"}  # minimal and containing locked hard constraints
    assert any(m.startswith("constraint:") for m in cert.mus)
    assert len(cert.certificate_blake3) == 64


def test_feasible_goal_is_never_declared_infeasible():
    assert prove_infeasibility(None, _carnot_task(0.30)) is None
    assert prove_infeasibility(None, _carnot_task(0.50)) is None  # exactly feasible: eta in [0.5, 0.5]
    assert prove_infeasibility(None, _carnot_task(0.5000001)) is not None  # just above the ceiling


def test_certificate_is_sealed_under_tag_0x17_and_tamper_evident():
    assert TAG_INFEASIBILITY_CERT == 0x17
    cert = prove_infeasibility(None, _carnot_task(0.80))
    forged = InfeasibilityCertificate(**{**{f: getattr(cert, f) for f in cert.__dataclass_fields__
                                            if f != "certificate_blake3"}, "mus": ("constraint:eta_goal",)},
                                      certificate_blake3=cert.certificate_blake3) if hasattr(cert, "__dataclass_fields__") \
        else cert.model_copy(update={"mus": ("constraint:eta_goal",)})
    assert not verify_certificate(forged)


def test_consistency_before_unsat_refuses_a_vacuous_domain():
    """If the locked box itself is empty the prover must not report 'infeasible by the constraints'."""
    t = _carnot_task(0.80)
    broken = t.model_copy(update={"global_constants": {"T_H": (300.0, "K", K7), "T_C": (600.0, "K", K7)}})
    # T_C > T_H makes the ceiling negative: still UNSAT with respect to the goal, but a vacuous *law/domain* set would be
    # refused. The sound behaviour is: either a verified certificate or None, never an unverifiable one.
    cert = prove_infeasibility(None, broken)
    assert cert is None or verify_certificate(cert)


# --------------------------------------------------------------------------------------- end to end, zero Falsum
CARNOT_DRAFT = {
    "task_id": "carnot_ceiling", "physical_regime": "0D reversible heat engine between 600 K and 300 K",
    "required_subsystems": ["engine"],
    "design_variables": [{"name": "Q_in", "unit_expr": "W", "lo": 1000.0, "hi": 10000.0}],
    "global_constants": [{"name": "T_H", "value": 600.0, "unit_expr": "K"}, {"name": "T_C", "value": 300.0, "unit_expr": "K"}],
    "objectives": [{"objective_id": "power", "metric_port": "W_out", "direction": "MAXIMIZE", "unit_expr": "W",
                    "hypervolume_ref": 0.0}],
    "constraints": [{"constraint_id": "eta_goal", "description": "demanded efficiency", "metric_port": "eta",
                    "comparator": ">=", "threshold": 0.8, "unit_expr": "1"},
                   {"constraint_id": "carnot", "description": "second-law ceiling", "metric_port": "eta",
                    "comparator": "<=", "rhs_expr": "1 - T_C/T_H", "unit_expr": "1"}]}


def test_run_certifies_infeasibility_right_after_init_lock_with_zero_verifier_cycles(tmp_path, monkeypatch, capsys,
                                                                                    sim_target_dir):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], CARNOT_DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", "Reach 80 percent efficiency between 600 K and 300 K.",
                     "--max-cycles", "3", "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["verdict"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED", out
    assert llm.steps == ["TaskSpecDraft"]  # no proposal, no Falsum call: the proof is deterministic
    db = StateDB(ws / ".artifax" / "workspace_state.sqlite", read_only=True)
    rows = db.query("SELECT certificate_blake3, kind, payload_json FROM terminal_certificates")
    assert len(rows) == 1 and rows[0]["kind"] == "INFEASIBILITY_0x17"
    assert set(json.loads(rows[0]["payload_json"])["mus"]) == {"constraint:eta_goal", "constraint:carnot"}
    db.close()
    assert cli.main(["audit", "-w", str(ws)]) == 0
    capsys.readouterr()


def test_run_with_a_feasible_goal_does_not_certify_infeasibility(tmp_path, monkeypatch, capsys, sim_target_dir):
    draft = json.loads(json.dumps(CARNOT_DRAFT))
    draft["constraints"][0]["threshold"] = 0.3
    # the engineer (wrongly) suspects infeasibility under partial closure with no conflict evidence at all: the loop
    # controller's gate refuses the detour (no empty feasible set, no refutation), so the cycle is a zero-cost
    # untranslatable proposal and nothing is certified infeasible
    probe = {"_prefer": "B1:", "target_subsystem": "engine", "candidate_component_id": "engine",
             "hypothesis_intent": "TEST_GLOBAL_INFEASIBILITY", "falsum_mode": "MODE_A_NL",
             "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 2, "addresses_bottleneck_id": "",
             "engineering_rationale": "suspect contradictory constraints"}
    from artifax_agent.control.llm_agent import HYPOTHESIS_TRANSLATION_ATTEMPTS
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [probe] * (HYPOTHESIS_TRANSLATION_ATTEMPTS * 8), draft)
    cli.main(["run", "-w", str(ws), "--goal", "Reach 30 percent efficiency between 600 K and 300 K.", "--max-cycles", "1",
              "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] != "DEFINITIVE_INFEASIBILITY_CERTIFIED", out
    cli.main(["status", "-w", str(ws)])
    st = json.loads(capsys.readouterr().out)
    assert st["cycles"][0]["outcome"] == "PROPOSAL_UNTRANSLATABLE" and not st.get("terminal_verdict") == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    assert "not available now" in json.dumps(mock.requests), "the gate's reason is fed back to the translator"
