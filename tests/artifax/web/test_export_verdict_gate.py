"""The simulator export gate and the card's `export.sim.allowed` flag, over every terminal verdict."""
from __future__ import annotations

import pytest

from artifax_agent.schemas.errors import DESIGN_CERTIFIED_VERDICTS, TERMINAL_VERDICT_EXIT
from tests.artifax.web.conftest import seed_workspace


@pytest.mark.parametrize("verdict", sorted(TERMINAL_VERDICT_EXIT))
def test_only_a_design_certification_opens_the_simulator_export(client, web_cfg, verdict):
    pid = "cryo-gate-e5f6"
    seed_workspace(web_cfg.projects_dir / pid, verdict=verdict, fsm_state=verdict)
    certified = verdict in DESIGN_CERTIFIED_VERDICTS
    assert certified == (int(TERMINAL_VERDICT_EXIT[verdict]) == 0)

    detail = client.get(f"/api/v1/projects/{pid}")
    assert detail.status_code == 200
    assert detail.json()["export"]["sim"]["allowed"] is certified

    response = client.get(f"/api/v1/projects/{pid}/export/sim.zip?lang=rust")
    if certified:
        assert response.status_code == 200
    else:
        assert response.status_code == 409 and response.json()["detail"]["code"] == "EXPORT_UNVERIFIED"
        override = client.get(f"/api/v1/projects/{pid}/export/sim.zip?lang=rust&allow_unverified=true")
        assert override.status_code == 200
