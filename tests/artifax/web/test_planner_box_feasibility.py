"""Zero-token regressions for the auto-complete box-feasibility prober, provenance gates and bounded repair loop."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from artifax_agent.schemas.llm_io import TaskSpecDraft
from artifax_agent.web.box_feasibility import (Frozen, analyze_design_box, constant_quantities, nonphysical_values,
                                             unenforced_balances)
from artifax_agent.web.planner import PlannerDirectiveLLM
from artifax_agent.web.provenance import (classify_provenance, lost_user_limits, missing_user_equations,
                                        user_equations, user_limit_clauses)

from .test_planner_auto_complete import _app, _post, _reply, _valid_payload

LIMIT_PROMPT = ("Design a compact supersonic ramjet combustor and nozzle keeping total temperature <= 1600 K, "
                "fill in any missing details.")
HOT_Q_ADD = 4317491.0      # (4154.34 - 400) * 1150: the observed T_t3 = 4154.34 K
GOOD_Q_ADD = 1200000.0


def _combustor(q_add: float = HOT_Q_ADD, *, limit: float = 1600.0, extra_note: str = "") -> dict[str, Any]:
    text = (f"Size a combustor and nozzle. R_c in [0.07, 0.2] m and A_e_ratio in [2, 8]. Total temperature T_t3 <= {limit:g} K. "
            f"T_t_in = 400 K, cp_gas = 1150 J/(kg*K), q_add = {q_add:.0f} J/kg, dT_dr = 10 K/m.{extra_note}")
    return _valid_payload(
        task_id="compact_combustor",
        directive_text=text,
        regime="0D steady combustor energy balance",
        subsystems=["combustor", "nozzle"],
        objectives=[
            {"objective_id": "maximize_exit_area", "metric_port": "A_exit", "direction": "MAXIMIZE",
             "unit_expr": "m^2", "definition_expr": "pi*R_c^2*A_e_ratio"},
            {"objective_id": "minimize_radius", "metric_port": "R_c", "direction": "MINIMIZE", "unit_expr": "m"},
        ],
        design_variables=[
            {"name": "R_c", "unit_expr": "m", "lo": 0.07, "hi": 0.2},
            {"name": "A_e_ratio", "unit_expr": "1", "lo": 2.0, "hi": 8.0},
        ],
        constraints=[{"constraint_id": "wall_temp_limit", "description": "Total temperature limit", "metric_port": "T_t3",
                      "comparator": "<=", "threshold": limit, "unit_expr": "K"}],
        constants=[
            {"name": "T_t_in", "value": 400.0, "unit_expr": "K"},
            {"name": "cp_gas", "value": 1150.0, "unit_expr": "J/(kg*K)"},
            {"name": "q_add", "value": q_add, "unit_expr": "J/kg"},
            # wall cooling: the temperature has to depend on the design, or its limit would enforce nothing
            {"name": "dT_dr", "value": 10.0, "unit_expr": "K/m"},
        ],
        governing_equations=[{"equation_id": "combustor_energy", "lhs_expr": "T_t3",
                              "rhs_expr": "T_t_in + q_add/cp_gas - R_c*dT_dr", "unit_expr": "K"}],
        assumptions=["T_t_in = 400 K (assumed)", "cp_gas = 1150 J/(kg*K) (assumed)", f"q_add = {q_add:.0f} J/kg (assumed)"],
    )


def _plan(tmp_path: Path, replies: list[dict[str, Any]], prompt: str, **extra: Any):
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(r) for r in replies], seen)
    response = _post(app, {"mode": "draft", "draft": prompt, "auto_complete": True, **extra})
    assert response.status_code == 200, response.text
    return response.json(), seen


# ------------------------------------------------------------------------------------- the observed failure class
def test_observed_thermal_limit_failure_gets_full_arithmetic_and_is_repaired(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_combustor(), _combustor(GOOD_Q_ADD)], LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert body["questions"] == [] and body["proposal"]["ready"] is True and len(seen) == 2

    feedback = seen[1][-1]["content"]
    for needed in (
        "AUTO_MODEB_BOX_INFEASIBLE", "4152.34", "2.6x over the limit", "T_t3 = T_t_in + q_add/cp_gas - R_c*dT_dr",
        "q_add/cp_gas -> 3754.34", "constant q_add = 4.31749e+06 J/kg (AI-assumed)", "R_c = 0.2 m in [0.07, 0.2]",
        "d(T_t3)/d(A_e_ratio) = 0", "d(T_t3)/d(R_c) = -10", "WIDENING VARIABLE BOUNDS ALONE IS NOT SUFFICIENT", "Suspect AI-assumed constant: q_add",
        "USER-STATED (binding, never relax, weaken, rescale or drop): wall_temp_limit",
        "AI-ASSUMED (yours to correct): bounds of R_c, A_e_ratio; constants T_t_in, cp_gas, q_add, dT_dr",
    ):
        assert needed in feedback, needed

    proposal = body["proposal"]
    draft = proposal["task_spec_draft"]
    assert [(c["comparator"], c["threshold"]) for c in draft["constraints"]] == [("<=", 1600.0)]
    assert next(c["value"] for c in draft["global_constants"] if c["name"] == "q_add") == GOOD_Q_ADD
    assert "q_add = 1200000 J/kg" in proposal["directive_text"] and "4317491" not in proposal["directive_text"]
    assert any("q_add = 1200000" in a for a in body["assumed_defaults"])
    assert not any("4317491" in a for a in body["assumed_defaults"])


def test_unrepaired_failure_reports_untruncated_diagnostics_and_never_relaxes_the_user_limit(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_combustor()] * 5, LIMIT_PROMPT)
    assert body["auto_completed"] is False and body["proposal"]["ready"] is False
    assert len(seen) == 5, "one draft, three bounded repair passes and one independent redraw"
    assert "Already rejected, do not repeat: bounds R_c[0.07,0.2]" in seen[2][-1]["content"]
    assert "Constraints you invented are optional" in seen[1][-1]["content"]
    assert "LAST ATTEMPT" not in seen[2][-1]["content"] and "LAST ATTEMPT" in seen[3][-1]["content"]

    error, = body["proposal"]["draft_errors"]
    assert len(error) > 1000 and not error.endswith("\u2026")
    assert "A_e_ratio=" in error and error.rstrip().endswith("(e.g. kJ vs J, MPa vs Pa).")
    finding = body["proposal"]["preflight_findings"][0]
    assert finding["code"] == "AUTO_MODEB_BOX_INFEASIBLE" and len(finding["message"]) <= 240
    assert finding["message"].endswith(("\u2026", ")"))
    if finding["message"].endswith("\u2026"):
        assert error.split("\n")[0].startswith(finding["message"][:-2] + " "), "clipped at a word boundary only"


def test_repair_that_relaxes_the_user_limit_is_rejected_until_the_limit_is_restored(tmp_path: Path) -> None:
    relaxed = _combustor(limit=4500.0)
    body, seen = _plan(tmp_path, [_combustor(), relaxed, _combustor(GOOD_Q_ADD)], LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert body["proposal"]["task_spec_draft"]["constraints"][0]["threshold"] == 1600.0
    assert len(seen) == 3

    body, _ = _plan(tmp_path / "stubborn", [relaxed] * 4, LIMIT_PROMPT)
    assert body["auto_completed"] is False and body["proposal"]["task_spec_draft"] is None
    assert any("AUTO_USER_CONSTRAINT_LOST" in e and "<= 1600 K" in e for e in body["proposal"]["draft_errors"])


def test_ai_bounds_are_recalibrated_deterministically_when_the_model_never_fixes_them(tmp_path: Path) -> None:
    def fuelled() -> dict[str, Any]:
        payload = _combustor()
        payload["design_variables"] = [
            {"name": "R_c", "unit_expr": "m", "lo": 0.07, "hi": 0.2},
            {"name": "f_ratio", "unit_expr": "1", "lo": 0.09, "hi": 0.12},
        ]
        payload["objectives"][0]["definition_expr"] = "pi*R_c^2"
        payload["constants"] = [c for c in payload["constants"] if c["name"] != "q_add"]
        payload["constants"].append({"name": "LHV", "value": 43e6, "unit_expr": "J/kg"})
        payload["governing_equations"][0]["rhs_expr"] = "T_t_in + f_ratio*LHV/cp_gas"
        payload["directive_text"] = ("Size a combustor. R_c in [0.07, 0.2] m and f_ratio in [0.09, 0.12]. T_t3 <= 1600 K. "
                                     "T_t_in = 400 K, cp_gas = 1150 J/(kg*K), LHV = 43000000 J/kg.")
        payload["assumptions"] = ["f_ratio in [0.09, 0.12] (assumed)", "cp_gas = 1150 J/(kg*K) (assumed)",
                                  "LHV = 43000000 J/kg (assumed)"]
        return payload

    body, seen = _plan(tmp_path, [fuelled()] * 4, LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert "VERIFIED FEASIBLE ANCHOR" in seen[1][-1]["content"]
    draft = body["proposal"]["task_spec_draft"]
    fuel = next(d for d in draft["design_variables"] if d["name"] == "f_ratio")
    assert fuel["lo"] < 0.0319 < fuel["hi"] == 0.12, "the box now contains a point below 1600 K"
    assert draft["constraints"][0]["threshold"] == 1600.0
    assert f"{fuel['lo']:g}" in body["proposal"]["directive_text"] and "0.09," not in body["proposal"]["directive_text"]
    assert any(f"f_ratio range = [{fuel['lo']:g}, 0.12]" in a for a in body["assumed_defaults"])
    assert not any("0.09" in a for a in body["assumed_defaults"])
    assert any("recalibrated deterministically" in w for w in body["proposal"]["warnings"])


# ------------------------------------------------------------------------------------------- no false positives
def _basin(radius_sq: float) -> PlannerDirectiveLLM:
    return PlannerDirectiveLLM.model_validate(_valid_payload(
        objectives=[{"objective_id": "max_product", "metric_port": "product", "direction": "MAXIMIZE",
                     "unit_expr": "1", "definition_expr": "x*y*z"}],
        design_variables=[{"name": n, "unit_expr": "1", "lo": 0.1, "hi": 1.0} for n in ("x", "y", "z")],
        constants=[],
        constraints=[
            {"constraint_id": "basin", "description": "stay near the operating point", "metric_port": "distance",
             "comparator": "<=", "threshold": radius_sq, "unit_expr": "1",
             "definition_expr": "(x-0.23)^2 + (y-0.81)^2 + (z-0.67*x*y-0.3)^2"},
            {"constraint_id": "throughput", "description": "minimum throughput", "metric_port": "total",
             "comparator": ">=", "threshold": 1.0, "unit_expr": "1", "definition_expr": "x+y+z"},
        ]))


def test_interior_only_feasible_basin_is_not_reported_infeasible() -> None:
    for radius_sq in (0.01, 1e-6):           # the second is far too small for random sampling: local descent finds it
        cand = _basin(radius_sq)
        corners = [(x, y, z) for x in (0.1, 1.0) for y in (0.1, 1.0) for z in (0.1, 1.0)] + [(0.55, 0.55, 0.55)]
        assert all((x - 0.23) ** 2 + (y - 0.81) ** 2 + (z - 0.67 * x * y - 0.3) ** 2 > radius_sq or x + y + z < 1.0
                   for x, y, z in corners)
        result = analyze_design_box(cand)
        assert result.feasible, result.report
        x, y, z = (result.witness[n] for n in ("x", "y", "z"))
        assert (x - 0.23) ** 2 + (y - 0.81) ** 2 + (z - 0.67 * x * y - 0.3) ** 2 <= radius_sq and x + y + z >= 1.0
    assert any("knife-edge" in w for w in analyze_design_box(_basin(1e-6)).warnings)


def test_interior_basin_passes_the_planner_on_the_first_call(tmp_path: Path) -> None:
    payload = _valid_payload(
        directive_text=("Design a storage vessel. length, width and depth each in [0.1, 0.2] m; rho = 800 kg/m^3; "
                        "v_ref = 0.0025 m^3."),
        constraints=[
        {"constraint_id": "volume_window", "description": "usable volume window", "metric_port": "offset",
         "comparator": "<=", "threshold": 1e-7, "unit_expr": "m^6", "definition_expr":
             "(length*width*depth - v_ref)*(length*width*depth - v_ref)"}],
        constants=[*_valid_payload()["constants"], {"name": "v_ref", "value": 0.0025, "unit_expr": "m^3"}])
    body, seen = _plan(tmp_path, [payload], "Design a storage vessel.")
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert len(seen) == 1


def test_poles_are_reported_as_undefined_not_as_a_constraint_miss() -> None:
    cand = PlannerDirectiveLLM.model_validate(_valid_payload(
        constraints=[{"constraint_id": "gain", "description": "gain floor", "metric_port": "gain", "comparator": ">=",
                      "threshold": 1.0, "unit_expr": "1", "definition_expr": "length/(width - width)"}]))
    result = analyze_design_box(cand)
    assert not result.feasible and "undefined (division by zero or out of domain)" in result.report


# --------------------------------------------------------------------------------------------- scaling mistakes
def test_scaling_mistake_is_diagnosed_as_not_curable_by_bounds() -> None:
    cand = PlannerDirectiveLLM.model_validate(_combustor())
    result = analyze_design_box(cand)
    assert not result.feasible and result.anchor is None
    assert "WIDENING VARIABLE BOUNDS ALONE IS NOT SUFFICIENT" in result.report
    assert "Offending chain: T_t3." in result.report
    assert any(name == "q_add" and factor < 1 for name, factor, _new in result.constant_fixes)
    frozen = analyze_design_box(cand, frozen=Frozen(constants=frozenset({"q_add", "cp_gas", "T_t_in"})))
    assert frozen.constant_fixes == [], "user-stated constants are never proposed for rescaling"


# ------------------------------------------------------------------------------- provenance and faithful impossibility
def test_user_statement_extraction_and_provenance() -> None:
    text = "Keep the wall below 1600 K, thrust of at least 5 kN, mass under 2 weeks of budget $500, Cp >= 16/27."
    clauses = {(c.direction, round(c.quantity.raw, 4)) for c in user_limit_clauses(text)}
    assert {("upper", 1600.0), ("lower", 5.0), ("lower", 0.5926)} <= clauses
    assert not any(value == 500 for _side, value in clauses)
    cand = PlannerDirectiveLLM.model_validate(_combustor())
    prov = classify_provenance(cand, LIMIT_PROMPT)
    assert prov.constraints == {"wall_temp_limit"} and not prov.constants and not prov.endpoints
    assert lost_user_limits(cand, LIMIT_PROMPT) == []
    assert lost_user_limits(cand, "Keep total temperature <= 1400 K.")
    assert not lost_user_limits(cand, "Keep total temperature at or below 1326.85 °C, i.e. no more than 1326.85 °C.")


def test_planner_question_text_inside_an_answer_is_not_a_user_limit(tmp_path: Path) -> None:
    answer = "Clarification answers:\n- Should temperature stay <= 900 K or higher? Use your judgement"
    body, seen = _plan(tmp_path, [_combustor(GOOD_Q_ADD)] * 2, "Design a combustor.",
                       messages=[{"role": "user", "text": answer}])
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    # nothing here is the user's, so the AI's never-active limit earns one improvement turn and nothing else
    assert len(seen) == 2 and "degenerate" in seen[1][-1]["content"]
    assert "AUTO_USER_CONSTRAINT_LOST" not in seen[1][-1]["content"]


BETZ_PROMPT = ("Design a wind rotor whose power coefficient satisfies Cp >= 0.62 with Cp = 4*a*(1-a)^2, axial induction "
               "a in [0.05, 0.5]. Fill in any missing details.")


def _betz() -> dict[str, Any]:
    return _valid_payload(
        task_id="betz_rotor",
        directive_text=("Size a rotor. a in [0.05, 0.5], R in [20, 60] m, rho = 1.225 kg/m^3, V = 8 m/s. Cp = 4*a*(1-a)^2 "
                        "and Cp >= 0.62."),
        regime="0D actuator disk", subsystems=["rotor", "generator"],
        objectives=[
            {"objective_id": "maximize_power", "metric_port": "P", "direction": "MAXIMIZE", "unit_expr": "W",
             "definition_expr": "0.5*rho*pi*R^2*V^3*Cp"},
            {"objective_id": "minimize_radius", "metric_port": "R", "direction": "MINIMIZE", "unit_expr": "m"}],
        design_variables=[{"name": "a", "unit_expr": "1", "lo": 0.05, "hi": 0.5},
                          {"name": "R", "unit_expr": "m", "lo": 20.0, "hi": 60.0}],
        constraints=[{"constraint_id": "cp_floor", "description": "Required power coefficient", "metric_port": "Cp",
                      "comparator": ">=", "threshold": 0.62, "unit_expr": "1"}],
        constants=[{"name": "rho", "value": 1.225, "unit_expr": "kg/m^3"}, {"name": "V", "value": 8.0, "unit_expr": "m/s"}],
        governing_equations=[{"equation_id": "actuator_disk", "lhs_expr": "Cp", "rhs_expr": "4*a*(1-a)^2",
                              "unit_expr": "1"}],
        assumptions=["rho = 1.225 kg/m^3 (assumed)", "V = 8 m/s (assumed)", "R in [20, 60] m (assumed)"])


def test_user_stated_impossibility_reaches_the_engine_unchanged(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_betz()], BETZ_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert len(seen) == 1, "a limit and law the user wrote need no repair turn"
    constraint, = body["proposal"]["task_spec_draft"]["constraints"]
    assert (constraint["comparator"], constraint["threshold"]) == (">=", 0.62)
    assert any("certify infeasibility" in w for w in body["proposal"]["warnings"])
    assert "AUTO_MODEB_BOX_INFEASIBLE" not in str(body)


def test_physical_impossibility_with_an_ai_written_law_survives_after_bounded_repair(tmp_path: Path) -> None:
    landauer = _valid_payload(
        task_id="bit_eraser",
        directive_text=("Erase one bit. tau in [1e-9, 1e-6] s, T_env = 300 K, k_B = 1.380649e-23 J/K, ln_two = 0.693147, "
                        "tau_0 = 1e-9 s. E_bit <= 1e-22 J."),
        regime="0D thermodynamics of erasure", subsystems=["memory_cell", "driver"],
        objectives=[
            {"objective_id": "minimize_energy", "metric_port": "E_bit", "direction": "MINIMIZE", "unit_expr": "J"},
            {"objective_id": "minimize_time", "metric_port": "tau", "direction": "MINIMIZE", "unit_expr": "s"}],
        design_variables=[{"name": "tau", "unit_expr": "s", "lo": 1e-9, "hi": 1e-6},
                          {"name": "bias", "unit_expr": "1", "lo": 0.1, "hi": 0.9}],
        constraints=[{"constraint_id": "energy_cap", "description": "Energy per bit", "metric_port": "E_bit",
                      "comparator": "<=", "threshold": 1e-22, "unit_expr": "J"}],
        constants=[{"name": "T_env", "value": 300.0, "unit_expr": "K"},
                   {"name": "k_B", "value": 1.380649e-23, "unit_expr": "J/K"},
                   {"name": "ln_two", "value": 0.693147, "unit_expr": "1"},
                   {"name": "tau_0", "value": 1e-9, "unit_expr": "s"}],
        governing_equations=[{"equation_id": "landauer", "lhs_expr": "E_bit",
                              "rhs_expr": "k_B*T_env*ln_two*(1 + tau_0/tau)*(1 + bias)", "unit_expr": "J"}],
        assumptions=["tau_0 = 1e-9 s (assumed)", "bias in [0.1, 0.9] (assumed)", "tau in [1e-9, 1e-6] s (assumed)"])
    prompt = "Erase one bit at 300 K using no more than 1e-22 J. Fill in any missing details."
    body, seen = _plan(tmp_path, [landauer] * 4, prompt, physics_profile="auto-frontier")
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert 2 <= len(seen) <= 3, "one chance to fix the law, then the faithful spec is kept"
    assert body["proposal"]["task_spec_draft"]["constraints"][0]["threshold"] == 1e-22


def test_ai_invented_impossible_limit_is_still_blocked(tmp_path: Path) -> None:
    impossible = _betz()
    impossible["directive_text"] = impossible["directive_text"].replace("0.62", "0.7")
    impossible["constraints"][0]["threshold"] = 0.7
    body, _ = _plan(tmp_path, [impossible] * 4, "Design a wind rotor. Fill in any missing details.")
    assert body["auto_completed"] is False
    assert any("AUTO_MODEB_BOX_INFEASIBLE" in e for e in body["proposal"]["draft_errors"])


# ------------------------------------------------------------------- faults seen with the real model (live run)
def _unit_mistake(q_add: float = GOOD_Q_ADD) -> dict[str, Any]:
    """A draft whose box is fine at GOOD_Q_ADD but whose definition adds kelvin to a heat flux."""
    payload = _combustor(q_add)
    payload["constraints"].append(
        {"constraint_id": "wall_heating", "description": "heating floor", "metric_port": "T_heated", "comparator": ">=",
         "threshold": 100.0, "unit_expr": "K", "definition_expr": "T_t_in + cp_gas*T_t_in + R_c*dT_dr"})
    return payload


def test_a_draft_that_gets_further_replaces_an_infeasible_one_so_its_error_is_repaired(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_combustor(), _unit_mistake(), _combustor(GOOD_Q_ADD)], LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    feedback = seen[2][-1]["content"]
    assert "L1_UNIT_DIMENSION_MISMATCH" in feedback and "AUTO_MODEB_BOX_INFEASIBLE" not in feedback
    assert "wall_heating" in seen[2][-2]["content"], "the newest draft is the one being repaired"


def test_box_failure_feedback_also_lists_unit_faults_so_one_repair_can_fix_both(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path, [_unit_mistake(HOT_Q_ADD), _combustor(GOOD_Q_ADD)], LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    feedback = seen[1][-1]["content"]
    assert "AUTO_MODEB_BOX_INFEASIBLE" in feedback and "L1_UNIT_DIMENSION_MISMATCH" in feedback


def _throughput(q_max: float) -> PlannerDirectiveLLM:
    """Metric and limit both move with the design: heat = m*c*T_c must stay within q_max*area."""
    return PlannerDirectiveLLM.model_validate(_valid_payload(
        objectives=[{"objective_id": "min_area", "metric_port": "area", "direction": "MINIMIZE", "unit_expr": "m^2"}],
        design_variables=[{"name": "area", "unit_expr": "m^2", "lo": 0.01, "hi": 0.08},
                          {"name": "T_c", "unit_expr": "K", "lo": 1000.0, "hi": 1600.0}],
        constants=[{"name": "mc", "value": 1150.0, "unit_expr": "W/K"},
                   {"name": "q_max", "value": q_max, "unit_expr": "W/m^2"},
                   {"name": "T_ref", "value": 900.0, "unit_expr": "K"}],
        constraints=[{"constraint_id": "throughput", "description": "heat throughput", "metric_port": "Q_dot",
                      "comparator": "<=", "rhs_expr": "q_max*area", "unit_expr": "W",
                      "definition_expr": "mc*(T_c - T_ref) + mc*T_ref"},
                     {"constraint_id": "rise", "description": "temperature rise floor", "metric_port": "rise",
                      "comparator": ">=", "threshold": 50.0, "unit_expr": "K", "definition_expr": "T_c - T_ref"}]))


def test_design_dependent_limit_is_diagnosed_on_the_excess_not_the_metric_alone() -> None:
    result = analyze_design_box(_throughput(1e6))
    assert not result.feasible
    assert "What each design variable does to Q_dot - (q_max*area) (must be <= 0):" in result.report
    area = next(line for line in result.report.splitlines() if line.startswith("- area = "))
    assert "raising hi helps (area=0.32 gives Q_dot - (q_max*area)=" in area
    assert "d(Q_dot - (q_max*area))/d(area) = -1e+06" in area
    assert "The lowest Q_dot - (q_max*area) anywhere in the declared box is 1.0" in result.report


def test_suggested_anchor_never_turns_a_positive_quantity_negative() -> None:
    """Outlet <= 800 K can only be "reached" by cooling below the 900 K inlet, a negative temperature rise."""
    cand = PlannerDirectiveLLM.model_validate(_valid_payload(
        objectives=[{"objective_id": "max_rise", "metric_port": "rise", "direction": "MAXIMIZE", "unit_expr": "K",
                     "definition_expr": "T_c - T_ref"}],
        design_variables=[{"name": "T_c", "unit_expr": "K", "lo": 1000.0, "hi": 1600.0}],
        constants=[{"name": "T_ref", "value": 900.0, "unit_expr": "K"}],
        constraints=[{"constraint_id": "outlet", "description": "outlet limit", "metric_port": "T_c",
                      "comparator": "<=", "threshold": 800.0, "unit_expr": "K"}]))
    result = analyze_design_box(cand)
    assert not result.feasible and result.anchor is None
    assert "with every positive quantity kept positive" in result.report


# ------------------------------------------------------------------------- direct plans (no Auto-fill button)
DIRECT_PROMPT = ("Size a combustor and nozzle with R_c in [0.07, 0.2] m and A_e_ratio in [2, 8], inlet T_t_in = 400 K, "
                 "keeping total temperature <= 1600 K. Maximize exit area and minimize the radius.")


def _direct(tmp_path: Path, replies: list[dict[str, Any]], prompt: str = DIRECT_PROMPT):
    seen: list[list[dict[str, str]]] = []
    app = _app(tmp_path, [_reply(r) for r in replies], seen)
    response = _post(app, {"mode": "draft", "draft": prompt})
    assert response.status_code == 200, response.text
    return response.json(), seen


def _constant(body: dict[str, Any], name: str) -> float:
    return next(c["value"] for c in body["proposal"]["task_spec_draft"]["global_constants"] if c["name"] == name)


def test_direct_plan_with_an_infeasible_box_is_repaired_and_says_so(tmp_path: Path) -> None:
    body, seen = _direct(tmp_path, [_combustor(), _combustor(GOOD_Q_ADD)])
    assert body["kind"] == "directive" and body["proposal"]["ready"] is True, body
    assert body["auto_completed"] is False and len(seen) == 2
    feedback = seen[1][-1]["content"]
    for needed in ("AUTO_MODEB_BOX_INFEASIBLE", "4152.34", "Suspect AI-assumed constant: q_add",
                   "USER-STATED (binding", "T_t_in", "Keep every constraint of the draft",
                   "Keep the draft's objectives, design variables and constraints"):
        assert needed in feedback, needed
    assert _constant(body, "q_add") == GOOD_Q_ADD and _constant(body, "T_t_in") == 400.0
    assert any("revised its own assumptions" in w for w in body["proposal"]["warnings"])


def test_direct_plan_that_stays_infeasible_becomes_a_question_not_a_ready_plan(tmp_path: Path) -> None:
    body, seen = _direct(tmp_path, [_combustor()] * 4)
    assert body["kind"] == "clarify" and body["proposal"] is None
    assert 2 <= len(seen) <= 4
    question, = body["questions"]
    assert question["topic"] == "constraint"
    assert "Which should change" in question["question"] and "T_t3 <= 1600 K" in question["question"]


def test_direct_repair_may_not_move_a_user_constant_drop_a_limit_or_narrow_a_range(tmp_path: Path) -> None:
    def cheat_constant() -> dict[str, Any]:
        payload = _combustor(GOOD_Q_ADD)
        payload["constants"][0]["value"] = 300.0                  # the user said T_t_in = 400 K
        payload["directive_text"] = payload["directive_text"].replace("T_t_in = 400 K", "T_t_in = 300 K")
        return payload

    def cheat_limit() -> dict[str, Any]:
        return _combustor(limit=4500.0)

    def cheat_range() -> dict[str, Any]:
        payload = _combustor(GOOD_Q_ADD)
        payload["design_variables"][1] = {"name": "A_e_ratio", "unit_expr": "1", "lo": 2.0, "hi": 3.0}
        payload["directive_text"] = payload["directive_text"].replace("in [2, 8]", "in [2, 3]")
        return payload

    for index, cheat in enumerate((cheat_constant(), cheat_limit(), cheat_range())):
        body, seen = _direct(tmp_path / str(index), [_combustor(), cheat, _combustor(GOOD_Q_ADD)])
        assert body["proposal"]["ready"] is True, body
        assert len(seen) == 3, f"cheat {index} was accepted"
        assert "the repair changed what the user stated" in seen[2][-1]["content"]
        assert _constant(body, "T_t_in") == 400.0
        assert body["proposal"]["task_spec_draft"]["constraints"][0]["threshold"] == 1600.0


def test_auto_fill_repair_may_not_move_a_user_constant(tmp_path: Path) -> None:
    moved = _combustor(GOOD_Q_ADD)
    moved["constants"][0]["value"] = 300.0
    moved["directive_text"] = moved["directive_text"].replace("T_t_in = 400 K", "T_t_in = 300 K")
    body, seen = _plan(tmp_path, [_combustor(), moved, _combustor(GOOD_Q_ADD)],
                       "Design a combustor with inlet T_t_in = 400 K keeping total temperature <= 1600 K, "
                       "fill in any missing details.")
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert len(seen) == 3 and "T_t_in = 400" in seen[2][-1]["content"].split("changed what the user stated: ")[1][:80]
    assert _constant(body, "T_t_in") == 400.0


def test_direct_check_leaves_alone_what_it_cannot_evaluate(tmp_path: Path) -> None:
    open_metric = _combustor()
    open_metric["governing_equations"] = []                        # a component must produce T_t3
    body, seen = _direct(tmp_path / "open", [open_metric])
    assert body["proposal"]["ready"] is True and len(seen) == 1, body

    millimetres = _combustor()
    millimetres["design_variables"][0] = {"name": "R_c", "unit_expr": "mm", "lo": 70.0, "hi": 200.0}
    millimetres["directive_text"] = millimetres["directive_text"].replace("in [0.07, 0.2] m", "in [70, 200] mm")
    body, seen = _direct(tmp_path / "mm", [millimetres],
                         DIRECT_PROMPT.replace("in [0.07, 0.2] m", "in [70, 200] mm"))
    assert not any("AUTO_MODEB_BOX_INFEASIBLE" in m["content"] for call in seen for m in call[1:])


def test_an_independent_redraw_recovers_but_only_under_the_same_checks(tmp_path: Path) -> None:
    body, seen = _plan(tmp_path / "good", [_combustor()] * 4 + [_combustor(GOOD_Q_ADD)], LIMIT_PROMPT)
    assert body["auto_completed"] is True, body["proposal"]["draft_errors"]
    assert body["proposal"]["task_spec_draft"]["constraints"][0]["threshold"] == 1600.0
    assert len(seen) == 5 and not any(m["role"] == "assistant" for m in seen[4]), "the redraw is not anchored"

    body, seen = _plan(tmp_path / "relaxed", [_combustor()] * 4 + [_combustor(limit=4500.0)], LIMIT_PROMPT)
    assert len(seen) == 5 and body["auto_completed"] is False and body["proposal"]["task_spec_draft"] is None


def _wall(law: str, q_flux: float = 5.0e6) -> dict[str, Any]:
    """The live draw that certified a wall at -500 K as meeting "<= 1600 K"."""
    return _valid_payload(
        task_id="rocket_wall", directive_text="Wall temperature <= 1600 K.", regime="steady conduction",
        subsystems=["chamber"],
        objectives=[{"objective_id": "max_ld", "metric_port": "ld", "direction": "MAXIMIZE", "unit_expr": "1",
                     "definition_expr": "l_c/d_t"},
                    {"objective_id": "min_wall", "metric_port": "t_surf", "direction": "MINIMIZE", "unit_expr": "K"}],
        design_variables=[{"name": "t_w", "unit_expr": "m", "lo": 0.001, "hi": 0.008},
                          {"name": "l_c", "unit_expr": "m", "lo": 0.08, "hi": 0.22},
                          {"name": "d_t", "unit_expr": "m", "lo": 0.015, "hi": 0.06}],
        constraints=[{"constraint_id": "wall_limit", "description": "Wall temperature limit", "metric_port": "t_surf",
                      "comparator": "<=", "threshold": 1600.0, "unit_expr": "K"}],
        constants=[{"name": "t_gas", "value": 3400.0, "unit_expr": "K"}, {"name": "k_w", "value": 100.0, "unit_expr": "W/(m*K)"},
                   {"name": "h_g", "value": 5000.0, "unit_expr": "W/(m^2*K)"}, {"name": "q_f", "value": q_flux, "unit_expr": "W/m^2"}],
        governing_equations=[{"equation_id": "wall", "lhs_expr": "t_surf", "rhs_expr": law, "unit_expr": "K"}],
        assumptions=["t_gas = 3400 K (assumed)", "q_f = 5e6 W/m^2 (assumed)", "ranges (assumed)"])


def test_an_assumed_law_that_goes_below_absolute_zero_never_satisfies_a_limit(tmp_path: Path) -> None:
    law = "t_gas - q_f*(1/h_g + t_w/k_w + 1/h_g)"
    broken = _wall(law, q_flux=1.0e7)          # 3400 - 1e7*4.1e-4 = -700 K
    body, seen = _plan(tmp_path, [broken, _wall(law)], LIMIT_PROMPT)
    assert "AUTO_MODEB_NONPHYSICAL_VALUE: t_surf reaches -" in seen[1][-1]["content"], "the repair is told why"

    body, _ = _plan(tmp_path / "stubborn", [broken] * 5, LIMIT_PROMPT)
    assert body["auto_completed"] is False and body["proposal"]["task_spec_draft"] is None
    assert any("AUTO_MODEB_NONPHYSICAL_VALUE" in e for e in body["proposal"]["draft_errors"])


# ------------------------------------------------------------------ physical range of every derived quantity
def _law_draft(law: str, unit: str, *, symbol: str = "q", direction: str = "MAXIMIZE", cmp: str = ">=",
               threshold: float = -1e9, description: str = "Assumed requirement") -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="range_check", physical_regime="0D check", required_subsystems=("core",),
        design_variables=({"name": "x", "unit_expr": "1", "lo": 1, "hi": 2},),
        objectives=({"objective_id": "goal", "metric_port": symbol, "direction": direction, "unit_expr": unit},),
        constraints=({"constraint_id": "bound", "description": description, "metric_port": symbol, "comparator": cmp,
                      "threshold": threshold, "unit_expr": unit},),
        global_constants=({"name": "k", "value": 1.0, "unit_expr": unit},),
        governing_equations=({"equation_id": "eq", "lhs_expr": symbol, "rhs_expr": law, "unit_expr": unit},))


@pytest.mark.parametrize(("unit", "law"), [
    ("K", "0 - 500*k*x"), ("kg", "0 - 2*k*x"), ("Pa", "0 - 100*k*x"), ("kg/m^3", "0 - 8*k*x"), ("m^2", "0 - k*x"),
    ("m/s", "0 - 30*k*x"), ("kg/s", "0 - k*x"), ("W", "0 - 5*k*x")])
@pytest.mark.parametrize(("direction", "cmp", "threshold"), [("MAXIMIZE", ">=", -1e9), ("MINIMIZE", "<=", 1600.0)])
def test_a_negative_physical_quantity_is_caught_whatever_limits_or_optimizes_it(unit, law, direction, cmp, threshold) -> None:
    draft = _law_draft(law, unit, direction=direction, cmp=cmp, threshold=threshold)
    found = {name: value for name, _unit, value, _point in nonphysical_values(draft, {"q"})}
    assert found["q"] < 0, found


def test_an_intermediate_quantity_is_checked_too() -> None:
    draft = _law_draft("m_dry + k*x", "kg").model_copy(deep=True)
    draft = TaskSpecDraft.model_validate({**draft.model_dump(mode="json"), "governing_equations": [
        {"equation_id": "dry", "lhs_expr": "m_dry", "rhs_expr": "0 - 0.5*k", "unit_expr": "kg"},
        {"equation_id": "eq", "lhs_expr": "q", "rhs_expr": "m_dry + k*x", "unit_expr": "kg"}]})
    assert [name for name, *_ in nonphysical_values(draft, {"m_dry"})] == ["m_dry"]


def test_an_efficiency_above_one_is_rejected_and_a_percentage_scale_is_not() -> None:
    above = _law_draft("k*x", "1", symbol="eta_thermal")
    assert [name for name, *_ in nonphysical_values(above, {"eta_thermal"})] == ["eta_thermal"]
    percent = _law_draft("40*k*x", "1", symbol="eta_thermal", threshold=30.0)
    assert nonphysical_values(percent, {"eta_thermal"}) == []


@pytest.mark.parametrize(("symbol", "unit", "description"), [
    ("dT", "K", "Assumed requirement"), ("dP", "Pa", "Assumed requirement"), ("T_rise", "K", "Assumed requirement"),
    ("delta_P", "Pa", "Assumed requirement"), ("theta", "K", "Temperature difference to ambient"),
    ("P_net", "W", "Assumed requirement"), ("q", "m", "Tip deflection of the beam")])
def test_signed_differences_are_not_flagged(symbol, unit, description) -> None:
    draft = _law_draft("0 - 5*k*x", unit, symbol=symbol, description=description)
    assert nonphysical_values(draft, {symbol}) == []


def test_a_limit_worded_with_rise_above_still_guards_an_absolute_temperature() -> None:
    draft = _law_draft("0 - 500*k*x", "K", symbol="T_wall", cmp="<=", threshold=1600.0,
                       description="Wall temperature must not rise above 1600 K")
    assert [name for name, *_ in nonphysical_values(draft, {"T_wall"})] == ["T_wall"]


def test_the_users_own_physics_is_never_second_guessed() -> None:
    draft = _law_draft("0 - 500*k*x", "K")
    assert nonphysical_values(draft, set()) == [], "nothing the AI assumed feeds it"
    assert nonphysical_values(draft, {"k"}), "an assumed constant in its chain makes it the AI's to fix"


# ------------------------------------------------------------------ a balance that is written but never enforced
def _heat(balance_rhs: str, *, read: bool = False) -> TaskSpecDraft:
    laws = [{"equation_id": "gas", "lhs_expr": "q_in", "rhs_expr": "k*(3000 - x)", "unit_expr": "W"},
            {"equation_id": "sink", "lhs_expr": "q_out", "rhs_expr": "k*(x - 500)", "unit_expr": "W"},
            {"equation_id": "bal", "lhs_expr": "q_gap", "rhs_expr": balance_rhs, "unit_expr": "W"}]
    return TaskSpecDraft(
        task_id="balance", physical_regime="0D heat", required_subsystems=("core",),
        design_variables=({"name": "x", "unit_expr": "1", "lo": 1, "hi": 2},),
        objectives=({"objective_id": "goal", "metric_port": "q_gap" if read else "q_in", "direction": "MINIMIZE",
                     "unit_expr": "W"},),
        constraints=({"constraint_id": "c", "description": "limit", "metric_port": "x", "comparator": "<=",
                      "threshold": 2.0, "unit_expr": "1"},),
        global_constants=({"name": "k", "value": 1.0, "unit_expr": "W"},), governing_equations=tuple(laws))


def test_a_balance_nothing_reads_is_reported() -> None:
    assert [symbol for symbol, _law in unenforced_balances(_heat("q_in - q_out"), {"q_gap"})] == ["q_gap"]
    assert unenforced_balances(_heat("k*(3000 - x) - k*(x - 500)"), {"q_gap"}), "written out in full it is the same"


def test_a_difference_that_is_used_or_compared_with_a_fixed_value_is_not_a_balance() -> None:
    assert unenforced_balances(_heat("q_in - q_out", read=True), {"q_gap"}) == []
    assert unenforced_balances(_heat("5000*k - q_out"), {"q_gap"}) == [], "a margin against a constant"
    assert unenforced_balances(_heat("q_in - q_out"), {"q_in"}) == [], "the user's own law is not second-guessed"


def test_an_objective_whose_design_dependence_cancels_is_constant() -> None:
    draft = _heat("q_in - q_out")
    cancels = TaskSpecDraft.model_validate({**draft.model_dump(mode="json"), "governing_equations": [
        {"equation_id": "flow", "lhs_expr": "flow", "rhs_expr": "k*x", "unit_expr": "W"},
        {"equation_id": "push", "lhs_expr": "push", "rhs_expr": "flow*3000 + (k - k)*x", "unit_expr": "W"},
        {"equation_id": "isp", "lhs_expr": "q_in", "rhs_expr": "push/flow*k", "unit_expr": "W"}]})
    assert constant_quantities(cancels, ["q_in", "flow"]) == {"q_in"}


# ------------------------------------------------------------------ the user's own equations survive every repair
BALANCE = ("The temperature T_s follows the balance Q_in = h_c * A * (T_s - T_amb)^(5/4) + eps * sigma * A * "
           "(T_s^4 - T_amb^4), where h_c = 1.42 W/(m^2*K^(5/4)) and Q_in = 240 W. Require T_s <= 363 K.")


def _laws(*laws):
    items = [{"equation_id": f"e{i}", "lhs_expr": lhs, "rhs_expr": rhs, "unit_expr": "W"} for i, (lhs, rhs) in enumerate(laws)]
    return TaskSpecDraft.model_validate({**_heat("q_in - q_out").model_dump(mode="json"), "governing_equations": items})


def test_only_relations_between_named_quantities_count_as_the_users_equations() -> None:
    assert [lhs for lhs, _rhs in user_equations(BALANCE)] == ["Q_in"]
    assert user_equations("Fixed T_amb = 300 K, sigma = 5.67e-8 W/(m^2*K^4) and T_s <= 363 K.") == []


def test_a_linearised_replacement_of_the_users_balance_is_reported() -> None:
    kept = _laws(("Q_in", "h_c*A*(T_s - T_amb)^(5/4) + eps*sigma*A*(T_s^4 - T_amb^4)"))
    assert missing_user_equations(kept, BALANCE) == []
    rewritten = _laws(("T_s", "T_amb + Q_in/(A*(h_c + 4*eps*sigma*T_amb^3))"))
    assert [law.split(" = ")[0] for law in missing_user_equations(rewritten, BALANCE)] == ["Q_in"]
