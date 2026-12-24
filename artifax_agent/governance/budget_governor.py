"""Atomic multi-axis BudgetGovernor (Layer 3): two-phase reserve/reconcile over SQLite WAL + fsync JSONL ledger.

Every outbound LLM call (outer agent Call 1 reasoning, Call 2 translation, and every embedded Falsum stage) must
`reserve()` BEFORE any socket is opened and `reconcile()` afterwards. A reservation is charged at its worst case
(prompt estimate + full max_output_tokens, times the pricing safety multiplier) until reconciled; a reservation left
PENDING by a crash is promoted to CRASH_CHARGED at 100 % of that worst case on resume, so no crash loop can ever spend
past a cap.
"""
from __future__ import annotations

import contextlib
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable, Iterator, Literal, Mapping

from ..schemas.budget import BudgetLimits, BudgetRemaining, BudgetUsage, ModelPricingRate
from ..schemas.errors import UnknownModelPricingError
from ..schemas.falsum_envelope import BudgetExceededAbort
from ..storage.billing_ledger import BillingLedger
from ..storage.state_db import StateDB, utc_now

Scope = Literal["OUTER_AGENT", "FALSUM_MODE_A", "FALSUM_MODE_B"]
_CHARGED = ("COMMITTED", "CRASH_CHARGED", "PROVIDER_ERROR")

REASONING_MIN_SAFE_OUTPUT_TOKENS = 1024
FAST_MIN_SAFE_OUTPUT_TOKENS = 512
# Conservative fixed prompt-template allowance used only for preflight budgeting. The exact wire estimate is still
# recomputed from the final messages inside reserve-before-socket; this floor exists to reject impossible caps early.
INIT_LOCK_REASONING_TEMPLATE_CHARS = 5_500
INIT_LOCK_TRANSLATION_TEMPLATE_CHARS = 12_000


def _rate(pricing: Mapping[str, ModelPricingRate], model_id: str) -> ModelPricingRate:
    rate = pricing.get(model_id)
    if rate is None:
        raise UnknownModelPricingError(model_id)
    return rate


def _reservation_cost(rate: ModelPricingRate, prompt_tokens: int, output_tokens: int, multiplier: float) -> float:
    return multiplier * ((prompt_tokens / 1_000_000.0) * rate.input_usd_per_1m
                         + (output_tokens / 1_000_000.0) * rate.output_usd_per_1m)


def estimate_min_lock_budget_usd(
    pricing: Mapping[str, ModelPricingRate],
    reasoning_model: str,
    fast_model: str,
    prompt_chars: int,
    *,
    pricing_safety_multiplier: float = 1.10,
) -> float:
    """Minimum worst-case reservation floor for one clamped INIT_LOCK reasoning call plus one translation call.

    `prompt_chars` is the user's goal/directive length. Fixed template/schema overhead is included conservatively; the
    result is deliberately a floor for admission preflight, while every actual wire request remains governed by the
    exact reserve-before-socket estimate."""
    def est_tokens(chars: int) -> int:
        return max(1, int(chars) // 3 + 16)

    goal_chars = max(0, int(prompt_chars))
    r_rate = _rate(pricing, reasoning_model)
    f_rate = _rate(pricing, fast_model)
    reasoning_prompt = est_tokens(goal_chars + INIT_LOCK_REASONING_TEMPLATE_CHARS)
    # Call 2 carries the schema/inventory and normally the reasoning artifact. Use the safe minimum artifact size rather
    # than the full 4096-token default: this is the floor of a clamped successful lock, not a forecast of a full run.
    fast_prompt = est_tokens(goal_chars + INIT_LOCK_TRANSLATION_TEMPLATE_CHARS + 4 * REASONING_MIN_SAFE_OUTPUT_TOKENS)
    exact = (_reservation_cost(r_rate, reasoning_prompt, REASONING_MIN_SAFE_OUTPUT_TOKENS, pricing_safety_multiplier)
             + _reservation_cost(f_rate, fast_prompt, FAST_MIN_SAFE_OUTPUT_TOKENS, pricing_safety_multiplier))
    # Report a stable centi-millcent value and round upward rather than hiding a marginal shortfall in binary error.
    return round(exact + 5e-7, 6)


_AXIS_PHRASES = {
    "cost_usd": "the spending limit", "cycles": "the cycle limit", "wall_clock_s": "the time limit",
    "total_input_tokens": "the input-token limit", "total_output_tokens": "the output-token limit",
    "tokens_per_cycle": "the per-cycle token limit", "tokens_per_falsum_run": "the per-verification token limit",
    "consecutive_llm_errors": "the limit on consecutive model errors", "falsum": "the budget during verification",
}


def budget_stop_reason(axis: str) -> str:
    """Why a run stopped, in words a person reads (the axis name stays in brackets for tooling)."""
    return f"budget cap reached: {_AXIS_PHRASES.get(axis, 'a run limit')} ({axis})"


class BudgetGovernor:
    """Satisfies `BudgetHookProtocol` (artifax_agent.schemas.falsum_envelope) and Falsum's duck-typed budget hook."""

    def __init__(self, db: StateDB, ledger: BillingLedger, run_id: str, limits: BudgetLimits,
                 pricing: Mapping[str, ModelPricingRate], *, wall_clock_base_s: float = 0.0,
                 clock=time.monotonic) -> None:
        self.db = db
        self.ledger = ledger
        self.run_id = run_id
        self.limits = limits
        self.pricing = dict(pricing)
        self._clock = clock
        self._session_start = clock()
        self._wall_clock_base_s = float(wall_clock_base_s)
        self._lock = threading.RLock()
        self._falsum_invocation: str | None = None
        self._falsum_max_tokens: int | None = None
        self._consecutive_errors = 0
        self.current_cycle = 0
        self.denied_axis: str | None = None

    # ----------------------------------------------------------------------------------------------------- helpers
    def wall_clock_elapsed_s(self) -> float:
        return self._wall_clock_base_s + (self._clock() - self._session_start)

    def _lookup_rate_fail_closed(self, model_id: str) -> ModelPricingRate:
        rate = self.pricing.get(model_id)
        if rate is None:
            if self.limits.fail_closed_unknown_model_price:
                raise UnknownModelPricingError(model_id)
            return ModelPricingRate(model_id=model_id, input_usd_per_1m=0.0, output_usd_per_1m=0.0)
        return rate

    def worst_case_cost(self, model_id: str, prompt_tokens: int, max_output_tokens: int) -> float:
        rate = self._lookup_rate_fail_closed(model_id)
        return self.limits.pricing_safety_multiplier * (
            (prompt_tokens / 1_000_000.0) * rate.input_usd_per_1m
            + (max_output_tokens / 1_000_000.0) * rate.output_usd_per_1m)

    def actual_cost(self, model_id: str, input_tokens: int, output_tokens: int) -> float:
        rate = self._lookup_rate_fail_closed(model_id)
        return (input_tokens / 1_000_000.0) * rate.input_usd_per_1m + (output_tokens / 1_000_000.0) * rate.output_usd_per_1m

    def affordable_max_output_tokens(
        self,
        model_id: str,
        prompt_tokens: int,
        requested_max_tokens: int,
        min_safe_tokens: int = 0,
        *,
        cycle_id: int | None = None,
    ) -> int:
        """Largest output-token request currently reservable on the cost/token axes (advisory, zero network).

        Pending reservations are counted at worst case, exactly as `reserve()` counts them. The return value is only a
        clamping input: callers use it when it reaches `min_safe_tokens`, and `reserve()` remains the sole enforcement
        point immediately before any socket opens."""
        del min_safe_tokens  # the floor is a caller policy; this helper reports the pure affordability ceiling
        requested = max(0, int(requested_max_tokens))
        if requested == 0:
            return 0
        rate = self._lookup_rate_fail_closed(model_id)
        usage = self.usage(cycle_id=cycle_id)
        remaining_cost = self.limits.max_cost_usd - usage.total_cost
        prompt_worst = self.limits.pricing_safety_multiplier * (
            (max(0, int(prompt_tokens)) / 1_000_000.0) * rate.input_usd_per_1m)
        output_room_usd = remaining_cost - prompt_worst
        if output_room_usd <= 0.0:
            return 0
        if rate.output_usd_per_1m <= 0.0:
            by_cost = requested
        else:
            usd_per_token = self.limits.pricing_safety_multiplier * rate.output_usd_per_1m / 1_000_000.0
            # One token of slack avoids a binary-rounding reservation that lands a few nanodollars above the cap.
            by_cost = max(0, int(output_room_usd / usd_per_token) - 1)
        by_output_axis = max(0, self.limits.max_total_output_tokens - usage.total_out)
        affordable = min(requested, by_cost, by_output_axis)
        if cycle_id is not None:
            cycle_room = max(0, self.limits.max_tokens_per_cycle - usage.cycle_tok - max(0, int(prompt_tokens)))
            affordable = min(affordable, cycle_room)
        return max(0, int(affordable))

    def _sum_usage_and_pending(self, cur, *, cycle_id: int | None = None) -> BudgetUsage:
        rows = cur.execute(
            "SELECT status, cycle_id, scope, falsum_invocation, reserved_in, reserved_out, reserved_cost_usd, "
            "actual_in, actual_out, actual_cost_usd FROM budget_reservations WHERE run_id = ?", (self.run_id,)).fetchall()
        total_in = total_out = cycle_tok = falsum_tok = 0
        total_cost = 0.0
        pending = crash = committed = 0
        for r in rows:
            status = r["status"]
            if status == "CANCELLED":
                continue
            if status in ("PENDING", "CRASH_CHARGED"):
                tin, tout, cost = r["reserved_in"], r["reserved_out"], r["reserved_cost_usd"]
                pending += status == "PENDING"
                crash += status == "CRASH_CHARGED"
            else:
                tin, tout, cost = r["actual_in"] or 0, r["actual_out"] or 0, r["actual_cost_usd"] or 0.0
                committed += 1
            total_in += tin
            total_out += tout
            total_cost += cost
            if cycle_id is not None and r["cycle_id"] == cycle_id:
                cycle_tok += tin + tout
            if self._falsum_invocation is not None and r["falsum_invocation"] == self._falsum_invocation:
                falsum_tok += tin + tout
        return BudgetUsage(total_in=total_in, total_out=total_out, total_cost=total_cost, cycle_tok=cycle_tok,
                           falsum_tok=falsum_tok, pending_count=pending, crash_charged_count=crash, committed_count=committed)

    def _assert_axis(self, axis: str, requested: float, cap: float) -> None:
        if requested > cap:
            self.denied_axis = axis
            raise BudgetExceededAbort(axis, requested, cap, f"budget cap reached on axis {axis}: {requested:.6g} > {cap:.6g}")

    # ----------------------------------------------------------------------------------------------- public API
    def check_cycle_cap(self, next_cycle_id: int, *, free_cycles: int = 0) -> None:
        """Cycle cap on *substantive* cycles. `free_cycles` untranslatable cycles (no verifier work reached) are not
        counted against `max_cycles`, but the total can never exceed twice the cap and every dollar/token/wall-clock axis
        stays fail-closed."""
        substantive = next_cycle_id - min(max(0, int(free_cycles)), self.limits.max_cycles)
        if substantive > self.limits.max_cycles or next_cycle_id > 2 * self.limits.max_cycles:
            self.denied_axis = "cycles"
            raise BudgetExceededAbort("cycles", float(next_cycle_id), float(self.limits.max_cycles), "Cycle cap reached")
        if self.wall_clock_elapsed_s() >= self.limits.max_wall_clock_s:
            self.denied_axis = "wall_clock_s"
            raise BudgetExceededAbort("wall_clock_s", self.wall_clock_elapsed_s(), 0.0, "Wall-clock cap reached")

    def reserve(self, *, scope: Scope, cycle_id: int | None = None, model_id: str, prompt_tokens_est: int,
                max_output_tokens: int, role: str = "") -> str:
        """Pre-flight reservation; raises BudgetExceededAbort (no row written) when any axis would be exceeded."""
        if cycle_id is None:
            cycle_id = self.current_cycle
        prompt_tokens_est = max(0, int(prompt_tokens_est))
        max_output_tokens = max(0, int(max_output_tokens))
        est_cost = self.worst_case_cost(model_id, prompt_tokens_est, max_output_tokens)  # unknown price fails here
        with self._lock:
            if self._consecutive_errors >= self.limits.max_consecutive_llm_errors:
                self.denied_axis = "consecutive_llm_errors"
                raise BudgetExceededAbort("consecutive_llm_errors", float(self._consecutive_errors),
                                          float(self.limits.max_consecutive_llm_errors), "Too many consecutive LLM errors")
            with self.db.begin_immediate() as cur:
                elapsed = self.wall_clock_elapsed_s()
                if elapsed >= self.limits.max_wall_clock_s:
                    self.denied_axis = "wall_clock_s"
                    raise BudgetExceededAbort("wall_clock_s", elapsed, 0.0, "Wall-clock cap reached")
                totals = self._sum_usage_and_pending(cur, cycle_id=cycle_id)
                self._assert_axis("total_input_tokens", totals.total_in + prompt_tokens_est, self.limits.max_total_input_tokens)
                self._assert_axis("total_output_tokens", totals.total_out + max_output_tokens, self.limits.max_total_output_tokens)
                self._assert_axis("tokens_per_cycle", totals.cycle_tok + prompt_tokens_est + max_output_tokens,
                                  self.limits.max_tokens_per_cycle)
                if scope != "OUTER_AGENT":
                    falsum_cap = self.limits.max_tokens_per_falsum_run
                    if self._falsum_max_tokens is not None:
                        falsum_cap = min(falsum_cap, self._falsum_max_tokens)
                    self._assert_axis("tokens_per_falsum_run", totals.falsum_tok + prompt_tokens_est + max_output_tokens,
                                      falsum_cap)
                self._assert_axis("cost_usd", totals.total_cost + est_cost, self.limits.max_cost_usd)
                res_id = "res_" + uuid.uuid4().hex
                cur.execute(
                    "INSERT INTO budget_reservations (reservation_id, run_id, cycle_id, scope, role, model_id, reserved_in, "
                    "reserved_out, reserved_cost_usd, status, falsum_invocation, created_at_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                    (res_id, self.run_id, cycle_id, scope, role, model_id, prompt_tokens_est, max_output_tokens, est_cost,
                     self._falsum_invocation if scope != "OUTER_AGENT" else None, utc_now()))
                # fsync'd ledger record inside the transaction: a crash after this line leaves a PENDING row + RESERVE
                self.ledger.append_fsync({"op": "RESERVE", "id": res_id, "run": self.run_id, "cycle": cycle_id,
                                          "scope": scope, "role": role, "model": model_id, "in": prompt_tokens_est,
                                          "out": max_output_tokens, "usd": round(est_cost, 12)})
                return res_id

    def reconcile(self, reservation_id: str, *, actual_input_tokens: int, actual_output_tokens: int,
                  status: Literal["COMMITTED", "PROVIDER_ERROR", "CANCELLED"]) -> None:
        with self._lock:
            with self.db.begin_immediate() as cur:
                row = cur.execute("SELECT model_id, status, reserved_in, reserved_out, reserved_cost_usd FROM "
                                  "budget_reservations WHERE reservation_id = ?", (reservation_id,)).fetchone()
                if row is None or row["status"] != "PENDING":
                    return  # idempotent: already reconciled or crash-charged
                ain, aout = max(0, int(actual_input_tokens)), max(0, int(actual_output_tokens))
                cost = self.actual_cost(row["model_id"], ain, aout)
                if status == "CANCELLED":
                    ain = aout = 0
                    cost = 0.0
                cur.execute("UPDATE budget_reservations SET actual_in = ?, actual_out = ?, actual_cost_usd = ?, status = ?, "
                            "reconciled_at_utc = ? WHERE reservation_id = ?",
                            (ain, aout, cost, status, utc_now(), reservation_id))
                self.ledger.append_fsync({"op": "COMMIT", "id": reservation_id, "run": self.run_id, "status": status,
                                          "in": ain, "out": aout, "usd": round(cost, 12)})
            self._consecutive_errors = self._consecutive_errors + 1 if status == "PROVIDER_ERROR" else 0

    def refund_unsent(self, reservation_ids: Iterable[str]) -> int:
        """Zero the charge of PROVIDER_ERROR reservations whose request provably never left the host (connection refused,
        proxy failure, DNS error): no byte reached a provider, so nothing was consumed. The consecutive-error counter that
        drives the circuit breaker is left untouched. Returns the number of rows refunded."""
        n = 0
        with self._lock:
            with self.db.begin_immediate() as cur:
                for rid in reservation_ids:
                    row = cur.execute("SELECT status, actual_in FROM budget_reservations WHERE reservation_id = ?",
                                      (rid,)).fetchone()
                    if row is None or row["status"] != "PROVIDER_ERROR" or not (row["actual_in"] or 0):
                        continue
                    cur.execute("UPDATE budget_reservations SET actual_in = 0, actual_out = 0, actual_cost_usd = 0.0, "
                                "reconciled_at_utc = ? WHERE reservation_id = ?", (utc_now(), rid))
                    self.ledger.append_fsync({"op": "REFUND", "id": rid, "run": self.run_id, "status": "PROVIDER_ERROR",
                                              "in": 0, "out": 0, "usd": 0.0})
                    n += 1
        return n

    def recover_orphaned_reservations(self) -> int:
        """Promote every PENDING row (a crash between reserve and reconcile) to CRASH_CHARGED at 100 % worst case."""
        with self._lock:
            with self.db.begin_immediate() as cur:
                rows = cur.execute("SELECT reservation_id, reserved_in, reserved_out, reserved_cost_usd FROM "
                                   "budget_reservations WHERE run_id = ? AND status = 'PENDING'", (self.run_id,)).fetchall()
                for r in rows:
                    cur.execute("UPDATE budget_reservations SET status = 'CRASH_CHARGED', actual_in = reserved_in, "
                                "actual_out = reserved_out, actual_cost_usd = reserved_cost_usd, reconciled_at_utc = ? "
                                "WHERE reservation_id = ?", (utc_now(), r["reservation_id"]))
                    self.ledger.append_fsync({"op": "CRASH_CHARGE", "id": r["reservation_id"], "run": self.run_id,
                                              "in": r["reserved_in"], "out": r["reserved_out"],
                                              "usd": round(r["reserved_cost_usd"], 12)})
                return len(rows)

    @contextlib.contextmanager
    def falsum_invocation(self, *, max_tokens: int | None = None) -> Iterator[str]:
        """Scope the per-Falsum-run token axis to one embedded Falsum invocation."""
        previous = self._falsum_invocation
        previous_cap = self._falsum_max_tokens
        self._falsum_invocation = "fal_" + uuid.uuid4().hex
        self._falsum_max_tokens = int(max_tokens) if max_tokens is not None else None
        try:
            yield self._falsum_invocation
        finally:
            self._falsum_invocation = previous
            self._falsum_max_tokens = previous_cap

    def usage(self, cycle_id: int | None = None) -> BudgetUsage:
        cur = self.db._conn().cursor()
        return self._sum_usage_and_pending(cur, cycle_id=cycle_id)

    def cycle_headroom_tokens(self, cycle_id: int | None = None) -> int:
        """Tokens this cycle may still reserve before the `tokens_per_cycle` axis denies (advisory, read-only).

        Planning input for callers that must leave room for a later, more expensive step of the same cycle (the Mode A
        verifier fallback needs its full reservation after the outer Pro + Flash calls). It never grants anything: every
        `reserve()` still enforces every axis fail-closed."""
        cid = self.current_cycle if cycle_id is None else cycle_id
        return max(0, self.limits.max_tokens_per_cycle - self.usage(cid).cycle_tok)

    def remaining(self, cycles_used: int = 0) -> BudgetRemaining:
        u = self.usage()
        return BudgetRemaining(
            input_tokens=self.limits.max_total_input_tokens - u.total_in,
            output_tokens=self.limits.max_total_output_tokens - u.total_out,
            cost_usd=self.limits.max_cost_usd - u.total_cost,
            cycles=self.limits.max_cycles - cycles_used,
            wall_clock_s=max(0.0, self.limits.max_wall_clock_s - self.wall_clock_elapsed_s()))


def ledger_spend(path: Path) -> dict[str, float]:
    """Recompute total charged spend from the JSONL ledger alone (independent of SQLite) for audits."""
    ledger = BillingLedger(path)
    reserved: dict[str, dict] = {}
    final: dict[str, dict] = {}
    for rec in ledger.records():
        if rec.get("op") == "RESERVE":
            reserved[rec["id"]] = rec
        elif rec.get("op") in ("COMMIT", "CRASH_CHARGE", "REFUND"):
            final[rec["id"]] = rec
    total_usd = total_in = total_out = 0.0
    for rid, rec in reserved.items():
        src = final.get(rid, rec)  # unreconciled RESERVE counts at worst case
        if src.get("status") == "CANCELLED":
            continue
        total_usd += float(src.get("usd", 0.0))
        total_in += float(src.get("in", 0))
        total_out += float(src.get("out", 0))
    return {"usd": total_usd, "in": total_in, "out": total_out, "reservations": float(len(reserved))}
