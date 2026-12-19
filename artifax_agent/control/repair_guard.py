"""Transactional monotonic repair guard and Call-1 reasoning recovery (Layer 4, zero LLM, pure).

A multi-attempt Call-2 repair loop feeds each rejection back to the translator. A retry can make things WORSE (2 errors
become 6); feeding the worse diagnostic forward, or reporting it as the final failure, discards the better candidate.
`RepairGuard` scores every failed attempt deterministically and keeps the best one: `observe` says whether the attempt
improved, `feedback` is what the next prompt must carry (the best attempt's, i.e. a rollback when the last one regressed).

`classify_call1` separates two failures that look alike downstream: a reasoning model that spent its whole budget in
`reasoning_content` and returned an EMPTY `content` (`CALL1_EMPTY_REASONING`, a Call-1 problem, recoverable by one bounded
retry) from a Call-2 output that is not JSON (`CALL2_PARSE_FAILED`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

__all__ = ["CALL1_EMPTY_REASONING", "CALL2_PARSE_FAILED", "RepairAttempt", "RepairGuard", "score_error_text",
           "classify_call1", "is_call2_parse_failure", "recover_empty_reasoning", "COMPACT_RETRY_DIRECTIVE"]

CALL1_EMPTY_REASONING = "CALL1_EMPTY_REASONING"
CALL2_PARSE_FAILED = "CALL2_PARSE_FAILED"
PARSE_FAILURE_SCORE = 1000   # no usable object at all: worse than any structured list of errors
COMPACT_RETRY_DIRECTIVE = ("\n\nYour previous reply contained no final answer (the output budget was spent while thinking). "
                           "Answer now, concisely: state the final explicit law with every parameter value and SI unit, "
                           "and the single claim. No preamble.")

_CODE = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]{2,}\b")
# severity weights: a syntax/operator or unit error blocks everything downstream of it
_SEVERITY = (("UNSUPPORTED", 5), ("SYNTAX", 5), ("PARSE", 5), ("UNIT", 4), ("DIMENSION", 4), ("MISMATCH", 4),
             ("UNBOUND", 3), ("UNDEFINED", 3), ("DOMAIN", 2), ("POLE", 2))


def score_error_text(text: str) -> int:
    """Deterministic badness of a rejection text: 0 for none, `PARSE_FAILURE_SCORE` for no JSON; otherwise the sum of the
    severity weights of the distinct error items (verifier codes, else `;`-/line-separated clauses)."""
    t = (text or "").strip()
    if not t:
        return 0
    low = t.lower()
    if low.startswith("no json") or "no json object" in low:
        return PARSE_FAILURE_SCORE
    codes = set(_CODE.findall(t))
    items = sorted(codes) if codes else [c for c in re.split(r"[;\n]+", t) if c.strip()]
    total = 0
    for it in items:
        up = it.upper()
        total += max([w for k, w in _SEVERITY if k in up] or [1])
    return total


@dataclass(frozen=True)
class RepairAttempt:
    index: int
    score: int
    error: str
    candidate: Any = None
    context: str = ""        # extra feedback that travels with the error (e.g. the draft's symbol/unit inventory)


@dataclass
class RepairGuard:
    attempts: list[RepairAttempt] = field(default_factory=list)
    rollbacks: int = 0
    best: RepairAttempt | None = None

    def observe(self, error: str, *, candidate: Any = None, context: str = "") -> bool:
        """Record a FAILED attempt. True when it is the best so far (an equal score counts: the newer text is as good and
        fresher); False means it regressed and `feedback` rolls back to the best attempt."""
        att = RepairAttempt(len(self.attempts) + 1, score_error_text(error), error, candidate, context)
        self.attempts.append(att)
        if self.best is None or att.score <= self.best.score:
            self.best = att
            return True
        self.rollbacks += 1
        return False

    @property
    def regressed(self) -> bool:
        return bool(self.attempts) and self.best is not None and self.attempts[-1] is not self.best

    def feedback(self) -> tuple[str, str]:
        """(error, context) the NEXT attempt's prompt carries: always the best attempt's."""
        return (self.best.error, self.best.context) if self.best else ("", "")


def classify_call1(content: str | None, *, output_tokens: int = 0, reasoning_tokens: int = 0,
                   finish_reason: str | None = None) -> str | None:
    """`CALL1_EMPTY_REASONING` when a Call-1 reply has no content although tokens were spent (reasoning exhausted the budget
    or the reply was cut), else None."""
    if (content or "").strip():
        return None
    if output_tokens > 0 or reasoning_tokens > 0 or finish_reason == "length":
        return CALL1_EMPTY_REASONING
    return None


def is_call2_parse_failure(error: str | None) -> bool:
    low = (error or "").lower()
    return "no json" in low or ("json" in low and any(k in low for k in ("parse", "decode", "expect", "invalid")))


def recover_empty_reasoning(brief: str, call: Callable[[str], tuple[str, int]], *, emit: Callable[[str, dict], None] | None = None,
                            step: str = "") -> str:
    """Run `call(brief) -> (text, output_tokens)`; on an empty text with spent tokens log `CALL1_EMPTY_REASONING` and retry
    ONCE with the compact directive. Returns the recovered text, or "" if the retry is empty too (the caller then fails with
    the Call-1 code, not a Call-2 parse failure)."""
    text, spent = call(brief)
    if (text or "").strip():
        return text
    if classify_call1(text, output_tokens=spent) is None:
        return ""
    if emit:
        emit(CALL1_EMPTY_REASONING, {"step": step, "output_tokens": spent, "action": "bounded_compact_retry"})
    text2, _ = call(brief + COMPACT_RETRY_DIRECTIVE)
    return text2 if (text2 or "").strip() else ""
