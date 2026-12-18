"""Unique random-draw streams for every call site of a compiled model (`nl`, layer 2).

The native evaluator and the kernels key a draw by ``(replicate, stream id)``. A call written without an explicit stream
id (`rand_normal01()`, `Binomial(n, p)` lowered to `rand_binomial(n, p)`) defaults to stream 0, so EVERY such site in a model
used the same stream: two independent random variables came out perfectly coupled (`P(X > Y)` of two independent
Bernoulli(1/2) draws was exactly 0). This pass gives each unstreamed call site its own deterministic stream id, in equation
order, skipping ids the author wrote explicitly (explicitly repeated ids stay coupled on purpose: common random numbers).

One draw SITE is one stream; a symbol that is read twice is still one draw. Pure and idempotent: a text whose sites all carry
an explicit stream is returned unchanged.
"""
from __future__ import annotations

import re
from typing import Sequence

#: Random primitives and how many arguments they take WITHOUT a stream id.
_ARITY_WITHOUT_STREAM = {"rand_uniform01": 0, "rand_normal01": 0, "rand_exponential1": 0, "rand_binomial": 2}
_CALL = re.compile(r"(?<![A-Za-z0-9_.])(rand_uniform01|rand_normal01|rand_exponential1|rand_binomial)\s*\(")
_INT = re.compile(r"^\s*(\d+)\s*$")


def _split_top_level(args: str) -> list[str]:
    parts: list[str] = []
    depth, start = 0, 0
    for i, ch in enumerate(args):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(args[start:i])
            start = i + 1
    tail = args[start:]
    if parts or tail.strip():
        parts.append(tail)
    return parts


def _sites(text: str) -> list[tuple[str, int, int, list[str]]]:
    """``(name, open_paren, close_paren, args)`` of every random call, in source order (nested calls included)."""
    out = []
    for m in _CALL.finditer(text):
        open_i = m.end() - 1
        depth = 0
        for j in range(open_i, len(text)):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    out.append((m.group(1), open_i, j, _split_top_level(text[open_i + 1:j])))
                    break
    return out


def assign_draw_streams(texts: Sequence[str]) -> list[str]:
    """Rewrite ``texts`` so every random call site carries an explicit, model-unique stream id."""
    explicit: set[int] = set()
    for text in texts:
        for name, _o, _c, args in _sites(text):
            if len(args) == _ARITY_WITHOUT_STREAM[name] + 1:
                m = _INT.match(args[-1])
                if m:
                    explicit.add(int(m.group(1)))
    counter = 0

    def next_id() -> int:
        nonlocal counter
        counter += 1
        while counter in explicit:
            counter += 1
        return counter

    out: list[str] = []
    for text in texts:
        edits: list[tuple[int, str]] = []
        for name, _open_i, close_i, args in _sites(text):
            if len(args) == _ARITY_WITHOUT_STREAM[name]:
                sep = ", " if args else ""
                edits.append((close_i, f"{sep}{next_id()}"))
        for pos, insert in sorted(edits, reverse=True):
            text = text[:pos] + insert + text[pos:]
        out.append(text)
    return out
