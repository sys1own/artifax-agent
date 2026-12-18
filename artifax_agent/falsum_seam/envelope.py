"""Translate a raw embedded-Falsum outcome dict into the canonical FalsumOutcomeEnvelope (Layer 2)."""
from __future__ import annotations

import json
import re
from typing import Any

from hypo_verify import _native
from hypo_verify.research.verification_positive import (
    ADVISORY_ONLY_MODES, POSITIVE_MODE_ALIASES, REFUTATION_MODE_ALIASES,
)

from ..schemas.falsum_envelope import (
    CounterexampleWitness, FalsumOutcomeEnvelope, FalsumVerdict, GateAuditSummary, IntervalBoxEntry,
    LlmCallTelemetry, ProofMode, Z3MusCore,
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SCIIR_DOMAIN = 0x01  # Falsum's own SciIR commitment domain (computed, never allocated by artifax)


def q7_from_dimension(dim: dict[str, Any] | None) -> tuple[int, int, int, int, int, int, int]:
    """SciIR rational exponents [[num, den], ...] -> integer Q7; a fractional exponent is refused (fail-closed)."""
    exps = (dim or {}).get("exponents") or [[0, 1]] * 7
    out = []
    for num, den in exps:
        if int(num) % int(den):
            raise ValueError("fractional SI exponent is not representable in an integer port signature")
        out.append(int(num) // int(den))
    return tuple(out)  # type: ignore[return-value]


def validity_box_from_sciir(sciir: dict[str, Any] | None) -> tuple[IntervalBoxEntry, ...]:
    if not sciir:
        return ()
    observed = {o.get("target") for o in sciir.get("observables") or ()}
    entries = []
    for s in sciir.get("symbols") or ():
        dom = s.get("domain") or {}
        lo, hi = dom.get("lo"), dom.get("hi")
        if lo is None or hi is None:
            continue
        role = s.get("role")
        if role == "CONTROL_PARAM" and float(lo) < float(hi):
            kind = "input_port"
        elif role == "CONSTANT":
            kind = "read_only_parameter"
        elif s.get("name") in observed:
            kind = "output_port"
        elif role in ("DYNAMIC_STATE", "STATE"):
            kind = "evolving_state"
        else:
            kind = "diagnostic"
        entries.append(IntervalBoxEntry(symbol=s["name"], lo=float(lo), hi=float(hi),
                                        unit=(s.get("dimension") or {}).get("unit_label", "1"), role=kind))
    return tuple(entries)


def sciir_digest(sciir: dict[str, Any] | None) -> str | None:
    if not sciir:
        return None
    return _native.py_domain_commit_json(_SCIIR_DOMAIN, json.dumps(sciir, allow_nan=False))


def to_envelope(raw: dict[str, Any]) -> FalsumOutcomeEnvelope:
    verdict = FalsumVerdict(raw.get("verdict") or "INCONCLUSIVE_UNVERIFIED")
    pos, fal = raw.get("positive_certificate") or {}, raw.get("falsification_certificate") or {}
    proof_mode = ProofMode.NONE
    basis = "UNVERIFIED"
    if verdict == FalsumVerdict.VERIFIED_DISCOVERY and pos:
        if pos.get("mode") in ADVISORY_ONLY_MODES or pos.get("certification_basis") != "DETERMINISTIC_FORMAL":
            basis = "ADVISORY_ONLY"
        else:
            basis = "FORMAL_DETERMINISTIC"
            proof_mode = ProofMode(POSITIVE_MODE_ALIASES.get(pos.get("mode"), "NONE"))
    elif verdict == FalsumVerdict.VERIFIED_FALSIFICATION and fal:
        if fal.get("mode") in ADVISORY_ONLY_MODES:
            basis = "ADVISORY_ONLY"
        else:
            basis = "FORMAL_DETERMINISTIC"
            proof_mode = ProofMode(REFUTATION_MODE_ALIASES.get(fal.get("mode"), "NONE"))
    elif verdict == FalsumVerdict.VERIFIED_BOUNDARY_DISCOVERY:
        basis, proof_mode = "FORMAL_DETERMINISTIC", ProofMode.BOUNDARY_BRACKET_CERTIFIED
    witness = None
    theta = fal.get("counterexample_theta")
    if theta:
        margin = fal.get("witness_margin_interval") or [fal.get("signed_margin_at_witness") or 0.0] * 2
        witness = CounterexampleWitness(point={k: float(v) for k, v in theta.items()},
                                        evaluated_margin_lo=float(margin[0]), evaluated_margin_hi=float(margin[1]),
                                        claim_expression="; ".join(sorted((fal.get("proof_constraints") or {}).values()))[:400]
                                        or str(raw.get("claim_expression") or ""),
                                        enclosure_sound=bool(fal.get("passed", True)))
    mus = None
    core = fal.get("minimal_unsat_core") or pos.get("minimal_unsat_core")
    if core:
        constraints = fal.get("proof_constraints") or pos.get("proof_constraints") or {}
        mus = Z3MusCore(unsat_core_ids=tuple(core), unsat_core_expressions=tuple(str(constraints.get(c, c)) for c in core),
                        consistency_checked=(fal or pos).get("model_consistency_status") == "SAT", solver_time_ms=0.0)
    gates = raw.get("gates")
    gate_audit = None
    if gates:
        gate_audit = GateAuditSummary(**{k: bool(v) for k, v in gates.items()},
                                      failed_reason_codes=tuple(k for k, v in gates.items() if not v))
    tele = raw.get("llm_telemetry") or {}
    telemetry = LlmCallTelemetry(call_count=int(tele.get("total_calls") or 0), input_tokens=int(tele.get("prompt_tokens") or 0),
                                 output_tokens=int(tele.get("completion_tokens") or 0),
                                 models_used=tuple(sorted({c.get("model", "") for c in tele.get("calls") or () if c.get("model")})))
    cds = raw.get("uniqueness_digest")
    sciir = raw.get("sciir_v2_payload")
    manifest_digest = raw.get("vault_manifest_blake3") or ""
    if not _HEX64.match(manifest_digest):
        raise ValueError("embedded Falsum returned no sealed Vault manifest digest")
    return FalsumOutcomeEnvelope(
        invocation_mode=raw["invocation_mode"], verdict=verdict, certification_basis=basis, proof_mode=proof_mode,
        reason_code=raw.get("reason_code") or raw.get("failure_reason"), vault_run_id=raw["vault_run_id"],
        vault_dir=raw["vault_dir"], vault_manifest_blake3=manifest_digest,
        cds_digest=cds if isinstance(cds, str) and _HEX64.match(cds) else None, sciir_digest=sciir_digest(sciir),
        sciir_v2_payload=sciir, validity_domain_omega=validity_box_from_sciir(sciir), counterexample_witness=witness,
        z3_mus_core=mus, gate_audit=gate_audit, llm_telemetry=telemetry, wall_clock_s=float(raw.get("wall_clock_s") or 0.0))
