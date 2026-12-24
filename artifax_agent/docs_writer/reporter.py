"""Deterministic FSM reporter (Layer 5): events.jsonl, PROGRESS_LOG.md, DESIGN_DOSSIER.md and run_manifest.json.

The FSM calls these hooks; nothing here talks to a language model, and nothing a language model produced is written
into the two Markdown documents except as bounded, quoted data fields of sealed records.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping, TextIO

from ..governance.refutation_ledger import RefutationLedger
from ..schemas.task_spec import TaskSpec
from ..storage.billing_ledger import BillingLedger
from ..storage.run_manifest import build_manifest, file_digest, write_manifest, pareto_digest
from ..storage.state_db import StateDB, utc_now
from .dossier import (PROPOSED_LAWS_FILE, DossierData, component_validity_notes, proposed_laws, read_assumed_laws, read_assumed_values,
                      read_validity_notes, render_dossier, write_dossier)
from .progress_log import append_cycle, render_cycle

__all__ = ["DocsReporter", "refresh_documents", "PROGRESS_LOG", "DOSSIER", "MANIFEST"]

PROGRESS_LOG = "PROGRESS_LOG.md"
DOSSIER = "DESIGN_DOSSIER.md"
MANIFEST = "run_manifest.json"


def _cycle_spend(db: StateDB, run_id: str, cycle_id: int) -> dict[str, float]:
    row = db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_in ELSE actual_in END),0) AS i,"
        " COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_out ELSE actual_out END),0) AS o,"
        " COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd END),0)"
        " AS u FROM budget_reservations WHERE run_id=? AND cycle_id=? AND status != 'CANCELLED'", (run_id, cycle_id))
    return {"in": float(row["i"]), "out": float(row["o"]), "usd": float(row["u"])}


def _total_spend(db: StateDB, run_id: str) -> float:
    row = db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd"
        " END),0) AS u FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'", (run_id,))
    return float(row["u"])


def refresh_documents(workspace: Path, db: StateDB, run_id: str, *, verdict: str | None = None,
                      reason: str = "") -> dict[str, Any]:
    """Re-render DESIGN_DOSSIER.md and re-seal run_manifest.json from the SQLite state alone (zero LLM)."""
    from ..composition.tx_store import TxStore  # local import keeps the docs layer light at import time

    ws = Path(workspace)
    art = ws / ".artifax"
    run = db.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    task = TaskSpec.model_validate_json(run["task_spec_json"])
    ctx = json.loads(run["fsm_context_json"] or "{}")
    verdict = verdict or run["terminal_verdict"]
    reason = reason or ctx.get("terminal_reason", "")
    ir = TxStore(db, run_id).active()
    front = []
    if ir is not None:
        for r in db.query("SELECT * FROM pareto_frontier WHERE run_id=? AND model_blake3=? ORDER BY point_idx",
                          (run_id, ir.model_blake3)):
            front.append({"design": json.loads(r["design_vars_json"]), "objectives": json.loads(r["objectives_json"]),
                          "slacks": json.loads(r["slacks_json"])})
        if task.objectives:
            o = task.objectives[0]
            front.sort(key=lambda p: -(p["objectives"].get(o.objective_id) or 0.0) * (1 if o.direction == "MAXIMIZE" else -1))
    supersessions = []
    for r in db.query("SELECT payload_json FROM diagnostics WHERE run_id=? AND kind='CONSISTENCY_AUDIT' "
                      "ORDER BY cycle_id, seq", (run_id,)):
        a = json.loads(r["payload_json"])
        if a.get("supersedes_component_id") and a.get("l4_passed"):
            supersessions.append(a)
    inf = None
    if ctx.get("infeasibility_cert"):
        c = db.query_one("SELECT payload_json FROM terminal_certificates WHERE certificate_blake3=?",
                         (ctx["infeasibility_cert"],))
        if c is not None:
            inf = {"digest": ctx["infeasibility_cert"], **json.loads(c["payload_json"])}
    certified = bool(verdict and verdict.endswith("_CERTIFIED"))
    eff_scope = ctx.get("epistemic_scope") or task.epistemic_scope
    if ir is not None and ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL":
        eff_scope = "CONDITIONAL_SHBT_MODEL"
    eff_pack = ctx.get("shbt_pack_blake3") or task.shbt_pack_blake3 or (ir.shbt_pack_blake3 if ir else None)
    if ir is not None:
        rows = proposed_laws(task, ir, (*(ctx.get("bound_components") or ()), *(ctx.get("pack_components") or ())))
        (art / PROPOSED_LAWS_FILE).write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    assumed_laws, approved = read_assumed_laws(ws)
    data = DossierData(task=task, assumed_laws=assumed_laws, assumed_approved=approved, assumed_values=read_assumed_values(ws), validity_notes=read_validity_notes(ws) + component_validity_notes(ir), ir=ir, verdict=verdict, verdict_reason=reason, cycle_id=int(run["current_cycle"]),
                       front=front, supersessions=supersessions, refutations=RefutationLedger(db, run_id).entries(),
                       bottlenecks=[] if certified else (ctx.get("bottlenecks") or []),
                       certified_bounds=ctx.get("certified_bounds") or {}, infeasibility=inf,
                       spend_usd=_total_spend(db, run_id), epistemic_scope=eff_scope, shbt_pack_blake3=eff_pack,
                       standard_infeasibility_cert=ctx.get("standard_infeasibility_cert"),
                       problem_space=ctx.get("problem_space"),
                       coverage=(lambda c: c if c and ir is not None and c.get("model_blake3") == ir.model_blake3 else None)(
                           ctx.get("last_cov")),
                       optimizer=ctx.get("last_opt") if isinstance(ctx.get("last_opt"), dict) else None)
    write_dossier(ws / DOSSIER, render_dossier(data))
    manifest = build_manifest(run_id=run_id, task_lock_digest=run["task_lock_digest"],
                              active_model_digest=ir.model_blake3 if ir else None,
                              vault_run_ids=ctx.get("vault_runs") or [],
                              billing_tail_hash=BillingLedger(art / "billing_ledger.jsonl").tail_hash(),
                              dossier_digest=file_digest(ws / DOSSIER), fsm_state=run["fsm_state"],
                              cycle_id=int(run["current_cycle"]), terminal_verdict=verdict,
                              physics_profile=task.physics_profile, epistemic_scope=eff_scope,
                              shbt_pack_blake3=eff_pack,
                              pareto_front_digest=pareto_digest(db, run_id, ir.model_blake3 if ir else None))
    write_manifest(art / MANIFEST, manifest)
    return manifest


class DocsReporter:
    """Implements the FSM `Reporter` protocol."""

    def __init__(self, workspace: Path, db: StateDB, run_id: str, *, console: TextIO | None = None) -> None:
        self.ws = Path(workspace)
        self.art = self.ws / ".artifax"
        self.db, self.run_id = db, run_id
        self.console = console if console is not None else sys.stderr

    def on_event(self, kind: str, payload: Mapping[str, Any]) -> None:
        line = json.dumps({"ts": utc_now(), "kind": kind, **payload}, sort_keys=True, default=str)
        with open(self.art / "events.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def on_cycle(self, record: Any, fsm: Any) -> None:
        rem = fsm.gov.remaining(cycles_used=record.cycle_id)
        remaining = {"USD": round(rem.cost_usd, 6), "input tokens": rem.input_tokens,
                     "output tokens": rem.output_tokens, "cycles": rem.cycles, "wall clock s": round(rem.wall_clock_s, 1)}
        rec = dict(record.__dict__)
        append_cycle(self.ws / PROGRESS_LOG, render_cycle(rec, spend=_cycle_spend(self.db, self.run_id, record.cycle_id),
                                                          remaining=remaining))
        fsm._persist(fsm.state, announce=False)  # SQLite must reflect the cycle before the dossier renders; no 2nd STATE event
        refresh_documents(self.ws, self.db, self.run_id)
        print(f"[artifax] cycle {record.cycle_id}: {record.outcome or 'n/a'}"
              + (f" best={record.best_objectives}" if record.best_objectives else ""), file=self.console)

    def on_error(self, fsm: Any) -> None:
        """A run stopped by an error: re-render the dossier and re-seal the manifest at the state that was reached."""
        refresh_documents(self.ws, self.db, self.run_id)

    def on_terminal(self, verdict: str, reason: str, fsm: Any) -> None:
        refresh_documents(self.ws, self.db, self.run_id, verdict=verdict, reason=reason)
        print(f"[artifax] terminal verdict {verdict}: {reason}", file=self.console)
