"""Build the read-only GroundingContext injected into Falsum (never hashed into the Claim Lock)."""
from __future__ import annotations

from typing import Any

from ..schemas.falsum_envelope import DomainBoundHint, GroundingContext, LockedConstantAnnotation
from ..schemas.system_ir import SystemModelIR
from ..schemas.task_spec import TaskSpec


def build_grounding(task: TaskSpec, ir: SystemModelIR | None = None, notes: tuple[str, ...] = ()) -> GroundingContext:
    constants = tuple(
        LockedConstantAnnotation(symbol=name, value=float(v[0]), unit=str(v[1]), provenance_note="TaskSpecLock 0x10")
        for name, v in sorted(task.global_constants.items()) if name[:1].isalpha())
    hints = [DomainBoundHint(symbol=d.name, lo=d.lo, hi=d.hi, unit=d.unit_expr) for d in task.design_variables]
    if ir is not None:
        for comp in ir.components:
            for p in comp.ports:
                if p.domain_lo is not None and p.domain_hi is not None:
                    hints.append(DomainBoundHint(symbol=f"{comp.component_id}.{p.name}"[:64], lo=p.domain_lo,
                                                 hi=p.domain_hi, unit=p.unit_expr))
    return GroundingContext(task_lock_digest=task.task_lock_blake3, locked_constants=constants,
                            active_domain_hints=tuple(hints[:48]), material_regime_notes=tuple(notes[:12]))


def grounding_annotations(ctx: GroundingContext) -> dict[str, Any]:
    return ctx.model_dump(mode="json")
