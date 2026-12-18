"""The committed draw fixtures: every manifest target is covered, counts never regress, nothing secret is stored."""
from __future__ import annotations

import json
import re

import pytest

from hypo_verify.ir.capabilities import get_manifest
from tests.audit import draw_fixtures
from tests.audit.draw_replay import BASELINE, DRAWS_DIR, load_fixtures, replay, wilson

FIXTURES = load_fixtures()


def test_every_manifest_target_has_a_fixture_and_the_recorded_measurements_are_kept():
    assert {f["target_id"] for f in FIXTURES} == set(get_manifest().known_target_ids)
    recorded = {f["name"]: len(f["draws"]) for f in FIXTURES if f["origin"] == "recorded-live"}
    assert recorded["recorded_mc16_pre_example"] == 20 and recorded["recorded_mc16_post_example"] == 20
    assert recorded["recorded_mc16_target_form"] == 10


def test_authored_fixtures_are_what_the_generator_writes():
    on_disk = {f["name"]: f for f in FIXTURES if f["origin"] == "authored"}
    assert on_disk == json.loads(json.dumps(draw_fixtures.build()))


def test_no_fixture_holds_a_key_a_host_path_or_an_address():
    pattern = re.compile(r"sk-[A-Za-z0-9_-]{8,}|Bearer |[A-Z]:\\\\|/Users/|/home/|[\w.]+@[\w-]+\.\w+|api[_-]?key", re.I)
    for path in DRAWS_DIR.glob("*.json"):
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f["name"])
def test_replay_does_not_regress_against_the_baseline(fixture):
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))[fixture["name"]]
    result = replay(fixture)
    assert result.n == baseline["n"]
    assert result.single >= baseline["single"] and result.pipeline >= baseline["pipeline"], result.details


def test_the_wilson_interval_matches_the_published_figures():
    low, high = wilson(3, 20)
    assert (round(low, 2), round(high, 2)) == (0.05, 0.36)
    low, high = wilson(4, 20)
    assert (round(low, 2), round(high, 2)) == (0.08, 0.42)
