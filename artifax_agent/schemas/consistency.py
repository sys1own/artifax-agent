"""Four-Level Consistency Gate audit record (Layer 0): sealed under tag 0x14 for every attempted integration."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

OverlapClass = Literal["FULL_COVERAGE", "PARTIAL_OVERLAP", "DISJOINT_OR_VACUOUS", "SKIPPED"]


class DomainGapEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    component_id: str
    port_name: str
    reachable_lo: float
    reachable_hi: float
    certified_lo: float
    certified_hi: float
    covered_fraction: float


class ConsistencyAuditReport(BaseModel):
    """Sealed under tag 0x14 for every attempted component integration or supersession."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["artifax.consistency_audit.v1"] = "artifax.consistency_audit.v1"
    candidate_component_id: str
    supersedes_component_id: str | None = None
    l1_passed: bool
    l2_overlap_class: OverlapClass
    l2_domain_gap_report: tuple[DomainGapEntry, ...] = ()
    l3_passed: bool
    l3_max_observable_discrepancy: float | None = None
    l3_max_conservation_residual: float | None = None
    l3_worst_witness: dict[str, float] | None = None
    diff_parity_max_rel_err: float | None = None
    l4_passed: bool | None = None
    l4_scc_receptiveness_fraction: float | None = None
    l4_delta_hypervolume: float | None = None
    l4_bias_shifts: dict[str, float] = Field(default_factory=dict)
    error_code: str | None = None
    diagnostic_summary: str = Field(..., max_length=600)
    audit_blake3: str = Field(..., pattern=r"^[0-9a-f]{64}$")
