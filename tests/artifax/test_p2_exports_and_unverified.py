"""P2 export regressions: canonical C++20 point results and the incomplete-model unverified-export gate."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from artifax_agent.composition.system_ir import build_system_ir
from artifax_agent.composition.tx_store import TxStore
from artifax_agent.docs_writer.reporter import refresh_documents
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.schemas.task_spec import TaskSpec
from artifax_agent.service import ART, DB_NAME
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from artifax_agent.sim.cpp20_exporter import emit_cpp20
from artifax_agent.sim.py_oracle import run_oracle, write_oracle
from artifax_agent.storage.state_db import StateDB
from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app
from tests.artifax import synth
from tests.artifax.web.conftest import PRICING_FIXTURE, seed_workspace


def _direct_design_metric_ir():
    power = synth.comp("power", inputs={"I": (0.0, 10.0), "V": (0.0, 50.0)}, outputs={"P": "V*I"})
    task = synth.task(
        {"I": (0.0, 10.0), "V": (0.0, 50.0)},
        {
            "maximize_operating_current": ("I", "MAXIMIZE", 20.0),
            "min_power": ("P", "MINIMIZE", 500.0),
        },
        {
            "voltage_cap": ("V", "<=", 48.0),
            "power_cap": ("P", "<=", 400.0),
        },
        task_id="direct_design_metric_export",
    )
    wires = [
        synth.wire(DESIGN_VAR, "I", "power", "I"),
        synth.wire(DESIGN_VAR, "V", "power", "V"),
        synth.wire(DESIGN_VAR, "I", OBJECTIVE, "maximize_operating_current"),
        synth.wire("power", "P", OBJECTIVE, "min_power"),
        synth.wire(DESIGN_VAR, "V", CONSTRAINT, "voltage_cap"),
        synth.wire("power", "P", CONSTRAINT, "power_cap"),
    ]
    return build_system_ir(task, [power], wires, snapshot_seq=0, parent_digest=None)


def _assert_close_map(actual: dict, expected: dict) -> None:
    assert set(actual) == set(expected)
    for key, want in expected.items():
        assert actual[key] == pytest.approx(want, rel=1e-12, abs=1e-12), key


@pytest.mark.skipif(shutil.which("g++") is None and shutil.which("clang++") is None, reason="no C++ compiler")
def test_cpp20_direct_design_variable_objective_parity_and_truthful_readme(tmp_path: Path, sim_target_dir: Path) -> None:
    ir = _direct_design_metric_ir()
    points = [[4.0, 12.0], [11.0, 12.0]]  # the second point leaves the locked I box and the certified input domain
    request = {"cmd": "probe", "points": points}

    py_result = run_oracle(write_oracle(ir, tmp_path / "oracle"), request)["results"]
    rust_bin = build_simulator(ir, tmp_path / "rust-sim", target_dir=sim_target_dir).binary
    rust_result = run_simulator(rust_bin, request)["results"]

    cpp_dir = tmp_path / "cpp"
    cpp_dir.mkdir()
    for rel, text in emit_cpp20(ir).items():
        (cpp_dir / rel).write_text(text, encoding="utf-8")
    compiler = shutil.which("g++") or shutil.which("clang++")
    exe = cpp_dir / ("simulator.exe" if sys.platform == "win32" else "simulator")
    subprocess.run([compiler, "-std=c++20", "-O2", "-fno-fast-math", "-Wall", "-Werror", str(cpp_dir / "simulator.cpp"),
                    "-o", str(exe)], check=True, capture_output=True, timeout=300)          # warning-free for the user
    stdin = "".join(" ".join(str(v) for v in p) + "\n" for p in points)
    run = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True, check=True, timeout=60)
    cpp_result = [json.loads(line) for line in run.stdout.splitlines()]

    assert len(cpp_result) == len(py_result) == len(rust_result) == 2
    for cpp, py, rust in zip(cpp_result, py_result, rust_result):
        assert cpp["status"] == py["status"] == rust["status"]
        for key in ("design", "objectives", "constraints", "slacks", "thresholds", "ports"):
            _assert_close_map(cpp[key], py[key])
            _assert_close_map(cpp[key], rust[key])
        assert cpp["objectives"]["maximize_operating_current"] == pytest.approx(cpp["design"]["I"], rel=0, abs=0)
        assert len(cpp["violations"]) == len(py["violations"]) == len(rust["violations"])
        for got, want in zip(cpp["violations"], py["violations"]):
            assert got["component_id"] == want["component_id"] and got["port_name"] == want["port_name"]
            for key in ("observed", "certified_lo", "certified_hi", "signed_margin"):
                assert got[key] == pytest.approx(want[key], rel=1e-12, abs=1e-12)
        assert cpp["min_margin"] == pytest.approx(py["min_margin"], rel=1e-12, abs=1e-12)
    assert cpp_result[0]["status"] == "CertifiedInDomain"
    assert all("out_of_bounds" not in r for r in (cpp_result[0], py_result[0], rust_result[0]))
    assert cpp_result[1]["status"] == "UnverifiedExtrapolation"
    assert cpp_result[1]["out_of_bounds"] == py_result[1]["out_of_bounds"] == rust_result[1]["out_of_bounds"] == ["I"]

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pid = "cryo-wall-a1b2"
    seed_workspace(cfg.projects_dir / pid)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.get(f"/api/v1/projects/{pid}/export/sim.zip?lang=cpp20")
    assert response.status_code == 200
    zip_path = tmp_path / "cpp-sim.zip"
    zip_path.write_bytes(response.content)
    with zipfile.ZipFile(zip_path) as zf:
        readme = zf.read("README.md").decode("utf-8")
        inner_readme = zf.read("README.md").decode("utf-8")
    assert "one point per line" in readme and "whitespace-separated design variables" in readme
    assert "not an `artifax.sim.v1` request/response envelope" in readme
    assert "The answer is one JSON line with `results`" not in readme
    assert '"cmd": "probe"' not in readme
    assert "echo '<x1> <x2> ...' | ./simulator" in inner_readme


def _commit_empty_partial_ir(ws: Path) -> None:
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        row = db.query_one("SELECT run_id, task_spec_json, terminal_verdict FROM runs ORDER BY updated_at_utc DESC LIMIT 1")
        task = TaskSpec.model_validate_json(row["task_spec_json"])
        ir = build_system_ir(task, [], [], snapshot_seq=0, parent_digest=None)
        TxStore(db, row["run_id"]).commit_candidate(ir, cycle_id=1)
        refresh_documents(ws, db, row["run_id"], verdict=row["terminal_verdict"], reason="budget exhausted")
    finally:
        db.close()


def test_incomplete_model_export_unverified_gate_and_prelock_sim_not_available(tmp_path: Path) -> None:
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pre_pid = "prelock-no-ir"
    seed_workspace(cfg.projects_dir / pre_pid, verdict=None, fsm_state="INIT_LOCK", with_ir=False)

    partial_pid = "partial-uncertified"
    partial_ws = seed_workspace(
        cfg.projects_dir / partial_pid,
        verdict="BUDGET_EXHAUSTED_CHECKPOINTED",
        fsm_state="BUDGET_EXHAUSTED_CHECKPOINTED",
        with_ir=False,
    )
    _commit_empty_partial_ir(partial_ws)
    assert audit_workspace(partial_ws)["passed"] is True

    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        for suffix in ("", "&allow_unverified=true"):
            pre = client.get(f"/api/v1/projects/{pre_pid}/export/sim.zip?lang=python{suffix}")
            assert pre.status_code == 409
            assert pre.json()["detail"]["code"] == "SIM_NOT_AVAILABLE"

        refused = client.get(f"/api/v1/projects/{partial_pid}/export/sim.zip?lang=python")
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "EXPORT_UNVERIFIED"

        allowed = client.get(f"/api/v1/projects/{partial_pid}/export/sim.zip?lang=python&allow_unverified=true")
        assert allowed.status_code == 200

    zip_path = tmp_path / "unverified.zip"
    zip_path.write_bytes(allowed.content)
    with zipfile.ZipFile(zip_path) as zf:
        manifest = json.loads(zf.read("SIM_EXPORT_MANIFEST.json"))
        readme = zf.read("README.md").decode("utf-8")
    assert manifest["certified"] is False
    assert manifest["unverified"] is True
    assert manifest["verdict"] == "BUDGET_EXHAUSTED_CHECKPOINTED"
    assert readme.startswith("## WARNING: UNVERIFIED SIMULATOR")
    assert "NOT CERTIFIED" in readme and "exploratory use only" in readme
    assert "## INCOMPLETE MODEL" in readme and "incomplete_model: true" in readme
