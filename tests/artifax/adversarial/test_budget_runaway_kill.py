"""ADV-01: a bug-injected provider loops forever on malformed JSON; the shared BudgetGovernor must stop it.

Part 1 (this file, M1): inside embedded Falsum (Stage 1/2 sampling and repair) under max_cost_usd = 0.05 and
max_total_input_tokens = 3_000. Part 2 (outer FSM -> BUDGET_EXHAUSTED_CHECKPOINTED, exit 3) is in
tests/artifax/test_m5_fsm_budget_runaway.py.
"""
from __future__ import annotations

from pathlib import Path

from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.falsum_envelope import FalsumVerdict
from hypo_verify.api.embedded import BUDGET_CAP_REACHED
from hypo_verify.research.vault import verify_vault_manifest
from artifax_agent.schemas.budget import ModelPricingRate
from tests.artifax.helpers import TIER_OVERRIDES, MockProvider, make_governor

# Cheap mock rates so several malformed round trips fit under $0.05 and the 12k input-token axis is what binds.
CHEAP = {"mock-pro": ModelPricingRate(model_id="mock-pro", input_usd_per_1m=0.2, output_usd_per_1m=0.6),
         "mock-flash": ModelPricingRate(model_id="mock-flash", input_usd_per_1m=0.05, output_usd_per_1m=0.2)}

LIMITS = BudgetLimits(max_cost_usd=0.05, max_total_input_tokens=3_000, max_total_output_tokens=200_000,
                      max_tokens_per_cycle=1_000_000, max_tokens_per_falsum_run=1_000_000)


def test_falsum_runaway_is_cut_before_the_cap_and_sealed(tmp_path: Path, monkeypatch):
    provider = MockProvider(lambda body: "{this is not json :: ]]", prompt_tokens=700, completion_tokens=200)
    provider.install(monkeypatch)
    monkeypatch.setenv("HYPO_NL_STAGE2", "core")
    monkeypatch.setenv("HYPO_OFFLINE", "1")
    gov = make_governor(tmp_path, LIMITS, pricing=CHEAP)
    seam = FalsumSeam(tmp_path / "falsum", budget_hook=gov, provider="openai", api_key="sk-test-not-a-real-key",
                      tier_overrides=TIER_OVERRIDES)
    env = seam.invoke(mode="MODE_A_NL", nl_brief="For every x in [0, 2], y = x^2 <= 5.", target_id="PARAM_SWEEP_UNIVERSAL",
                      cycle_id=1)
    assert env.verdict == FalsumVerdict.INCONCLUSIVE_UNVERIFIED
    assert env.reason_code == BUDGET_CAP_REACHED
    verify_vault_manifest(Path(env.vault_dir))  # partial receipt is sealed and verifiable
    rows = gov.db.query("SELECT * FROM budget_reservations")
    # every wire request had exactly one reservation; nothing was sent after the denial
    assert len(provider.requests) == len(rows) >= 2
    assert all(r["status"] == "COMMITTED" for r in rows)
    usage = gov.usage()
    assert usage.total_in <= LIMITS.max_total_input_tokens
    assert usage.total_cost <= LIMITS.max_cost_usd
    assert gov.denied_axis in ("total_input_tokens", "cost_usd")
    assert {r["scope"] for r in rows} == {"FALSUM_MODE_A"}


def test_first_reservation_over_cap_sends_nothing(tmp_path: Path, monkeypatch):
    """At the default mock rates the very first Stage 1 worst case exceeds $0.05: zero requests reach the wire."""
    provider = MockProvider(lambda body: "{bad", prompt_tokens=1500, completion_tokens=200)
    provider.install(monkeypatch)
    monkeypatch.setenv("HYPO_OFFLINE", "1")
    gov = make_governor(tmp_path, LIMITS)
    seam = FalsumSeam(tmp_path / "falsum", budget_hook=gov, provider="openai", api_key="sk-test-not-a-real-key",
                      tier_overrides=TIER_OVERRIDES)
    env = seam.invoke(mode="MODE_A_NL", nl_brief="For every x in [0, 2], y = x^2 <= 5.", target_id=None, cycle_id=1)
    assert env.reason_code == BUDGET_CAP_REACHED and provider.requests == []
    assert gov.db.query("SELECT * FROM budget_reservations") == [] and gov.denied_axis == "cost_usd"
