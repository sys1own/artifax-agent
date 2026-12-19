"""P0: a non-editable wheel carries the simulator runtime crate and compiles simulators outside any git checkout."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from artifax_agent import cli
from artifax_agent.schemas.errors import ToolchainError
from artifax_agent.sim import cargo_driver, rust_emitter
from artifax_agent.sim.rust_emitter import RUNTIME_ENV, resolve_runtime_crate, runtime_crate_candidates
from tests.artifax import synth
from tests.artifax.campaign import setup_campaign
from tests.artifax.test_e2e_ramjet import DRAFT, GOAL, SCRIPT

REPO = Path(__file__).resolve().parents[2]
RUNTIME_SRC = REPO / "crates" / "artifax_sim_runtime"


def _fake_crate(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text("[package]\nname = \"artifax_sim_runtime\"\n", encoding="utf-8")
    (root / "src" / "lib.rs").write_text("// stub\n", encoding="utf-8")
    return root


def test_runtime_resolution_precedence_env_then_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv(RUNTIME_ENV, raising=False)
    assert [o for o, _ in runtime_crate_candidates()] == ["checkout"]
    assert resolve_runtime_crate() == ("checkout", RUNTIME_SRC)
    good = _fake_crate(tmp_path / "override")
    monkeypatch.setenv(RUNTIME_ENV, str(good))
    assert [o for o, _ in runtime_crate_candidates()] == ["env", "checkout"]
    assert resolve_runtime_crate() == ("env", good)
    monkeypatch.setenv(RUNTIME_ENV, str(tmp_path / "does_not_exist"))  # an invalid override falls through
    assert resolve_runtime_crate() == ("checkout", RUNTIME_SRC)


def test_bundled_runtime_is_staged_once_by_digest_so_cargo_never_writes_into_site_packages(tmp_path):
    bundled = tmp_path / "site" / "crates" / "artifax_sim_runtime"
    shutil.copytree(RUNTIME_SRC, bundled, ignore=shutil.ignore_patterns("target"))
    target = tmp_path / "target"
    staged = cargo_driver._writable_runtime("wheel", bundled, target)
    assert staged.parent == target / "runtime_stage" and bundled not in staged.parents
    assert cargo_driver._runtime_digest(staged) == cargo_driver._runtime_digest(bundled)
    assert sorted(p.name for p in (staged / "src").iterdir()) == sorted(p.name for p in (bundled / "src").iterdir())
    marker = staged / "Cargo.toml"
    mtime = marker.stat().st_mtime_ns
    assert cargo_driver._writable_runtime("wheel", bundled, target) == staged and marker.stat().st_mtime_ns == mtime
    assert cargo_driver._writable_runtime("checkout", RUNTIME_SRC, target) in (RUNTIME_SRC, )  # a writable checkout is used in place


def test_missing_runtime_error_code_appears_once(tmp_path, monkeypatch):
    monkeypatch.setattr(rust_emitter, "runtime_crate_candidates", lambda: [("checkout", tmp_path / "nope")])
    with pytest.raises(ToolchainError) as ei:
        cargo_driver.build_simulator(synth.coupled_system(), tmp_path / "b", target_dir=tmp_path / "t")
    assert ei.value.code == "SIM_RUNTIME_MISSING" and str(ei.value).count("SIM_RUNTIME_MISSING") == 1


@pytest.mark.cargo
def test_missing_runtime_halts_the_run_with_a_single_error_code(tmp_path, monkeypatch, capsys, sim_target_dir):
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, SCRIPT[:1], DRAFT)
    monkeypatch.setattr(rust_emitter, "runtime_crate_candidates", lambda: [("checkout", tmp_path / "nope")])
    code = cli.main(["run", "-w", str(ws), "--goal", GOAL, "--max-cycles", "3", "--max-cost-usd", "0.50",
                     "--cargo-target-dir", str(sim_target_dir)])
    out = capsys.readouterr().out
    assert code == 7 and "FATAL_TOOLCHAIN_HALT" in out
    assert "SIM_RUNTIME_MISSING: SIM_RUNTIME_MISSING" not in out and out.count("SIM_RUNTIME_MISSING") >= 1
    log = (ws / "PROGRESS_LOG.md").read_text(encoding="utf-8")
    assert "SIM_RUNTIME_MISSING: SIM_RUNTIME_MISSING" not in log and "SIM_RUNTIME_MISSING" in log


# ------------------------------------------------------------------------------------------------ real wheel
_CHILD = r"""
import json, os, sys
site, ir_json, target, build = sys.argv[1:5]
sys.path.insert(0, site)
import artifax_agent, hypo_verify
assert os.path.realpath(artifax_agent.__file__).startswith(os.path.realpath(site)), artifax_agent.__file__
from artifax_agent.schemas.system_ir import SystemModelIR
from artifax_agent.sim import rust_emitter, cargo_driver
from artifax_agent.sim.differential import differential_check
from artifax_agent.sim.py_oracle import write_oracle
origin, path = rust_emitter.resolve_runtime_crate()
ir = SystemModelIR.model_validate_json(open(ir_json, encoding="utf-8").read())
b = cargo_driver.build_simulator(ir, __import__("pathlib").Path(build), target_dir=__import__("pathlib").Path(target))
rep = differential_check(ir, b.binary, write_oracle(ir, __import__("pathlib").Path(build + "_oracle")))
print(json.dumps({"origin": origin, "path": str(path), "cargo": b.cargo_invoked, "passed": bool(rep.passed),
                  "points": rep.points, "parity": rep.status_parity,
                  "manifest": open(os.path.join(build, "Cargo.toml"), encoding="utf-8").read()}))
"""


def _maturin() -> list[str] | None:
    exe = shutil.which("maturin")
    if exe:
        return [exe]
    return [sys.executable, "-m", "maturin"] if subprocess.run([sys.executable, "-m", "maturin", "--version"],
                                                              capture_output=True).returncode == 0 else None


@pytest.mark.slow
@pytest.mark.cargo
@pytest.mark.xdist_group(name="wheel_build")
# A cold `maturin build --release` plus the simulator compile can exceed the global 300 s pytest-timeout on a
# fresh macOS runner; with --timeout-method=thread that kills the whole xdist worker ("worker crashed").
# The subprocess calls below carry their own 1700 s ceilings, so this test's budget sits just above them.
@pytest.mark.timeout(3500)
def test_built_wheel_bundles_the_runtime_and_compiles_a_simulator_outside_the_checkout(tmp_path):
    mat = _maturin()
    if mat is None:
        pytest.skip("maturin is not installed")
    cache = Path(os.environ.get("ARTIFAX_WHEEL_TARGET_DIR") or REPO / "target" / "artifax-wheel-test")
    cache.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "wheelhouse"
    env = {**os.environ, "CARGO_TARGET_DIR": str(cache)}
    res = subprocess.run([*mat, "build", "--release", "-o", str(out)], cwd=REPO, env=env, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=1700)
    assert res.returncode == 0, res.stderr[-2000:]
    [wheel] = list(out.glob("artifax_agent-*.whl"))
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        extracted = tmp_path / "site"
        zf.extractall(extracted)
    expected = {"crates/artifax_sim_runtime/Cargo.toml",
                *(f"crates/artifax_sim_runtime/src/{p.name}" for p in (RUNTIME_SRC / "src").glob("*.rs"))}
    assert expected <= names
    assert not [n for n in names if n.startswith("crates/") and n not in expected]  # no target/, no stray files
    assert not [n for n in names if "/.git" in n or n.endswith(".env") or n.endswith(".sqlite")]

    # non-editable "install": the extracted wheel on a read-only path, cwd outside the checkout, env override unset
    for root, dirs, files in os.walk(extracted):
        for name in [*dirs, *files]:
            p = Path(root) / name
            p.chmod(p.stat().st_mode & ~0o222)
    ir_file = tmp_path / "ir.json"
    ir_file.write_text(synth.coupled_system().model_dump_json(), encoding="utf-8")
    run_dir = tmp_path / "elsewhere"
    run_dir.mkdir()
    child_env = {k: v for k, v in os.environ.items() if k not in (RUNTIME_ENV, "PYTHONPATH")}
    target = tmp_path / "cargo_target"
    shared = os.environ.get("ARTIFAX_CARGO_TARGET_DIR")
    if shared:  # reuse a prebuilt dependency cache where one exists
        target = Path(shared)
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _CHILD, str(extracted), str(ir_file), str(target),
                               str(run_dir / "sim")], cwd=run_dir, env=child_env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=1700)
    finally:
        for root, dirs, files in os.walk(extracted):
            for name in [*dirs, *files]:
                p = Path(root) / name
                p.chmod(p.stat().st_mode | 0o200)
    assert proc.returncode == 0, proc.stderr[-3000:]
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["origin"] == "wheel" and Path(info["path"]).is_relative_to(extracted / "crates")
    assert info["cargo"] is True and info["passed"] is True and info["points"] == info["parity"] == 32
    assert str(extracted) not in info["manifest"] and "runtime_stage" in info["manifest"]  # cargo sees the staged copy
    assert not list((extracted / "crates").rglob("Cargo.lock")) and not (extracted / "crates" / "artifax_sim_runtime" / "target").exists()
