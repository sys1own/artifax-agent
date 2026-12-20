"""Offline regression tests for theta Mode B preflight diagnostics, deterministic constraint fast-path,
Mode A fallback budgeting, and Web UI / Dossier §8 hint observability."""
from __future__ import annotations

from artifax_agent.control.direct_definition import build_definition_sweep_form, factor_power_differences
from artifax_agent.control.form_projection import diagnostic_fields, preflight_form
from artifax_agent.control.llm_agent import MODE_A_COOLDOWN_CYCLES
from artifax_agent.docs_writer.dossier import _problem_space_section
from artifax_agent.falsum_seam.client import MODE_A_FALLBACK_MAX_TOKENS
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.task_spec import (
    DesignVariableSpec,
    GoverningEquationSpec,
    SystemConstraintSpec,
    ObjectiveSpec,
    TaskSpec,
)
from artifax_agent.web.log_projector import ProjectorContext, project_event, translation_failure_reason


def _shaft_task() -> TaskSpec:
    return TaskSpec(
        task_id="shaft_test",
        raw_goal_text="Design a minimum-mass hollow circular steel drive shaft.",
        physical_regime="ENGINEERING_CTRL",
        task_lock_blake3="a" * 64,
        design_variables=(
            DesignVariableSpec(name="r_o", unit_expr="m", si_dim_q7=(1, 0, 0, 0, 0, 0, 0), lo=0.015, hi=0.045),
            DesignVariableSpec(name="kappa", unit_expr="1", si_dim_q7=(0, 0, 0, 0, 0, 0, 0), lo=0.30, hi=0.85),
        ),
        objectives=(
            ObjectiveSpec(
                objective_id="minimize_mass",
                metric_port="m_shaft",
                direction="MINIMIZE",
                unit_expr="kg",
                hypervolume_ref=50.0,
                definition_expr="rho * pi * L * r_o^2 * (1 - kappa^2)",
            ),
        ),
        constraints=(
            SystemConstraintSpec(
                constraint_id="tau_allowable",
                description="Max shear stress <= 120 MPa",
                metric_port="tau_max",
                comparator="<=",
                threshold=120e6,
                unit_expr="Pa",
                si_dim_q7=(-1, 1, -2, 0, 0, 0, 0),
            ),
            SystemConstraintSpec(
                constraint_id="theta_allowable",
                description="Max twist angle <= 0.035 rad",
                metric_port="theta",
                comparator="<=",
                threshold=0.035,
                unit_expr="rad",
                si_dim_q7=(0, 0, 0, 0, 0, 0, 0),
            ),
        ),
        global_constants={
            "T_load": (450.0, "N*m", (2, 1, -2, 0, 0, 0, 0)),
            "L": (1.2, "m", (1, 0, 0, 0, 0, 0, 0)),
            "rho": (7850.0, "kg/m^3", (-3, 1, 0, 0, 0, 0, 0)),
            "G": (79.3e9, "Pa", (-1, 1, -2, 0, 0, 0, 0)),
        },
        governing_equations=(
            GoverningEquationSpec(
                equation_id="tau_law",
                lhs_expr="tau_max",
                rhs_expr="2 * T_load / (pi * r_o^3 * (1 - kappa^4))",
                unit_expr="Pa",
                si_dim_q7=(-1, 1, -2, 0, 0, 0, 0),
            ),
            GoverningEquationSpec(
                equation_id="theta_law",
                lhs_expr="theta",
                rhs_expr="2 * T_load * L / (G * pi * r_o^4 * (1 - kappa^4))",
                unit_expr="rad",
                si_dim_q7=(0, 0, 0, 0, 0, 0, 0),
            ),
        ),
        required_subsystems=("shaft",),
    )


def _theta_form(unit: str, expr: str, rhs: str) -> dict:
    return {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "ENGINEERING_CTRL",
        "problem_summary": "torsional twist angle of hollow circular shaft",
        "quantifier": "forall_domain",
        "parameters": [
            {"name": "T_load", "unit": "N*m", "value": "450"},
            {"name": "L", "unit": "m", "value": "1.2"},
            {"name": "G", "unit": "Pa", "value": "79300000000"},
        ],
        "searched": [
            {"name": "r_o", "unit": "m", "low": "0.015", "high": "0.045"},
            {"name": "kappa", "unit": "1", "low": "0.30", "high": "0.85"},
        ],
        "formulas": [{"name": "theta", "unit": unit, "expr": expr}],
        "extrema": [],
        "conditions": [{"lhs": "theta", "op": "<=", "rhs": rhs}],
        "claim_unit": unit,
        "source_quote": f"For every r_o in [0.015, 0.045] m and kappa in [0.30, 0.85] 1, theta <= {rhs} {unit}",
    }


def test_theta_unfactored_emits_structured_interval_dependency_diagnostic() -> None:
    res = preflight_form(_theta_form("rad", "2 * T_load * L / (G * pi * r_o^4 * (1 - kappa^4))", "0.25"), deep=True)
    assert res is not None
    fields = diagnostic_fields(res)
    assert fields["code"] == "FORMAL_EVIDENCE_UNVERIFIED"
    assert fields["field"] == "formulas[0].expr"
    assert fields["diagnosis"] == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"
    assert "factor" in fields["hint"].lower()


def test_theta_factored_passes_preflight_in_rad_and_dimensionless() -> None:
    expr = "2 * T_load * L / (G * pi * r_o^4 * (1 - kappa) * (1 + kappa) * (1 + kappa^2))"
    assert preflight_form(_theta_form("rad", expr, "0.25"), deep=True) is None
    assert preflight_form(_theta_form("1", expr, "0.25"), deep=True) is None


def test_theta_falsified_bound_emits_verified_falsification_code() -> None:
    expr = "2 * T_load * L / (G * pi * r_o^4 * (1 - kappa) * (1 + kappa) * (1 + kappa^2))"
    res = preflight_form(_theta_form("rad", expr, "0.035"), deep=True)
    assert res is not None
    assert diagnostic_fields(res)["code"] == "VERIFIED_FALSIFICATION"


def test_factor_power_differences_and_closed_form_constraint_fastpath() -> None:
    assert "((1 - kappa) * (1 + kappa) * (1 + kappa^2))" in factor_power_differences("1 / (1 - kappa^4)")
    task = _shaft_task()
    for sym in ("tau_max", "theta"):
        built = build_definition_sweep_form(task, sym)
        assert built is not None
        form, _src = built
        assert preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


def test_inlined_correlated_power_difference_keeps_denominator_positive() -> None:
    task = _shaft_task()
    task = task.model_copy(update={"governing_equations": (
        task.governing_equations[1].model_copy(update={"rhs_expr":
            "2*T_load*L/(G*pi*((r_o + L*kappa)^4 - r_o^4))"}),
    )})
    built = build_definition_sweep_form(task, "theta")
    assert built is not None
    form, _ = built
    assert "L * kappa" in form["formulas"][0]["expr"]
    assert preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None


def test_mode_a_budget_defaults_and_cooldown() -> None:
    lim = BudgetLimits()
    assert lim.max_tokens_per_cycle >= 90_000
    assert lim.max_tokens_per_falsum_run >= 60_000
    assert MODE_A_FALLBACK_MAX_TOKENS == 45_000
    assert lim.max_tokens_per_cycle - MODE_A_FALLBACK_MAX_TOKENS >= 45_000
    assert MODE_A_COOLDOWN_CYCLES == 1


def test_web_log_projector_and_dossier_surface_blocking_hints() -> None:
    assert "FORMAL_EVIDENCE_UNVERIFIED" in translation_failure_reason(
        "the verifier could not certify this form (FORMAL_EVIDENCE_UNVERIFIED: nonzero denominator)"
    )
    assert "VERIFIED_FALSIFICATION" in translation_failure_reason(
        "the verifier FALSIFIED this claim"
    )
    ctx = ProjectorContext(project_id="p1")
    frames = project_event(
        {
            "kind": "TARGET_FORM_PREFLIGHT_REJECTED",
            "ts": "2026-01-01T00:00:00Z",
            "cycle": 3,
            "attempt": 1,
            "max_attempts": 4,
            "code": "FORMAL_EVIDENCE_UNVERIFIED",
        },
        ctx,
    )
    assert len(frames) == 1
    assert "FORMAL_EVIDENCE_UNVERIFIED" in frames[0].data["text"]

    sec = "\n".join(
        _problem_space_section(
            {
                "bottlenecks": {
                    "B1:theta_allowable": {
                        "status": "BLOCKED_FORMULATION",
                        "hints": [
                            {
                                "kind": "INTERVAL_DEPENDENCY",
                                "code": "FORMAL_EVIDENCE_UNVERIFIED",
                                "directive": "Factor (1 - kappa^4) into strictly positive terms.",
                            }
                        ],
                    }
                }
            }
        )
    )
    assert "`B1:theta_allowable`" in sec
    assert "`INTERVAL_DEPENDENCY`" in sec
    assert "`FORMAL_EVIDENCE_UNVERIFIED`" in sec
    assert "Factor (1 - kappa^4)" in sec
