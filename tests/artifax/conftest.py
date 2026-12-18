from __future__ import annotations

import pytest

from tests.artifax.vault_fixtures import certify, combustor_form, fixed_point_form, inlet_form


@pytest.fixture(scope="session")
def vault_bundles(tmp_path_factory):
    """One workspace holding four real sealed bundles: three discoveries and one falsification."""
    ws = tmp_path_factory.mktemp("falsum_ws")
    envs = {"inlet": certify(ws, inlet_form("0.6")), "combustor": certify(ws, combustor_form()),
            "closure": certify(ws, fixed_point_form()), "inlet_false": certify(ws, inlet_form("0.8"))}
    return ws, envs


@pytest.fixture(scope="session")
def sim_target_dir():
    """One shared CARGO_TARGET_DIR for every simulator build in the test session (runtime compiled once)."""
    import os
    from pathlib import Path
    env = os.environ.get("ARTIFAX_CARGO_TARGET_DIR")
    path = Path(env) if env else Path(__file__).resolve().parents[2] / "target" / "artifax-sim-tests"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(scope="session")
def certified_pair(vault_bundles):
    """SystemModelIR of the real certified inlet + combustor components."""
    from artifax_agent.composition.system_ir import auto_wire, build_system_ir
    from tests.artifax.test_m2_composition import _admit, _task
    ws, envs = vault_bundles
    comps = [_admit(ws, envs["inlet"], "inlet", "inlet").component,
             _admit(ws, envs["combustor"], "combustor", "combustor").component]
    task = _task()
    return build_system_ir(task, comps, auto_wire(task, comps), snapshot_seq=0, parent_digest=None)
