"""PROGRESS_LOG.md writer (Layer 5, zero LLM): one fixed Markdown section per cycle, appended and fsync'd."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping

from ..schemas.errors import clip_text

__all__ = ["append_cycle", "render_cycle", "HEADER"]

HEADER = ("# PROGRESS_LOG\n\nAppend-only, machine-written record of every closed-loop cycle. Every value below is "
          "copied from the run's SQLite state, the Falsum Vault receipts and the billing ledger; nothing is written "
          "by a language model.\n")


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.6g}"
    if isinstance(v, Mapping):
        return ", ".join(f"{k} = {_fmt(x)}" for k, x in v.items()) or "none"
    return str(v)


def _render_note(note: Any) -> str:
    text = clip_text(str(note))
    if text.count("`") % 2:          # an unpaired backtick (a verifier's `name') would open a code span that never closes
        text = text.replace("`", "'")
    parts = re.split(r"(`[^`]*`)", text)
    for index in range(0, len(parts), 2):
        def wrap(match: re.Match[str]) -> str:
            token = match.group()
            core = token.lstrip("([{'\"")
            leading = token[:len(token) - len(core)]
            trimmed = core.rstrip(".,;:)]}'\"")
            trailing = core[len(trimmed):]
            if any(ch in token for ch in "'\"`"):
                return token
            return f"{leading}`{trimmed}`{trailing}" if any(ch in trimmed for ch in "*_^") else token

        parts[index] = re.sub(r"\S+", wrap, parts[index])
    return "".join(parts)


def render_cycle(rec: Mapping[str, Any], *, spend: Mapping[str, float], remaining: Mapping[str, float]) -> str:
    p = rec.get("proposal") or {}
    c = rec.get("consistency") or {}
    lines = [f"\n## Cycle {rec['cycle_id']} ({rec['started_utc']})", "",
             f"- Top bottleneck: {rec.get('top_bottleneck') or 'none'} (phase {rec.get('phase') or 'n/a'})"]
    if p.get("bottleneck") and p.get("bottleneck") != rec.get("top_bottleneck"):
        lines.append(f"- Bottleneck addressed this cycle: {p.get('bottleneck')}")
    if rec.get("epistemic_scope") == "CONDITIONAL_SHBT_MODEL":
        lines.append(f"- Epistemic scope: `CONDITIONAL_SHBT_MODEL` (SHBT pack 0x18 "
                     f"`{(rec.get('shbt_pack_blake3') or 'none')[:16]}`)")
    if p:
        lines.append(f"- Hypothesis: {p.get('mode')} {p.get('intent')} {p.get('target_id')} -> component "
                     f"`{p.get('component')}` (subsystem {p.get('subsystem')}, addresses {p.get('bottleneck')})")
    else:
        lines.append("- Hypothesis: none")
    if rec.get("falsum_verdict"):
        lines.append(f"- Falsum verdict: {rec['falsum_verdict']}, vault run `{rec.get('vault_run_id')}`, manifest "
                     f"BLAKE3 `{(rec.get('vault_manifest') or '')[:16]}`")
    if c:
        lines.append(f"- Consistency gate: L1 {'pass' if c.get('l1') else 'fail'}, L2 {c.get('l2')}, "
                     f"L3 {'pass' if c.get('l3') else 'fail'}, L4 {_fmt(c.get('l4'))}; code {c.get('code') or 'none'}; "
                     f"differential max rel err {_fmt(c.get('parity'))}; audit `{(c.get('audit') or '')[:16]}`")
        if c.get("bias_shifts"):
            lines.append(f"- Regression bias shifts: {_fmt(c['bias_shifts'])}; delta hypervolume {_fmt(c.get('delta_hv'))}")
    lines.append(f"- Outcome: {rec.get('outcome') or 'n/a'}"
                 + (f", snapshot `{rec['committed_digest'][:16]}`" if rec.get("committed_digest") else ""))
    lines.append(f"- Best certified objectives: {_fmt(rec.get('best_objectives'))}; hypervolume "
                 f"{_fmt(rec.get('hypervolume'))} (delta {_fmt(rec.get('hv_delta'))})")
    for n in rec.get("notes") or ():
        lines.append(f"- Note: {_render_note(n)}")
    lines.append(f"- Cycle spend: {int(spend.get('in', 0))} input tokens, {int(spend.get('out', 0))} output tokens, "
                 f"${spend.get('usd', 0.0):.6f}")
    lines.append("- Remaining budget: " + ", ".join(f"{k} {_fmt(v)}" for k, v in remaining.items()))
    return "\n".join(lines) + "\n"


def append_cycle(path: Path, text: str) -> None:
    path = Path(path)
    new = not path.is_file()
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write(HEADER)
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
