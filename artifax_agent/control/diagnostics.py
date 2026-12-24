"""Ranked multi-diagnostic card and telemetry hygiene (Layer 4, zero LLM, pure).

One rejection can carry several root errors; showing only the first (or the loudest downstream cascade) hides the root that
the repair must fix first. `rank_diagnostics` orders distinct errors by causality (syntax/operator -> unit/dimension ->
unbound symbol -> domain/singularity -> downstream cascade) and keeps up to three. The text helpers guarantee what the
progress log needs: word-boundary truncation, expressions in inline code, `.value` for enums (Python 3.11+ `Enum.__str__`),
one code prefix, escaped Markdown emphasis, and no raw `state[i]` slot indices.
"""
from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

__all__ = ["complete_sentences", "Diagnostic", "classify", "rank_diagnostics", "truncate_words", "inline_code", "enum_text", "prefix_code",
           "escape_markdown", "scrub_state_indices", "render_card", "MAX_ROOTS"]

MAX_ROOTS = 3
_ORDER = (  # (rank, name, keywords) in causality order
    (0, "syntax", ("UNSUPPORTED_SYNTAX", "UNSUPPORTED_OPERATOR", "UNSUPPORTED", "SYNTAX", "PARSE", "UNKNOWN_FUNCTION")),
    (1, "unit", ("UNIT", "DIMENSION", "SI_OR_SEMANTIC", "MISMATCH")),
    (2, "unbound", ("UNBOUND", "UNDEFINED", "UNKNOWN_SYMBOL", "NOT_DECLARED")),
    (3, "domain", ("DOMAIN", "SINGULAR", "POLE", "DENOMINATOR", "UNBOUNDED", "DIVISION")),
)
_CASCADE_RANK = 4


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str = ""
    expression: str = ""


def classify(d: Diagnostic) -> tuple[int, str]:
    key = f"{d.code} {d.message}".upper()
    for rank, name, words in _ORDER:
        if any(w in key for w in words):
            return rank, name
    return _CASCADE_RANK, "cascade"


def rank_diagnostics(items: Iterable[Diagnostic | str | tuple[str, str]], limit: int = MAX_ROOTS) -> list[Diagnostic]:
    """Up to `limit` DISTINCT diagnostics (by code + expression), root causes first; stable within a rank."""
    norm: list[Diagnostic] = []
    for it in items:
        if isinstance(it, Diagnostic):
            norm.append(it)
        elif isinstance(it, tuple):
            norm.append(Diagnostic(str(it[0]), str(it[1]) if len(it) > 1 else "", str(it[2]) if len(it) > 2 else ""))
        else:
            m = re.match(r"\s*([A-Z][A-Z0-9_]{3,})\s*:\s*(.*)", str(it), flags=re.S)
            norm.append(Diagnostic(m.group(1), m.group(2)) if m else Diagnostic("", str(it)))
    seen: set[tuple[str, str, str]] = set()
    ranked: list[tuple[int, int, Diagnostic]] = []
    for i, d in enumerate(norm):
        k = (d.code, d.expression, "" if d.code else d.message)
        if k in seen:
            continue
        seen.add(k)
        ranked.append((classify(d)[0], i, d))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [d for _, _, d in ranked[:limit]]


def truncate_words(text: str, limit: int, ellipsis: str = "…") -> str:
    """Clip to at most `limit` characters (ellipsis included) on a word boundary; a single over-long token is hard-cut."""
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    room = max(limit - len(ellipsis), 0)
    cut = t[:room]
    if t[room:room + 1] not in ("", " "):  # the cut fell inside a word: drop its stub, unless that empties the text
        head = cut.rsplit(" ", 1)[0] if " " in cut else ""
        cut = head or cut
    return cut.rstrip(" ,;:-") + ellipsis


def complete_sentences(text: str, limit: int) -> str:
    """Clip to at most `limit` characters, ending on a sentence (or "; " clause) boundary when one is far enough in;
    otherwise on a word boundary with an ellipsis. Never a clipped half-word."""
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    ends = [m.end() for m in re.finditer(r"[.!?;](?=\s)", t[:limit])]
    if ends and ends[-1] > limit // 3:
        return t[:ends[-1]].rstrip(";").rstrip(".") + "."
    return truncate_words(t, limit)


def inline_code(expression: str) -> str:
    s = " ".join(str(expression or "").split())
    if not s:
        return ""
    fence = "``" if "`" in s else "`"
    return f"{fence}{s}{fence}"


def enum_text(x: Any) -> str:
    """`Verdict.CERTIFIED` -> `CERTIFIED` (an f-string of a str-mixin Enum prints `Class.MEMBER` on Python >= 3.11)."""
    return str(x.value) if isinstance(x, enum.Enum) else str(x)


def prefix_code(code: str, message: str) -> str:
    """`CODE: message` with the code stated exactly once (`CODE: CODE: m` and a repeated bare `CODE m` collapse)."""
    c, m = enum_text(code).strip(), str(message or "").strip()
    while c and re.match(rf"{re.escape(c)}\s*:?\s", m + " ") and m.upper().startswith(c.upper()):
        m = m[len(c):].lstrip(" :").strip()
    return f"{c}: {m}" if c and m else (c or m)


_MD_SPAN = re.compile(r"(`[^`]*`)")


def escape_markdown(text: str) -> str:
    """Escape `*` and `_` outside inline-code spans so identifiers like `T_max` and products like `a*b` never turn into
    emphasis; code spans are left verbatim."""
    parts = _MD_SPAN.split(str(text or ""))
    return "".join(p if i % 2 else re.sub(r"([*_])", r"\\\1", p) for i, p in enumerate(parts))


_STATE_IDX = re.compile(r"\bstate\[(\d+)\]")


def scrub_state_indices(text: str, names: Sequence[str] | None = None) -> str:
    """Replace raw `state[i]` slot indices by the state's own name when known, else by a neutral phrase."""
    def sub(m: re.Match[str]) -> str:
        i = int(m.group(1))
        return names[i] if names and 0 <= i < len(names) else "a state variable"
    return _STATE_IDX.sub(sub, str(text or ""))


def render_card(items: Iterable[Diagnostic | str | tuple[str, str]], *, limit: int = MAX_ROOTS, max_chars: int = 600,
                state_names: Sequence[str] | None = None) -> str:
    """The ranked repair/log card: one numbered line per root error, expression in inline code, whole card word-clipped."""
    roots = rank_diagnostics(items, limit)
    lines = []
    for n, d in enumerate(roots, 1):
        body = scrub_state_indices(prefix_code(d.code, d.message), state_names)
        code = enum_text(d.code).strip()
        if code and body.startswith(code):
            head, tail = inline_code(code), escape_markdown(body[len(code):])
        else:
            head, tail = "", escape_markdown(body)
        line = f"{n}. {head}{tail}" + (f" — {inline_code(d.expression)}" if d.expression else "")
        lines.append(line)
    each = max(max_chars // max(len(lines), 1), 40)
    return "\n".join(_clip_line(l, each) for l in lines)


def _clip_line(line: str, limit: int) -> str:
    """Word-boundary clip that never leaves an unbalanced inline-code span."""
    out = truncate_words(line, limit)
    if out.count("`") % 2:
        out = out.rstrip("…").rstrip() + "`…"
    return out
