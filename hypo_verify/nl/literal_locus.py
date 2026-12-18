"""Where does a prompt literal belong? Structured, patchable locations for `E_NUMERIC_LITERAL_LOST` (layer 2).

The old diagnostic pointed at ``root:<number>`` (a field that does not exist), so every repair patch for it was
rejected. A lost literal is instead mapped, deterministically and from the prompt text alone, to the blueprint fields
that can legitimately carry it: an empty ``value_expr`` of the symbol written just before it, the empty bounds of a
symbol it brackets (``R in [lo, hi]``), or the empty window of a trajectory functional (``t in [3, 10]``).
No constants are invented and nothing is bound unless the location is unique.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from hypo_verify.nl.contracts import IntentBlueprint

_CONTEXT = 64
_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_NUM = r"[+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?"
_BRACKET = re.compile(rf"(?P<var>[A-Za-z][A-Za-z0-9_]*)\s*(?:\\in|∈|in|from)\s*\[\s*(?P<lo>{_NUM})\s*,\s*(?P<hi>{_NUM})\s*\]")
_ASSIGN_BEFORE = re.compile(r"(?P<sym>[A-Za-z][A-Za-z0-9_]*)\s*(?:\([^)]*\))?\s*(?:=|:=|equals|of|is)\s*$")


@dataclass(frozen=True)
class LiteralBinding:
    target: str  # 'collection:id.field'
    value: str


def _bracket_around(prompt: str, start: int, end: int) -> re.Match[str] | None:
    for m in _BRACKET.finditer(prompt):
        if m.start("lo") <= start and end <= m.end("hi"):
            return m
    return None


def candidate_bindings(bp: IntentBlueprint, prompt: str, start: int, end: int) -> tuple[LiteralBinding, ...]:
    """Every empty blueprint field the literal at ``prompt[start:end]`` could fill (possibly several)."""
    literal = prompt[start:end].strip()
    out: list[LiteralBinding] = []
    sym_by_name = {s.name: s for s in bp.symbols}

    br = _bracket_around(prompt, start, end)
    if br is not None:
        var, lo, hi = br.group("var"), br.group("lo"), br.group("hi")
        sym = sym_by_name.get(var)
        if sym is not None and sym.role in ("parameter", "state") and not sym.domain_low.strip() and not sym.domain_high.strip():
            out.append(LiteralBinding(f"symbols:{var}.domain_low", lo))
            out.append(LiteralBinding(f"symbols:{var}.domain_high", hi))
        if var == bp.independent_var or sym is not None and sym.role == "independent":
            for fn in bp.functionals:
                if not fn.window_low.strip() and not fn.window_high.strip():
                    out.append(LiteralBinding(f"functionals:{fn.id}.window_low", lo))
                    out.append(LiteralBinding(f"functionals:{fn.id}.window_high", hi))
        return tuple(out)

    before = prompt[max(0, start - _CONTEXT):start]
    m = _ASSIGN_BEFORE.search(before)
    if m is not None:
        sym = sym_by_name.get(m.group("sym"))
        if sym is not None and not sym.value_expr.strip():
            out.append(LiteralBinding(f"symbols:{sym.name}.value_expr", literal))
    return tuple(out)


def unique_binding(bp: IntentBlueprint, prompt: str, start: int, end: int) -> LiteralBinding | None:
    """The single deterministic location for a literal, or None when it is absent or ambiguous."""
    cands = candidate_bindings(bp, prompt, start, end)
    targets = {c.target for c in cands}
    # a bracketed pair resolves as a unit only when it names exactly one owner
    owners = {t.rsplit(".", 1)[0] for t in targets}
    if len(owners) != 1:
        return None
    literal = prompt[start:end].strip()
    matches = [c for c in cands if _same_number(c.value, literal)]
    return matches[0] if len(matches) == 1 else None


def _same_number(a: str, b: str) -> bool:
    try:
        return float(a) == float(b)
    except ValueError:
        return a.strip() == b.strip()


def option_strings(bp: IntentBlueprint, prompt: str, start: int, end: int) -> list[str]:
    return [f"set {c.target} = {c.value}" for c in candidate_bindings(bp, prompt, start, end)]
