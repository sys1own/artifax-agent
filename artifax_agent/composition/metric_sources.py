"""Name-based source resolution for a metric / symbol (Layer 2, pure): shared by system wiring and symbolic RHS checks."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..schemas.system_ir import DESIGN_VAR, CertifiedComponent
from .slot_roles import is_producing_port

__all__ = ["_canon_name", "_metric_sources"]


def _canon_name(name: str) -> str:
    return name.replace("_", "").lower()


def _metric_sources(metric: str, components: Sequence[CertifiedComponent],
                    dvs: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    if "." in metric:
        cid, port = metric.split(".", 1)
        if cid == DESIGN_VAR and dvs and port in dvs:
            return [(DESIGN_VAR, port)]
        comp = next((c for c in components if c.component_id == cid), None)
        p = comp.port(port) if comp else None
        return [(cid, port)] if p is not None and is_producing_port(p.role) else []
    comp_srcs = [(c.component_id, p.name) for c in components for p in c.ports
                 if p.name == metric and is_producing_port(p.role)]
    if comp_srcs:
        return comp_srcs
    if dvs and metric in dvs:
        return [(DESIGN_VAR, metric)]
    # Secondary canonical match (e.g. d_tot <-> dtot) when exact match finds nothing
    cm = _canon_name(metric)
    canon_srcs = [(c.component_id, p.name) for c in components for p in c.ports
                  if _canon_name(p.name) == cm and is_producing_port(p.role)]
    if len(canon_srcs) == 1:
        return canon_srcs
    if dvs:
        dv_canon = [(DESIGN_VAR, k) for k in dvs if _canon_name(k) == cm]
        if len(dv_canon) == 1:
            return dv_canon
    return []
