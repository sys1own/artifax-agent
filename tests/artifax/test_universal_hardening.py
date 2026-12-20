"""Universal hardening modules: interior sampler, repair guard, input normalizer, capability preflight, diagnostics, wheel."""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import zipfile
from fractions import Fraction
from pathlib import Path

import pytest
import z3

from artifax_agent.control.capability_preflight import blocking_findings, preflight_expression, preflight_slot_roles, ranked_hints
from artifax_agent.control.diagnostics import (enum_text, escape_markdown, inline_code, prefix_code, rank_diagnostics,
                                               render_card, scrub_state_indices, truncate_words)
from artifax_agent.control.input_normalizer import (exact_decimal, exact_z3_real, normalize_expression_field, normalize_thousands,
                                                    strip_lhs, strip_markup)
from artifax_agent.control.repair_guard import (CALL1_EMPTY_REASONING, RepairGuard, classify_call1, recover_empty_reasoning,
                                                score_error_text)
from artifax_agent.sim.differential import _err
from artifax_agent.sim.domain_sampler import interior_points, port_scale, scale_invariant_close, scaled_error

REPO = Path(__file__).resolve().parents[2]


# ----------------------------------------------------------------------------------------------- interior sampler
def test_interior_sampler_survives_correlated_subtraction_and_log_singularities() -> None:
    pts = interior_points([(0.1, 1.0), (0.1, 1.0)], 64, seed=7)  # k_1 and k_2 share one range: ties are possible
    for k1, k2 in pts:
        assert k1 != k2
        assert k1 / (k1 - k2)  # no ZeroDivisionError
    for (x,) in interior_points([(0.0, 1.0)], 64, seed=3):
        assert 0.0 < x < 1.0
        math.log(1.0 - x)       # [0.0]*N and [1.0]*N crash or hit the pole; interior points never do
    with pytest.raises(ZeroDivisionError):
        1.0 / (1.0 - 1.0)       # the failure mode the constant vectors trigger
    assert interior_points([(1e-6, 5e-6), (0.025, 0.06)], 8, seed=1) == interior_points([(1e-6, 5e-6), (0.025, 0.06)], 8, seed=1)
    assert all(1e-6 < a < 5e-6 and 0.025 < b < 0.06 for a, b in interior_points([(1e-6, 5e-6), (0.025, 0.06)], 32))


def test_scale_invariant_tolerance_holds_at_micro_and_macro_scale() -> None:
    assert scale_invariant_close(2.3e-24, 2.3e-24 * (1 + 1e-12), 1e-9)
    assert not scale_invariant_close(2.3e-24, 2.5e-24, 1e-9)          # an absolute 1e-9 would call these equal
    assert scale_invariant_close(1.69e11, 1.69e11 * (1 + 1e-12), 1e-9)
    assert not scale_invariant_close(1.69e11, 1.70e11, 1e-9)
    assert scaled_error(0.0, 1e-30, scale=1.0) < 1e-23                # cancellation noise near 0 is not a huge relative error
    assert port_scale([None, 1e-24, -3e-24]) == 3e-24
    # differential parity: legacy O(1) behaviour is unchanged, a micro-scale port is no longer trivially equal
    assert _err(1.0, 1.0 + 1e-12) == pytest.approx(1e-12 / (1.0 + 1e-12))
    assert _err(2.3e-24, 2.5e-24, scale=2.5e-24) > 1e-2
    assert _err(2.3e-24, 2.5e-24) < 1e-11                              # without the port scale the floor of 1 hides it


# ------------------------------------------------------------------------------------------------- repair guard
def test_repair_guard_rolls_back_when_attempt_two_triples_errors() -> None:
    g = RepairGuard()
    first = "E_UNIT_MISMATCH: a; E_UNBOUND_SYMBOL: b"
    worse = "E_UNIT_MISMATCH: a; E_UNBOUND_SYMBOL: b; E_UNSUPPORTED_SYNTAX: c; E_DOMAIN_POLE: d; E_UNIT_MISMATCH: e; E_UNBOUND_SYMBOL: f"
    assert score_error_text(worse) > score_error_text(first) > 0
    assert g.observe(first, context="inv-1") is True
    assert g.observe(worse, context="inv-2") is False and g.regressed and g.rollbacks == 1
    assert g.feedback() == (first, "inv-1")                            # the next prompt carries the better candidate
    assert g.observe("E_UNIT_MISMATCH: a", context="inv-3") is True and g.feedback()[1] == "inv-3"
    assert score_error_text("no JSON object") > score_error_text(worse)
    assert score_error_text("") == 0


def test_call1_empty_reasoning_is_classified_and_recovered_not_a_parse_failure() -> None:
    assert classify_call1("", output_tokens=4096) == CALL1_EMPTY_REASONING == "CALL1_EMPTY_REASONING"
    assert classify_call1("   ", reasoning_tokens=900) == CALL1_EMPTY_REASONING
    assert classify_call1("final law ...", output_tokens=10) is None and classify_call1("") is None
    events: list[tuple[str, dict]] = []
    replies = iter([("", 4096), ("F = m*a, claim F <= 3 N", 120)])
    seen: list[str] = []

    def call(brief: str) -> tuple[str, int]:
        seen.append(brief)
        return next(replies)

    out = recover_empty_reasoning("brief", call, emit=lambda k, p: events.append((k, p)), step="PROPOSE")
    assert out.startswith("F = m*a") and events[0][0] == CALL1_EMPTY_REASONING and len(seen) == 2 and "Answer now" in seen[1]
    assert recover_empty_reasoning("b", lambda _b: ("", 50), step="s") == ""   # still empty: the caller fails with the Call-1 code


def test_translate_rolls_back_and_two_stage_recovers_empty_reasoning(tmp_path) -> None:
    from artifax_agent.control import llm_agent as la

    class Agent(la.OuterLLMAgent):
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []
            self.n = 0

        def _emit(self, kind, payload):
            self.events.append((kind, payload))

        def reason(self, step, brief, *, cycle_id):
            self.n += 1
            text = "" if self.n == 1 else "law"
            return la.ReasoningArtifact(step=step, cycle_id=cycle_id, model_id="m", text=text, input_tokens=1, output_tokens=4096,
                                        reservation_id="")

        def translate(self, step, source_text, model, inventory, **kw):
            return "ok"

    a = Agent()
    assert a.two_stage("PROPOSE_HYPOTHESIS", "brief", object, {}, cycle_id=1)[0] == "ok"
    assert [k for k, _ in a.events] == [CALL1_EMPTY_REASONING] and a.n == 2

    b = Agent()
    b.reason = lambda *a_, **k_: la.ReasoningArtifact(step="INIT_LOCK", cycle_id=1, model_id="m", text="", input_tokens=1, output_tokens=9,
                                                      reservation_id="")
    with pytest.raises(la.TranslationFailed) as ei:
        b.two_stage("INIT_LOCK", "brief", object, {}, cycle_id=1)
    assert CALL1_EMPTY_REASONING in str(ei.value) and "no JSON" not in str(ei.value)


def test_translate_feeds_back_the_best_attempt_after_a_regression() -> None:
    from types import SimpleNamespace

    from pydantic import BaseModel

    from artifax_agent.control import llm_agent as la

    class M(BaseModel):
        v: int

    first = "E_UNIT_MISMATCH: a; E_UNBOUND_SYMBOL: b"
    worse = "E_UNIT_MISMATCH: a; E_UNBOUND_SYMBOL: b; E_UNSUPPORTED_SYNTAX: c; E_DOMAIN_POLE: d; E_UNIT_MISMATCH: e; E_UNBOUND_SYMBOL: f"
    problems = iter([first, worse, None])
    prompts: list[str] = []

    class Agent(la.OuterLLMAgent):
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="m")

        def _emit(self, kind, payload):
            self.events.append((kind, payload))

        def _structured(self, *, stage, messages, schema, schema_name, cycle_id):
            prompts.append(messages[-1]["content"])
            return SimpleNamespace(ok=True, parsed={"v": 1}, error=None, input_tokens=1, output_tokens=1, tier_used="fast")

    a = Agent()
    obj = a.translate("PROPOSE_HYPOTHESIS", "src", M, {}, cycle_id=1, validate=lambda _o: next(problems), max_attempts=3)
    assert obj.v == 1 and len(prompts) == 3
    assert first in prompts[1]                       # attempt 2 was told the first problem
    assert first in prompts[2] and "triples" not in prompts[2] and "E_DOMAIN_POLE" not in prompts[2]   # attempt 3 rolled back to it
    assert [k for k, _ in a.events if k == "REPAIR_ROLLBACK"] == ["REPAIR_ROLLBACK"]


# --------------------------------------------------------------------------------------------- input normalizer
def test_input_normalizer_thousands_lhs_and_markup() -> None:
    assert normalize_thousands("T = 1,200 N*m, tau 110,000,000 Pa, rho 2,700 kg/m^3") == \
        "T = 1200 N*m, tau 110000000 Pa, rho 2700 kg/m^3"
    assert normalize_thousands("f(1,200) and 1, 200 and 1,2000") == "f(1,200) and 1, 200 and 1,2000"   # lists are not numbers
    assert strip_lhs("sigma = a/b", "sigma") == "a/b" and strip_lhs("sigma = a/b", "tau") == "sigma = a/b"
    assert strip_lhs("a <= b") == "a <= b" and strip_lhs("y == 2") == "y == 2" and strip_lhs("a/b") == "a/b"
    assert strip_markup(r"T_<sub>max</sub> <i>x</i> 0.25\ \text{mW} \frac{a}{b}") == "T_max x 0.25 mW (a)/(b)"
    assert strip_markup("x<y and y>z") == "x<y and y>z"
    assert normalize_expression_field("sigma = 2,700*<i>L</i>", "sigma") == "2700*L"


def test_lock_fidelity_reads_thousands_grouped_goal_numbers_as_one_value() -> None:
    """Live Test 1 defect: `1,200 N*m` / `2,700 kg/m^3` were scanned as 200 / 700 and the faithful lock was rejected."""
    from types import SimpleNamespace

    from artifax_agent.service.lock import check_numeric_fidelity, placeholder_constants

    def draft(*consts: tuple[str, float]):
        return SimpleNamespace(design_variables=[SimpleNamespace(name="r", lo=0.025, hi=0.06, unit_expr="m")],
                               global_constants=[SimpleNamespace(name=n, value=v) for n, v in consts],
                               objectives=[], constraints=[], governing_equations=[], physical_regime="")

    goal = "torque T = 1,200 N*m, density rho = 2,700 kg/m^3, allowable stress 110,000,000 Pa, radius r in [0.025, 0.060] m."
    ok = draft(("T", 1200.0), ("rho", 2700.0), ("tau_allow", 1.1e8))
    assert check_numeric_fidelity(ok, goal) == [] and placeholder_constants(ok, goal) == []
    assert check_numeric_fidelity(draft(("T", 1000.0), ("rho", 2700.0), ("tau_allow", 1.1e8)), goal)   # a wrong value still fails
    assert check_numeric_fidelity(draft(("T", 200.0), ("rho", 2700.0), ("tau_allow", 1.1e8)), goal)    # the fragment is not the value


def test_exact_decimal_z3_encoding_has_no_binary64_drift() -> None:
    assert exact_decimal(0.1) == Fraction(1, 10) and exact_decimal("4.4e-17") == Fraction(44, 10 ** 18)
    assert exact_z3_real(0.1).as_fraction() == Fraction(1, 10)
    x = z3.Real("x")
    fb = Fraction(0.1)                  # the exact binary64 expansion of the float, off by ~5.55e-18
    binary = z3.RealVal(f"{fb.numerator}/{fb.denominator}")
    assert abs(binary.as_fraction() - Fraction(1, 10)) > Fraction(1, 10 ** 19) and exact_z3_real(fb).as_fraction() != Fraction(1, 10)
    # razor-edge boundary: x == 0.1 satisfies x <= 0.1 exactly under the decimal encoding, but not under the float one
    s = z3.Solver()
    s.add(x == exact_z3_real(0.1), x > exact_z3_real(0.1))
    assert s.check() == z3.unsat
    s2 = z3.Solver()
    s2.add(x == exact_z3_real(0.1), x <= exact_z3_real(0.1))
    assert s2.check() == z3.sat
    s3 = z3.Solver()
    s3.add(x == exact_z3_real(0.1), x < binary)       # the binary64 bound is above 1/10: a spurious 5.5e-18 gap
    assert s3.check() == z3.sat                      # a float-encoded bound would mis-decide the razor-edge case


# ------------------------------------------------------------------------------------------ capability preflight
def test_capability_preflight_catches_unsupported_syntax_at_zero_cost() -> None:
    bad_fn = preflight_expression("foo_cdf(x) + a/b")
    assert [f.code for f in bad_fn] == ["E_UNSUPPORTED_OPERATOR"] and "foo_cdf" in bad_fn[0].detail
    assert preflight_expression("erf(x) + normal_cdf(y) + exp(-s*k*tau) + ln(1 - x) + sqrt(a)") == []   # live registry: supported
    idx = preflight_expression(r"\sum_{i=1}^{n} a_i*x^i")
    assert idx and idx[0].code == "E_UNSUPPORTED_SYNTAX" and "indexed" in idx[0].detail
    dim = preflight_expression("L^k + 2", dimensional_symbols={"L"})
    assert [f.code for f in dim] == ["E_DIMENSIONAL_POW"]
    assert preflight_expression("L^2 + L^0.5", dimensional_symbols={"L"}) == []
    unb = preflight_expression("a/b", known_symbols={"a"})
    assert unb[0].code == "E_UNBOUND_SYMBOL"
    many = preflight_expression("bar(x) + L^k + c", dimensional_symbols={"L"}, known_symbols={"x", "L", "k"})
    hints = ranked_hints(many)
    assert len(hints) == 3 and hints[0].startswith("E_UNSUPPORTED_OPERATOR") and hints[-1].startswith("E_UNBOUND_SYMBOL")
    assert blocking_findings("erf(x)") == [] and blocking_findings("zeta(x)")
    roles = preflight_slot_roles(writable_parameters={"t", "k"}, read_only_parameters={"k"}, ode_dependent=True)
    assert len(roles) == 2 and all(r.code == "E_SLOT_ROLE" for r in roles)
    assert preflight_slot_roles(writable_parameters={"t"}, ode_dependent=False) == []


def test_micro_scale_swept_divisor_below_the_verifier_floor_is_named_with_a_repair() -> None:
    """Live Test 2: `b*h^2` = 2e-17 m^3 is refused by the verifier's absolute 1e-12 divisor floor (NATIVE_HEALING_DOMAIN_MISMATCH)."""
    from artifax_agent.control.capability_preflight import divisor_floor_findings
    from artifax_agent.control.form_projection import _healing_floor_diagnostic

    ranges = {"h": (1e-6, 5e-6), "L": (1e-4, 4e-4), "b": (2e-5, 2e-5), "F": (2e-7, 2e-7), "E": (1.69e11, 1.69e11)}
    f = divisor_floor_findings({"sigma": "6*F*L/(b*h^2)", "delta": "4*F*L^3/(E*b*h^3)"}, ranges)
    assert [x.code for x in f] == ["E_DIVISOR_BELOW_FLOOR"] and "b * h ** 2" in f[0].detail and "sigma" in f[0].detail
    # a divisor of sealed constants only is one known number (exempt); a scaled-unit model clears the floor
    assert divisor_floor_findings({"k": "x/(b*c)"}, {"x": (0.0, 1.0), "b": (1e-30, 1e-30), "c": (2.0, 2.0)}) == []
    scaled = {"h": (1.0, 5.0), "L": (100.0, 400.0), "b": (20.0, 20.0), "F": (0.2, 0.2)}
    assert divisor_floor_findings({"sigma": "6*F*L/(b*h^2)"}, scaled) == []
    form = {"searched": [{"name": n, "low": str(lo), "high": str(hi), "unit": "m"} for n, (lo, hi) in ranges.items() if lo != hi],
            "parameters": [{"name": n, "value": lo, "unit": "1"} for n, (lo, hi) in ranges.items() if lo == hi],
            "formulas": [{"name": "sigma", "expr": "6*F*L/(b*h^2)", "unit": "Pa"}]}
    text = _healing_floor_diagnostic(form, "NATIVE_HEALING_DOMAIN_MISMATCH")
    assert "NATIVE_HEALING_DOMAIN_MISMATCH" in text and "scaled units" in text and "b * h ** 2" in text


def test_planner_infeasibility_message_carries_the_evaluated_numbers() -> None:
    """Live Test 4: R_th = (T_base - T_amb)/Q was the constant 3 K/W against a 0.45 K/W limit; the repair prompt now says so."""
    from types import SimpleNamespace

    from artifax_agent.service.lock_domain import constraint_evidence

    task = SimpleNamespace(
        design_variables=[SimpleNamespace(name="H", lo=0.01, hi=0.06)],
        global_constants=[SimpleNamespace(name=n, value=v) for n, v in (("T_base", 343.0), ("T_amb", 298.0), ("Q", 15.0))],
        objectives=[], governing_equations=[],
        constraints=[SimpleNamespace(constraint_id="rth_limit", metric_port="R_th", comparator="<=", threshold=0.45,
                                     unit_expr="K/W", definition_expr="(T_base - T_amb)/Q", rhs_expr=None),
                     SimpleNamespace(constraint_id="h_cap", metric_port="H", comparator="<=", threshold=0.05, unit_expr="m",
                                     definition_expr=None, rhs_expr=None)])
    ev = constraint_evidence(task)
    assert ev[0] == "R_th is the constant 3 on the whole box (no design variable moves it) but must satisfy <= 0.45"
    assert ev[1].startswith("H spans [0.01, 0.06]")


def test_l3_definition_mismatch_names_an_exact_power_of_ten_unit_prefix_error() -> None:
    """Live Test 2: a scaled-unit stress model returned 0.00123908 against the locked 1.23908e6 Pa (factor 1e-9)."""
    from artifax_agent.consistency.gate_l3_physics import unit_prefix_hint

    assert "x 1e-9" in unit_prefix_hint(0.00123908, 1.23908e6) and "unit-prefix" in unit_prefix_hint(0.00123908, 1.23908e6)
    assert "x 1e6" in unit_prefix_hint(2.5e6, 2.5)
    assert unit_prefix_hint(3.0, 1.0) == "" and unit_prefix_hint(0.0, 1.0) == "" and unit_prefix_hint(-1e3, 1.0) == ""
    assert unit_prefix_hint(1.0000001, 1.0) == ""


def test_lock_validation_refuses_an_unsupported_operator_before_any_falsum_cycle() -> None:
    from artifax_agent.service import engine_preflight, lifecycle  # noqa: F401  (import wiring)
    # lock validation is the shared engine preflight, whose S3 stage runs `blocking_findings` over every locked expression
    assert "run_engine_preflight" in vars(lifecycle)
    assert "blocking_findings" in vars(engine_preflight) and "ranked_hints" in vars(engine_preflight)


# ----------------------------------------------------------------------------------------------- diagnostics card
class _Verdict(__import__("enum").Enum):
    CERTIFIED = "CERTIFIED"


def test_diagnostics_rank_roots_and_keep_the_text_clean() -> None:
    items = ["E_DOMAIN_POLE: denominator crosses 0", "E_UNIT_MISMATCH: m vs s", ("E_UNSUPPORTED_SYNTAX", "indexed sum"),
             "E_UNIT_MISMATCH: m vs s", "E_CASCADE_X: downstream"]
    roots = rank_diagnostics(items)
    assert [r.code for r in roots] == ["E_UNSUPPORTED_SYNTAX", "E_UNIT_MISMATCH", "E_DOMAIN_POLE"]   # root causes, 3 distinct, no dup
    assert truncate_words("the quick brown fox jumps over the dog", 17) == "the quick brown…"
    assert truncate_words("supercalifragilistic", 8) .endswith("…") and len(truncate_words("supercalifragilistic", 8)) == 8
    assert truncate_words("short", 50) == "short"
    assert enum_text(_Verdict.CERTIFIED) == "CERTIFIED" and "_Verdict" in str(_Verdict.CERTIFIED)
    assert prefix_code("E_X_Y", "E_X_Y: E_X_Y: bad") == "E_X_Y: bad" and prefix_code("E_X_Y", "bad") == "E_X_Y: bad"
    assert escape_markdown("a*b T_max `T_max*2`") == r"a\*b T\_max `T_max*2`"
    assert inline_code("a  *  b") == "`a * b`"
    assert scrub_state_indices("d state[1] / dt, state[9]", ["x", "v"]) == "d v / dt, a state variable"
    card = render_card([("E_UNIT_MISMATCH", "E_UNIT_MISMATCH: m vs s", "a*b"), ("E_UNSUPPORTED_SYNTAX", "erf2 is unknown state[0]"),
                        "E_DOMAIN_POLE: " + "word " * 80], max_chars=300, state_names=["T_w"])
    lines = card.splitlines()
    assert len(lines) == 3 and lines[0].startswith("1. `E_UNSUPPORTED_SYNTAX`") and "T\\_w" in lines[0] and "state[" not in card
    assert "`E_UNIT_MISMATCH`: m vs s — `a*b`" in lines[1] and "UNIT_MISMATCH: E_UNIT" not in card
    assert lines[2].endswith("…") and lines[2].count("`") % 2 == 0 and not lines[2].rstrip("…").endswith("wo")


def test_log_text_is_markup_free_and_word_clipped() -> None:
    from artifax_agent.web.log_projector import sanitize_log_text, translation_failure_reason
    out = sanitize_log_text("T_<sub>max</sub> is <i>fine</i> " + "alpha " * 100, max_len=60)
    assert "<" not in out and len(out) <= 60 and out.endswith("…") and out.rstrip("…").endswith("alpha")
    assert translation_failure_reason("reasoning call returned no text [CALL1_EMPTY_REASONING]") == "the reasoning step returned no text"


# ---------------------------------------------------------------------------------------- non-editable wheel
def _maturin() -> list[str] | None:
    exe = shutil.which("maturin")
    if exe:
        return [exe]
    return [sys.executable, "-m", "maturin"] if subprocess.run([sys.executable, "-m", "maturin", "--version"],
                                                              capture_output=True).returncode == 0 else None


_WHEEL_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import artifax_agent, hypo_verify
from pathlib import Path
from artifax_agent.sim.rust_emitter import resolve_runtime_crate
from artifax_agent.extensions.shbt.loader import default_pack_dir
from artifax_agent.web import server
from artifax_agent.control import input_normalizer, repair_guard, capability_preflight, diagnostics
from artifax_agent.sim import domain_sampler
rt = resolve_runtime_crate()
root = Path(sys.argv[1]).resolve()
print(json.dumps({"pkg": str(Path(artifax_agent.__file__).resolve()), "origin": rt[0], "runtime": str(Path(rt[1]).resolve()),
                  "static": (Path(server.STATIC_DIR) / "app.js").is_file(), "pack": Path(default_pack_dir()).is_dir(),
                  "schema": (Path(artifax_agent.__file__).parent / "storage" / "schema.sql").is_file()}))
"""


@pytest.mark.slow
@pytest.mark.xdist_group(name="wheel_build")
def test_non_editable_wheel_resolves_every_bundled_resource_outside_the_checkout(tmp_path) -> None:
    mat = _maturin()
    if mat is None:
        pytest.skip("maturin is not installed")
    cache = Path(os.environ.get("ARTIFAX_WHEEL_TARGET_DIR") or REPO / "target" / "artifax-wheel-test")
    cache.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "wheelhouse"
    res = subprocess.run([*mat, "build", "--release", "--interpreter", sys.executable, "-o", str(out)], cwd=REPO, env={**os.environ, "CARGO_TARGET_DIR": str(cache)},
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1700)
    assert res.returncode == 0, res.stderr[-2000:]
    [wheel] = list(out.glob("artifax_agent-*.whl"))
    site = tmp_path / "site"
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        zf.extractall(site)
    for rel in ("artifax_agent/control/input_normalizer.py", "artifax_agent/control/repair_guard.py",
                "artifax_agent/control/capability_preflight.py", "artifax_agent/control/diagnostics.py",
                "artifax_agent/sim/domain_sampler.py", "artifax_agent/static/app.js", "artifax_agent/storage/schema.sql"):
        assert rel in names, rel
    assert any(n.startswith("artifax_agent/data/shbt_pack/") for n in names)
    work = tmp_path / "elsewhere"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("ARTIFAX_SIM_RUNTIME_DIR", "PYTHONPATH")}
    proc = subprocess.run([sys.executable, "-I", "-c", _WHEEL_CHILD, str(site)], cwd=work, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    assert proc.returncode == 0, proc.stderr[-3000:]
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert Path(info["pkg"]).is_relative_to(site.resolve()) and not Path(info["pkg"]).is_relative_to(REPO)
    assert info["origin"] == "wheel" and Path(info["runtime"]).is_relative_to(site.resolve())
    assert info["static"] and info["pack"] and info["schema"]
