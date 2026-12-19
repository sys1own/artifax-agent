"""Crash-resumable SQLite store: WAL + synchronous=FULL, BEGIN IMMEDIATE writes, NFS/SMB fallback to TRUNCATE."""
from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_NETWORK_FS = {"nfs", "nfs4", "cifs", "smbfs", "smb2", "smb3", "afs", "9p", "fuse.sshfs", "davfs"}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _mount_fstype(path: Path) -> str | None:
    """Best-effort filesystem type of `path` (Linux /proc/mounts); None when unknown."""
    try:
        target = str(path.resolve())
        best, best_type = "", None
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3 and target.startswith(parts[1]) and len(parts[1]) > len(best):
                    best, best_type = parts[1], parts[2]
        return best_type
    except OSError:
        return None


def journal_mode_for(directory: Path) -> str:
    forced = os.environ.get("ARTIFAX_SQLITE_JOURNAL", "").upper()
    if forced in ("WAL", "TRUNCATE"):
        return forced
    fstype = _mount_fstype(directory)
    return "TRUNCATE" if fstype and fstype.lower() in _NETWORK_FS else "WAL"


class StateDB:
    """One writer, many concurrent readers. Every write goes through `begin_immediate()`."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self._local = threading.local()
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.journal_mode = journal_mode_for(self.path.parent)
            conn = self._conn()
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            with self.begin_immediate() as cur:
                if not any(row["name"] == "completed_at_utc" for row in cur.execute("PRAGMA table_info(cycles)")):
                    cur.execute("ALTER TABLE cycles ADD COLUMN completed_at_utc TEXT")
        else:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            self.journal_mode = "WAL"

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self.read_only:
                conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10.0,
                                       isolation_level=None, check_same_thread=False)
            else:
                conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None, check_same_thread=False)
                conn.execute(f"PRAGMA journal_mode={self.journal_mode}")
                conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        return conn

    @contextlib.contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Cursor]:
        if self.read_only:
            raise PermissionError("read-only StateDB")
        conn = self._conn()
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self._conn().execute(sql, params).fetchall())

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self._conn().execute(sql, params).fetchone()

    def checkpoint(self) -> None:
        if not self.read_only and self.journal_mode == "WAL":
            self._conn().execute("PRAGMA wal_checkpoint(FULL)")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
