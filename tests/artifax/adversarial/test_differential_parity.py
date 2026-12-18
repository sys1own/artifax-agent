"""ADV-07: the native Rust simulator and the isolated Python oracle agree on 32 SplitMix64 points (32/32 status parity,
<= 1e-11 algebraic, <= 1e-8 SCC/ODE), and a perturbed oracle is caught."""
from __future__ import annotations

from artifax_agent.sim.cargo_driver import build_simulator
from artifax_agent.sim.differential import (
    N_POINTS, TOL_ALGEBRAIC, TOL_COUPLED, SplitMix64, differential_check, port_tolerances, sample_points,
)
from artifax_agent.sim.py_oracle import write_oracle
from tests.artifax import synth


def test_splitmix_is_the_reference_sequence():
    r = SplitMix64(1234567)
    assert [r.next_u64() for _ in range(3)] == [6457827717110365317, 3203168211198807973, 9817491932198370423]


def test_sampling_is_deterministic_and_inside_the_box(certified_pair):
    a, b = sample_points(certified_pair), sample_points(certified_pair)
    assert a == b and len(a) == N_POINTS
    for m0, t2 in a:
        assert 2.5 <= m0 <= 4.0 and 600 <= t2 <= 1200


def test_algebraic_parity_32_of_32(certified_pair, sim_target_dir, tmp_path):
    ir = certified_pair
    assert set(port_tolerances(ir).values()) == {TOL_ALGEBRAIC}
    rep = differential_check(ir, build_simulator(ir, tmp_path / "s", target_dir=sim_target_dir).binary,
                             write_oracle(ir, tmp_path / "o"))
    assert rep.points == 32 and rep.status_parity == 32 and rep.passed
    assert rep.max_err_algebraic <= TOL_ALGEBRAIC


def test_coupled_parity_32_of_32(sim_target_dir, tmp_path):
    ir = synth.coupled_system()
    tol = port_tolerances(ir)
    assert tol["plant"] == tol["closure"] == tol["loop_a"] == TOL_COUPLED
    rep = differential_check(ir, build_simulator(ir, tmp_path / "s", target_dir=sim_target_dir).binary,
                             write_oracle(ir, tmp_path / "o"))
    assert rep.status_parity == 32 and rep.passed and rep.max_err_coupled <= TOL_COUPLED


def test_perturbed_oracle_is_detected(certified_pair, sim_target_dir, tmp_path):
    ir = certified_pair
    binary = build_simulator(ir, tmp_path / "s", target_dir=sim_target_dir).binary
    runner = write_oracle(ir, tmp_path / "o")
    comp = runner.parent / "components.py"
    text = comp.read_text(encoding="utf-8")
    assert "1200.0" in text
    comp.write_text(text.replace("1200.0", "1200.0000001"), encoding="utf-8")  # cp drift ~1e-10 relative
    rep = differential_check(ir, binary, runner)
    assert not rep.passed
    assert any(m["kind"] == "VALUE" and "T4" in m["key"] for m in rep.mismatches)
