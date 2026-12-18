"""Command line entry point: ``hypo-verify vault``.

The web console (``serve``) and the provider-backed one-shot ``run`` were dropped together with ``server.py`` in the
artifax-agent distribution; the embedded seam ``hypo_verify.api.embedded`` replaces them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_CONFIGURED = 3
EXIT_NOT_VERIFIED = 4


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hypo-verify", description="Physics and technology hypothesis falsifier/verifier")
    parser.add_argument("--workspace", default=None, help="workspace directory (default: ./workspace or HYPO_WORKSPACE_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    vault = sub.add_parser("vault", help="inspect the Research Vault")
    vsub = vault.add_subparsers(dest="vault_command", required=True)
    vsub.add_parser("list", help="list archived runs")
    show = vsub.add_parser("show", help="print one run's report")
    show.add_argument("run_id")
    verify = vsub.add_parser("verify", help="verify a run's manifest and certificate receipt")
    verify.add_argument("run_id")
    export = vsub.add_parser("export", help="write a leak-scanned zip of one run")
    export.add_argument("run_id")
    export.add_argument("--out", default=None, help="output path (default: <run_id>.hypo-research.zip)")
    return parser


def _cmd_vault(args: argparse.Namespace) -> int:
    from .config import resolve_project_workspace
    from .research.vault import ResearchVaultManager, VaultIntegrityError, admit_vault_run, verify_vault_manifest

    workspace = resolve_project_workspace(args.workspace)
    vault = ResearchVaultManager(workspace)
    if args.vault_command == "list":
        for run in vault.list_runs():
            print(f"{run.get('run_id', '?'):<40} {run.get('epistemic_verdict') or run.get('status') or '?'}")
        return EXIT_OK
    if args.vault_command == "show":
        detail = vault.get_run(args.run_id)
        if detail is None:
            print(f"error: run not found: {args.run_id}", file=sys.stderr)
            return EXIT_USAGE
        print(detail.get("report_md") or "(no report archived)")
        return EXIT_OK
    if args.vault_command == "verify":
        directory = vault.run_dir(args.run_id)
        try:
            verify_vault_manifest(directory)
            admission = admit_vault_run(workspace, args.run_id)
        except VaultIntegrityError as exc:
            print(f"INTEGRITY ERROR [{exc.code}]: {exc.message}", file=sys.stderr)
            return EXIT_NOT_VERIFIED
        except ValueError as exc:
            print(f"manifest ok; not admissible as evidence: {getattr(exc, 'code', exc)}")
            return EXIT_NOT_VERIFIED
        print(f"manifest ok; certificate ok; role={admission.role}")
        return EXIT_OK
    if args.vault_command == "export":
        from .research.zip_export import ExportBlockedError, write_scanned_zip

        directory = vault.run_dir(args.run_id)
        if not directory.is_dir():
            print(f"error: run not found: {args.run_id}", file=sys.stderr)
            return EXIT_USAGE
        members = {f"{directory.name}/{p.relative_to(directory).as_posix()}": p for p in sorted(directory.rglob("*")) if p.is_file()}
        out = Path(args.out) if args.out else Path(f"{directory.name}.hypo-research.zip")
        try:
            write_scanned_zip(members, out, workspace_root=workspace)
        except ExportBlockedError as exc:
            print(f"export blocked [{exc.code}]: {exc.message}", file=sys.stderr)
            return EXIT_NOT_VERIFIED
        print(f"wrote {out}")
        return EXIT_OK
    return EXIT_USAGE


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    handler = {"vault": _cmd_vault}[args.command]
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
