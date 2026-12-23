"""ADV-06: jointly unsatisfiable locked constraints -> sealed 0x17 InfeasibilityCertificate -> exit code 2.

High-Mach combustor (M0 in [3.4, 3.6], phi in [0.6, 0.8]) gives T4 in roughly [2383, 2999] K; the certified liner law
T_w = 0.55*T4 + 250*(1 - eps) then cannot reach the locked wall limit T_w <= 1100 K. Both laws are Falsum-certified;
once the closure is complete the optimizer finds no feasible design and the Z3 QF_NRA prover extracts an MUS
containing the wall constraint and the certified laws.
"""
from __future__ import annotations

import json

import pytest

from artifax_agent import cli
from artifax_agent.consistency.infeasibility import InfeasibilityCertificate, verify_certificate
from artifax_agent.storage.state_db import StateDB
from tests.artifax.campaign import setup_campaign, sweep

pytestmark = [pytest.mark.cargo, pytest.mark.xdist_group(name="e2e_infeasible")]

COMBUSTOR = sweep("high Mach combustor exit temperature", [("T0", "K", "216.65"), ("dT", "K", "2776")],
                  [("M0", "1", "3.4", "3.6"), ("phi", "1", "0.6", "0.8")],
                  [("T4", "K", "T0*(1 + 0.2*M0^2) + phi*dT")], [("T4", "<=", "3100")], "K")
LINER = sweep("film-cooled liner wall temperature", [("kw", "1", "0.55"), ("dTc", "K", "250")],
              [("T4", "K", "1500", "3200"), ("eps", "1", "0.7", "0.85")],
              [("T_w", "K", "kw*T4 + dTc*(1 - eps)")], [("T_w", "<=", "2000")], "K")

DRAFT = {"task_id": "hot_liner", "physical_regime": "0D high-Mach ramjet liner thermal balance",
         "required_subsystems": ["combustor", "liner"],
         "global_constants": [{"name": "T0", "value": 216.65, "unit_expr": "K"}, {"name": "dT", "value": 2776.0, "unit_expr": "K"},
                              {"name": "dTc", "value": 250.0, "unit_expr": "K"}],
         "design_variables": [{"name": "M0", "unit_expr": "1", "lo": 3.4, "hi": 3.6},
                              {"name": "phi", "unit_expr": "1", "lo": 0.6, "hi": 0.8},
                              {"name": "eps", "unit_expr": "1", "lo": 0.7, "hi": 0.85}],
         "objectives": [{"objective_id": "wall_temp", "metric_port": "T_w", "direction": "MINIMIZE", "unit_expr": "K",
                         "hypervolume_ref": 3000.0}],
         "constraints": [{"constraint_id": "wall_limit", "description": "uncooled superalloy limit", "metric_port": "T_w",
                          "comparator": "<=", "threshold": 1100.0, "unit_expr": "K"},
                         {"constraint_id": "t4_floor", "description": "minimum specific thrust", "metric_port": "T4",
                          "comparator": ">=", "threshold": 2200.0, "unit_expr": "K"}]}


def _p(sub, cid, form):
    return {"_prefer": "B1:", "target_subsystem": sub, "candidate_component_id": cid,
            "hypothesis_intent": "NEW_SUBSYSTEM_MODEL", "falsum_mode": "MODE_B_STRUCTURED",
            "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": 2, "structured_target_form": form,
            "addresses_bottleneck_id": "", "engineering_rationale": f"scripted {cid}"}


def test_a_conflict_resting_on_model_written_laws_is_sealed_as_conditional_and_exit_2(tmp_path, monkeypatch, capsys,
                                                                                     sim_target_dir):
    """The user locked limits and ranges, not the two laws: the model wrote them during the search, so the proof is
    conditional on them, and it is returned only after another model of the quantity was asked for."""
    ws, llm, _ = setup_campaign(tmp_path, monkeypatch, [_p("combustor", "combustor", COMBUSTOR),
                                                        *[_p("liner", "liner", LINER)] * 3], DRAFT)
    spec = tmp_path / "draft.json"
    spec.write_text(json.dumps(DRAFT), encoding="utf-8")
    code = cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cycles", "6",
                     "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["verdict"] == "CONDITIONAL_INFEASIBILITY_CERTIFIED"
    assert len(llm.script) < 2  # both laws were certified, then an independent model was asked for

    db = StateDB(ws / ".artifax" / "workspace_state.sqlite", read_only=True)
    rows = db.query("SELECT certificate_blake3, kind, payload_json FROM terminal_certificates")
    assert len(rows) == 1 and rows[0]["kind"] == "INFEASIBILITY_0x17"
    p = json.loads(rows[0]["payload_json"])
    p.pop("schema_version")
    cert = InfeasibilityCertificate(**{**p, "mus": tuple(p["mus"]), "mus_expressions": tuple(p["mus_expressions"])},
                                    certificate_blake3=rows[0]["certificate_blake3"])
    assert verify_certificate(cert)
    assert cert.method == "Z3_QF_NRA_MUS"
    assert "constraint:wall_limit" in cert.mus and any(m.startswith("law:") for m in cert.mus)
    assert "constraint:t4_floor" not in cert.mus  # minimal: the thrust floor is not part of the conflict
    assert any("T4" in x for x in cert.assumed_premises) and any("T_w" in x for x in cert.assumed_premises)
    assert set(cert.law_vault_runs) == {"law:combustor.T4", "law:liner.T_w"}  # every law bound to its Vault receipt
    assert all(v.startswith("nl_") for v in cert.law_vault_runs.values())
    db.close()

    dossier = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert "CONDITIONAL (NOT DEFINITIVE)" in dossier and "CONDITIONAL INFEASIBILITY NOTICE" in dossier
    assert f"Definitive infeasibility certificate (0x17) `{cert.certificate_blake3}`" in dossier
    assert cli.main(["audit", "-w", str(ws)]) == 0
    assert json.loads(capsys.readouterr().out)["checks"]["infeasibility_certificates_0x17"] is True
