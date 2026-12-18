"""Deterministic hygiene for planner briefs (`nl`, layer 2; pure, no LLM, no I/O).

A brief is compiled literally: every numeral has to appear in the model and every comparator-plus-number sentence needs a
bound claim. These rules are mechanical, so code enforces them instead of prose in the planner prompt:

1. Literature retrieval queries are words only (a numeral in a query is read as a model input).
2. The claim lives in one sentence of the Verification Protocol. Another sentence that only restates its comparison is
   removed. Anything that cannot be removed safely (a second, different claim; a restatement inside a definition) is
   reported as a conflict so the planner can be asked once to fix it.
3. Advisory briefs carry no replicate-count or confidence-level directive: the engine sets its own schedule.

Only text is removed, never rewritten or added, and only from a brief (a `Target:` line with `##` sections). A user's own
prompt is never touched.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from hypo_verify.ir.capabilities import get_manifest
from hypo_verify.ir.provenance import _CLAIM, scan_quantitative_clauses

_TARGET_LINE = re.compile(r"(?im)^\W*target\s*:\s*`?([A-Z][A-Z_]+)`?")
_HEADING = re.compile(r"(?m)^##\s+.*$")
# Sentence boundaries, kept as separate pieces so the text re-joins exactly.
_BOUNDARY = re.compile(r"((?<=[.!?;])[ \t]+|\n+)")
_CONFIG = re.compile(r"(?i)\b(?:toleranc|confidence|alpha|step size|steps?\b|replicat|sample|seed|grid)")
_DEFINITION = re.compile(r"(?<![<>!=])=(?!=)")
_INTERVAL = re.compile(r"(?:\bin\b|\\in|∈)\s*\$?\[")
_DIRECTIVE = re.compile(
    r"(?i)\b\d[\d,]*(?:\s*\^\s*\d+)?\s*(?:replicates?|samples|monte[- ]carlo (?:samples|runs|trials|draws|iterations)|"
    r"simulated trials)\b|\b\d+(?:\.\d+)?\s*%\s*(?:confidence|CI\b)|\bconfidence (?:level|interval)\b[^.;\n]*\d|"
    r"\b(?:use|run|perform|simulate)\b[^.;\n]{0,40}\b\d[\d,]*\s*(?:trials|runs|iterations)\b")


@dataclass(frozen=True)
class BriefLint:
    text: str
    findings: tuple[str, ...] = ()
    #: Problems only the planner can fix (at most one targeted re-ask).
    conflicts: tuple[str, ...] = ()


def is_brief(text: str) -> bool:
    return bool(_TARGET_LINE.search(text or "")) and bool(_HEADING.search(text or ""))


def _sections(text: str) -> list[tuple[str, str]]:
    """`(heading line, body)` pairs; the text before the first heading has heading ''."""
    marks = list(_HEADING.finditer(text))
    out = [("", text[: marks[0].start()] if marks else text)]
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(0), text[m.end():end]))
    return out


def _claim_values(sentence: str) -> frozenset[Decimal]:
    """The numbers a sentence compares against (empty when it states no testable clause)."""
    values: set[Decimal] = set()
    for clause in scan_quantitative_clauses(sentence):
        if _CLAIM.search(clause.quote) is None:
            continue
        try:
            values.add(Decimal(clause.number_text))
        except InvalidOperation:
            continue
    return frozenset(values)


def _words_only(body: str) -> tuple[str, int]:
    """Retrieval queries without numerals or math symbols; a line with no word left is dropped."""
    out: list[str] = []
    changed = 0
    for line in body.split("\n"):
        bullet = re.match(r"^\s*(?:[-*]\s+)?", line).group(0)  # type: ignore[union-attr]
        rest = line[len(bullet):]
        kept = [w for w in rest.split() if not re.search(r"[\d=<>≤≥^$\\]", w)]
        if len(kept) == len(rest.split()):
            out.append(line)
            continue
        changed += 1
        if any(re.search(r"[A-Za-z]{2}", w) for w in kept):
            out.append(bullet + " ".join(kept))
    return "\n".join(out), changed


def _drop(pieces: list[str], index: int) -> None:
    """Remove the sentence at `index` together with the separator that follows it when that is only spacing."""
    pieces[index] = ""
    if index + 1 < len(pieces) and not pieces[index + 1].startswith("\n"):
        pieces[index + 1] = ""


def lint_brief(text: str, target_id: str | None = None) -> BriefLint:
    """Return the brief with mechanical problems removed, plus what was done and what needs the planner."""
    if not is_brief(text):
        return BriefLint(text)
    match = _TARGET_LINE.search(text)
    target_id = target_id or (match.group(1) if match else None)
    advisory = get_manifest().advisory_target(target_id) is not None
    findings: list[str] = []
    conflicts: list[str] = []
    sections = [[head, _BOUNDARY.split(body), body] for head, body in _sections(text)]

    canonical: frozenset[Decimal] = frozenset()
    canonical_at: tuple[int, int] | None = None
    for i, (head, pieces, _) in enumerate(sections):
        if "verification" not in str(head).lower():
            continue
        for j in range(0, len(pieces), 2):
            values = _claim_values(pieces[j])
            if values and not _CONFIG.search(pieces[j]):
                canonical, canonical_at = values, (i, j)
                break

    for i, section in enumerate(sections):
        head, pieces, body = str(section[0]).lower(), section[1], section[2]
        if "literature" in head or "retrieval" in head:
            cleaned, n = _words_only(body)
            if n:
                section[1] = [cleaned]
                findings.append(f"retrieval_numerals_removed:{n}")
            continue
        for j in range(0, len(pieces), 2):
            sentence = pieces[j]
            if not sentence or (i, j) == canonical_at:
                continue
            values = _claim_values(sentence)
            if advisory and _DIRECTIVE.search(sentence) and not values and "binomial" not in sentence.lower():
                _drop(pieces, j)
                findings.append("run_directive_removed")
                continue
            if not values or canonical_at is None or _CONFIG.search(sentence) or _INTERVAL.search(sentence):
                continue
            if values <= canonical:
                if _DEFINITION.search(sentence):
                    if "P(" in sentence:
                        conflicts.append(f"the claim's comparison is restated inside a definition: {sentence.strip()[:160]!r}")
                    continue
                _drop(pieces, j)
                findings.append("restated_claim_removed")
            elif "verification" in head:
                conflicts.append(f"a second comparison in the Verification Protocol: {sentence.strip()[:160]!r}")

    if not findings:
        return BriefLint(text, (), tuple(conflicts))
    out = "".join(str(head) + "".join(pieces) if head else "".join(pieces) for head, pieces, _ in sections)
    return BriefLint(out, tuple(findings), tuple(conflicts))


def render_reask(conflicts: tuple[str, ...]) -> str:
    lines = "\n".join(f"- {c}" for c in conflicts[:4])
    return (f"Your previous brief cannot be compiled:\n{lines}\nState the claim's comparison in exactly one sentence of the "
            "Verification Protocol and nowhere else. Answer again with the same strict JSON.")


__all__ = ["BriefLint", "is_brief", "lint_brief", "render_reask"]
