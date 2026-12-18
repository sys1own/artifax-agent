"""Fail-closed BLAKE3 (0x18) loader for shbt_pack.v1 (Layer 1, deterministic, zero LLM).

Verifies `shbt_pack_manifest.json` under tag `0x18` and every referenced shard file's raw BLAKE3 digest
before parsing any JSON payload. Any 1-byte tamper raises `ShbtPackTamperError` (exit code 6).
Never called when `TaskSpec.physics_profile == "STANDARD"`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ...schemas.errors import ShbtPackTamperError
from ...schemas.shbt_pack import (
    ShbtConstantEntry,
    ShbtIndexRule,
    ShbtLawEntry,
    ShbtNoGoInvariant,
    ShbtPackManifest,
    ShbtRegimeRule,
)
from ...storage.sealing import TAG_SHBT_KNOWLEDGE_PACK, raw_digest, seal_model

__all__ = ["ShbtPack", "default_pack_dir", "verify_shbt_pack_seal", "load_shbt_pack"]

_REQUIRED_CORE_FILES = (
    "constants.json",
    "no_go_invariants.json",
    "regime_compatibility.json",
    "shbt_index.json",
)


@dataclass(frozen=True)
class ShbtPack:
    manifest: ShbtPackManifest
    constants: dict[str, ShbtConstantEntry]
    laws: dict[str, ShbtLawEntry]
    laws_by_domain: dict[str, tuple[ShbtLawEntry, ...]]
    no_go_invariants: tuple[ShbtNoGoInvariant, ...]
    regime_rules: tuple[ShbtRegimeRule, ...]
    index: tuple[ShbtIndexRule, ...]

    @property
    def pack_blake3(self) -> str:
        return self.manifest.pack_blake3


def default_pack_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "shbt_pack"


def verify_shbt_pack_seal(pack_dir: Path | None = None) -> ShbtPackManifest:
    """Verify shbt_pack_manifest.json (tag 0x18) and every sealed file digest fail-closed."""
    root = Path(pack_dir) if pack_dir is not None else default_pack_dir()
    man_path = root / "shbt_pack_manifest.json"
    if not man_path.is_file():
        raise ShbtPackTamperError("shbt_pack_manifest.json is missing")
    try:
        manifest = ShbtPackManifest.model_validate_json(man_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ShbtPackTamperError(f"shbt_pack_manifest.json malformed: {exc}") from exc

    expected_pack = seal_model(TAG_SHBT_KNOWLEDGE_PACK, manifest, "pack_blake3")
    if expected_pack != manifest.pack_blake3:
        raise ShbtPackTamperError(
            f"manifest pack_blake3 mismatch: expected {expected_pack[:16]}, got {manifest.pack_blake3[:16]}"
        )

    for req in _REQUIRED_CORE_FILES:
        if req not in manifest.file_digests:
            raise ShbtPackTamperError(f"required file {req!r} missing from manifest")

    for rel, expected_digest in sorted(manifest.file_digests.items()):
        p = root / rel
        if not p.is_file():
            raise ShbtPackTamperError(f"sealed pack file missing: {rel}")
        actual = raw_digest(TAG_SHBT_KNOWLEDGE_PACK, p.read_bytes())
        if actual != expected_digest:
            raise ShbtPackTamperError(
                f"tamper detected in {rel}: digest {actual[:16]} != {expected_digest[:16]}"
            )
    return manifest


def load_shbt_pack(pack_dir: Path | None = None) -> ShbtPack:
    """Verify tag 0x18 seal fail-closed and return the immutable ShbtPack."""
    root = Path(pack_dir) if pack_dir is not None else default_pack_dir()
    manifest = verify_shbt_pack_seal(root)
    try:
        consts_raw = json.loads((root / "constants.json").read_text(encoding="utf-8"))
        constants = {c.symbol: c for c in (ShbtConstantEntry.model_validate(x) for x in consts_raw)}

        laws: dict[str, ShbtLawEntry] = {}
        laws_by_domain: dict[str, tuple[ShbtLawEntry, ...]] = {}
        for rel in sorted(manifest.file_digests):
            if rel.startswith("laws/") and rel.endswith(".json"):
                dom = Path(rel).stem
                raw_list = json.loads((root / rel).read_text(encoding="utf-8"))
                parsed = tuple(ShbtLawEntry.model_validate(x) for x in raw_list)
                laws_by_domain[dom] = parsed
                for law in parsed:
                    laws[law.law_id] = law

        nogos_raw = json.loads((root / "no_go_invariants.json").read_text(encoding="utf-8"))
        no_gos = tuple(ShbtNoGoInvariant.model_validate(x) for x in nogos_raw)

        rules_raw = json.loads((root / "regime_compatibility.json").read_text(encoding="utf-8"))
        rules = tuple(ShbtRegimeRule.model_validate(x) for x in rules_raw)

        idx_raw = json.loads((root / "shbt_index.json").read_text(encoding="utf-8"))
        index = tuple(ShbtIndexRule.model_validate(x) for x in idx_raw)
    except (OSError, ValueError, KeyError) as exc:
        raise ShbtPackTamperError(f"failed to parse sealed SHBT pack payload: {exc}") from exc

    if len(constants) != manifest.constants_count or len(laws) != manifest.laws_count or len(no_gos) != manifest.no_go_count:
        raise ShbtPackTamperError("sealed SHBT pack counts do not match manifest")

    return ShbtPack(
        manifest=manifest,
        constants=constants,
        laws=laws,
        laws_by_domain=laws_by_domain,
        no_go_invariants=no_gos,
        regime_rules=rules,
        index=index,
    )
