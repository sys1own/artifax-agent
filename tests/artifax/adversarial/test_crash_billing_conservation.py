"""ADV-02: abrupt process kill between reserve() and reconcile(), resumed 10 consecutive times.

Each orphaned PENDING reservation must be promoted to CRASH_CHARGED at 100 % of its worst-case cost, and the cumulative
charge across every crash-restart must never exceed max_cost_usd.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from artifax_agent.governance.budget_governor import ledger_spend
from artifax_agent.schemas.budget import BudgetLimits
from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
from tests.artifax.helpers import make_governor

LIMITS = BudgetLimits(max_cost_usd=0.05, max_total_input_tokens=1_000_000, max_total_output_tokens=1_000_000,
                      max_tokens_per_cycle=1_000_000)

CRASHER = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[2])
    from tests.artifax.helpers import make_governor
    from artifax_agent.schemas.budget import BudgetLimits
    from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
    limits = BudgetLimits.model_validate_json(sys.argv[3])
    gov = make_governor(Path(sys.argv[1]), limits)
    recovered = gov.recover_orphaned_reservations()          # what `artifax resume` does first
    try:
        gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-pro", prompt_tokens_est=4000, max_output_tokens=1600)
    except BudgetExceededAbort:
        print("DENIED", recovered, flush=True)
        sys.exit(3)
    print("RESERVED", recovered, flush=True)
    # crash before reconcile(): SIGKILL where available, otherwise an immediate hard exit
    if hasattr(signal, "SIGKILL"):
        os.kill(os.getpid(), signal.SIGKILL)
    os._exit(137)
""")


def _run(tmp: Path) -> subprocess.CompletedProcess:
    repo = Path(__file__).resolve().parents[3]
    return subprocess.run([sys.executable, "-c", CRASHER, str(tmp), str(repo), LIMITS.model_dump_json()],
                          capture_output=True, text=True, timeout=60, cwd=repo)


def test_crash_loop_conserves_budget(tmp_path: Path):
    outcomes = [_run(tmp_path) for _ in range(10)]
    reserved = [o for o in outcomes if o.stdout.startswith("RESERVED")]
    denied = [o for o in outcomes if o.stdout.startswith("DENIED")]
    assert len(reserved) + len(denied) == 10, [o.stderr[-400:] for o in outcomes]
    assert reserved and denied, "the cap must be reached inside 10 crash loops"
    gov = make_governor(tmp_path, LIMITS)
    gov.recover_orphaned_reservations()
    rows = gov.db.query("SELECT status, reserved_cost_usd, actual_cost_usd FROM budget_reservations")
    assert len(rows) == len(reserved)
    assert all(r["status"] == "CRASH_CHARGED" for r in rows)
    assert all(r["actual_cost_usd"] == pytest.approx(r["reserved_cost_usd"]) for r in rows)  # 100 % worst case
    usage = gov.usage()
    assert usage.total_cost <= LIMITS.max_cost_usd + 1e-12
    # the fsync'd JSONL ledger alone reproduces the same conserved spend
    spend = ledger_spend(gov.ledger.path)
    assert spend["usd"] == pytest.approx(usage.total_cost) and spend["usd"] <= LIMITS.max_cost_usd
    ok, _ = gov.ledger.verify_chain()
    assert ok
    with pytest.raises(BudgetExceededAbort):
        gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-pro", prompt_tokens_est=4000, max_output_tokens=1600)


def test_reconcile_after_recovery_is_a_noop(tmp_path: Path):
    gov = make_governor(tmp_path, LIMITS)
    rid = gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="mock-flash", prompt_tokens_est=100, max_output_tokens=100)
    assert gov.recover_orphaned_reservations() == 1
    gov.reconcile(rid, actual_input_tokens=1, actual_output_tokens=1, status="COMMITTED")
    row = gov.db.query_one("SELECT status FROM budget_reservations WHERE reservation_id = ?", (rid,))
    assert row["status"] == "CRASH_CHARGED"
    lines = [json.loads(x) for x in gov.ledger.path.read_text(encoding="utf-8").splitlines()]
    assert [x["op"] for x in lines] == ["RESERVE", "CRASH_CHARGE"]


def test_unknown_model_price_fails_closed_before_any_row(tmp_path: Path):
    from artifax_agent.schemas.errors import UnknownModelPricingError

    gov = make_governor(tmp_path, LIMITS)
    with pytest.raises(UnknownModelPricingError):
        gov.reserve(scope="OUTER_AGENT", cycle_id=1, model_id="no-such-model", prompt_tokens_est=10, max_output_tokens=10)
    assert gov.db.query("SELECT * FROM budget_reservations") == []
