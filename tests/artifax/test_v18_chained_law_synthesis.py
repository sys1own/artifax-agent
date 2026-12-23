"""Chained locked-law synthesis, form-rendered prompts, budget gate, topological progress and diagnostics (offline).

The fixture is a counter-flow shell-and-tube exchanger whose locked equations form a chain
`v_tube -> Re -> Nu -> U -> NTU -> epsilon -> Q_dot` (`Pr` is defined from constants only).
"""
from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from artifax_agent.composition.system_ir import build_system_ir, extend_wiring
from artifax_agent.composition.vault_admission import admit_bundle
from artifax_agent.consistency.gate_l2_domain import (certified_output_ranges, check_l2, refined_reachable_interval)
from artifax_agent.control import llm_agent
from artifax_agent.control.dag_synthesis import build_locked_law_form, locked_law_order
from artifax_agent.control.form_projection import (form_guidance, preflight_form, sanitize_reserved_identifiers)
from artifax_agent.control.llm_agent import OuterLLMAgent, TranslationFailed
from artifax_agent.control.loop_recovery import LoopController, halt_reason
from artifax_agent.control.sound_bounds import (canonical_source_quote, normalize_form, positive_denominator_rewrite,
                                               preflight_with_rewrite, repair_claim_bound, snap_input_boxes)
from artifax_agent.falsum_seam.client import MODE_A_FALLBACK_MAX_TOKENS, FalsumSeam
from artifax_agent.composition.rhs_expr import rhs_ast
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.schemas.system_ir import FidelityTier
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.web.log_projector import ProjectorContext, project_event, translation_failure_reason

SWEEP = "PARAM_SWEEP_UNIVERSAL"
CHAIN = ["v_tube", "Re", "Nu", "U", "NTU", "epsilon", "Q_dot"]
EPSILON = ("(1 - exp(-NTU*(1 - m_dot_h/m_dot_c))) / (1 - (m_dot_h/m_dot_c)*exp(-NTU*(1 - m_dot_h/m_dot_c)))")

CONSTANTS = [("m_dot_h", 1.5, "kg/s"), ("m_dot_c", 1.8, "kg/s"), ("rho_t", 990, "kg/m^3"), ("mu_t", 6e-4, "Pa*s"),
             ("cp", 4180, "J/(kg*K)"), ("k_f", 0.63, "W/(m*K)"), ("h_o", 3000, "W/(m^2*K)"),
             ("R_wall", 1e-4, "m^2*K/W"), ("dT_in", 60, "K")]
EQUATIONS = [("v_tube", "v_tube", "m_dot_h/(rho_t*N_t*pi*D_i^2/4)", "m/s"),
             ("reynolds", "Re", "rho_t*v_tube*D_i/mu_t", "1"),
             ("prandtl", "Pr", "mu_t*cp/k_f", "1"),
             ("nusselt", "Nu", "0.023*Re^0.8*Pr^0.3", "1"),
             ("overall_u", "U", "1/(R_wall+D_i/(Nu*k_f)+1/h_o)", "W/(m^2*K)"),
             ("ntu", "NTU", "U*pi*D_i*L*N_t/(m_dot_h*cp)", "1"),
             ("effectiveness", "epsilon", EPSILON, "1"),
             ("heat_duty", "Q_dot", "epsilon*m_dot_h*cp*dT_in", "W")]


def _task():
    draft = TaskSpecDraft(
        task_id="shell_tube_hx", physical_regime="steady counter-flow shell and tube", required_subsystems=("exchanger",),
        design_variables=tuple(DesignVariableDraft(name=n, unit_expr=u, lo=a, hi=b) for n, u, a, b in
                               (("D_i", "m", 0.01, 0.025), ("L", "m", 1.0, 6.0), ("N_t", "1", 10, 60))),
        objectives=(ObjectiveDraft(objective_id="max_q", metric_port="Q_dot", direction="MAXIMIZE", unit_expr="W",
                                   hypervolume_ref=0),),
        constraints=(ConstraintDraft(constraint_id="q_min", description="duty", metric_port="Q_dot", comparator=">=",
                                     threshold=150000, unit_expr="W"),),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in CONSTANTS),
        governing_equations=tuple(GoverningEquationDraft(equation_id=i, lhs_expr=lhs, rhs_expr=rhs, unit_expr=u)
                                  for i, lhs, rhs, u in EQUATIONS))
    return draft_to_task_spec(draft, "shell and tube heat exchanger")


# ------------------------------------------------------------------------------------------- interval propagation
def test_refined_enclosure_is_sound_and_far_tighter_than_naive_for_a_repeated_variable() -> None:
    ast = rhs_ast(EPSILON.replace("m_dot_h/m_dot_c", "0.8333333333333334"))
    lo, hi = refined_reachable_interval(ast, {"NTU": (0.1, 20.0)})
    true = lambda n: (1 - math.exp(-n / 6)) / (1 - (5 / 6) * math.exp(-n / 6))
    assert lo <= true(0.1) <= true(20.0) <= hi
    assert lo > 0.9 * true(0.1) and hi < 1.1 * true(20.0)


def test_locked_law_order_is_topological_inlines_constants_and_fails_closed_on_cycles() -> None:
    task = _task()
    assert locked_law_order(task, ["Q_dot"], {}) == CHAIN
    assert locked_law_order(task, ["Q_dot"], {"v_tube": 1, "Re": 1, "Nu": 1}) == CHAIN[3:]
    assert build_locked_law_form(task, "Re", {}) is None          # v_tube is not certified yet
    cyclic = task.model_copy(update={"governing_equations": tuple(
        e.model_copy(update={"rhs_expr": "rho_t*v_tube*D_i/mu_t + 0*Q_dot"}) if e.lhs_expr == "Re" else e
        for e in task.governing_equations)})
    assert locked_law_order(cyclic, ["Q_dot"], {}) == ["v_tube"]   # nothing on the cycle, only what feeds it


def test_locked_law_chain_certifies_step_by_step_with_full_coverage(tmp_path) -> None:
    """Every step, `epsilon` included, certifies through Mode B with zero verifier tokens and FULL_COVERAGE."""
    task = _task()
    seam = FalsumSeam(tmp_path / "vault")
    components, wires, ir = [], (), None
    for cycle, symbol in enumerate(CHAIN, start=1):
        built = build_locked_law_form(task, symbol, certified_output_ranges(ir))
        assert built is not None, symbol
        form, problem, _notes = preflight_with_rewrite(built[0], target_id=SWEEP, constructive=True)
        assert problem is None, (symbol, str(problem))
        env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=form, cycle_id=cycle)
        assert env.llm_telemetry.call_count == 0
        component = admit_bundle(seam.workspace_root, env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3,
                                 component_id=f"def_{symbol.lower()}", subsystem_tag="exchanger",
                                 fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION, cycle_id=cycle).component
        wires, unresolved = extend_wiring(task, components, wires, component)
        assert not unresolved
        components.append(component)
        ir = build_system_ir(task, components, wires, snapshot_seq=cycle, parent_digest=ir.model_blake3 if ir else None)
        level, overlap, gaps = check_l2(ir, component.component_id)
        assert level.passed and overlap == "FULL_COVERAGE", (symbol, gaps)
    ranges = certified_output_ranges(ir)
    # a sound enclosure of the composed chain: positive, and only slightly above the physical ceiling of 1
    assert 0.0 < ranges["epsilon"][0] < ranges["epsilon"][1] <= 1.05
    assert ranges["Nu"][0] > 0.0


def test_denominator_floor_is_only_added_when_interval_arithmetic_proves_it() -> None:
    base = {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "e",
            "quantifier": "forall_domain", "parameters": [], "extrema": [], "claim_unit": "1", "source_quote": "",
            "searched": [{"name": "x", "unit": "1", "low": "0.1", "high": "20"}],
            "conditions": [{"lhs": "y", "op": "<=", "rhs": "2"}]}
    provable = {**base, "formulas": [{"name": "y", "unit": "1", "expr": "1/(1 - 0.5*exp(-x))"}]}
    rewritten, notes = positive_denominator_rewrite(provable)
    assert notes and "max(" in rewritten["formulas"][0]["expr"]
    pole = {**base, "formulas": [{"name": "y", "unit": "1", "expr": "1/(1 - 2*exp(-x))"}]}
    assert positive_denominator_rewrite(pole) == (pole, [])


# ------------------------------------------------------------------------------- prompt rendering, reserved names
def _sweep(expr: str = "a*x", bound: str = "1", op: str = "<=", quote: str = "") -> dict:
    return {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "sweep of y",
            "quantifier": "forall_domain", "parameters": [{"name": "a", "unit": "1", "value": "2"}],
            "searched": [{"name": "x", "unit": "1", "low": "1", "high": "4"}],
            "formulas": [{"name": "y", "unit": "1", "expr": expr}], "extrema": [],
            "conditions": [{"lhs": "y", "op": op, "rhs": bound}], "claim_unit": "1", "source_quote": quote}


@pytest.mark.parametrize("quote", [
    "For every x in [1, 4], 1 <= y <= 100000 and y <= 10",                  # E_DROPPED_REGIME_BRANCH bait
    "With k = 3.14159265358979 and x <= 71.2809126740622, y <= 10",           # E_NUMERIC_LITERAL_LOST bait
    "y <= 10 and the pressure never exceeds 5 and efficiency is at least 0.9",   # E_GAMED_CLAIM_DEMOTION bait
])
def test_the_prompt_is_rendered_from_the_form_never_from_model_prose(quote) -> None:
    form, _notes = normalize_form(_sweep(bound="10", quote=quote), constructive=True)
    assert form["source_quote"] == "For every x in [1, 4] 1, y <= 10 1" == canonical_source_quote(form)
    assert preflight_form(form, target_id=SWEEP, deep=True) is None


def test_declared_pi_and_e_are_removed_and_the_literal_becomes_pi() -> None:
    form = _sweep("pi*x + 0*e + 3.14159265358979", bound="20")
    form["parameters"] = [{"name": "pi", "unit": "1", "value": "3.14159265358979"},
                          {"name": "e", "unit": "1", "value": "2.718281828459045"}]
    clean, notes = sanitize_reserved_identifiers(form)
    assert clean["parameters"] == [] and notes
    assert clean["formulas"][0]["expr"] == "pi*x + 0*e_euler + pi"
    other = _sweep("e*x", bound="20")
    other["parameters"] = [{"name": "e", "unit": "1", "value": "3"}]
    renamed, _ = sanitize_reserved_identifiers(other)          # a genuine user quantity called `e` is renamed, not dropped
    assert renamed["parameters"][0]["name"] == "e_val" and renamed["formulas"][0]["expr"] == "e_val*x"
    assert "never declare `pi`/`e`" in form_guidance(SWEEP)


def test_claim_repair_snapping_and_the_users_own_claim() -> None:
    false_bound = _sweep(bound="5")
    repaired, notes = repair_claim_bound(false_bound, {})
    assert notes and float(repaired["conditions"][0]["rhs"]) >= 8.0
    assert repair_claim_bound(false_bound, {"y": [5.0]}) == (false_bound, [])      # a locked requirement is never edited
    snapped, moved = snap_input_boxes(_sweep(), {"x": (2.0000000000001, 3.0, "1")})
    assert moved and (snapped["searched"][0]["low"], snapped["searched"][0]["high"]) == ("2", "3")
    untouched, notes = normalize_form(false_bound, constructive=False, ranges={"x": (2.0, 3.0, "1")})
    assert not notes and untouched["conditions"] == false_bound["conditions"] and untouched["searched"] == false_bound["searched"]


# ------------------------------------------------------------------------------- repair vs fallback budget gate
def _agent(headroom: list[int], events: list, *, tokens: int = 1500) -> OuterLLMAgent:
    class _Agent(OuterLLMAgent):
        def __init__(self) -> None:
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="f")
            self.governor = SimpleNamespace(cycle_headroom_tokens=lambda cid: headroom[0])
            self.projection_failures, self.mode_a_attempts, self.projection_memory = {}, {}, {}

        def _emit(self, kind, payload):
            events.append((kind, dict(payload)))

        def _structured(self, **kw):
            headroom[0] -= tokens
            return SimpleNamespace(ok=True, parsed={"schema_version": "x"}, error="", input_tokens=tokens,
                                   output_tokens=0, tier_used="fast")

    return _Agent()


def _proposal(brief=None):
    return SimpleNamespace(falsum_target_id=SWEEP, addresses_bottleneck_id="B1:x", nl_hypothesis_brief=brief,
                           target_subsystem="s", model_copy=lambda update: SimpleNamespace(**update))


@pytest.mark.parametrize("room", [MODE_A_FALLBACK_MAX_TOKENS + 1_000, MODE_A_FALLBACK_MAX_TOKENS + 7_000, 200_000, 9_000])
def test_repair_never_stops_for_a_fallback_that_is_then_skipped_for_budget(monkeypatch, room) -> None:
    events: list = []
    headroom = [room]
    agent = _agent(headroom, events)
    monkeypatch.setattr(llm_agent, "preflight_form", lambda form, **kw: f"rejection {headroom[0]}")
    agent.translate = lambda *a, **k: SimpleNamespace(nl_hypothesis_brief="one atomic claim")
    key = agent._mode_key(_proposal())
    refused, need = agent._fallback_gate(_proposal(), key, 1)
    with pytest.raises(TranslationFailed):
        agent.project_target_form("r", SWEEP, {}, cycle_id=1, reserve_tokens=need if refused is None else 0)
    stopped_for_fallback = [p for k, p in events if k == "TARGET_FORM_REPAIR_STOPPED" and p["reserve_tokens"]]
    fallback = agent._mode_a_fallback(_proposal(), "r", {}, key, 1)
    if stopped_for_fallback:
        assert fallback is not None, "budget was kept back for a fallback that then could not run"
    if refused == "CYCLE_HEADROOM":
        assert not stopped_for_fallback        # nothing is held back for an unaffordable fallback: repair gets it all


def test_cooldown_releases_the_reserve_to_the_repair() -> None:
    agent = _agent([500_000], [])
    agent.mode_a_cooldown = {agent._mode_key(_proposal()): 4}
    assert agent._fallback_gate(_proposal(), agent._mode_key(_proposal()), 3)[0] == "COOLDOWN"


# -------------------------------------------------------------------------------------------- progress tracking
def _record(loop: LoopController, cycle: int, outcome: str, **kw):
    return loop.record(cycle=cycle, bottleneck_id="B1:q_min", action="NEW_SUBSYSTEM_MODEL", mode="MODE_B_STRUCTURED",
                       outcome=outcome, detail="", progress=False, graph_key=(), open_bottlenecks=["B1:q_min"], **kw)


def test_an_advancing_commit_restarts_the_ladder() -> None:
    loop = LoopController()
    for cycle in (1, 2):
        _record(loop, cycle, "PROPOSAL_UNTRANSLATABLE")
    assert loop.state["escalation"] and loop.halt is None
    for cycle in (4, 5, 6, 7, 8):
        assert _record(loop, cycle, "COMMITTED", intermediate=True, advancing=True) == (None, None)
    assert not loop.state["escalation"] and loop.halt is None
    _record(loop, 9, "PROPOSAL_UNTRANSLATABLE")     # one failure after progress is not a halt
    assert loop.halt is None and (loop.plan is None or loop.plan.rung < 3)


def test_halt_reason_never_lists_committed_as_a_failure() -> None:
    history = [{"outcome": "COMMITTED", "progress": False}, {"outcome": "PROPOSAL_UNTRANSLATABLE", "progress": False},
               {"outcome": "PROPOSAL_UNTRANSLATABLE", "progress": False}]
    text = halt_reason(history, [{}])
    assert "COMMITTED" not in text and "2 of the last 2" in text
    assert "COMMITTED" not in halt_reason([{"outcome": "COMMITTED", "progress": False}] * 3, [{}])


# ------------------------------------------------------------------------------------------------- diagnostics
def test_a_zero_reaching_divisor_without_subtraction_is_named_with_its_certified_range() -> None:
    form = {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "problem_summary": "u",
            "quantifier": "forall_domain", "parameters": [{"name": "c", "unit": "1", "value": "1"}],
            "searched": [{"name": "Nu", "unit": "1", "low": "0", "high": "400"}],
            "formulas": [{"name": "r", "unit": "1", "expr": "c + 1/Nu"}], "extrema": [],
            "conditions": [{"lhs": "r", "op": "<=", "rhs": "1000000"}], "claim_unit": "1",
            "source_quote": "For every Nu in [0, 400] 1, r <= 1000000 1"}
    binding = {"certified_ranges": {"Nu": [43.7, 442.0, "1"]}, "locked_constants": {"c": (1.0, "1")}}
    problem = preflight_form(form, target_id=SWEEP, deep=True, binding=binding)
    assert problem is not None and problem.diagnosis == "DIVISOR_REACHES_ZERO"
    assert "`Nu` with box [0, 400]" in problem and "[43.7, 442]" in problem and "A(x) - B(x)" not in problem


@pytest.mark.parametrize("error, expected", [
    ("E_DROPPED_REGIME_BRANCH (equations:eq_Pr): interval '1 <= U <= 100000' is missing", "E_DROPPED_REGIME_BRANCH"),
    ("E_NUMERIC_LITERAL_LOST: literal 71.28 is missing", "E_NUMERIC_LITERAL_LOST"),
    ("E_GAMED_CLAIM_DEMOTION: clause not covered, field required", "E_GAMED_CLAIM_DEMOTION"),
    ("E_SCHEMA at quantities.7.name: Value error, reserved identifier: 'pi'", "reserved name"),
])
def test_fidelity_errors_are_not_reported_as_schema_errors(error, expected) -> None:
    reason = translation_failure_reason(error)
    assert expected in reason and "expected schema" not in reason
    ctx = ProjectorContext(project_id="p")
    line = {"kind": "TARGET_FORM_PREFLIGHT_REJECTED", "cycle": 3, "ts": "2026-12-19T10:00:00Z", "error": error,
            "code": "E_SCHEMA", "attempt": 1, "max_attempts": 4}
    assert expected in json.dumps([f.data for f in project_event(line, ctx)])


def test_a_declared_pi_constant_is_dropped_at_the_lock_in_favour_of_the_builtin() -> None:
    from artifax_agent.service.lock_domain import rename_reserved_symbols

    draft = TaskSpecDraft(
        task_id="fin_rod", physical_regime="fin", required_subsystems=("fin",),
        design_variables=(DesignVariableDraft(name="D", unit_expr="m", lo=0.01, hi=0.04),),
        objectives=(ObjectiveDraft(objective_id="mass", metric_port="m", direction="MINIMIZE", unit_expr="kg",
                                   hypervolume_ref=1, definition_expr="rho*pi*D^2/4*H"),),
        global_constants=(ConstantDraft(name="pi", value=3.14159, unit_expr="1"),
                          ConstantDraft(name="rho", value=2700, unit_expr="kg/m^3"),
                          ConstantDraft(name="H", value=0.1, unit_expr="m")))
    fixed, mapping = rename_reserved_symbols(draft)
    assert [c.name for c in fixed.global_constants] == ["rho", "H"] and "pi" in mapping
    assert fixed.objectives[0].definition_expr == "rho*pi*D^2/4*H"
    assert "pi" not in draft_to_task_spec(fixed, "fin").global_constants
    assert rename_reserved_symbols(fixed) == (fixed, {})
    rough = draft.model_copy(update={"global_constants": (ConstantDraft(name="pi", value=3.0, unit_expr="1"),
                                                         *draft.global_constants[1:])})
    kept, renamed = rename_reserved_symbols(rough)          # a user quantity that merely shares the name is renamed
    assert renamed == {"pi": "pi_var"} and kept.global_constants[0].name == "pi_var"


def test_an_optional_upgrade_is_retired_after_two_attempts_so_it_cannot_halt_a_closed_model() -> None:
    from types import SimpleNamespace

    from artifax_agent.control.fsm import ArtifaxFSM

    fsm = SimpleNamespace(ctx={"examined_upgrades": []}, cycle_id=4,
                          record=SimpleNamespace(notes=[], outcome="COMMITTED"),
                          _current_bottleneck=lambda: "B4:mass_law")
    ArtifaxFSM._retire_spent_upgrade(fsm, False)                      # an open metric: nothing is retired
    assert fsm.ctx == {"examined_upgrades": []}
    fsm.record.outcome = "PROPOSAL_UNTRANSLATABLE"                    # never reached the verifier: no attempt
    ArtifaxFSM._retire_spent_upgrade(fsm, True)
    ArtifaxFSM._retire_spent_upgrade(fsm, True)
    assert fsm.ctx == {"examined_upgrades": []}
    fsm.record.outcome = "FALSUM_INCONCLUSIVE_UNVERIFIED"
    fsm.ctx["last_failure"] = {"cycle": 4, "code": "UNIQUENESS_FAILED:EXACT_ALGEBRAIC_DUPLICATE"}
    ArtifaxFSM._retire_spent_upgrade(fsm, True)
    assert fsm.ctx["examined_upgrades"] == []                        # one retry is still allowed
    fsm.record.outcome = "COMMITTED"
    ArtifaxFSM._retire_spent_upgrade(fsm, True)
    assert fsm.ctx["examined_upgrades"] == ["mass_law"] and "retired" in fsm.record.notes[0]


def test_halt_reason_names_unhelpful_commits_rather_than_projection_exhaustion() -> None:
    history = [{"outcome": "UNIQUENESS_FAILED:EXACT_ALGEBRAIC_DUPLICATE", "progress": False},
               {"outcome": "COMMITTED", "progress": False}, {"outcome": "COMMITTED", "progress": False}]
    reason = halt_reason(history, [{}])
    assert reason.startswith("no open metric closed: 2 certified") and "projection exhaustion" not in reason
