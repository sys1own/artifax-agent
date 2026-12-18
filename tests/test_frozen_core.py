"""Frozen trust-core gate (spec section 1.3): every FROZEN_UNTOUCHED file of the embedded Falsum core is byte-identical
to the upstream falsum-validator snapshot it was cloned from.

`tests/frozen_core_manifest.json` was generated once, at M0, from a pristine read-only clone of falsum-validator (never
from this tree). Any logic edit, deletion or addition inside a frozen directory fails this test.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((REPO_ROOT / "tests" / "frozen_core_manifest.json").read_text(encoding="utf-8"))
FILES: dict[str, str] = MANIFEST["files"]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifest_is_well_formed_and_covers_the_trust_core() -> None:
    assert MANIFEST["schema_version"] == "artifax.frozen_core.v1" and MANIFEST["algorithm"] == "sha256"
    required = (
        "hypo_verify/_native/src/his.rs", "hypo_verify/_native/src/lib.rs", "hypo_verify/research/meaningfulness.py",
        "hypo_verify/research/epistemic.py", "hypo_verify/research/vault.py", "hypo_verify/research/uniqueness.py",
        "hypo_verify/runtime/kernel_runner.py", "hypo_verify/verification/__init__.py", "hypo_verify/compiler/hole_verifier.py",
        "hypo_verify/ir/unit_algebra.py", "hypo_verify/nl/normalize.py",
    )
    missing = [r for r in required if r not in FILES]
    assert not missing, missing
    assert all(len(d) == 64 for d in FILES.values())


@pytest.mark.parametrize("rel", sorted(FILES))
def test_frozen_file_is_byte_identical(rel: str) -> None:
    path = REPO_ROOT / rel
    assert path.is_file(), f"frozen file deleted: {rel}"
    assert _sha256(path) == FILES[rel], f"FROZEN_UNTOUCHED file modified: {rel}"


def test_no_file_was_added_inside_a_frozen_directory() -> None:
    present = set()
    for d in MANIFEST["frozen_dirs"]:
        present |= {p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / d).rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts}
    added = sorted(present - set(FILES))
    assert not added, f"files added inside frozen directories: {added}"


def test_claim_lock_and_vault_domains_are_unchanged() -> None:
    """Spot-check the two most load-bearing constants even if someone regenerated the manifest."""
    vault = (REPO_ROOT / "hypo_verify/research/vault.py").read_text(encoding="utf-8")
    assert 'VAULT_MANIFEST_SCHEMA_VERSION = "invar.vault.manifest.v2"' in vault
    assert 'VAULT_MANIFEST_DOMAIN = b"invar:vault:manifest:v2:"' in vault
    his = (REPO_ROOT / "hypo_verify/_native/src/his.rs").read_text(encoding="utf-8")
    for tag in ("DOMAIN_SCIIR: u8 = 0x01", "DOMAIN_IHCG_V1: u8 = 0x02", "DOMAIN_VERDICT_RECEIPT: u8 = 0x05"):
        assert tag in his, tag
    fidelity = (REPO_ROOT / "hypo_verify/nl/fidelity.py").read_text(encoding="utf-8")
    assert "0x07 || JCS" in fidelity  # Claim Lock domain tag
