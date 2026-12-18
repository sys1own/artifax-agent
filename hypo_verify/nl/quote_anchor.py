"""Deterministic re-anchoring of a paraphrased ``source_quote`` onto the exact prompt text it quotes.

Stage 2 is told to copy quotes character for character, but a prompt typeset in LaTeX (``$d(P_{\\text{out}} - P_{\\text{in}})/dT > 0$``,
``$T \\in [300, 550]\\ \\text{K}$``) is routinely quoted in its rendered form (``d(P_out - P_in)/dT > 0``, ``T ∈ [300, 550] K``) and with ``...``
for elided text. Rejecting those quotes as "not verbatim" sends the whole blueprint into repair for a notation difference.

``reanchor_quote`` finds the quote in the prompt after both sides are reduced to the same notation-free character stream
(LaTeX commands to their Unicode glyph; text wrappers, braces, dollars, whitespace, subscript underscores and the caret of a
star removed) and returns the *exact
substring of the prompt* that matched. The result is always a verbatim prompt substring, so the Claim Lock invariants
(the quote contains the claim wording and every threshold number) are still checked against real prompt text; a quote whose
words or numbers are not in the prompt is never matched.
"""
from __future__ import annotations

import re
import unicodedata

_WRAPPERS = re.compile(r"\\(?:text|mathrm|mathit|mathbf|operatorname|textrm|textit|left|right|displaystyle|,|;|!|:|quad|qquad)\b|\\[,;:! ]")
_GLYPHS = {
    r"\in": "∈", r"\ge": "≥", r"\geq": "≥", r"\le": "≤", r"\leq": "≤", r"\ne": "≠", r"\neq": "≠", r"\cdot": "·", r"\times": "×",
    r"\pm": "±", r"\approx": "≈", r"\to": "→", r"\infty": "∞",
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ", r"\epsilon": "ε", r"\varepsilon": "ε", r"\eta": "η",
    r"\theta": "θ", r"\kappa": "κ", r"\lambda": "λ", r"\mu": "μ", r"\nu": "ν", r"\pi": "π", r"\rho": "ρ", r"\sigma": "σ",
    r"\tau": "τ", r"\phi": "φ", r"\varphi": "φ", r"\chi": "χ", r"\psi": "ψ", r"\omega": "ω",
    r"\Delta": "Δ", r"\Omega": "Ω", r"\Sigma": "Σ", r"\Phi": "Φ", r"\Gamma": "Γ", r"\Lambda": "Λ", r"\Theta": "Θ",
}
_GLYPH_RE = re.compile("|".join(sorted((re.escape(k) + r"(?![A-Za-z])" for k in _GLYPHS), key=len, reverse=True)))
_DROP = set(" \t\r\n$\\{}~")
_STAR = re.compile(r"[{\s]*\*")  # the caret of an equilibrium star: ``x_1^*`` is routinely rendered ``x1*``
_ELLIPSIS_RE = re.compile(r"\.{3,}|…")
_MAX_SPAN = 900


def _canon_with_map(text: str) -> tuple[str, list[int]]:
    """Notation-free stream of ``text`` plus, for every kept character, its index in ``text``."""
    text = unicodedata.normalize("NFC", text)
    kept: list[str] = []
    index: list[int] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            glyph = _GLYPH_RE.match(text, i)
            if glyph:
                kept.append(_GLYPHS[glyph.group(0)])
                index.append(i)
                i = glyph.end()
                continue
            wrapper = _WRAPPERS.match(text, i)
            if wrapper:
                i = wrapper.end()
                continue
            i += 1  # \exp, \sin, ... lose only the backslash
            continue
        if ch in _DROP or ch.isspace() or ch == "_" or (ch == "^" and _STAR.match(text, i + 1)):
            i += 1
            continue
        if i + 1 < n and text[i : i + 2] in (">=", "<=", "!="):
            two = text[i : i + 2]
            kept.append("≥" if two == ">=" else ("≤" if two == "<=" else "≠"))
            index.append(i)
            i += 2
            continue
        kept.append(ch)
        index.append(i)
        i += 1
    return "".join(kept), index


def canonical(text: str) -> str:
    return _canon_with_map(text)[0]


def reanchor_quote(prompt: str, quote: str) -> str | None:
    """Exact prompt substring that ``quote`` denotes, or ``None`` when the quote is not in the prompt (modulo notation)."""
    prompt = unicodedata.normalize("NFC", prompt or "")
    quote = unicodedata.normalize("NFC", quote or "").strip()
    if not quote:
        return None
    if quote in prompt:
        return quote
    canon_prompt, pmap = _canon_with_map(prompt)
    fragments = [f for f in (canonical(part) for part in _ELLIPSIS_RE.split(quote)) if f]
    if not fragments:
        return None
    start_at = 0
    first_start = last_end = -1
    for frag in fragments:
        pos = canon_prompt.find(frag, start_at)
        if pos < 0:
            return None
        if first_start < 0:
            first_start = pos
        last_end = pos + len(frag) - 1
        start_at = pos + len(frag)
    if len(fragments) == 1 and canon_prompt.count(fragments[0]) > 1:
        # an ambiguous short quote would anchor on the wrong occurrence: refuse rather than guess
        first = canon_prompt.find(fragments[0])
        if canon_prompt.find(fragments[0], first + 1) >= 0 and len(fragments[0]) < 12:
            return None
    lo, hi = pmap[first_start], pmap[last_end] + 1
    # swallow a closing brace / dollar that belongs to a token the span ends inside (``P_{\text{out}}`` ends at its ``}``)
    while hi < len(prompt) and prompt[hi] in "}$" and prompt[lo:hi].count("{") > prompt[lo:hi].count("}"):
        hi += 1
    span = prompt[lo:hi]
    return span if 0 < len(span) <= _MAX_SPAN else None
