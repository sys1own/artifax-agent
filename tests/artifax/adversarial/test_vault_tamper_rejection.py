"""ADV-05: a single flipped byte, or a deleted manifest, in a previously valid Vault bundle fails admission closed.

The last test runs a one-cycle CLI campaign, flips one byte of a committed component's Vault bundle and asserts that
`artifax audit` exits 6.
"""
from __future__ import annotations

import shutil

import pytest

from artifax_agent.composition.vault_admission import admit_bundle, verify_bundle_integrity
from artifax_agent.schemas.errors import ExitCode, VaultAdmissionError
from artifax_agent.schemas.system_ir import FidelityTier
from hypo_verify.research.vault import ResearchVaultManager


def _fresh_copy(vault_bundles, tmp_path):
    ws, envs = vault_bundles
    dst = tmp_path / "ws"
    shutil.copytree(ws, dst)
    env = envs["inlet"]
    return dst, env, ResearchVaultManager(dst).run_dir(env.vault_run_id)


def _admit(ws, env):
    return admit_bundle(ws, env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3, component_id="inlet",
                        subsystem_tag="inlet", fidelity_tier=FidelityTier.CONSTANT_PROPERTY_0D, cycle_id=1)


def _flip(path, offset_frac=0.5):
    data = bytearray(path.read_bytes())
    i = int(len(data) * offset_frac)
    data[i] ^= 0x01
    path.write_bytes(bytes(data))


def test_untampered_copy_is_admitted(vault_bundles, tmp_path):
    ws, env, _ = _fresh_copy(vault_bundles, tmp_path)
    assert _admit(ws, env).component.component_id == "inlet"


@pytest.mark.parametrize("artifact", ["sci_ir.json", "meaningfulness_certificate.json", "unified_module.py",
                                      "metadata.json", "blueprint.json", "report.md"])
@pytest.mark.parametrize("where", [0.1, 0.5, 0.9])
def test_single_byte_flip_is_rejected(vault_bundles, tmp_path, artifact, where):
    ws, env, vdir = _fresh_copy(vault_bundles, tmp_path)
    _flip(vdir / artifact, where)
    with pytest.raises(VaultAdmissionError) as err:
        _admit(ws, env)
    assert err.value.code == "VAULT_DIGEST_MISMATCH", str(err.value)
    assert err.value.exit_code == ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR == 6
    with pytest.raises(VaultAdmissionError):
        verify_bundle_integrity(ws, env.vault_run_id)


def test_manifest_byte_flip_is_rejected(vault_bundles, tmp_path):
    ws, env, vdir = _fresh_copy(vault_bundles, tmp_path)
    text = (vdir / "manifest.json").read_text(encoding="utf-8")
    (vdir / "manifest.json").write_text(text.replace('"status": "VERIFIED_DISCOVERY"', '"status": "VERIFIED_DISCOVERX"'),
                                        encoding="utf-8")
    with pytest.raises(VaultAdmissionError) as err:
        _admit(ws, env)
    assert err.value.code == "VAULT_DIGEST_MISMATCH"


def test_deleted_manifest_is_rejected(vault_bundles, tmp_path):
    ws, env, vdir = _fresh_copy(vault_bundles, tmp_path)
    (vdir / "manifest.json").unlink()
    with pytest.raises(VaultAdmissionError) as err:
        _admit(ws, env)
    assert err.value.code == "VAULT_MANIFEST_MISSING"
    assert err.value.exit_code == 6


def test_deleted_sciir_is_rejected(vault_bundles, tmp_path):
    ws, env, vdir = _fresh_copy(vault_bundles, tmp_path)
    (vdir / "sci_ir.json").unlink()
    with pytest.raises(VaultAdmissionError) as err:
        _admit(ws, env)
    assert err.value.code in ("VAULT_ARTIFACT_MISSING", "VAULT_DIGEST_MISMATCH")


@pytest.mark.cargo
def test_cli_audit_exits_6_on_a_tampered_committed_bundle(tmp_path, monkeypatch, capsys, sim_target_dir):
    import json

    from artifax_agent import cli
    from tests.artifax.campaign import setup_campaign
    from tests.artifax.test_e2e_ramjet import DRAFT, SCRIPT

    ws, _, _ = setup_campaign(tmp_path, monkeypatch, SCRIPT[:1], DRAFT)
    spec = tmp_path / "draft.json"
    spec.write_text(json.dumps(DRAFT), encoding="utf-8")
    assert cli.main(["run", "-w", str(ws), "--task-spec", str(spec), "--max-cycles", "1",
                     "--cargo-target-dir", str(sim_target_dir)]) == 3  # cycle cap -> budget checkpoint
    capsys.readouterr()
    assert cli.main(["audit", "-w", str(ws)]) == 0
    capsys.readouterr()
    vault = ws / ".artifax" / "falsum"
    run_dir = next(ResearchVaultManager(vault).run_dir(r) for r in
                   json.loads((ws / ".artifax" / "run_manifest.json").read_text(encoding="utf-8"))["vault_run_ids"])
    _flip(run_dir / "sci_ir.json")
    assert cli.main(["audit", "-w", str(ws)]) == ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR == 6
    rep = json.loads(capsys.readouterr().out)
    assert rep["passed"] is False and rep["checks"]["vault_bundles_blake3"] is False
    assert "VAULT_DIGEST_MISMATCH" in rep["detail"]["vault"]
