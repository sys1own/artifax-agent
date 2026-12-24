"""R1: the standalone Rust export builds with every compiler warning turned into an error (zero tokens)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.service.readonly import emit_sim_files
from artifax_agent.sim.lowering import lower_expr
from tests.artifax import synth


def _algebraic():
    """One algebraic law using the constructs that lower to parentheses: negative literals, negation, n-ary calls."""
    c = synth.comp("alg", inputs={"x": (0.0, 2.0)},
                   outputs={"y": "max(x, 0.5, -1.0) + clamp(-x, -2.0, 2.0) + pow(x + 1.0, 2.0) + sqrt(x*x + 1.0)",
                            "z": "-x", "w": "-2.0", "q": "(x + 1.0) / (x + 2.0)"})
    t = synth.task({"x": (0.0, 2.0)}, {"o": ("alg.y", "MINIMIZE", 10.0)}, {"k": ("alg.y", "<=", 40.0)})
    return synth.system(t, [c], [synth.wire(DESIGN_VAR, "x", "alg", "x"), synth.wire("alg", "y", OBJECTIVE, "o"),
                                 synth.wire("alg", "y", CONSTRAINT, "k")])


def _multi_implicit():
    """Two objectives, a locked constant parameter and an implicit (Newton/Anderson) residual."""
    c = synth.comp("mm", inputs={"x": (0.0, 2.0), "z": (0.1, 1.0)}, outputs={"a": "x*z + k", "b": "(2 - x)^2 + z"},
                   consts={"k": 1.5})
    r = synth.comp("rr", inputs={"a": (0.0, 10.0)}, residuals={"u": ("u^3 + u - a", 0.0, 5.0)}, outputs={"u2": "u"})
    t = synth.task({"x": (0.0, 2.0), "z": (0.1, 1.0)},
                   {"o1": ("rr.u2", "MINIMIZE", 10.0), "o2": ("mm.b", "MINIMIZE", 10.0)}, {"k": ("mm.a", ">=", 1.6)})
    return synth.system(t, [c, r], [synth.wire(DESIGN_VAR, "x", "mm", "x"), synth.wire(DESIGN_VAR, "z", "mm", "z"),
                                    synth.wire("mm", "a", "rr", "a"), synth.wire("rr", "u2", OBJECTIVE, "o1"),
                                    synth.wire("mm", "b", OBJECTIVE, "o2"), synth.wire("mm", "a", CONSTRAINT, "k")])


FIXTURES = {"algebraic": _algebraic, "implicit_multi_objective": _multi_implicit, "coupled": synth.coupled_system}


def test_generated_kernels_carry_no_blanket_allow() -> None:
    for build in FIXTURES.values():
        files = emit_sim_files(build(), "rust")
        kernels = [text for name, text in files.items() if name.startswith("src/comp_")]
        assert kernels and not any("allow(" in text for text in kernels)


def test_only_redundant_parentheses_are_dropped() -> None:
    add = {"kind": "binary", "op": "add", "lhs": {"kind": "sym", "name": "a"}, "rhs": {"kind": "sym", "name": "b"}}
    mul = {"kind": "binary", "op": "mul", "lhs": add, "rhs": add}
    idx = {"a": 0, "b": 1}
    assert lower_expr(add, "rust", idx) == "v[0] + v[1]"
    assert lower_expr(mul, "rust", idx) == "(v[0] + v[1]) * (v[0] + v[1])"      # grouping is kept
    assert lower_expr(add, "cpp", idx) == "(v[0] + v[1])"                        # other dialects are unchanged


@pytest.mark.skipif(shutil.which("cargo") is None, reason="no cargo on this runner")
@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_rust_export_builds_with_warnings_denied(name: str, tmp_path: Path) -> None:
    crate = tmp_path / name
    for rel, text in emit_sim_files(FIXTURES[name](), "rust").items():
        path = crate / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    env = {**os.environ, "RUSTFLAGS": "-D warnings", "CARGO_TARGET_DIR": str(tmp_path / "target")}
    done = subprocess.run(["cargo", "check", "--offline"], cwd=crate, env=env, capture_output=True, text=True,
                          timeout=600)
    assert done.returncode == 0, done.stderr[-4000:]
