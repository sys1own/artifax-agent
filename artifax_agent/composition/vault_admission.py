"""Fail-closed Vault Manifest v2 admission gate (Layer 2): the sole entry point for Falsum artifacts.

Ported from invar-agent's vault_adapter and generalized to multi-artifact graphs. It reuses Falsum's own frozen
verifier (`hypo_verify.research.vault.admit_vault_run`: manifest schema lock, per-artifact BLAKE3, certificate receipt
and executed-module binding) and adds, in order:

  1. envelope binding: the manifest digest must equal the one the Falsum seam reported for this invocation;
  2. polarity segregation: VERIFIED_DISCOVERY / VERIFIED_BOUNDARY_DISCOVERY with a deterministic formal basis and all
     eight epistemic gates -> SystemModelIR candidate; VERIFIED_FALSIFICATION -> NEGATIVE_CONSTRAINT_ONLY (refutation
     ledger only, never compiled); anything else -> VAULT_VERDICT_INADMISSIBLE;
  3. SciIR presence and lifting into a sealed CertifiedComponent.

No SciIR payload is parsed before every digest has been verified.
"""
from __future__ import annotations

import hmac
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from hypo_verify.research.vault import VaultAdmissionError as FalsumVaultAdmissionError
from hypo_verify.research.vault import ResearchVaultManager, admit_vault_run

from ..falsum_seam.envelope import sciir_digest
from ..schemas.errors import VaultAdmissionError
from ..schemas.system_ir import CertifiedComponent, ComponentProvenance, FidelityTier
from .system_ir import lift_component

__all__ = ["AdmittedComponent", "AdmittedRefutation", "admit_bundle", "verify_bundle_integrity", "override_status",
           "DIGEST_MISMATCH_CODES"]

# Falsum's fine-grained integrity codes collapse onto the spec's single tamper code (the original is kept in the message).
DIGEST_MISMATCH_CODES = frozenset({"VAULT_ARTIFACT_TAMPERED", "VAULT_MANIFEST_TAMPERED", "VAULT_CERTIFICATE_TAMPERED",
                                   "VAULT_CERTIFICATE_MISMATCH", "VAULT_CERTIFICATE_INVALID"})
_INADMISSIBLE_CODES = frozenset({"COMPUTED_NO_CLAIM_NOT_EVIDENCE", "INCONCLUSIVE_UNVERIFIED"})
_POSITIVE = frozenset({"VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"})


@dataclass(frozen=True)
class AdmittedComponent:
    run_id: str
    manifest_digest: str
    component: CertifiedComponent
    sciir: Mapping[str, Any]
    gates: Mapping[str, bool]
    route: str = "SYSTEM_MODEL_CANDIDATE"


@dataclass(frozen=True)
class AdmittedRefutation:
    run_id: str
    manifest_digest: str
    sciir: Mapping[str, Any] | None
    claim_expression: str
    witness: Mapping[str, float] | None
    mus_core: tuple[str, ...]
    domain_box: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    route: str = "NEGATIVE_CONSTRAINT_ONLY"


def _map_falsum_error(err: FalsumVaultAdmissionError) -> VaultAdmissionError:
    code = err.code
    if code in DIGEST_MISMATCH_CODES:
        return VaultAdmissionError("VAULT_DIGEST_MISMATCH", f"{code}: {err}")
    if code in _INADMISSIBLE_CODES:
        return VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE", f"{code}: {err}")
    return VaultAdmissionError(code, str(err))


def verify_bundle_integrity(workspace_root: Path, run_id: str) -> Any:
    """Integrity-only check (used by `artifax audit`): every digest, receipt and executed-archive binding."""
    try:
        return admit_vault_run(Path(workspace_root), run_id)
    except FalsumVaultAdmissionError as err:
        if err.code in _INADMISSIBLE_CODES:  # integrity held; only the verdict is not evidence
            return None
        raise _map_falsum_error(err) from err


def _manifest_digest(workspace_root: Path, run_id: str) -> str:
    path = ResearchVaultManager(Path(workspace_root)).run_dir(run_id) / "manifest.json"
    return str(json.loads(path.read_text(encoding="utf-8")).get("manifest_digest") or "")


def _gates(certificate: Any) -> dict[str, bool]:
    from hypo_verify.research.meaningfulness import meaningfulness_gates
    return {k: bool(v) for k, v in meaningfulness_gates(certificate).items()}


def _box(raw: Any) -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                out[str(k)] = (float(v[0]), float(v[1]))
            elif isinstance(v, Mapping) and "lo" in v and "hi" in v:
                out[str(k)] = (float(v["lo"]), float(v["hi"]))
    return out


def admit_bundle(workspace_root: Path, run_id: str, *, expected_manifest_digest: str | None, component_id: str,
                 subsystem_tag: str, fidelity_tier: FidelityTier, cycle_id: int,
                 supersedes_component_id: str | None = None) -> AdmittedComponent | AdmittedRefutation:
    root = Path(workspace_root)
    try:
        admission = admit_vault_run(root, run_id)
    except FalsumVaultAdmissionError as err:
        raise _map_falsum_error(err) from err
    manifest_digest = _manifest_digest(root, run_id)
    if expected_manifest_digest is not None and not hmac.compare_digest(manifest_digest, expected_manifest_digest):
        raise VaultAdmissionError("VAULT_DIGEST_MISMATCH", "manifest digest differs from the Falsum envelope")
    vault_dir = ResearchVaultManager(root).run_dir(run_id)
    cert = admission.certificate
    verdict = cert.epistemic_verdict.value
    sciir: dict[str, Any] | None = None
    if (vault_dir / "sci_ir.json").is_file():  # its digest was verified by the manifest above
        sciir = json.loads((vault_dir / "sci_ir.json").read_text(encoding="utf-8"))

    if admission.role == "NEGATIVE_CONSTRAINT_ONLY":
        fal = cert.falsification_certificate
        if fal is None:
            raise VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE", "falsification without a falsification certificate")
        fal_d = fal.model_dump(mode="json")
        if fal_d.get("mode") == "MC_CLOPPER_PEARSON":
            raise VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE", "advisory (statistical) refutation is not formal")
        quotes = [q.get("quote", "") for q in (cert.ihcg_anchor.model_dump(mode="json").get("prompt_obligation_quotes") or ())]
        constraints = fal_d.get("proof_constraints") or {}
        claim = "; ".join(sorted(str(v) for v in constraints.values())) or "; ".join(quotes)
        theta = fal_d.get("counterexample_theta") or None
        return AdmittedRefutation(run_id=run_id, manifest_digest=manifest_digest, sciir=sciir, claim_expression=claim[:400],
                                  witness={k: float(v) for k, v in theta.items()} if theta else None,
                                  mus_core=tuple(fal_d.get("minimal_unsat_core") or ()),
                                  domain_box=_box(fal_d.get("domain") or (sciir and {
                                      s["name"]: (s["domain"]["lo"], s["domain"]["hi"])
                                      for s in sciir.get("symbols") or () if s.get("domain")
                                      and s["domain"].get("lo") is not None and s["domain"].get("hi") is not None})))

    if verdict not in _POSITIVE:
        raise VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE", f"verdict {verdict} is not admissible")
    gates = _gates(cert)
    if not all(gates.values()):
        raise VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE",
                                  f"epistemic gates failed: {sorted(k for k, v in gates.items() if not v)}")
    pos = cert.positive_certificate.model_dump(mode="json") if cert.positive_certificate is not None else {}
    if verdict == "VERIFIED_DISCOVERY":
        if pos.get("certification_basis") != "DETERMINISTIC_FORMAL" or pos.get("mode") == "MC_CLOPPER_PEARSON":
            raise VaultAdmissionError("VAULT_VERDICT_INADMISSIBLE", "positive verdict without a deterministic formal basis")
    if not sciir:
        raise VaultAdmissionError("VAULT_SCIIR_MISSING", "a positive candidate must carry a sealed sci_ir.json")
    digest = sciir_digest(sciir)
    proof_mode = str(pos.get("mode") or ("BOUNDARY_BRACKET_CERTIFIED" if verdict == "VERIFIED_BOUNDARY_DISCOVERY" else "NONE"))
    provenance = ComponentProvenance(vault_run_id=run_id, vault_manifest_blake3=manifest_digest, sciir_digest=digest,
                                     verdict=verdict, proof_mode=proof_mode, admitted_cycle=cycle_id,
                                     supersedes_component_id=supersedes_component_id)
    component = lift_component(sciir, component_id=component_id, subsystem_tag=subsystem_tag, fidelity_tier=fidelity_tier,
                               provenance=provenance, certified_domain=_box(pos.get("domain")))
    return AdmittedComponent(run_id=run_id, manifest_digest=manifest_digest, component=component, sciir=sciir, gates=gates)


def override_status(component: CertifiedComponent, overrides: Mapping[str, float]) -> str:
    """Post-admission override downgrade: any manual value outside a port's certified box (or on an unknown port)
    downgrades the workspace snapshot to USER_MODIFIED_UNVERIFIED and bars certified reporting."""
    for name, value in overrides.items():
        port = component.port(name)
        if port is None or port.domain_lo is None or port.domain_hi is None:
            if port is not None and port.default_value is not None and float(value) == port.default_value:
                continue
            return "USER_MODIFIED_UNVERIFIED"
        if not port.domain_lo <= float(value) <= port.domain_hi:
            return "USER_MODIFIED_UNVERIFIED"
    return "CERTIFIED"
