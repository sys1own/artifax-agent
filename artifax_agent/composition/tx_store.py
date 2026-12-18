"""Versioned transactional SystemModelIR snapshots (Layer 2).

Every candidate integration is staged inside one SQLite `BEGIN IMMEDIATE` transaction: the snapshot row is written, the
caller's gate callbacks run (consistency L1-L4, incremental build, differential oracle), and only if every callback
returns does `runs.active_model_digest` advance. Any exception rolls the whole transaction back, so a failed candidate
leaves zero partial rows and the active model untouched.
"""
from __future__ import annotations

from typing import Any, Callable, Sequence

from ..schemas.errors import IntegrityError
from ..schemas.system_ir import SystemModelIR
from ..storage.state_db import StateDB
from .system_ir import verify_system_ir_seal

__all__ = ["TxStore", "SnapshotRejected"]

GateCallback = Callable[[SystemModelIR], Any]


class SnapshotRejected(IntegrityError):
    """The candidate violated snapshot lineage (stale parent, sequence gap or broken seal)."""


class TxStore:
    def __init__(self, db: StateDB, run_id: str) -> None:
        self.db, self.run_id = db, run_id

    def active_digest(self) -> str | None:
        row = self.db.query_one("SELECT active_model_digest FROM runs WHERE run_id=?", (self.run_id,))
        if row is None:
            raise IntegrityError("RUN_NOT_FOUND", f"run {self.run_id!r} has no state row")
        return row["active_model_digest"]

    def load(self, digest: str) -> SystemModelIR:
        row = self.db.query_one("SELECT system_ir_json FROM model_snapshots WHERE model_blake3=? AND run_id=?",
                                (digest, self.run_id))
        if row is None:
            raise IntegrityError("SNAPSHOT_MISSING", f"snapshot {digest[:12]} not found")
        ir = SystemModelIR.model_validate_json(row["system_ir_json"])
        if not verify_system_ir_seal(ir) or ir.model_blake3 != digest:
            raise IntegrityError("SNAPSHOT_TAMPERED", f"snapshot {digest[:12]} fails its tag-0x11 seal")
        return ir

    def active(self) -> SystemModelIR | None:
        digest = self.active_digest()
        return self.load(digest) if digest else None

    def history(self) -> list[str]:
        return [r["model_blake3"] for r in self.db.query(
            "SELECT model_blake3 FROM model_snapshots WHERE run_id=? ORDER BY snapshot_seq", (self.run_id,))]

    def commit_candidate(self, candidate: SystemModelIR, *, cycle_id: int, gates: Sequence[GateCallback] = (),
                         diff_parity_passed: bool = True) -> str:
        """Stage, gate and atomically activate `candidate`; returns its digest. Re-raises the first gate failure after
        rolling back."""
        if not verify_system_ir_seal(candidate):
            raise SnapshotRejected("SNAPSHOT_SEAL_INVALID", "candidate SystemModelIR fails its tag-0x11 seal")
        with self.db.begin_immediate() as cur:
            row = cur.execute("SELECT active_model_digest FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
            if row is None:
                raise IntegrityError("RUN_NOT_FOUND", f"run {self.run_id!r} has no state row")
            active = row[0]
            if candidate.parent_digest != active:
                raise SnapshotRejected("SNAPSHOT_STALE_PARENT", "candidate is not based on the active snapshot")
            prev_seq = cur.execute("SELECT snapshot_seq FROM model_snapshots WHERE model_blake3=?", (active,)).fetchone() \
                if active else None
            expected_seq = (prev_seq[0] + 1) if prev_seq else 0
            if candidate.snapshot_seq != expected_seq:
                raise SnapshotRejected("SNAPSHOT_SEQUENCE_GAP", f"expected snapshot_seq {expected_seq}")
            cur.execute("INSERT INTO model_snapshots (model_blake3, run_id, snapshot_seq, parent_digest, system_ir_json, "
                        "diff_parity_passed, created_cycle) VALUES (?,?,?,?,?,?,?)",
                        (candidate.model_blake3, self.run_id, candidate.snapshot_seq, candidate.parent_digest,
                         candidate.model_dump_json(), int(bool(diff_parity_passed)), cycle_id))
            for gate in gates:
                gate(candidate)  # any exception -> ROLLBACK of the snapshot row and of the activation below
            cur.execute("UPDATE runs SET active_model_digest=? WHERE run_id=?", (candidate.model_blake3, self.run_id))
        return candidate.model_blake3
