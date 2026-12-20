"""Durable journal-backed SSE event bridge with Last-Event-ID replay, heartbeat, and budget/artifact polling (§4.3)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Mapping

from ..control.fsm import TERMINAL_STATES
from ..docs_writer.reporter import DOSSIER, MANIFEST, PROGRESS_LOG
from ..service import ART, DB_NAME
from ..service.readonly import latest_run, open_db
from ..storage.state_db import utc_now
from .log_projector import ProjectedFrame, ProjectorContext, project_closed_cycle, project_event
from .project_store import ProjectStore, phase_for_state
from .run_manager import RunManager

__all__ = ["StreamRegistry", "stream_project_events", "format_sse"]

MAX_STREAMS_PER_PROJECT = 4
MAX_STREAMS_TOTAL = 16
REPLAY_LINE_CAP = 5000
REPLAY_BYTE_CAP = 1024 * 1024
MIN_POLL_S = 0.05
_RESUME_CURSOR = re.compile(r"(\d+):([A-Za-z0-9_-]+):(\d+):([01])")


def format_sse(
    *,
    event_type: str,
    project_id: str,
    run_id: str | None,
    eid: str | None,
    ts: str,
    data: dict[str, Any],
    sse_id: int | str | None = None,
) -> str:
    payload = {
        "event_version": "2.0",
        "type": event_type,
        "project_id": project_id,
        "run_id": run_id or "",
        "eid": eid,
        "ts": ts or utc_now(),
        "data": data,
    }
    lines = [f"event: {event_type}"]
    if sse_id is not None:
        lines.append(f"id: {sse_id}")
    lines.append(f"data: {json.dumps(payload, separators=(',', ':'), default=str)}")
    return "\n".join(lines) + "\n\n"


class StreamRegistry:
    """Enforces ≤ 4 concurrent streams per project and ≤ 16 total (§4.3)."""

    def __init__(self, *, per_project: int = MAX_STREAMS_PER_PROJECT, total: int = MAX_STREAMS_TOTAL) -> None:
        self.per_project = per_project
        self.total = total
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._total_count = 0

    def acquire(self, project_id: str) -> bool:
        with self._lock:
            if self._total_count >= self.total:
                return False
            if self._counts.get(project_id, 0) >= self.per_project:
                return False
            self._counts[project_id] = self._counts.get(project_id, 0) + 1
            self._total_count += 1
            return True

    def release(self, project_id: str) -> None:
        with self._lock:
            n = self._counts.get(project_id, 0)
            if n <= 1:
                self._counts.pop(project_id, None)
            else:
                self._counts[project_id] = n - 1
            self._total_count = max(0, self._total_count - 1)


def _read_budget_and_cycles(ws: Path) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, str]]:
    db_path = ws / ART / DB_NAME
    if not db_path.is_file():
        return None, [], {}
    try:
        db = open_db(ws, read_only=True)
        try:
            row = latest_run(db)
            rid = row["run_id"]
            limits = json.loads(row["budget_limits_json"] or "{}")
            ts = json.loads(row["task_spec_json"] or "{}")
            run_ctx = json.loads(row["fsm_context_json"] or "{}")
            raw_cycle = int(row["current_cycle"] or 0)
            retry_cycles = min(max(0, int(run_ctx.get("untranslatable_cycles") or 0)), raw_cycle)
            obj_units = {o["objective_id"]: o.get("unit_expr", "1") for o in (ts.get("objectives") or [])}
            sp = db.query_one(
                "SELECT COALESCE(SUM(CASE WHEN status='CRASH_CHARGED' THEN reserved_cost_usd "
                "WHEN status='PENDING' THEN 0.0 ELSE actual_cost_usd END),0) AS usd, "
                "COALESCE(SUM(CASE WHEN status='PENDING' THEN reserved_cost_usd ELSE 0.0 END),0) AS pusd, "
                "COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_in ELSE actual_in END),0) AS tin, "
                "COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_out ELSE actual_out END),0) AS tout, "
                "COALESCE(SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END),0) AS pend "
                "FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'",
                (rid,),
            )
            cap_usd = float(limits.get("max_cost_usd") or 0.0)
            spent = round(float(sp["usd"]), 6) if sp else 0.0
            reserved = round(float(sp["pusd"]), 6) if sp else 0.0
            budget = {
                "spent_usd": spent,
                "cap_usd": cap_usd,
                "input_tokens": int(sp["tin"]) if sp else 0,
                "output_tokens": int(sp["tout"]) if sp else 0,
                "cycles_used": raw_cycle,
                "cycles_cap": int(limits.get("max_cycles") or 0),
                "substantive_cycles_used": max(0, raw_cycle - retry_cycles),
                "retry_cycles_used": retry_cycles,
                "wall_clock_s": round(float(row["wall_clock_used_s"] or 0.0), 1),
                "wall_clock_cap_s": float(limits.get("max_wall_clock_s") or 0.0),
                "pct": round(min(100.0, (spent / cap_usd) * 100.0), 1) if cap_usd > 0 else 0.0,
                "pending_reservations": int(sp["pend"]) if sp else 0,
                # P2-4: `spent_usd` is committed spend only (monotonic); the in-flight worst-case hold is shown apart
                "pending_reserved_usd": reserved,
                "reserved_usd": reserved,
            }
            cycles = []
            for cr in db.query(
                "SELECT * FROM cycles WHERE run_id=? AND outcome IS NOT NULL "
                "ORDER BY cycle_id",
                (rid,),
            ):
                cycles.append(dict(cr))
            return budget, cycles, obj_units
        finally:
            db.close()
    except Exception:
        return None, [], {}


def _artifact_mtimes(ws: Path) -> dict[str, str]:
    files = {
        "dossier": ws / DOSSIER,
        "progress_log": ws / PROGRESS_LOG,
        "manifest": ws / ART / MANIFEST,
        "tech_spec": ws / "TECH_SPEC.md",
    }
    out: dict[str, str] = {}
    for name, path in files.items():
        if path.is_file():
            try:
                st = path.stat()
                out[name] = f"{st.st_mtime_ns}:{st.st_size}"
            except OSError:
                pass
    return out


async def stream_project_events(
    *,
    project_id: str,
    store: ProjectStore,
    run_manager: RunManager,
    registry: StreamRegistry,
    last_event_id: int | str = 0,
    heartbeat_s: float = 15.0,
    poll_s: float = 0.25,
    once: bool = False,
) -> AsyncIterator[str]:
    """Async SSE generator tailing `<project>/.artifax/events.jsonl` by byte offset."""
    ws = store.resolve_dir(project_id, must_exist=True)
    events_path = ws / ART / "events.jsonl"
    ctx = ProjectorContext(project_id=project_id)
    try:
        detail = store.get_detail(project_id, is_running_cb=run_manager.is_running)
        ctx.scope = detail.scope
        if detail.run:
            ctx.run_id = detail.run.run_id
    except Exception:
        pass

    line_no = 0
    byte_offset = 0
    inode: int | None = None
    last_budget: dict[str, Any] | None = None
    last_artifacts: dict[str, str] = {}
    last_send = time.monotonic()
    last_poll_1s = 0.0
    terminal_sent = False
    resume = _RESUME_CURSOR.fullmatch(str(last_event_id))
    if resume and resume[2] != ctx.run_id:
        resume, last_event_id = None, 0
    resume_line = int(resume[1]) if resume else int(last_event_id) if str(last_event_id).isdigit() else 0
    acknowledged = (int(resume[3]), int(resume[4])) if resume else (0, 0)
    delivered = acknowledged

    def _cursor(line: int) -> int | str:
        return f"{line}:{ctx.run_id}:{delivered[0]}:{delivered[1]}" if delivered[0] else line

    def _flush_closed(through: int, line: int) -> list[str]:
        if through <= ctx.flushed_through:
            return []
        budget, rows, units = _read_budget_and_cycles(ws)
        if budget is None:
            return []
        ctx.flushed_through = through
        ctx.objective_units.update(units)
        out: list[str] = []
        for crow in rows:
            cid = int(crow.get("cycle_id") or 0)
            if cid <= through:
                out.extend(_emit_closed(crow, line, budget))
        return out

    def _emit_closed(row: Mapping[str, Any], line: int, budget: Mapping[str, Any] | None = None) -> list[str]:
        nonlocal delivered
        cid = int(row["cycle_id"])
        if row["run_id"] != ctx.run_id:
            return []
        ts = row.get("completed_at_utc") or ctx.cycle_last_ts.get(cid)
        if not ts:
            return []  # old workspace without a journal entry for this cycle
        out: list[str] = []
        frames = project_closed_cycle(ts, row, ctx)
        if budget is not None:
            cycle_meta = {"cycles_cap": budget.get("cycles_cap"),
                          "substantive_cycles_used": budget.get("substantive_cycles_used"),
                          "retry_cycles_used": budget.get("retry_cycles_used")}
            frames = [ProjectedFrame(event_type=fr.event_type, ts=fr.ts,
                                     data=({**fr.data, **cycle_meta} if fr.event_type == "cycle_update" else fr.data))
                      for fr in frames]
        for i, fr in enumerate(frames):
            if (cid, i) <= acknowledged:
                continue
            delivered = max(delivered, (cid, i))
            out.append(format_sse(event_type=fr.event_type, project_id=project_id, run_id=ctx.run_id,
                                  eid=f"cycle:{ctx.run_id}:{cid}:{i}", ts=fr.ts, data=fr.data, sse_id=_cursor(line)))
        return out

    def _closed_before_event(obj: Mapping[str, Any], line: int) -> list[str]:
        """Closed-cycle frames that must precede `obj`: earlier cycles before a later cycle's first event, every cycle
        before the finalize / terminal frames."""
        ev_cycle = obj.get("cycle")
        kind, state = obj.get("kind"), obj.get("state")
        if kind == "WEB_RUN_ENDED" or (kind == "STATE" and (state == "FINALIZE_DOSSIER" or state in TERMINAL_STATES)):
            return _flush_closed(int(ev_cycle) if isinstance(ev_cycle, int) else ctx.last_cycle, line)
        if kind == "STATE" and state == "DIAGNOSE_SIM_BOTTLENECK" and isinstance(ev_cycle, int) and ev_cycle >= 1:
            # this STATE is persisted after cycle `ev_cycle` closed and before the next cycle's counter advances: `Cycle N
            # done` must precede `Cycle N+1 · diagnosing`
            return _flush_closed(ev_cycle, line)
        if isinstance(ev_cycle, int) and ev_cycle > 1:
            return _flush_closed(ev_cycle - 1, line)
        return []

    def _dedupe(frames: list[ProjectedFrame]) -> list[ProjectedFrame]:
        """P2-8: drop a log line identical to the one just before it (repeated 'checking stopping conditions')."""
        kept: list[ProjectedFrame] = []
        for fr in frames:
            if fr.event_type == "log":
                key = (fr.data.get("cycle"), fr.data.get("text"))
                if key == ctx.last_log_key:
                    continue
                if fr.data.get("phase") == "finalize":      # v1.6: STATE terminal + WEB_RUN_ENDED both project the verdict line
                    if fr.data.get("text") in ctx.finalize_logged:
                        continue
                    ctx.finalize_logged.add(str(fr.data.get("text")))
                ctx.last_log_key = key
            kept.append(fr)
        return kept

    def _emit_group(frames: list[ProjectedFrame], cur_line: int) -> list[str]:
        nonlocal last_budget
        out: list[str] = []
        frames = _dedupe(frames)
        for idx, fr in enumerate(frames):
            is_last = idx == len(frames) - 1
            if fr.event_type == "run_terminal":
                settled, _, _ = _read_budget_and_cycles(ws)
                if settled is None and last_budget is None:
                    settled = {"spent_usd": fr.data["spent_usd"], "pending_reservations": 0,
                               "pending_reserved_usd": 0.0, "reserved_usd": 0.0}
                if settled is not None:
                    last_budget = settled
                    out.append(format_sse(event_type="budget_update", project_id=project_id, run_id=ctx.run_id,
                                          eid=None, ts=fr.ts, data=settled))
            out.append(
                format_sse(
                    event_type=fr.event_type,
                    project_id=project_id,
                    run_id=ctx.run_id,
                    eid=f"{cur_line}:{idx}",
                    ts=fr.ts,
                    data=fr.data,
                    sse_id=_cursor(cur_line) if is_last else None,
                )
            )
            text = str(fr.data.get("text") or "")
            if fr.event_type == "log" and fr.data.get("tag") == "tech_spec" and (
                    text == "Technology specification ready" or text.startswith("Technology specification skipped")):
                settled, _, _ = _read_budget_and_cycles(ws)
                if settled is not None:
                    last_budget = settled
                    out.append(format_sse(event_type="budget_update", project_id=project_id, run_id=ctx.run_id,
                                          eid=None, ts=fr.ts, data=settled))
        return out

    try:
        # Phase 1: Initial replay from events.jsonl
        try:
            st = events_path.stat()
            raw_bytes = events_path.read_bytes()
        except OSError:
            pass
        else:
            inode = st.st_ino
            # Hold back trailing partial line without newline
            last_nl = raw_bytes.rfind(b"\n")
            complete = raw_bytes[: last_nl + 1] if last_nl >= 0 else b""
            byte_offset = len(complete)
            all_lines = complete.decode("utf-8", errors="replace").splitlines()
            total_lines = len(all_lines)
            start_idx = min(resume_line, total_lines)
            if total_lines - start_idx > REPLAY_LINE_CAP:
                hidden = (total_lines - REPLAY_LINE_CAP) - start_idx
                if resume_line > 0:
                    yield format_sse(
                        event_type="error",
                        project_id=project_id,
                        run_id=ctx.run_id,
                        eid=None,
                        ts=utc_now(),
                        data={
                            "code": "STREAM_REPLAY_GAP",
                            "message": f"{hidden} earlier events outside replay window",
                            "retryable": False,
                            "phase": None,
                        },
                    )
                start_idx = total_lines - REPLAY_LINE_CAP
                yield format_sse(
                    event_type="log",
                    project_id=project_id,
                    run_id=ctx.run_id,
                    eid=None,
                    ts=utc_now(),
                    data={
                        "level": "info",
                        "phase": None,
                        "cycle": None,
                        "text": f"…{hidden} earlier events hidden",
                        "count": 1,
                        "tag": None,
                    },
                )
            # Resume (Last-Event-ID): the skipped lines were already delivered. Replay them silently so the context knows
            # the cycles they closed and their real timestamps; otherwise the first poll would re-announce every closed
            # cycle stamped with the current time.
            for skipped_line, raw_line in enumerate(all_lines[:start_idx]):
                if not raw_line.strip():
                    continue
                try:
                    skipped = json.loads(raw_line)
                except ValueError:
                    continue
                if not resume:
                    _closed_before_event(skipped, skipped_line)
                project_event(skipped, ctx)
            ctx.last_log_key = None
            line_no = start_idx
            for raw_line in all_lines[start_idx:]:
                line_no += 1
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line)
                except ValueError:
                    continue
                for extra in _closed_before_event(obj, line_no - 1):
                    yield extra
                frames = project_event(obj, ctx)
                for chunk in _emit_group(frames, line_no):
                    if "event: run_terminal\n" in chunk:
                        terminal_sent = True
                    yield chunk
                    last_send = time.monotonic()

        # Phase 2: Emit initial ephemeral snapshot (budget + artifacts)
        budget, cycles, obj_units = _read_budget_and_cycles(ws)
        ctx.objective_units.update(obj_units)
        for crow in cycles:
            for chunk in _emit_closed(crow, line_no, budget):
                yield chunk
                last_send = time.monotonic()
        if budget is not None and budget != last_budget:
            last_budget = budget
            yield format_sse(
                event_type="budget_update",
                project_id=project_id,
                run_id=ctx.run_id,
                eid=None,
                ts=utc_now(),
                data=budget,
            )
            last_send = time.monotonic()
        last_artifacts = _artifact_mtimes(ws)
        for art_name, etag in sorted(last_artifacts.items()):
            yield format_sse(
                event_type="artifact_updated",
                project_id=project_id,
                run_id=ctx.run_id,
                eid=None,
                ts=utc_now(),
                data={"artifact": art_name, "etag": etag},
            )
            last_send = time.monotonic()

        if once:
            return

        # Phase 3: Follow mode
        poll_s = max(MIN_POLL_S, float(poll_s))   # a zero / negative interval can never become a busy loop
        while True:
            await asyncio.sleep(poll_s)
            now = time.monotonic()

            if events_path.is_file():
                try:
                    st = events_path.stat()
                except OSError:
                    st = None
                if st is not None:
                    if inode is not None and (st.st_ino != inode or st.st_size < byte_offset):
                        # Rotation or truncation -> restart from line 1
                        inode = st.st_ino
                        byte_offset = 0
                        line_no = 0
                    if st.st_size > byte_offset:
                        inode = st.st_ino
                        try:
                            with open(events_path, "rb") as fh:
                                fh.seek(byte_offset)
                                chunk_bytes = fh.read()
                        except OSError:
                            chunk_bytes = b""     # transient (rotation / lock): retry on the next tick, keep the context
                        last_nl = chunk_bytes.rfind(b"\n")
                        if last_nl >= 0:
                            complete = chunk_bytes[: last_nl + 1]
                            byte_offset += len(complete)
                            for raw_line in complete.decode("utf-8", errors="replace").splitlines():
                                line_no += 1
                                if not raw_line.strip():
                                    continue
                                try:
                                    obj = json.loads(raw_line)
                                except ValueError:
                                    continue
                                for extra in _closed_before_event(obj, line_no - 1):
                                    yield extra
                                frames = project_event(obj, ctx)
                                for out_chunk in _emit_group(frames, line_no):
                                    if "event: run_terminal\n" in out_chunk:
                                        deadline_exit = time.monotonic() + 1.5
                                        while run_manager.is_running(project_id) and time.monotonic() < deadline_exit:
                                            await asyncio.sleep(0.05)
                                        terminal_sent = True
                                    yield out_chunk
                                    last_send = time.monotonic()

            # 1 s budget + closed-cycle + artifact poll
            if now - last_poll_1s >= 1.0:
                last_poll_1s = now
                budget, cycles, obj_units = _read_budget_and_cycles(ws)
                ctx.objective_units.update(obj_units)
                for crow in cycles:
                    for chunk in _emit_closed(crow, line_no, budget):
                        yield chunk
                        last_send = time.monotonic()
                if budget is not None and budget != last_budget:
                    last_budget = budget
                    yield format_sse(
                        event_type="budget_update",
                        project_id=project_id,
                        run_id=ctx.run_id,
                        eid=None,
                        ts=utc_now(),
                        data=budget,
                    )
                    last_send = time.monotonic()
                cur_arts = _artifact_mtimes(ws)
                for art_name, etag in sorted(cur_arts.items()):
                    if last_artifacts.get(art_name) != etag:
                        last_artifacts[art_name] = etag
                        yield format_sse(
                            event_type="artifact_updated",
                            project_id=project_id,
                            run_id=ctx.run_id,
                            eid=None,
                            ts=utc_now(),
                            data={"artifact": art_name, "etag": etag},
                        )
                        last_send = time.monotonic()

            if now - last_send >= heartbeat_s:
                yield f": keep-alive {int(time.time())}\n\n"
                last_send = now
    finally:
        registry.release(project_id)
