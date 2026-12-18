"""v1.3 regression tests for §5.2: exact rational SI exponents (Case A, zero frozen-core edits).

Proves:
1. Rational SI exponents (e.g. Sutton-Graves `kg^(1/2)/m` and `W/(m^2*(kg/m^3)^(1/2)*(m/s)^3*m^(-1/2))`)
   lock cleanly into TaskSpec (0x10) with normalized `(num, den)` tuples, while integer exponents stay
   plain ints so historical digests remain byte-identical.
2. Sutton-Graves Mode B structured fastpath certifies `VERIFIED_DISCOVERY` with fractional-dimension
   constant `k_sg`, lifts via `admit_bundle`, passes L1-L3 (including Rust build + 32-pt parity).
"""
from __future__ import annotations

from pathlib import Path

from artifax_agent.composition.system_ir import auto_wire, build_system_ir
from artifax_agent.composition.vault_admission import AdmittedComponent, admit_bundle
from artifax_agent.consistency.pipeline import integrate
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.schemas.system_ir import FidelityTier
from artifax_agent.schemas.task_spec import TaskSpec, normalize_q7, q7_to_fractions
from artifax_agent.service.lock import draft_to_task_spec, q7


def test_rational_q7_normalization_and_integer_preservation() -> None:
    d_sg = q7("kg^(1/2)/m")
    assert d_sg == ((1, 2), -1, 0, 0, 0, 0, 0)
    assert q7("W/(m^2*(kg/m^3)^(1/2)*(m/s)^3*m^(-1/2))") == d_sg
    # Integer exponents remain plain Python ints (never 2-tuples)
    d_int = q7("W/m^2")
    assert d_int == (1, 0, -3, 0, 0, 0, 0)
    assert all(type(x) is int for x in d_int)
    # Normalization reduces fractions and collapses den==1 to int
    assert normalize_q7([(2, 4), (-2, 2), 0, 0, 0, 0, 0]) == ((1, 2), -1, 0, 0, 0, 0, 0)
    assert len(q7_to_fractions(d_sg)) == 7
    # check_numeric_fidelity must not mistake rational unit exponents ^(1/2) for missing numeric constants
    from artifax_agent.service.lock import check_numeric_fidelity
    d_check = TaskSpecDraft(
        task_id="sg_num_fid",
        physical_regime="hypersonic",
        required_subsystems=("aero",),
        design_variables=(DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),),
        objectives=(ObjectiveDraft(objective_id="o1", metric_port="q", direction="MINIMIZE", unit_expr="W/m^2"),),
        global_constants=(ConstantDraft(name="k_sg", value=1.7415e-4, unit_expr="kg^(1/2)/m"),),
    )
    assert check_numeric_fidelity(d_check, "k_sg = 1.7415e-4 kg^(1/2)/m for M in [5.0, 8.0]") == []


def test_sutton_graves_fractional_si_locks_certifies_and_passes_l3_parity(tmp_path: Path) -> None:
    draft = TaskSpecDraft(
        task_id="sutton_graves_raw",
        physical_regime="hypersonic stagnation heating with raw Sutton-Graves constant",
        required_subsystems=("aero_thermal",),
        design_variables=(
            DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
            DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05),
        ),
        objectives=(
            ObjectiveDraft(objective_id="min_q", metric_port="q_sg", direction="MINIMIZE", unit_expr="W/m^2", hypervolume_ref=1e7),
        ),
        constraints=(
            ConstraintDraft(constraint_id="q_cap", description="flux cap", metric_port="q_sg", comparator="<=", threshold=8e6, unit_expr="W/m^2"),
        ),
        global_constants=(
            ConstantDraft(name="k_sg", value=1.7415e-4, unit_expr="kg^(1/2)/m"),
            ConstantDraft(name="rho", value=0.088, unit_expr="kg/m^3"),
            ConstantDraft(name="a_sound", value=295.0, unit_expr="m/s"),
        ),
    )
    task = draft_to_task_spec(draft, "Sutton-Graves raw k_sg = 1.7415e-4 kg^(1/2)/m")
    assert task.global_constants["k_sg"][2] == ((1, 2), -1, 0, 0, 0, 0, 0)
    # Round-trip JSON serialization preserves rational Q7
    rt = TaskSpec.model_validate_json(task.model_dump_json())
    assert rt.global_constants["k_sg"][2] == ((1, 2), -1, 0, 0, 0, 0, 0)

    form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "Sutton-Graves stagnation point convective heat flux",
        "quantifier": "forall_domain",
        "parameters": [
            {"name": "k_sg", "unit": "kg^(1/2)/m", "value": "1.7415e-4"},
            {"name": "rho", "unit": "kg/m^3", "value": "0.088"},
            {"name": "a_sound", "unit": "m/s", "value": "295.0"},
        ],
        "searched": [
            {"name": "M", "unit": "1", "low": "5.0", "high": "8.0"},
            {"name": "R_n", "unit": "m", "low": "0.01", "high": "0.05"},
        ],
        "formulas": [
            {"name": "q_sg", "unit": "W/m^2", "expr": "k_sg * sqrt(rho / R_n) * (M * a_sound)^3"},
        ],
        "extrema": [],
        "conditions": [{"lhs": "q_sg", "op": "<=", "rhs": "10000000"}],
        "claim_unit": "W/m^2",
        "source_quote": "For every M in [5.0, 8.0] and R_n in [0.01, 0.05] m, q_sg <= 10000000 W/m^2",
    }
    seam = FalsumSeam(tmp_path / "vault")
    env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=form, target_id="PARAM_SWEEP_UNIVERSAL", cycle_id=1)
    assert env.verdict.value == "VERIFIED_DISCOVERY", f"Expected VERIFIED_DISCOVERY, got {env.verdict} {env.reason_code}"

    adm = admit_bundle(
        tmp_path / "vault",
        env.vault_run_id,
        expected_manifest_digest=env.vault_manifest_blake3,
        component_id="sutton_graves_flux",
        subsystem_tag="aero_thermal",
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        cycle_id=1,
    )
    assert isinstance(adm, AdmittedComponent)
    comp = adm.component
    k_port = comp.port("k_sg")
    assert k_port is not None and k_port.si_dim_q7 == ((1, 2), -1, 0, 0, 0, 0, 0)

    ir = build_system_ir(task, [comp], auto_wire(task, [comp]), snapshot_seq=0, parent_digest=None)
    out = integrate(ir, task, comp.component_id, workdir=tmp_path / "gate")
    assert out.passed, out.report.diagnostic_summary
    assert out.l3 is not None and out.l3.diff is not None and out.l3.diff.passed
