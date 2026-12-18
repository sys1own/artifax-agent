"""M5 exit gate: full offline closed-loop campaign (scripted mock LLM, real embedded Falsum Mode B, real Rust simulator).

Mach 2.5-4.0 JP-7 ramjet, maximize overall efficiency subject to T4 <= 2600 K and inlet recovery >= 0.6:
  cycle 1  inlet recovery law (tier 2)                       -> VERIFIED, committed
  cycle 2  compact Rayleigh combustor claim                  -> VERIFIED_FALSIFICATION, refutation ledger 0x15
  cycle 3  constant-cp combustor (tier 1)                    -> committed
  cycle 4  overall efficiency (tier 2)                       -> closure complete, optimizer + sensitivities
  cycle 5  variable-cp combustor (tier 3)                    -> L3 contradiction -> RECONCILE (two-stage) -> L4 supersede
  cycle 6  deterministic physical ceiling of eta_o (B5)      -> Falsum-certified bound -> PARETO_CONVERGED_CERTIFIED
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time

import pytest

from artifax_agent import cli
from artifax_agent.storage.billing_ledger import BillingLedger
from tests.artifax.campaign import setup_campaign, sweep

pytestmark = [pytest.mark.cargo, pytest.mark.xdist_group(name="e2e_ramjet")]


FORMS = {
    "inlet": sweep("inlet total pressure recovery", [("a", "1", "0.075")], [("M0", "1", "2.5", "4.0")],
                   [("pid", "1", "1 - a*(M0 - 1)^1.35")], [("pid", ">=", "0.6")], "1"),
    "rayleigh": sweep("compact Rayleigh combustor stays below the choking temperature",
                      [("Tt2", "K", "700"), ("f_st", "1", "0.0676"), ("Q_R", "J/kg", "43900000"),
                       ("cp", "J/(kg*K)", "1004.675")], [("phi", "1", "0.55", "0.8")],
                      [("T4", "K", "Tt2 + phi*f_st*Q_R/cp")], [("T4", "<=", "2400")], "K"),
    "combustor": sweep("combustor exit temperature", [("T0", "K", "216.65"), ("dT", "K", "2776")],
                       [("M0", "1", "2.5", "4.0"), ("phi", "1", "0.35", "0.8")],
                       [("T4", "K", "T0*(1 + 0.2*M0^2) + phi*dT")], [("T4", "<=", "3200")], "K"),
    "perf": sweep("overall efficiency", [("T0", "K", "216.65")],
                  [("pid", "1", "0.5", "1.0"), ("T4", "K", "1000", "3300"), ("M0", "1", "2.5", "4.0")],
                  [("eta_o", "1", "0.9*pid*(1 - T0*(1 + 0.2*M0^2)/T4)")], [("eta_o", "<=", "0.8")], "1"),
    "combustor_vcp": sweep("variable cp combustor exit temperature", [("T0", "K", "216.65"), ("dT", "K", "2776")],
                           [("M0", "1", "2.5", "4.0"), ("phi", "1", "0.35", "0.8")],
                           [("T4", "K", "T0*(1 + 0.2*M0^2) + phi*dT*(1 - 0.12*phi)")], [("T4", "<=", "3000")], "K"),
}

GOAL = ("Design a Mach 2.5 to 4.0 JP-7 ramjet cruising at 20 km (T0 = 216.65 K). Choose the flight Mach number and "
        "equivalence ratio to maximize overall efficiency, keeping the combustor exit temperature at or below 2600 K "
        "and the inlet total pressure recovery at or above 0.6.")

DRAFT = {"task_id": "ramjet_jp7", "physical_regime": "0D steady Brayton ramjet, JP-7, Mach 2.5-4.0 at 20 km",
         "required_subsystems": ["inlet", "combustor", "performance"],
         "global_constants": [{"name": "T0", "value": 216.65, "unit_expr": "K"}, {"name": "dT", "value": 2776.0, "unit_expr": "K"}],
         "design_variables": [{"name": "M0", "unit_expr": "1", "lo": 2.5, "hi": 4.0},
                              {"name": "phi", "unit_expr": "1", "lo": 0.35, "hi": 0.8}],
         "objectives": [{"objective_id": "eta_o", "metric_port": "eta_o", "direction": "MAXIMIZE", "unit_expr": "1",
                         "hypervolume_ref": 0.0}],
         "constraints": [{"constraint_id": "t4_limit", "description": "turbine-free liner limit", "metric_port": "T4",
                          "comparator": "<=", "threshold": 2600.0, "unit_expr": "K"},
                         {"constraint_id": "pid_min", "description": "inlet recovery floor", "metric_port": "pid",
                          "comparator": ">=", "threshold": 0.6, "unit_expr": "1"}]}


def _proposal(sub, cid, form, tier, intent="NEW_SUBSYSTEM_MODEL", prefer="B1:"):
    return {"_prefer": prefer, "target_subsystem": sub, "candidate_component_id": cid, "hypothesis_intent": intent,
            "falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL", "fidelity_tier": tier,
            "structured_target_form": FORMS[form] if form else None, "addresses_bottleneck_id": "",
            "engineering_rationale": f"scripted {cid}"}


SCRIPT = [
    _proposal("inlet", "inlet", "inlet", 2),
    _proposal("combustor", "combustor_rayleigh", "rayleigh", 1),
    _proposal("combustor", "combustor", "combustor", 1),
    _proposal("performance", "perf", "perf", 2),
    _proposal("combustor", "combustor_vcp", "combustor_vcp", 3, "UPGRADE_MODEL_FIDELITY", "B4:"),
    _proposal("performance", "eta_ceiling", None, 2, "CERTIFY_PHYSICAL_UPPER_BOUND", "B5:"),
]


@pytest.fixture()
def campaign(tmp_path, monkeypatch, sim_target_dir):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, SCRIPT, DRAFT)
    return ws, llm, mock, sim_target_dir


def _json_out(capsys):
    return json.loads(capsys.readouterr().out)


def test_six_cycle_ramjet_campaign_certifies_pareto_convergence(campaign, capsys):
    ws, llm, mock, target = campaign
    # concurrent read-only status while the run is active must never block or corrupt the writer
    statuses, stop = [], threading.Event()

    def poll():
        while not stop.is_set():
            if (ws / ".artifax" / "workspace_state.sqlite").is_file():
                r = subprocess.run([sys.executable, "-m", "artifax_agent.cli", "status", "-w", str(ws)],
                                   capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    statuses.append(json.loads(r.stdout))
            time.sleep(0.5)
    poller = threading.Thread(target=poll, daemon=True)
    poller.start()
    code = cli.main(["run", "-w", str(ws), "--goal", GOAL, "--max-cycles", "8", "--max-cost-usd", "0.50",
                     "--cargo-target-dir", str(target)])
    stop.set()
    poller.join(timeout=60)
    summary = _json_out(capsys)
    assert code == 0, summary
    assert summary["verdict"] == "PARETO_CONVERGED_CERTIFIED" and summary["cycles"] == 6
    assert statuses, "concurrent `artifax status` never succeeded during the run"

    # two-stage pipeline: every reasoning call was prose, every translation a separate fast-tier call
    assert llm.steps == ["TaskSpecDraft"] + ["HypothesisProposal"] * 5 + ["AssumptionReconciliation"] \
        + ["HypothesisProposal"] or llm.steps.count("AssumptionReconciliation") == 1
    assert len(llm.pro_requests) == len(llm.steps)
    recs = list(BillingLedger(ws / ".artifax" / "billing_ledger.jsonl").records())
    roles = [(r["role"], r["model"]) for r in recs if r["op"] == "RESERVE"]
    assert roles.count(("reasoning", "mock-pro")) == roles.count(("fast", "mock-flash")) == len(llm.steps)

    # cycle-by-cycle outcomes
    code = cli.main(["status", "-w", str(ws)])
    st = _json_out(capsys)
    assert code == 0 and st["terminal_verdict"] == "PARETO_CONVERGED_CERTIFIED"
    by = {c["cycle_id"]: c for c in st["cycles"]}
    assert by[1]["falsum_verdict"] == "VERIFIED_DISCOVERY" and by[1]["outcome"] == "COMMITTED"
    assert by[2]["falsum_verdict"] == "VERIFIED_FALSIFICATION" and by[2]["outcome"] == "REFUTATION_RECORDED"
    assert by[3]["outcome"] == "COMMITTED" and by[4]["outcome"] == "COMMITTED" and by[4]["hypervolume"] > 0
    # the variable-cp upgrade removes the constant-cp model's optimistic bias: max eta_o drops 0.6365 -> 0.6303
    assert by[5]["outcome"] == "COMMITTED" and by[5]["hypervolume"] < by[4]["hypervolume"]
    assert by[4]["hypervolume"] == pytest.approx(0.6365, abs=2e-3) and by[5]["hypervolume"] == pytest.approx(0.6302, abs=1e-3)
    assert by[6]["outcome"] == "UPPER_BOUND_CERTIFIED"
    bound = st["certified_bounds"]["eta_o"]
    assert 0.6302 < bound < 0.64
    assert 0 < st["spend_usd"] < 0.50

    # deterministic documents
    log = (ws / "PROGRESS_LOG.md").read_text(encoding="utf-8")
    assert [int(x) for x in re.findall(r"^## Cycle (\d+)", log, re.M)] == [1, 2, 3, 4, 5, 6]
    assert "VERIFIED_FALSIFICATION" in log and "Remaining budget" in log
    dossier = (ws / "DESIGN_DOSSIER.md").read_text(encoding="utf-8")
    assert "**CERTIFIED: PARETO_CONVERGED_CERTIFIED**" in dossier
    for sec in range(1, 8):
        assert f"## {sec}. " in dossier
    assert "`combustor` superseded by `combustor_vcp`" in dossier
    assert "Tt2 + phi*f_st*Q_R/cp" in dossier or "combustor_rayleigh" in dossier or "refuted by vault run" in dossier
    assert "Falsum-certified bound on eta_o" in dossier

    # audit passes on an untouched workspace
    assert cli.main(["audit", "-w", str(ws)]) == 0
    assert _json_out(capsys)["passed"] is True

    # resume on an absorbing run is idempotent and keeps the verdict
    assert cli.main(["resume", "-w", str(ws)]) == 0
    assert _json_out(capsys)["verdict"] == "PARETO_CONVERGED_CERTIFIED"

    # simulate at the expected optimum: M0 = 2.5, phi = 0.8 -> eta_o ~ 0.6302, all constraints met, certified status
    assert cli.main(["simulate", "-w", str(ws), "--point", "M0=2.5", "--point", "phi=0.8",
                     "--cargo-target-dir", str(target)]) == 0
    pt = _json_out(capsys)["result"]["results"][0]
    assert pt["objectives"]["eta_o"] == pytest.approx(0.9 * (1 - 0.075 * 1.5 ** 1.35)
                                                      * (1 - 487.4625 / (487.4625 + 2220.8 * 0.904)), rel=1e-9)
    assert pt["status"] == "CertifiedInDomain" and min(pt["slacks"].values()) >= 0

    # polyglot export
    for lang, marker in (("rust", "src/main.rs"), ("python", "run_oracle.py"), ("cpp20", None)):
        out = ws.parent / f"export_{lang}"
        assert cli.main(["export-sim", "-w", str(ws), "--lang", lang, "--out", str(out)]) == 0
        files = _json_out(capsys)["files"]
        assert files and (marker is None or marker in files)
    py = subprocess.run([sys.executable, str(ws.parent / "export_python" / "run_oracle.py")],
                        input=json.dumps({"cmd": "probe", "points": [{"M0": 2.5, "phi": 0.8}]}),
                        capture_output=True, text=True, timeout=120)
    assert py.returncode == 0
    assert json.loads(py.stdout)["results"][0]["objectives"]["eta_o"] == pytest.approx(pt["objectives"]["eta_o"], rel=1e-9)

    # tamper: an out-of-band dossier edit is caught by audit (exit 6) and refused by resume (exit 6)
    with open(ws / "DESIGN_DOSSIER.md", "a", encoding="utf-8") as fh:
        fh.write("\nedited by hand\n")
    assert cli.main(["audit", "-w", str(ws)]) == 6
    assert _json_out(capsys)["checks"]["run_manifest_0x16"] is False
    assert cli.main(["resume", "-w", str(ws)]) == 6
