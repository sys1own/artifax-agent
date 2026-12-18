"""Two-tier BLAKE3 incremental build of the generated simulator crate (Layer 2).

Tier 1 (per file): a file is rewritten only when its BLAKE3 digest changes, so unchanged `comp_<id>.rs` keep their
mtimes and rustc's incremental cache reuses their codegen units. Tier 2 (per crate): the fingerprint over every file
digest, the runtime crate sources and the toolchain version; when it matches the stamp and the stamped binary still
hashes to its recorded digest, cargo is not invoked at all. All builds of a run share one CARGO_TARGET_DIR, so the
runtime crate is compiled once.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import blake3

from ..sandbox.os_runner import SandboxLimits, run_sandboxed
from ..schemas.errors import ToolchainError
from ..schemas.system_ir import SystemModelIR
from .rust_emitter import CRATE_NAME, emit_crate, resolve_runtime_crate

__all__ = ["BuildResult", "build_simulator", "sync_files", "default_target_dir", "run_simulator"]

_STAMP = ".artifax_build_stamp.json"
_EXE = ".exe" if sys.platform == "win32" else ""


@dataclass(frozen=True)
class BuildResult:
    binary: Path
    fingerprint: str
    cargo_invoked: bool
    files_written: tuple[str, ...]
    wall_s: float


def _digest(data: bytes) -> str:
    return blake3.blake3(data).hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def sync_files(root: Path, files: dict[str, str]) -> tuple[str, ...]:
    """Tier 1: write only changed files; delete stale generated components. Returns the paths written."""
    written = []
    for rel, text in sorted(files.items()):
        path = root / rel
        if path.is_file() and _digest(path.read_bytes()) == _digest(text.encode("utf-8")):
            continue
        _atomic_write(path, text)
        written.append(rel)
    src = root / "src"
    if src.is_dir():
        for stale in src.glob("comp_*.rs"):
            if f"src/{stale.name}" not in files:
                stale.unlink()
                written.append(f"src/{stale.name} (removed)")
    return tuple(written)


def _toolchain_version() -> str:
    res = run_sandboxed(["cargo", "--version"], limits=SandboxLimits(timeout_s=60, max_rss_mb=None))
    if not res.ok:
        raise ToolchainError("CARGO_UNAVAILABLE", "cargo is not runnable")
    return res.stdout.decode("utf-8", "replace").strip()


def _runtime_digest(rt: Path) -> str:
    h = blake3.blake3()
    for p in sorted([rt / "Cargo.toml", *(rt / "src").glob("*.rs")]):
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def _writable_runtime(origin: str, rt: Path, target: Path) -> Path:
    """Cargo must never write into a read-only site-packages: a wheel-bundled (or otherwise unwritable) runtime crate is
    staged once, keyed by its content digest, under the shared target directory and referenced from there."""
    if origin in ("env", "checkout") and os.access(rt, os.W_OK):
        return rt
    digest = _runtime_digest(rt)[:16]
    staged = target / "runtime_stage" / digest
    if (staged / "Cargo.toml").is_file() and _runtime_digest(staged)[:16] == digest:
        return staged
    tmp = target / "runtime_stage" / f".{digest}.{os.getpid()}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "src").mkdir(parents=True)
    for src in [rt / "Cargo.toml", *sorted((rt / "src").glob("*.rs"))]:
        dst = tmp / src.relative_to(rt)
        dst.write_bytes(src.read_bytes())
    try:
        os.replace(tmp, staged)
    except OSError:  # a concurrent builder staged the identical digest first
        shutil.rmtree(tmp, ignore_errors=True)
        if not (staged / "Cargo.toml").is_file():
            raise
    return staged


@contextlib.contextmanager
def _target_lock(target: Path, timeout_s: float):
    """Exclusive lock over a shared CARGO_TARGET_DIR spanning `cargo build` *and* the copy of its binary (cargo's own
    lock is released before the copy, and every crate here shares the binary name)."""
    import time
    target.mkdir(parents=True, exist_ok=True)
    fh = open(target / ".artifax_build.lock", "a+b")  # noqa: SIM115 - held for the context lifetime
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                if sys.platform == "win32":  # pragma: no cover
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise ToolchainError("CARGO_TARGET_LOCKED", "timed out waiting for the shared target dir") from None
                time.sleep(0.1)
        yield
    finally:
        try:
            if sys.platform == "win32":  # pragma: no cover
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def default_target_dir(build_dir: Path) -> Path:
    env = os.environ.get("ARTIFAX_CARGO_TARGET_DIR")
    return Path(env) if env else build_dir.parent / "cargo_target"


def build_simulator(ir: SystemModelIR, build_dir: Path, *, target_dir: Path | None = None,
                    timeout_s: float = 900.0) -> BuildResult:
    import time
    started = time.monotonic()
    found = resolve_runtime_crate()
    if found is None:
        raise ToolchainError("SIM_RUNTIME_MISSING", "artifax_sim_runtime crate sources not found")
    build_dir = Path(build_dir)
    target = Path(target_dir) if target_dir else default_target_dir(build_dir)
    rt = _writable_runtime(*found, target)
    # stable per build directory (keeps incremental reuse) yet unique across directories sharing one target dir
    bin_name = f"{CRATE_NAME}_{_digest(str(build_dir.resolve()).encode('utf-8'))[:12]}"
    files = emit_crate(ir, runtime_dir=rt, bin_name=bin_name)
    written = sync_files(build_dir, files)
    file_digests = {rel: _digest(t.encode("utf-8")) for rel, t in sorted(files.items())}
    fingerprint = _digest(json.dumps({"files": file_digests, "runtime": _runtime_digest(rt),
                                      "toolchain": _toolchain_version()}, sort_keys=True).encode())
    stamp_path = build_dir / _STAMP
    if stamp_path.is_file():
        try:
            stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
            exe = build_dir / stamp["binary"]
            if stamp.get("fingerprint") == fingerprint and exe.is_file() and _digest(exe.read_bytes()) == stamp["binary_blake3"]:
                return BuildResult(exe, fingerprint, False, written, time.monotonic() - started)
        except (OSError, ValueError, KeyError):
            pass
    argv = ["cargo", "build", "--release", "--offline", "--quiet", "--manifest-path", str(build_dir / "Cargo.toml")]
    rel = f"bin/{CRATE_NAME}_{fingerprint[:16]}{_EXE}"
    exe = build_dir / rel
    with _target_lock(target, timeout_s):
        res = run_sandboxed(argv, cwd=build_dir, limits=SandboxLimits(timeout_s=timeout_s, max_rss_mb=None),
                            env_extra={"CARGO_TARGET_DIR": str(target), "CARGO_INCREMENTAL": "1"})
        if not res.ok:
            tail = res.stderr.decode("utf-8", "replace")[-2000:]
            raise ToolchainError("CARGO_BUILD_FAILED", f"{res.killed_reason or res.returncode}: {tail}")
        built = target / "release" / f"{bin_name}{_EXE}"
        if not built.is_file():
            raise ToolchainError("CARGO_BUILD_FAILED", "cargo reported success but produced no binary")
        exe.parent.mkdir(parents=True, exist_ok=True)
        tmp = exe.with_name(exe.name + ".tmp")
        shutil.copy2(built, tmp)
        os.replace(tmp, exe)
    for old in exe.parent.glob(f"{CRATE_NAME}_*"):
        if old != exe:
            old.unlink(missing_ok=True)
    _atomic_write(stamp_path, json.dumps({"fingerprint": fingerprint, "binary": rel,
                                          "binary_blake3": _digest(exe.read_bytes())}, indent=1, sort_keys=True))
    return BuildResult(exe, fingerprint, True, written, time.monotonic() - started)


def run_simulator(binary: Path, request: dict, *, timeout_s: float = 600.0, max_rss_mb: int = 2048) -> dict:
    """Run a built native simulator under the OS sandbox with one JSON request."""
    res = run_sandboxed([str(binary)], stdin=json.dumps(request).encode("utf-8"), cwd=Path(binary).parent,
                        limits=SandboxLimits(timeout_s=timeout_s, max_rss_mb=max_rss_mb, cpu_s=int(timeout_s) + 5))
    if not res.ok:
        raise ToolchainError("SIMULATOR_FAILED", f"{res.killed_reason or res.returncode}: "
                             f"{res.stderr.decode('utf-8', 'replace')[-800:]}")
    return json.loads(res.stdout)
