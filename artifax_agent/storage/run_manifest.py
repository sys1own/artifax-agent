"""Run checkpoint manifest (Layer 0): `.artifax/run_manifest.json`, RFC 8785 JCS + BLAKE3 under tag 0x16.

Binds the TaskSpec lock, the active SystemModelIR digest, every Vault run id, the billing-ledger hash-chain tail and
the DESIGN_DOSSIER.md digest, so `artifax resume` and `artifax audit` detect any out-of-band edit.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from .sealing import TAG_RUN_CHECKPOINT, raw_digest, seal

__all__ = ["build_manifest", "write_manifest", "read_manifest", "verify_manifest_seal", "file_digest"]


def file_digest(path: Path) -> str | None:
    p = Path(path)
    return raw_digest(TAG_RUN_CHECKPOINT, p.read_bytes()) if p.is_file() else None


def build_manifest(*, run_id: str, task_lock_digest: str, active_model_digest: str | None, vault_run_ids: Iterable[str],
                   billing_tail_hash: str, dossier_digest: str | None, fsm_state: str, cycle_id: int,
                   terminal_verdict: str | None, physics_profile: str = "STANDARD",
                   epistemic_scope: str = "STANDARD_PHYSICS", shbt_pack_blake3: str | None = None) -> dict[str, Any]:
    body = {"schema_version": "artifax.run_manifest.v1", "run_id": run_id, "task_lock_digest": task_lock_digest,
            "active_model_digest": active_model_digest, "vault_run_ids": sorted(set(vault_run_ids)),
            "billing_tail_hash": billing_tail_hash, "dossier_digest": dossier_digest, "fsm_state": fsm_state,
            "cycle_id": cycle_id, "terminal_verdict": terminal_verdict,
            "physics_profile": physics_profile, "epistemic_scope": epistemic_scope,
            "shbt_pack_blake3": shbt_pack_blake3}
    return {**body, "manifest_blake3": seal(TAG_RUN_CHECKPOINT, body)}


def verify_manifest_seal(manifest: dict[str, Any]) -> bool:
    body = {k: v for k, v in manifest.items() if k != "manifest_blake3"}
    return seal(TAG_RUN_CHECKPOINT, body) == manifest.get("manifest_blake3")


def write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(manifest, indent=1, sort_keys=True))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_manifest(path: Path) -> dict[str, Any] | None:
    p = Path(path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))
