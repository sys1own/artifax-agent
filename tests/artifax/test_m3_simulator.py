"""M3 exit gate: emitters, incremental Cargo build, OS sandbox, lowering totality, C++20 export."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from artifax_agent.composition.system_ir import build_system_ir
from artifax_agent.sandbox.os_runner import SandboxLimits, run_sandboxed, scrubbed_env
from artifax_agent.schemas.errors import SandboxError, UnsupportedAstNodeError
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from artifax_agent.sim.cpp20_exporter import emit_cpp20
from artifax_agent.sim.differential import TOL_ALGEBRAIC, differential_check
from artifax_agent.sim.lowering import INTRINSICS, lower_expr
from artifax_agent.sim.py_oracle import run_oracle, write_oracle
from artifax_agent.sim.rust_emitter import emit_crate
from tests.artifax import synth


# --------------------------------------------------------------------------------------------- lowering
def test_lowering_covers_every_registry_intrinsic():
    from hypo_verify.ir.function_registry import FUNCTION_REGISTRY
    numeric = {n for n in FUNCTION_REGISTRY if not n.startswith("rand_")}
    assert numeric <= set(INTRINSICS), numeric - set(INTRINSICS)


@pytest.mark.parametrize("bad", [
    {"kind": "rand", "dist": "uniform01", "draw_stream_id": 0},
    {"kind": "call", "fn": "gamma", "args": [{"kind": "const", "num": "1", "den": "1"}]},
    {"kind": "call", "fn": "sqrt", "args": []},
    {"kind": "const", "num": "1" + "0" * 400, "den": "1"},
    {"kind": "sym", "name": "not_a_port"},
    {"kind": "binary", "op": "mod", "lhs": {"kind": "sym", "name": "x"}, "rhs": {"kind": "sym", "name": "x"}},
    {"kind": "lambda"},
])
def test_lowering_is_fail_closed(bad):
    for dialect in ("rust", "py", "cpp"):
        with pytest.raises(UnsupportedAstNodeError):
            lower_expr(bad, dialect, {"x": 0})


def test_lowering_dialects_share_structure():
    e = synth.ex("clamp(x, 0, 1) + max(x, 2, 3) / pow(x, 0.5)")
    assert lower_expr(e, "rust", {"x": 3}).count("m::max(") == 2
    assert "_m.div(" in lower_expr(e, "py", {"x": 3})
    assert "am::clamp(v[3], 0.0, 1.0)" in lower_expr(e, "cpp", {"x": 3})


# ----------------------------------------------------------------------------------------- native build
def test_certified_pair_builds_probes_and_matches_oracle_to_1e11(certified_pair, sim_target_dir, tmp_path):
    ir = certified_pair
    b = build_simulator(ir, tmp_path / "sim", target_dir=sim_target_dir)
    out = run_simulator(b.binary, {"cmd": "probe", "points": [{"M0": 3.0, "T2": 900.0}]})["results"][0]
    assert out["status"] == "CertifiedInDomain"
    assert out["objectives"]["recovery"] == pytest.approx(1 - 0.05 * 2.0 ** 1.35, rel=1e-14)
    assert out["constraints"]["t4_limit"] == pytest.approx(900 + 1.5e6 / 1200, rel=1e-15)
    rep = differential_check(ir, b.binary, write_oracle(ir, tmp_path / "oracle"))
    assert rep.passed and rep.status_parity == 32 and rep.max_err_algebraic <= TOL_ALGEBRAIC
    info = run_simulator(b.binary, {"cmd": "info"})
    assert info["model_digest"] == ir.model_blake3


def test_coupled_scc_implicit_ode_dae_parity(sim_target_dir, tmp_path):
    ir = synth.coupled_system()
    strategies = {b.component_ids: b.solver_strategy for b in ir.execution_plan}
    assert strategies[("dae_alg", "dae_ode")] == "COUPLED_ODE_DAE"
    assert strategies[("loop_a", "loop_b")] == "DEUFLHARD_NEWTON_ANDERSON"
    b = build_simulator(ir, tmp_path / "sim", target_dir=sim_target_dir)
    r = run_simulator(b.binary, {"cmd": "probe", "points": [[1.0]]})["results"][0]
    assert r["status"] == "CertifiedInDomain"
    import math
    yb = r["ports"]["loop_b.yb"]
    assert abs(yb - math.sqrt(0.5 * math.cos(yb) + 1.0 + 2)) < 1e-11              # algebraic SCC closed
    u = r["ports"]["closure.u"]
    assert abs(yb + 0.5 * u - u * u) < 1e-11                                       # implicit residual solved
    assert r["ports"]["dae_ode.q"] == pytest.approx(2 - math.exp(-0.5), abs=1e-9)  # index-1 DAE: q' = -q/2 + 1
    assert r["ports"]["plant.s"] == pytest.approx(u * (1 - math.exp(-2)), abs=1e-9)
    rep = differential_check(ir, b.binary, write_oracle(ir, tmp_path / "oracle"))
    assert rep.passed, rep.mismatches[:3]


def test_singular_dae_closure_fails_closed(sim_target_dir, tmp_path):
    comps = [synth.comp("dae_ode", inputs={"g": (-10.0, 10.0)}, odes={"q": ("-q + g", 1.0)}, outputs={"q_out": "q"}),
             synth.comp("dae_alg", inputs={"q_out": (-10.0, 10.0), "x": (0.0, 2.0), "h": (-5.0, 5.0)},
                        outputs={"g": "0*h + q_out", "hh": "h"})]
    wires = [synth.wire("$DESIGN_VAR", "x", "dae_alg", "x"), synth.wire("dae_ode", "q_out", "dae_alg", "q_out"),
             synth.wire("dae_alg", "g", "dae_ode", "g"), synth.wire("dae_alg", "hh", "dae_alg", "h"),
             synth.wire("dae_ode", "q_out", "$OBJECTIVE", "o")]
    t = synth.task({"x": (0.0, 2.0)}, {"o": ("dae_ode.q_out", "MAXIMIZE", 0.0)})
    ir = build_system_ir(t, comps, wires, snapshot_seq=0, parent_digest=None)
    b = build_simulator(ir, tmp_path / "sim", target_dir=sim_target_dir)
    r = run_simulator(b.binary, {"cmd": "probe", "points": [[1.0]]})["results"][0]
    assert r["status"] == "UnsupportedHighIndexDae"  # h = h has a singular algebraic Jacobian
    o = run_oracle(write_oracle(ir, tmp_path / "oracle"), {"cmd": "probe", "points": [[1.0]]})["results"][0]
    assert o["status"] == "UnsupportedHighIndexDae"


def test_incremental_rebuild_preserves_unchanged_component_mtimes(sim_target_dir, tmp_path):
    ir = synth.coupled_system()
    out = tmp_path / "sim"
    b1 = build_simulator(ir, out, target_dir=sim_target_dir)
    assert b1.cargo_invoked
    mt = {p.name: p.stat().st_mtime_ns for p in (out / "src").glob("comp_*.rs")}
    b2 = build_simulator(ir, out, target_dir=sim_target_dir)
    assert not b2.cargo_invoked and b2.files_written == () and b2.binary == b1.binary
    # change one component body only
    comps = [c for c in ir.components if c.component_id != "plant"]
    comps.append(synth.comp("plant", inputs={"u2": (0.0, 20.0)}, odes={"s": ("-3*s + u2", 0.0)}, outputs={"s_out": "s"},
                            steps=200))
    t = synth.task({"x": (0.0, 2.0)}, {"settle": ("plant.s_out", "MAXIMIZE", 0.0)}, {"q_cap": ("dae_ode.q_out", "<=", 8.0)})
    ir2 = build_system_ir(t, comps, ir.wires, snapshot_seq=1, parent_digest=ir.model_blake3)
    b3 = build_simulator(ir2, out, target_dir=sim_target_dir)
    assert b3.cargo_invoked and "src/comp_plant.rs" in b3.files_written
    assert not any(f.startswith("src/comp_") and f != "src/comp_plant.rs" for f in b3.files_written)
    mt2 = {p.name: p.stat().st_mtime_ns for p in (out / "src").glob("comp_*.rs")}
    for name, ns in mt.items():
        if name != "comp_plant.rs":
            assert mt2[name] == ns, name
    assert mt2["comp_plant.rs"] != mt["comp_plant.rs"] or b3.binary != b1.binary
    assert b3.binary.is_file() and not b1.binary.exists()  # superseded binary removed
    r = run_simulator(b3.binary, {"cmd": "probe", "points": [[1.0]]})["results"][0]
    u2 = r["ports"]["plant.u2"]
    import math
    assert r["ports"]["plant.s"] == pytest.approx(u2 / 3 * (1 - math.exp(-3)), abs=1e-9)


def test_emitted_crate_forbids_unsafe_and_is_byte_stable(certified_pair):
    a, b = emit_crate(certified_pair), emit_crate(certified_pair)
    assert a == b
    assert "#![forbid(unsafe_code)]" in a["src/main.rs"]
    assert not any("unsafe" in t for k, t in a.items() if k.startswith("src/comp_"))


@pytest.mark.skipif(shutil.which("c++") is None, reason="no C++ compiler on this runner")
def test_cpp20_export_compiles_and_agrees_with_oracle(tmp_path):
    ir = synth.coupled_system()
    out = tmp_path / "cpp"
    out.mkdir()
    for rel, text in emit_cpp20(ir).items():
        (out / rel).write_text(text, encoding="utf-8")
    exe = out / ("simulator.exe" if sys.platform == "win32" else "simulator")
    subprocess.run(["c++", "-std=c++20", "-O2", "-o", str(exe), str(out / "simulator.cpp")], check=True,
                   capture_output=True, timeout=300)
    import json
    res = subprocess.run([str(exe)], input=b"0.5\n1.5\n", capture_output=True, check=True, timeout=60)
    lines = [json.loads(x) for x in res.stdout.decode().splitlines()]
    oracle = run_oracle(write_oracle(ir, tmp_path / "oracle"), {"cmd": "probe", "points": [[0.5], [1.5]]})["results"]
    for c, o in zip(lines, oracle):
        assert c["status"] == o["status"] == "CertifiedInDomain"
        for k, v in o["ports"].items():
            assert c["ports"][k] == pytest.approx(v, rel=1e-9, abs=1e-12), k


# ------------------------------------------------------------------------------------------------ sandbox
def test_sandbox_scrubs_secrets_from_the_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    env = scrubbed_env()
    assert "OPENAI_API_KEY" not in env and "HTTPS_PROXY" not in env
    res = run_sandboxed([sys.executable, "-c", "import os; print(sorted(os.environ))"], limits=SandboxLimits(timeout_s=30))
    assert res.ok and b"OPENAI_API_KEY" not in res.stdout
    with pytest.raises(SandboxError):
        scrubbed_env({"MY_TOKEN": "x"})


def test_sandbox_kills_on_wall_clock_timeout():
    res = run_sandboxed([sys.executable, "-c", "import time; time.sleep(30)"], limits=SandboxLimits(timeout_s=1.0))
    assert res.killed_reason == "WALL_CLOCK_TIMEOUT" and res.wall_s < 10 and not res.ok


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX RSS watchdog")
def test_sandbox_kills_on_rss_limit():
    hog = "x = bytearray(600 * 1024 * 1024)\nimport time\ntime.sleep(20)"
    res = run_sandboxed([sys.executable, "-c", hog], limits=SandboxLimits(timeout_s=20, max_rss_mb=200))
    assert res.killed_reason == "RSS_LIMIT_EXCEEDED" or (res.returncode != 0 and res.wall_s < 20)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_CPU semantics")
def test_sandbox_cpu_rlimit():
    res = run_sandboxed([sys.executable, "-c", "while True: pass"], limits=SandboxLimits(timeout_s=30, cpu_s=1))
    assert not res.ok and res.wall_s < 25


def test_sandbox_spawn_failure_is_typed(tmp_path):
    with pytest.raises(SandboxError):
        run_sandboxed([str(tmp_path / "does-not-exist")])


def test_generated_python_is_never_imported_in_process(tmp_path):
    runner = write_oracle(synth.coupled_system(), tmp_path / "oracle")
    assert "components" not in sys.modules and "oracle_runtime" not in sys.modules
    assert runner.is_file() and os.path.basename(runner) == "run_oracle.py"
