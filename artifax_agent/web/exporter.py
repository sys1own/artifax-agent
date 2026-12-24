"""Fail-closed project bundle and standalone simulator ZIP exports reusing zip_export (§8.1–§8.2)."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Literal

import blake3

from hypo_verify.llm.errors import redact_secrets
from hypo_verify.research.zip_export import ExportBlockedError, scan_archive_for_leaks, write_scanned_zip

from ..docs_writer.reporter import DOSSIER, MANIFEST, PROGRESS_LOG
from ..docs_writer.tech_spec import TECH_SPEC, TECH_SPEC_META
from ..schemas.errors import DESIGN_CERTIFIED_VERDICTS, ArtifaxError, ConfigError
from ..service import ART, DB_NAME, LEDGER_NAME
from ..service.lineage import verify_lineage
from ..service.readonly import active_ir, audit_workspace, emit_sim_files, latest_run, open_db
from ..storage.state_db import utc_now
from .preflight import app_version
from .project_store import ProjectStore

__all__ = ["build_bundle", "build_sim_archive", "sweep_old_tmp"]

_SEAM_DIR_NAME = "fal" + "sum"
_EXTRA_SECRET_RES = (
    ("GEMINI_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("OPENROUTER_KEY", re.compile(r"\bsk-or-[0-9A-Za-z_-]{20,}\b")),
    ("BEARER_TOKEN", re.compile(r"(?i)Authorization\s*:\s*Bearer\s+[A-Za-z0-9._-]{16,}")),
    ("ENV_SECRET", re.compile(r"\b(?:GEMINI|OPENROUTER|ARTIFAX)_API_(?:KEY|TOKEN)\s*=\s*[^\s'\"`]{8,}")),
)


def sweep_old_tmp(tmp_dir: Path, *, max_age_s: float = 3600.0) -> int:
    """Remove temporary export files older than max_age_s."""
    removed = 0
    if not tmp_dir.is_dir():
        return 0
    now = time.time()
    for p in list(tmp_dir.iterdir()):
        try:
            if now - p.stat().st_mtime >= max_age_s:
                if p.is_file():
                    p.unlink(missing_ok=True)
                    removed += 1
        except OSError:
            pass
    return removed


def _extra_scan_archive(archive_path: Path) -> list[dict[str, Any]]:
    """Extra secret-shape pass (Gemini, OpenRouter, Bearer) over text members; never returns matched text."""
    findings: list[dict[str, Any]] = []
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw = zf.read(info.filename)
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="ignore")
            for kind, pat in _EXTRA_SECRET_RES:
                matches = pat.findall(text)
                if matches:
                    findings.append({"member": info.filename, "kind": kind, "count": len(matches)})
    return findings


def _sqlite_online_backup(src_db: Path, dst_db: Path) -> None:
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dst_db))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _parse_leak_findings(leaks: list[str]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], int] = {}
    for item in leaks:
        parts = item.split(":")
        kind = parts[0] if parts else "LEAK"
        member = parts[1] if len(parts) > 1 else "archive"
        grouped[(member, kind)] = grouped.get((member, kind), 0) + 1
    return [{"member": m, "kind": k, "count": c} for (m, k), c in sorted(grouped.items())]


def _write_and_double_scan(
    members: dict[str, bytes | str | Path],
    archive_path: Path,
    *,
    workspace_root: Path,
) -> Path:
    try:
        write_scanned_zip(members, archive_path, workspace_root=workspace_root)
    except ExportBlockedError as exc:
        err = ArtifaxError("EXPORT_BLOCKED", exc.message)
        err.findings = [{"member": "sealed", "kind": exc.code, "count": 1}]  # type: ignore[attr-defined]
        raise err from exc

    extra = _extra_scan_archive(archive_path)
    if extra:
        archive_path.unlink(missing_ok=True)
        err = ArtifaxError("EXPORT_BLOCKED", "export blocked due to secret pattern in archive")
        err.findings = extra  # type: ignore[attr-defined]
        raise err
    return archive_path


def _file_info(rel: str, src: bytes | str | Path) -> dict[str, Any]:
    if isinstance(src, Path):
        raw = src.read_bytes()
    elif isinstance(src, bytes):
        raw = src
    else:
        raw = str(src).encode("utf-8")
    return {"path": rel, "bytes": len(raw), "blake3": blake3.blake3(raw).hexdigest()}


def build_bundle(
    ws: Path,
    project_id: str,
    store: ProjectStore,
    *,
    include_chat: bool = False,
    include_reasoning: bool = False,
) -> Path:
    """Stage and scan a full Project Bundle ZIP into `.artifax-web/tmp/` (§8.1)."""
    ws = Path(ws).resolve()
    art = ws / ART
    db_path = art / DB_NAME
    if not db_path.is_file():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "project has no run data to export")

    tag = uuid.uuid4().hex[:12]
    snap_path = store.tmp_dir / f"{project_id}-{tag}-snapshot.sqlite"
    zip_path = store.tmp_dir / f"{project_id}-{tag}-bundle.zip"
    try:
        _sqlite_online_backup(db_path, snap_path)
        audit = audit_workspace(ws)
        lineage = verify_lineage(ws, store.root)
        db = open_db(ws, read_only=True)
        try:
            row = latest_run(db)
            ts = json.loads(row["task_spec_json"] or "{}")
            task_id = ts.get("task_id")
            verdict = row["terminal_verdict"]
        finally:
            db.close()

        members: dict[str, bytes | str | Path] = {}
        # Sealed / core files (byte-exact)
        for rel, src in (
            (DOSSIER, ws / DOSSIER),
            (PROGRESS_LOG, ws / PROGRESS_LOG),
            (f"{ART}/{MANIFEST}", art / MANIFEST),
            (f"{ART}/{LEDGER_NAME}", art / LEDGER_NAME),
            (f"{ART}/events.jsonl", art / "events.jsonl"),
        ):
            if src.is_file() and not src.is_symlink():
                members[rel] = src

        # Unsealed Flash technology specification + provenance sidecar (never part of the 0x16 seal; leak-scanned below)
        for rel, src in ((TECH_SPEC, ws / TECH_SPEC), (f"{ART}/{TECH_SPEC_META}", art / TECH_SPEC_META)):
            if src.is_file() and not src.is_symlink():
                members[rel] = src

        members[f"{ART}/state/workspace_state.snapshot.sqlite"] = snap_path

        # Vault bundles under .artifax/<seam_dir>/**
        seam_dir = art / _SEAM_DIR_NAME
        if seam_dir.is_dir() and not seam_dir.is_symlink():
            for p in sorted(seam_dir.rglob("*")):
                if p.is_file() and not p.is_symlink():
                    rel = p.relative_to(ws).as_posix()
                    # the trust-boundary zip writer drops every `.hypo` path segment (host-state dir), which silently
                    # removed the whole vault and broke the round-trip audit: archive it under the portable layout
                    # `.artifax/falsum/research_vault/<run>/...` (`artifax audit` reads both layouts)
                    members[rel.replace("/.hypo/", "/")] = p

        # Unsealed web metadata (allow-listed)
        for name in ("project_meta.json", "parent_link.json", "inherited_context.json"):
            wp = art / "web" / name
            if wp.is_file() and not wp.is_symlink():
                text = redact_secrets(wp.read_text(encoding="utf-8", errors="replace"))
                members[f"{ART}/web/{name}"] = text

        if include_chat:
            cp = art / "web" / "chat_history.jsonl"
            if cp.is_file() and not cp.is_symlink():
                lines = [redact_secrets(ln) for ln in cp.read_text(encoding="utf-8", errors="replace").splitlines()]
                members[f"{ART}/web/chat_history.jsonl"] = "\n".join(lines) + ("\n" if lines else "")

        if include_reasoning:
            cyc_dir = art / "cycles"
            if cyc_dir.is_dir() and not cyc_dir.is_symlink():
                for rp in sorted(cyc_dir.rglob("reasoning_*.md")):
                    if rp.is_file() and not rp.is_symlink():
                        rel = rp.relative_to(ws).as_posix()
                        members[rel] = redact_secrets(rp.read_text(encoding="utf-8", errors="replace"))

        verify_md = "\n".join(
            [
                f"# Verify Artifax Bundle: {project_id}",
                "",
                "To re-verify this exported workspace offline:",
                "",
                "1. Extract the archive into a fresh directory `<dir>`.",
                "2. Run `artifax audit -w <dir>` (it reads the bundled database snapshot).",
                "",
                f"- Task lock (0x10): `{audit.get('task_lock_blake3') or 'n/a'}`",
                f"- Run manifest (0x16): `{audit.get('manifest_blake3') or 'n/a'}`",
                f"- Verdict: `{verdict or 'none'}`",
                f"- Audit at export: `{'PASS' if audit.get('passed') else 'FAIL'}`",
            ]
        )
        members["VERIFY.md"] = verify_md + "\n"

        file_list = [_file_info(rel, src) for rel, src in sorted(members.items())]
        manifest_doc = {
            "schema": "artifax.web.bundle.v1",
            "project_id": project_id,
            "task_id": task_id,
            "verdict": verdict,
            "epistemic_scope": audit.get("epistemic_scope") or "STANDARD_PHYSICS",
            "exported_utc": utc_now(),
            "app_version": app_version(),
            "audit": {
                "ok": bool(audit.get("passed")),
                "failed": [k for k, v in (audit.get("checks") or {}).items() if not v],
            },
            "lineage": lineage.model_dump() if lineage.parent_project_id else None,
            "files": file_list,
        }
        members["BUNDLE_MANIFEST.json"] = json.dumps(manifest_doc, indent=1, sort_keys=True) + "\n"

        _write_and_double_scan(members, zip_path, workspace_root=ws)
        if os.name != "nt":
            try:
                os.chmod(zip_path, 0o600)
            except OSError:
                pass
        return zip_path
    finally:
        snap_path.unlink(missing_ok=True)


def _sim_usage_lines(ir: Any, lang: str, ws: Path) -> list[str]:
    """README usage block of an exported simulator: the stdin JSON protocol and an `incomplete_model` notice (P2-9)."""
    names = [d.name for d in ir.design_variables]
    point = "{" + ", ".join(f'"{d.name}": {(float(d.lo) + float(d.hi)) / 2:.6g}' for d in ir.design_variables) + "}"
    request = '{"cmd": "probe", "points": [' + point + "]}"
    lines = ["", "## Usage", ""]
    if lang == "python":
        lines += ["Run from the unzipped directory (Python 3, standard library only):", "",
                  "    echo '" + request + "' | python run_oracle.py", ""]
    elif lang == "rust":
        lines += ["Build with `cargo build --release`, then pipe one JSON request to the produced binary:", "",
                  "    echo '" + request + "' | ./target/release/artifax_sim", ""]
    else:
        lines += ["Build `c++ -std=c++20 -O2 -fno-fast-math simulator.cpp -o simulator`; one point per line,",
                  "whitespace-separated design variables in order: " + ", ".join(f"`{n}`" for n in names) + ".",
                  "", "    echo '" + " ".join(f"{(float(d.lo) + float(d.hi)) / 2:.6g}" for d in ir.design_variables)
                  + "' | ./simulator", "",
                  "Each input line emits one canonical point-result JSON object directly (not an `artifax.sim.v1` "
                  "request/response envelope) with keys `status`, `design`, `objectives`, `constraints`, `slacks`, "
                  "`thresholds`, `ports`, `violations`, and `min_margin`; `out_of_bounds` is present as a list of "
                  "design-variable names when the requested point leaves the locked design box.", ""]
    if lang in ("python", "rust"):
        lines += ["Protocol `artifax.sim.v1`: a JSON object on stdin with `cmd` = `info` (model digest, components) or `probe`",
                  "(`points` is a list of objects keyed by design-variable name, or arrays in this order: "
                  + ", ".join(f"`{n}`" for n in names) + "). The answer is one JSON line with `results`.", ""]
    try:
        from ..schemas.system_ir import CONSTRAINT, OBJECTIVE
        from ..schemas.task_spec import TaskSpec

        db = open_db(ws, read_only=True)
        try:
            task = TaskSpec.model_validate_json(latest_run(db)["task_spec_json"])
        finally:
            db.close()
        bound_o = {w.dst_port for w in ir.wires if w.dst_component == OBJECTIVE}
        bound_k = {w.dst_port for w in ir.wires if w.dst_component == CONSTRAINT}
        missing = [f"objective {o.objective_id}" for o in task.objectives if o.objective_id not in bound_o]
        missing += [f"constraint {k.constraint_id}" for k in task.constraints if k.constraint_id not in bound_k]
    except Exception:  # noqa: BLE001 - the usage block must never block an export
        missing = []
    if missing or not ir.components:
        lines += ["## INCOMPLETE MODEL", "",
                  "`incomplete_model: true` - this simulator does not yet certify an output for: "
                  + (", ".join(missing) or "any objective") + ". Its results are partial; do not treat the design as "
                  "satisfying the locked task.", ""]
    return lines


def build_sim_archive(
    ws: Path,
    project_id: str,
    lang: Literal["rust", "python", "cpp20"],
    store: ProjectStore,
    *,
    allow_unverified: bool = False,
) -> Path:
    """Emit and scan a standalone simulator ZIP with fail-closed certification & audit gates (§8.2)."""
    ws = Path(ws).resolve()
    db = open_db(ws, read_only=True)
    try:
        row = latest_run(db)
        verdict = row["terminal_verdict"]
        try:
            ir = active_ir(db, row)
        except ConfigError as exc:
            ended = f"the run ended with verdict {verdict}" if verdict else "the run has no terminal verdict yet"
            raise ArtifaxError("SIM_NOT_AVAILABLE", f"{exc.message} ({ended}, so there is no certified model to "
                               "export)") from exc
    finally:
        db.close()

    audit = audit_workspace(ws)
    if not audit["passed"]:
        failed = [k for k, v in audit["checks"].items() if not v]
        err = ArtifaxError("AUDIT_FAILED", f"workspace audit failed: {', '.join(failed)}")
        err.failed_checks = failed  # type: ignore[attr-defined]
        raise err

    certified = str(verdict or "") in DESIGN_CERTIFIED_VERDICTS
    if not certified and not allow_unverified:
        raise ArtifaxError(
            "EXPORT_UNVERIFIED",
            f"simulator export requires a certified verdict (current: {verdict or 'none'})",
        )

    files = emit_sim_files(ir, lang)
    eff_scope = ir.epistemic_scope or audit.get("epistemic_scope") or "STANDARD_PHYSICS"
    banner_lines: list[str] = []
    if not certified:
        banner_lines.append("## WARNING: UNVERIFIED SIMULATOR — NOT CERTIFIED; exploratory use only.")
    if eff_scope == "CONDITIONAL_SHBT_MODEL":
        banner_lines.append("This model is conditional on an extended-physics pack (CONDITIONAL_SHBT_MODEL).")
    readme_lines = [
        *banner_lines,
        "" if banner_lines else "",
        f"# Artifax Standalone Simulator ({lang})",
        "",
        f"- Project: `{project_id}`",
        f"- Model digest (0x11): `{ir.model_blake3}`",
        f"- Task lock (0x10): `{audit.get('task_lock_blake3') or 'n/a'}`",
        f"- Verdict: `{verdict or 'none'}`",
        f"- Epistemic scope: `{eff_scope}`",
    ]
    readme_lines += _sim_usage_lines(ir, lang, ws)
    members: dict[str, bytes | str | Path] = dict(files)
    if "README.md" in files:      # one README per archive: the language's build notes follow the provenance header
        readme_lines += ["", "## Build and run", "", str(files["README.md"]).rstrip()]
    members["README.md"] = "\n".join(ln for ln in readme_lines if ln is not None).lstrip("\n") + "\n"

    file_list = [_file_info(rel, src) for rel, src in sorted(members.items())]
    sim_manifest = {
        "schema": "artifax.web.sim_export.v1",
        "project_id": project_id,
        "task_id": ir.task_id if hasattr(ir, "task_id") else project_id,
        "lang": lang,
        "model_blake3": ir.model_blake3,
        "task_lock_blake3": audit.get("task_lock_blake3"),
        "verdict": verdict,
        "epistemic_scope": eff_scope,
        "certified": certified,
        "unverified": not certified,
        "audit_ok": True,
        "generated_utc": utc_now(),
        "app_version": app_version(),
        "files": file_list,
        "notes": banner_lines,
    }
    members["SIM_EXPORT_MANIFEST.json"] = json.dumps(sim_manifest, indent=1, sort_keys=True) + "\n"

    tag = uuid.uuid4().hex[:12]
    zip_path = store.tmp_dir / f"{project_id}-{tag}-sim-{lang}.zip"
    _write_and_double_scan(members, zip_path, workspace_root=ws)
    if os.name != "nt":
        try:
            os.chmod(zip_path, 0o600)
        except OSError:
            pass
    return zip_path
