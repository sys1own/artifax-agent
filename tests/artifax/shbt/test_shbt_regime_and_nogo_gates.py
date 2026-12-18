"""Offline tests for SHBT Level 1 regime compatibility and Level 3 No-Go invariant gates.

Proves:
1. Level 1 rejects conflated CRT rings (D_cond = 362,670 vs N_prim = 2,901,360) with L1_SHBT_REGIME_CONFLICT.
2. Level 1 rejects incompatible SHBT tiers (TIER_A_PURE_DARK mixed with TIER_B_LAB) with L1_SHBT_REGIME_CONFLICT.
3. Level 3 rejects a candidate SHBT subsystem violating Ford-Roman QI ceiling (qi_wall_ratio > 1.0)
   with L3_SHBT_NO_GO_VIOLATED.
4. Level 3 rejects a candidate SHBT subsystem violating visible sub-Landauer heat floor with L3_SHBT_NO_GO_VIOLATED.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from artifax_agent.composition.system_ir import build_system_ir, lock_task_spec, seal_component
from artifax_agent.consistency.gate_l1_static import check_l1
from artifax_agent.consistency.gate_l3_physics import check_l3
from artifax_agent.extensions.shbt.loader import verify_shbt_pack_seal
from artifax_agent.schemas.system_ir import (
    DESIGN_VAR,
    OBJECTIVE,
    ComponentProvenance,
    FidelityTier,
    PortSpec,
    PortWire,
    ProgramKind,
    SlotRole,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec
from hypo_verify.ir.expr_ast import parse_expr

REPO_ROOT = Path(__file__).resolve().parents[3]
Q0 = (0, 0, 0, 0, 0, 0, 0)
Q_J = (1, 2, -2, 0, 0, 0, 0)
Q_K = (0, 0, 0, 0, 1, 0, 0)


def _prov() -> ComponentProvenance:
    return ComponentProvenance(
        vault_run_id="test_shbt_gate",
        vault_manifest_blake3="a" * 64,
        sciir_digest="b" * 64,
        verdict="VERIFIED_DISCOVERY",
        proof_mode="DUAL_MODE2B_INTERVAL_BB",
        admitted_cycle=1,
    )


def _shbt_task(task_id: str, dv: DesignVariableSpec, obj: ObjectiveSpec, global_constants: dict | None = None):
    digest = verify_shbt_pack_seal().pack_blake3
    return lock_task_spec(
        task_id=task_id,
        raw_goal_text="SHBT gate verification task",
        physical_regime="SHBT_EXTENDED",
        required_subsystems=("core",),
        global_constants=global_constants or {},
        design_variables=(dv,),
        objectives=(obj,),
        physics_profile="SHBT_EXTENDED",
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
    )


def test_l1_rejects_conflated_crt_rings() -> None:
    digest = verify_shbt_pack_seal().pack_blake3
    task = _shbt_task(
        "crt_ring_conflict",
        DesignVariableSpec(name="x", unit_expr="1", si_dim_q7=Q0, lo=1.0, hi=2.0),
        ObjectiveSpec(objective_id="obj_y", metric_port="comp_a.y", direction="MINIMIZE",
                      unit_expr="1", target_value=1.0, hypervolume_ref=10.0),
        global_constants={
            "D_cond_crt": (2901360.0, "1", Q0),  # Conflated with N_prim_dark_crt!
        },
    )
    comp = seal_component(
        component_id="comp_a",
        subsystem_tag="core",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D,
        ports=(
            PortSpec(name="x", role=SlotRole.INPUT_PORT, unit_expr="1", si_dim_q7=Q0, domain_lo=1.0, domain_hi=2.0),
            PortSpec(name="y", role=SlotRole.OUTPUT_PORT, unit_expr="1", si_dim_q7=Q0),
        ),
        equations=({"kind": "assign", "target": "y", "expr": parse_expr("x").model_dump(mode="json")},),
        provenance=_prov(),
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
        regime_tier="UNIVERSAL_FOUNDATION",
    )
    wires = (
        PortWire(wire_id="w_x", src_component=DESIGN_VAR, src_port="x", dst_component="comp_a", dst_port="x"),
        PortWire(wire_id="w_y", src_component="comp_a", src_port="y", dst_component=OBJECTIVE, dst_port="obj_y"),
    )
    ir = build_system_ir(task, (comp,), wires, snapshot_seq=0, parent_digest=None)
    res = check_l1(ir, "comp_a")
    assert not res.passed
    assert res.code == "L1_SHBT_REGIME_CONFLICT"


def test_l1_rejects_incompatible_shbt_tiers() -> None:
    digest = verify_shbt_pack_seal().pack_blake3
    task = _shbt_task(
        "tier_conflict",
        DesignVariableSpec(name="x", unit_expr="1", si_dim_q7=Q0, lo=1.0, hi=2.0),
        ObjectiveSpec(objective_id="obj_z", metric_port="comp_b.z", direction="MINIMIZE",
                      unit_expr="1", target_value=1.0, hypervolume_ref=10.0),
    )
    comp_a = seal_component(
        component_id="comp_a",
        subsystem_tag="dark_core",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        ports=(
            PortSpec(name="x", role=SlotRole.INPUT_PORT, unit_expr="1", si_dim_q7=Q0, domain_lo=1.0, domain_hi=2.0),
            PortSpec(name="y", role=SlotRole.OUTPUT_PORT, unit_expr="1", si_dim_q7=Q0),
        ),
        equations=({"kind": "assign", "target": "y", "expr": parse_expr("2 * x").model_dump(mode="json")},),
        provenance=_prov(),
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
        regime_tier="TIER_A_PURE_DARK",
    )
    comp_b = seal_component(
        component_id="comp_b",
        subsystem_tag="lab_cryo",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        ports=(
            PortSpec(name="y", role=SlotRole.INPUT_PORT, unit_expr="1", si_dim_q7=Q0, domain_lo=1.0, domain_hi=5.0),
            PortSpec(name="z", role=SlotRole.OUTPUT_PORT, unit_expr="1", si_dim_q7=Q0),
        ),
        equations=({"kind": "assign", "target": "z", "expr": parse_expr("y + 1").model_dump(mode="json")},),
        provenance=_prov(),
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
        regime_tier="TIER_B_LAB",
    )
    wires = (
        PortWire(wire_id="w_x", src_component=DESIGN_VAR, src_port="x", dst_component="comp_a", dst_port="x"),
        PortWire(wire_id="w_y", src_component="comp_a", src_port="y", dst_component="comp_b", dst_port="y"),
        PortWire(wire_id="w_z", src_component="comp_b", src_port="z", dst_component=OBJECTIVE, dst_port="obj_z"),
    )
    ir = build_system_ir(task, (comp_a, comp_b), wires, snapshot_seq=0, parent_digest=None)
    res = check_l1(ir, "comp_b")
    assert not res.passed
    assert res.code == "L1_SHBT_REGIME_CONFLICT"


@pytest.mark.cargo
def test_l3_rejects_ford_roman_qi_ceiling_violation(tmp_path: Path) -> None:
    digest = verify_shbt_pack_seal().pack_blake3
    task = _shbt_task(
        "qi_violation_test",
        DesignVariableSpec(name="beta_s", unit_expr="1", si_dim_q7=Q0, lo=1.0, hi=5.0),
        ObjectiveSpec(objective_id="min_qi", metric_port="warp_wall.qi_wall_ratio", direction="MINIMIZE",
                      unit_expr="1", target_value=0.5, hypervolume_ref=10.0),
    )
    # Candidate violates Ford-Roman QI ceiling (qi_wall_ratio = 0.5 * beta_s > 1.0 for beta_s > 2)
    comp = seal_component(
        component_id="warp_wall",
        subsystem_tag="propulsion",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        ports=(
            PortSpec(name="beta_s", role=SlotRole.INPUT_PORT, unit_expr="1", si_dim_q7=Q0, domain_lo=1.0, domain_hi=5.0),
            PortSpec(name="qi_wall_ratio", role=SlotRole.OUTPUT_PORT, unit_expr="1", si_dim_q7=Q0),
        ),
        equations=({"kind": "assign", "target": "qi_wall_ratio", "expr": parse_expr("0.5 * beta_s").model_dump(mode="json")},),
        provenance=_prov(),
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
        regime_tier="TIER_A_PURE_DARK",
    )
    wires = (
        PortWire(wire_id="w_dv", src_component=DESIGN_VAR, src_port="beta_s", dst_component="warp_wall", dst_port="beta_s"),
        PortWire(wire_id="w_obj", src_component="warp_wall", src_port="qi_wall_ratio", dst_component=OBJECTIVE, dst_port="min_qi"),
    )
    ir = build_system_ir(task, (comp,), wires, snapshot_seq=0, parent_digest=None)
    l3 = check_l3(ir, "warp_wall", task, build_dir=tmp_path / "sim", oracle_dir=tmp_path / "oracle",
                  target_dir=REPO_ROOT / "target")
    assert not l3.result.passed
    assert l3.result.code == "L3_SHBT_NO_GO_VIOLATED"
    assert "NG_FORD_ROMAN_QI_CEILING" in l3.result.summary


@pytest.mark.cargo
def test_l3_rejects_visible_sub_landauer_heat_violation(tmp_path: Path) -> None:
    digest = verify_shbt_pack_seal().pack_blake3
    task = _shbt_task(
        "landauer_violation_test",
        DesignVariableSpec(name="T_vis", unit_expr="K", si_dim_q7=Q_K, lo=4.0, hi=20.0),
        ObjectiveSpec(objective_id="min_q", metric_port="erasure_cell.Q_vis_per_bit", direction="MINIMIZE",
                      unit_expr="J", target_value=1.0e-25, hypervolume_ref=1.0e-20),
    )
    # Candidate outputs Q_vis_per_bit = 1e-25 * T_vis < k_B * ln(2) * T_vis (~9.57e-24 * T_vis)
    comp = seal_component(
        component_id="erasure_cell",
        subsystem_tag="thermal",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION,
        ports=(
            PortSpec(name="T_vis", role=SlotRole.INPUT_PORT, unit_expr="K", si_dim_q7=Q_K, domain_lo=4.0, domain_hi=20.0),
            PortSpec(name="k_sub", role=SlotRole.READ_ONLY_PARAMETER, unit_expr="J/K",
                     si_dim_q7=(1, 2, -2, 0, -1, 0, 0), default_value=1.0e-25),
            PortSpec(name="Q_vis_per_bit", role=SlotRole.OUTPUT_PORT, unit_expr="J", si_dim_q7=Q_J),
        ),
        equations=({"kind": "assign", "target": "Q_vis_per_bit", "expr": parse_expr("k_sub * T_vis").model_dump(mode="json")},),
        constants={"k_sub": (1.0e-25, "J/K")},
        provenance=_prov(),
        epistemic_scope="CONDITIONAL_SHBT_MODEL",
        shbt_pack_blake3=digest,
        regime_tier="TIER_B_LAB",
    )
    wires = (
        PortWire(wire_id="w_dv", src_component=DESIGN_VAR, src_port="T_vis", dst_component="erasure_cell", dst_port="T_vis"),
        PortWire(wire_id="w_obj", src_component="erasure_cell", src_port="Q_vis_per_bit", dst_component=OBJECTIVE, dst_port="min_q"),
    )
    ir = build_system_ir(task, (comp,), wires, snapshot_seq=0, parent_digest=None)
    l3 = check_l3(ir, "erasure_cell", task, build_dir=tmp_path / "sim", oracle_dir=tmp_path / "oracle",
                  target_dir=REPO_ROOT / "target")
    assert not l3.result.passed
    assert l3.result.code == "L3_SHBT_NO_GO_VIOLATED"
    assert "NG_VISIBLE_LANDAUER_FLOOR" in l3.result.summary
