"""Large locked specifications: the pinned block borrows brief headroom instead of crashing (offline, zero tokens).

The fixture is a counter-flow shell-and-tube exchanger (10 constants, 10 locked equations, 4 constraints, 2 objectives)
with the verbose regime and repeated definitions a real lock carries, plus a 15-equation stress variant.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from hypo_verify.llm.budget import estimate_prompt_tokens

from artifax_agent import cli
from artifax_agent.composition.rhs_expr import RhsError, parse_rhs
from artifax_agent.control.bottleneck import Bottleneck, rank_bottlenecks
from artifax_agent.control.cycle_brief import (BLOCK_A_HARD_CAP, BLOCK_CAPS, BLOCK_FLOORS, MAX_BRIEF_TOKENS,
                                               PROMPT_OVERHEAD_TOKENS, _fit_model, block_a, build_brief,
                                               estimate_tokens)
from artifax_agent.control.dag_synthesis import build_locked_law_form, locked_law_order, unbounded_locked_laws
from artifax_agent.control.direct_definition import definition_of
from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.control.llm_agent import REASONING_SYSTEM
from artifax_agent.control.repair_guard import COMPACT_RETRY_DIRECTIVE
from artifax_agent.control.sound_bounds import canonical_source_quote, preflight_with_rewrite
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.governance.budget_governor import ledger_spend
from artifax_agent.schemas.errors import ConfigError
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.schemas.system_ir import SlotRole
from artifax_agent.service.design_dependence import dependency_map, independent_constraints
from artifax_agent.service.lock import draft_to_task_spec, drop_redundant_definitions
from tests.artifax.campaign import setup_campaign
from tests.artifax.test_e2e_ramjet import DRAFT

GOAL = ("Design a counter-flow shell-and-tube heat exchanger: T_h_in = 360 K, m_dot_h = 1.5 kg/s, T_c_in = 295 K, "
        "m_dot_c = 1.8 kg/s. D_i in [0.008, 0.025] m, L in [1.0, 4.5] m, N_t in [20, 120]. c_p = 4184 J/(kg*K), "
        "rho = 990 kg/m^3, mu = 6.5e-4 Pa*s, k_f = 0.64 W/(m*K), f_D = 0.025, R_wall = 1.5e-4 m^2*K/W. Maximize Q_dot "
        "and minimize P_pump with Q_dot >= 150000 W, dP_tube <= 35000 Pa and v_tube in [0.5, 2.5] m/s.")
DVS = (("D_i", "m", 0.008, 0.025), ("L", "m", 1.0, 4.5), ("N_t", "1", 20, 120))
CONSTANTS = (("T_h_in", 360, "K"), ("T_c_in", 295, "K"), ("m_dot_h", 1.5, "kg/s"), ("m_dot_c", 1.8, "kg/s"),
             ("c_p", 4184, "J/(kg*K)"), ("rho", 990, "kg/m^3"), ("mu", 6.5e-4, "Pa*s"), ("k_f", 0.64, "W/(m*K)"),
             ("f_D", 0.025, "1"), ("R_wall", 1.5e-4, "m^2*K/W"))
EPSILON = ("(1 - exp(-NTU*(1 - m_dot_h/m_dot_c))) / (1 - (m_dot_h/m_dot_c)*exp(-NTU*(1 - m_dot_h/m_dot_c)))")
CHAIN = (("v_tube", "4*m_dot_h/(rho*pi*D_i^2*N_t)", "m/s"), ("Re", "rho*v_tube*D_i/mu", "1"), ("Pr", "c_p*mu/k_f", "1"),
         ("Nu", "0.023*Re^0.8*Pr^0.4", "1"), ("U", "1/(D_i/(Nu*k_f) + R_wall)", "W/(m^2*K)"),
         ("NTU", "U*pi*D_i*L*N_t/(m_dot_h*c_p)", "1"), ("epsilon", EPSILON, "1"),
         ("Q_dot", "epsilon*m_dot_h*c_p*(T_h_in - T_c_in)", "W"), ("dP_tube", "f_D*(L/D_i)*rho*v_tube^2/2", "Pa"),
         ("P_pump", "m_dot_h*dP_tube/rho", "W"))
STRESS = (("A_ht", "pi*D_i*L*N_t", "m^2"), ("h_i", "Nu*k_f/D_i", "W/(m^2*K)"), ("C_h", "m_dot_h*c_p", "W/K"),
          ("Q_max", "C_h*(T_h_in - T_c_in)", "W"), ("T_h_out", "T_h_in - Q_dot/C_h", "K"))
ESSAY = ("Steady single-pass counter-flow exchanger with turbulent tube flow above Re = 4000. "
         + "The engineering context is broad and the designer should weigh fouling, manufacturing and service life. " * 9
         + "Water properties are constant.")[:1200]
_V = "(4*m_dot_h/(rho*pi*D_i^2*N_t))"
_U = f"(1/(D_i/((0.023*(rho*{_V}*D_i/mu)^0.8*(c_p*mu/k_f)^0.4)*k_f) + R_wall))"
_NTU = f"({_U}*pi*D_i*L*N_t/(m_dot_h*c_p))"
_EPS = f"((1 - exp(-{_NTU}*(1 - m_dot_h/m_dot_c))) / (1 - (m_dot_h/m_dot_c)*exp(-{_NTU}*(1 - m_dot_h/m_dot_c))))"
#: the fully inlined formulas a lock carries when it states the metrics by definition_expr and no equations
INLINED = {"Q_dot": f"{_EPS}*m_dot_h*c_p*(T_h_in - T_c_in)", "dP_tube": f"f_D*(L/D_i)*rho*{_V}^2/2", "v_tube": _V,
           "P_pump": f"m_dot_h*(f_D*(L/D_i)*rho*{_V}^2/2)/rho"}
ASSUMED = tuple((f"assumed_material_property_{i}", i + 0.5, "W/(m*K)") for i in range(30))


def _draft(equations=CHAIN, *, regime="steady counter-flow", definitions=False, constants=CONSTANTS, dvs=DVS):
    table = INLINED if definitions == "inlined" else {s: e for s, e, _u in equations}
    define = table.get if definitions else (lambda _port: None)
    return TaskSpecDraft(
        task_id="shell_tube_hx", physical_regime=regime, required_subsystems=("exchanger",),
        design_variables=tuple(DesignVariableDraft(name=n, unit_expr=u, lo=a, hi=b) for n, u, a, b in dvs),
        objectives=(ObjectiveDraft(objective_id="maximize_heat_transfer_rate", metric_port="Q_dot", direction="MAXIMIZE",
                                   unit_expr="W", hypervolume_ref=0, definition_expr=define("Q_dot")),
                    ObjectiveDraft(objective_id="minimize_tube_side_pumping_power", metric_port="P_pump",
                                   direction="MINIMIZE", unit_expr="W", hypervolume_ref=5000,
                                   definition_expr=define("P_pump"))),
        constraints=tuple(ConstraintDraft(constraint_id=i, description=i, metric_port=p, comparator=c, threshold=t,
                                          unit_expr=u, definition_expr=define(p))
                          for i, p, c, t, u in (("heat_duty_floor", "Q_dot", ">=", 150000, "W"),
                                                ("tube_pressure_drop_limit", "dP_tube", "<=", 35000, "Pa"),
                                                ("tube_velocity_floor", "v_tube", ">=", 0.5, "m/s"),
                                                ("tube_velocity_ceiling", "v_tube", "<=", 2.5, "m/s"))),
        global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in constants),
        governing_equations=tuple(GoverningEquationDraft(equation_id=f"eq_{s}", lhs_expr=s, rhs_expr=e, unit_expr=u)
                                  for s, e, u in equations))


def _task(**kw):
    return draft_to_task_spec(_draft(**kw), GOAL)


def _assert_lossless(a: str, task) -> None:
    for d in task.design_variables:
        assert f"{d.name} in [{d.lo:.10g}, {d.hi:.10g}] {d.unit_expr}" in a
    for name, (value, unit) in ((n, v[:2]) for n, v in task.global_constants.items()):
        assert f"{name} = {value:.10g} {unit}" in a
    for o in task.objectives:
        assert f"{o.objective_id}: {o.direction} {o.metric_port} [{o.unit_expr}]" in a
    for k in task.constraints:
        assert f"{k.constraint_id}: {k.metric_port}" in a and f"{k.comparator} {k.threshold:.10g} {k.unit_expr}" in a
    for eq in task.governing_equations:
        assert f"{eq.equation_id}: {eq.lhs_expr} = {eq.rhs_expr} [{eq.unit_expr}]" in a
    for item in (*task.objectives, *task.constraints):
        if item.definition_expr:
            assert item.definition_expr in a, item.metric_port


def _crowded_brief(task):
    """Every flexible block filled far past its cap."""
    noisy = [Bottleneck(f"B1:m{i}", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "x" * 300, {}) for i in range(60)]
    return build_brief(task, None, front=[], bottlenecks=noisy, refutations=[], phase="EXPLORE_SUBSYSTEM",
                       directive="decide the next law " * 800, l3_notes=["n" * 800] * 10,
                       rejections=["E_CODE something went wrong " * 10] * 8, recovery="change the approach " * 200,
                       problem_space_block="\n".join(["# P. map"] + ["certified limit " * 12] * 60))


def _wire_tokens(brief) -> int:
    return estimate_prompt_tokens([{"role": "system", "content": REASONING_SYSTEM},
                                   {"role": "user", "content": brief.text + COMPACT_RETRY_DIRECTIVE}])


@pytest.mark.parametrize("kw", [
    dict(equations=CHAIN, definitions="governing", regime=ESSAY),                           # 10 constants, 10 equations
    dict(equations=CHAIN + STRESS, definitions="governing", regime=ESSAY),                  # 15 equations
    dict(equations=CHAIN + STRESS, definitions="governing", regime=ESSAY, constants=CONSTANTS + ASSUMED),
    dict(equations=(), definitions="inlined", regime=ESSAY, constants=CONSTANTS + ASSUMED),
], ids=["10-equations", "15-equations", "15-equations-40-constants", "inlined-definitions"])
def test_a_large_spine_builds_losslessly_and_the_whole_prompt_stays_in_budget(kw) -> None:
    task = _task(**kw)
    brief = _crowded_brief(task)
    a = brief.blocks["A"]
    assert estimate_tokens(a) <= BLOCK_A_HARD_CAP
    _assert_lossless(a, task)
    assert _wire_tokens(brief) <= MAX_BRIEF_TOKENS
    for k in ("C", "P", "E"):          # nothing vanishes, however large the spine is
        assert estimate_tokens(brief.blocks[k]) > 100, k


def test_a_spine_over_its_nominal_size_borrows_from_the_flexible_blocks() -> None:
    wide = CONSTANTS + tuple((f"material_property_constant_{i}", i + 0.5, "W/(m*K)") for i in range(90))
    task = _task(definitions="governing", constants=wide)
    brief = _crowded_brief(task)
    assert BLOCK_CAPS["A"] < estimate_tokens(brief.blocks["A"]) <= BLOCK_A_HARD_CAP
    _assert_lossless(brief.blocks["A"], task)
    assert estimate_tokens(brief.blocks["P"]) < BLOCK_CAPS["P"]                   # the map gives up headroom first
    assert estimate_tokens(brief.blocks["E"]) > BLOCK_FLOORS["E"]                 # the directive gives it up last
    assert _wire_tokens(brief) <= MAX_BRIEF_TOKENS


def test_compaction_keeps_quantitative_regime_text_and_prints_each_formula_once() -> None:
    task = _task(regime=ESSAY, definitions="governing")
    full, compact = block_a(task), block_a(task, compact_regime=True)
    assert "service life" in full and "service life" not in compact
    assert "above Re = 4000" in compact
    for _symbol, expr, _unit in CHAIN:          # printed in its equation, not again on an objective or constraint
        assert full.count(f"= {expr} [") == 1 and f":= {expr}" not in full, expr
    repeated = block_a(_task(equations=(), definitions="inlined"))
    assert repeated.count(f":= {INLINED['v_tube']}") == 1         # floor and ceiling share one formula


def test_locked_numbers_are_never_rounded() -> None:
    fine = (("D_i", "m", 0.0080000000012345, 0.025), *DVS[1:])
    task = _task(dvs=fine, constants=(*CONSTANTS, ("g_ref", 9.80665000123456, "m/s^2")))
    a = block_a(task)
    assert "0.0080000000012345" in a and "g_ref = 9.80665000123456 m/s^2" in a


def test_a_pathological_spine_still_fails_closed_with_its_size() -> None:
    wide = CONSTANTS + tuple((f"material_property_constant_{i}", i + 0.5, "W/(m*K)") for i in range(400))
    task = _task(constants=wide)
    assert estimate_tokens(block_a(task)) > 5000
    with pytest.raises(ConfigError) as err:
        _crowded_brief(task)
    assert err.value.code == "PINNED_SPINE_OVER_CAP" and str(BLOCK_A_HARD_CAP) in err.value.message


def test_a_cut_model_block_keeps_the_reusable_outputs() -> None:
    components = [f"- def_{i} (exchanger, tier 2, ALGEBRAIC): in x_{i} m [0, 1]; out y_{i} m [0, 1]" for i in range(40)]
    text = "\n".join(["# B. Active certified system model", "Snapshot 1.", *components,
                      "Reusable certified outputs: y_39 m [0, 1] (from def_39)"])
    cut = _fit_model(text, 300)
    assert "y_39 m [0, 1] (from def_39)" in cut and estimate_tokens(cut) <= 300


def test_prompt_overhead_covers_the_system_prompt_and_the_retry_suffix() -> None:
    assert estimate_prompt_tokens([{"content": REASONING_SYSTEM}, {"content": COMPACT_RETRY_DIRECTIVE}]) \
        <= PROMPT_OVERHEAD_TOKENS


# ------------------------------------------------------------------------------------- several equations per quantity
BALANCES = (("Q_dot", "m_dot_h*c_p*(T_h_in - T_h_out)", "W"), ("Q_dot", "m_dot_c*c_p*(T_c_out - T_c_in)", "W"),
            ("Q_dot", "epsilon*m_dot_h*c_p*(T_h_in - T_c_in)", "W"),
            ("T_h_out", "T_h_in - Q_dot/(m_dot_h*c_p)", "K"), ("T_c_out", "T_c_in + Q_dot/(m_dot_c*c_p)", "K"))


def _balance_draft():
    base = _draft(tuple(e for e in CHAIN if e[0] != "Q_dot"))
    extra = tuple(GoverningEquationDraft(equation_id=f"balance_{i}", lhs_expr=s, rhs_expr=e, unit_expr=u)
                  for i, (s, e, u) in enumerate(BALANCES))
    return base.model_copy(update={"governing_equations": base.governing_equations + extra})


def test_the_computable_equation_defines_a_quantity_listed_first_as_a_circular_balance() -> None:
    draft = _balance_draft()
    assert independent_constraints(draft) == []
    task = draft_to_task_spec(draft, GOAL)
    assert definition_of(task, "Q_dot")[0].startswith("epsilon*")
    assert locked_law_order(task, ["Q_dot"], {}) == ["v_tube", "Re", "Nu", "U", "NTU", "epsilon", "Q_dot"]


def test_a_purely_implicit_balance_still_depends_on_the_design() -> None:
    draft = _balance_draft()
    implicit = draft.model_copy(update={"governing_equations": tuple(
        e for e in draft.governing_equations if not e.rhs_expr.startswith("epsilon*")) + (GoverningEquationDraft(
            equation_id="rate", lhs_expr="Q_dot", rhs_expr="U*pi*D_i*L*N_t*(T_h_out - T_c_out)", unit_expr="W"),)})
    assert dependency_map(implicit).of(["Q_dot"]) >= {"D_i", "L", "N_t"}
    assert independent_constraints(implicit) == []


def test_laws_feeding_a_circular_closure_are_still_listed() -> None:
    lmtd = tuple(e for e in CHAIN if e[0] not in ("NTU", "epsilon", "Q_dot")) + (
        ("T_h_out", "T_h_in - Q_dot/(m_dot_h*c_p)", "K"),
        ("Q_dot", "U*pi*D_i*L*N_t*(T_h_out - T_c_in)", "W"))
    task = _task(equations=lmtd)
    assert locked_law_order(task, ["Q_dot"], {}) == ["v_tube", "Re", "Nu", "U"]


def test_a_ready_law_without_a_finite_enclosure_is_named() -> None:
    task = _task(equations=(("v_tube", "4*m_dot_h/(rho*pi*D_i^2*N_t)", "m/s"),
                            ("Re", "rho*v_tube*D_i/mu", "1"), ("Q_dot", "c_p*m_dot_h*(T_h_in - T_c_in)*v_tube/v_tube", "W")))
    crossing = {"v_tube": (-1.0, 1.0, "m/s", "def_v")}
    assert unbounded_locked_laws(task, ["Q_dot"], crossing) == ["Q_dot"]
    assert unbounded_locked_laws(task, ["Q_dot"], {"v_tube": (0.5, 1.0, "m/s", "def_v")}) == []


def test_an_undefined_symbol_is_to_be_defined_before_its_equation_is_dropped() -> None:
    draft = _draft(tuple(e for e in CHAIN if e[0] != "Nu"))       # U still needs Nu
    with pytest.raises(ConfigError) as err:
        draft_to_task_spec(draft, GOAL)
    assert err.value.code == "TASK_UNDEFINED_SYMBOL"
    assert err.value.message.index("Prefer defining it") < err.value.message.index("delete the equation")


def test_the_reasoning_tier_is_told_a_law_predicts_and_never_bounds() -> None:
    assert "PREDICT its value: never substitute a one-sided bound" in REASONING_SYSTEM


def test_a_locked_law_that_writes_pi_out_in_full_is_still_certified_without_a_model_call(tmp_path) -> None:
    written = tuple((s, e.replace("pi*", "3.141592653589793*"), u) for s, e, u in CHAIN)
    task = _task(equations=written)
    form, _source = build_locked_law_form(task, "v_tube", {})
    assert "3.14159" not in form["formulas"][0]["expr"] and "pi" in form["formulas"][0]["expr"]
    checked, problem, _notes = preflight_with_rewrite(form, target_id="PARAM_SWEEP_UNIVERSAL", constructive=True)
    assert problem is None, str(problem)
    env = FalsumSeam(tmp_path / "vault").invoke(mode="MODE_B_STRUCTURED", target_form=checked, cycle_id=1)
    assert env.llm_telemetry.call_count == 0 and env.vault_run_id


def test_a_law_the_verifier_cannot_decide_tightly_is_certified_with_the_unsplit_bound() -> None:
    fin = {"schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO", "quantifier": "forall_domain",
           "problem_summary": "fin efficiency", "parameters": [], "extrema": [], "claim_unit": "1", "source_quote": "",
           "searched": [{"name": "h_ch", "unit": "m", "low": "0.002", "high": "0.012"},
                        {"name": "m_fin", "unit": "1/m", "low": "45.2859326573", "high": "271.870978422"}],
           "formulas": [{"name": "eta_fin", "unit": "1", "expr": "tanh(m_fin * h_ch) / (m_fin * h_ch)"}],
           "conditions": [{"lhs": "eta_fin", "op": "<=", "rhs": "1.5044"}]}
    fin["source_quote"] = canonical_source_quote(fin)
    checked, problem, notes = preflight_with_rewrite(fin, target_id="PARAM_SWEEP_UNIVERSAL", constructive=True)
    assert problem is None and any("unsplit" in n for n in notes), str(problem)
    assert 11.0 < float(checked["conditions"][0]["rhs"]) < 20.0


def test_a_definition_that_only_inlines_the_other_governing_equations_is_dropped_not_fatal() -> None:
    law = "T_in + Q * (R_base + R_conv)"
    inlined = "T_in + Q * (t / (k * A) + 1 / (h * A))"

    def draft(definition: str) -> TaskSpecDraft:
        return TaskSpecDraft(
            task_id="plate", physical_regime="steady conduction", required_subsystems=("plate",),
            design_variables=(DesignVariableDraft(name="t", unit_expr="m", lo=0.001, hi=0.01),),
            objectives=(ObjectiveDraft(objective_id="min_t", metric_port="T_base", direction="MINIMIZE", unit_expr="K",
                                       definition_expr=definition),),
            constraints=(ConstraintDraft(constraint_id="t_max", description="base temperature at most 400 K",
                                         metric_port="T_base", comparator="<=", threshold=400, unit_expr="K"),),
            global_constants=tuple(ConstantDraft(name=n, value=v, unit_expr=u) for n, v, u in (
                ("T_in", 300, "K"), ("Q", 100, "W"), ("k", 180, "W/(m*K)"), ("h", 900, "W/(m^2*K)"), ("A", 0.01, "m^2"))),
            governing_equations=tuple(GoverningEquationDraft(equation_id=f"eq_{lhs.lower()}", lhs_expr=lhs, rhs_expr=rhs, unit_expr=u)
                                      for lhs, rhs, u in (("T_base", law, "K"), ("R_base", "t / (k * A)", "K/W"),
                                                          ("R_conv", "1 / (h * A)", "K/W"))))

    fixed, notes = drop_redundant_definitions(draft(inlined))
    assert notes and fixed.objectives[0].definition_expr is None
    assert draft_to_task_spec(fixed, "minimise T_base with T_base <= 400 K").objectives[0].definition_expr is None
    for different in ("T_in + Q * (t / (k * A))", "T_in + Q * (R_base + 2 * R_conv)"):
        kept, notes = drop_redundant_definitions(draft(different))
        assert not notes and kept.objectives[0].definition_expr == different
        with pytest.raises(ConfigError) as err:
            draft_to_task_spec(kept, "minimise T_base with T_base <= 400 K")
        assert err.value.code == "TASK_DEFINITION_GOVERNING_MISMATCH"


def test_an_intermediate_is_never_wired_to_a_metric_just_because_the_units_match() -> None:
    """Live cold plate: the coolant outlet temperature, built toward the base temperature, was certified as it."""
    kelvin = (0, 0, 0, 0, 1, 0, 0)
    law = lambda lhs, rhs: SimpleNamespace(lhs_expr=lhs, rhs_expr=rhs)  # noqa: E731
    metric = SimpleNamespace(objective_id="min_t", metric_port="T_base_max", unit_expr="K")

    def bound(output: str, equations: tuple) -> set[str]:
        task = SimpleNamespace(objectives=[metric], constraints=[], design_variables=[], global_constants={},
                               governing_equations=equations)
        cand = SimpleNamespace(component_id="c", ports=[SimpleNamespace(name=output, role=SlotRole.OUTPUT_PORT, si_dim_q7=kelvin)])
        return {w.src_port for w in ArtifaxFSM._bind_addressed_metric(SimpleNamespace(task=task), (), cand, "min_t")}

    balance = law("T_in + Q_load / (m_dot * c_p)", "T_out")      # written with its sides swapped, as the live lock had it
    assert bound("T_out", (balance, law("T_out + Q_load * R_th", "T_base_max"))) == set()
    assert bound("T_guess", (law("T_base_max", "T_out + Q_load * R_th"), balance)) == set()   # the metric has its own law
    assert bound("T_out", (balance,)) == set()                   # the lock already means something else by T_out
    assert bound("T_base", ()) == {"T_base"}                     # an unknown name with no locked law is still bound


def test_a_rounded_channel_count_is_rejected_with_what_to_write_instead() -> None:
    with pytest.raises(RhsError) as err:
        parse_rhs("floor(W / (w_ch + w_fin))")
    assert err.value.code == "RHS_UNSUPPORTED_FUNCTION" and "continuous ratio" in str(err.value)


def test_an_open_metric_tells_the_model_the_exact_output_name_it_needs() -> None:
    """Live cold plate: the Reynolds number was certified four times under other names and the constraint on `Re` stayed open."""
    task = _task()
    for found in rank_bottlenecks(task, None):
        if found.bottleneck_id.startswith("B1:") and "needed by" in found.summary:
            assert f"name that law's output exactly {found.detail['metric_port']}" in found.summary
            return
    raise AssertionError("no open metric was reported")


# ------------------------------------------------------------------------------------------ control-plane failure
def test_a_control_plane_error_mid_run_settles_reservations_and_stays_auditable(tmp_path, monkeypatch, capsys) -> None:
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], DRAFT)

    def boom(self, ir, bns, phase, directive):
        self.gov.reserve(scope="OUTER_AGENT", cycle_id=self.cycle_id, model_id="mock-pro", prompt_tokens_est=100,
                         max_output_tokens=100)
        raise ConfigError("PINNED_SPINE_OVER_CAP", "injected")

    monkeypatch.setattr(ArtifaxFSM, "_brief", boom)
    spec = tmp_path / "draft.json"
    spec.write_text(json.dumps(DRAFT), encoding="utf-8")
    code = cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cost-usd", "1.0"])
    out = json.loads(capsys.readouterr().out)
    assert code == 5 and out["error_code"] == "PINNED_SPINE_OVER_CAP"

    art = ws / ".artifax"
    db = sqlite3.connect(art / "workspace_state.sqlite")
    assert db.execute("SELECT COUNT(*) FROM budget_reservations WHERE status = 'PENDING'").fetchone()[0] == 0
    events = [json.loads(line) for line in (art / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    failed = [e for e in events if e["kind"] == "CONTROL_PLANE_ERROR"]
    assert failed and failed[-1]["code"] == "PINNED_SPINE_OVER_CAP" and failed[-1]["reservations_settled"] == 1
    assert cli.main(["audit", "-w", str(ws)]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["ledger_spend_usd"] == pytest.approx(audit["sqlite_spend_usd"])
    assert ledger_spend(art / "billing_ledger.jsonl")["usd"] == pytest.approx(audit["ledger_spend_usd"])


# ------------------------------------------------------------------------------------- the whole chain, full pipeline
@pytest.mark.serial                  # ten verifier runs and simulator builds: minutes, and slower under parallel load
@pytest.mark.timeout(1200)
def test_the_ten_equation_exchanger_certifies_to_a_pareto_front_with_zero_model_calls(tmp_path, monkeypatch, capsys) -> None:
    ws, llm, mock = setup_campaign(tmp_path, monkeypatch, [], DRAFT)
    spec = tmp_path / "hx.json"
    spec.write_text(json.dumps({**json.loads(_draft().model_dump_json()), "raw_goal_text": GOAL}), encoding="utf-8")
    code = cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cost-usd", "1.0", "--max-cycles", "16",
                     "--no-tech-spec"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["verdict"] == "PARETO_CONVERGED_CERTIFIED", out
    assert mock.requests == []
    events = [json.loads(line) for line in (ws / ".artifax" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    audits = [e for e in events if e["kind"] == "CONSISTENCY_AUDIT"]
    committed = {e["candidate_component_id"] for e in audits if e["l1_passed"]}
    assert {"def_re", "def_nu", "def_u", "def_ntu", "def_epsilon", "def_q_dot"} <= committed, committed
    for e in audits:
        assert e["l2_overlap_class"] == "FULL_COVERAGE", e["candidate_component_id"]
        assert (e["diff_parity_max_rel_err"] or 0.0) <= 1e-9, e["candidate_component_id"]
    assert cli.main(["audit", "-w", str(ws)]) == 0
