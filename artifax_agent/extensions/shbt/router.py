"""Deterministic zero-LLM SHBT context router (Layer 2).

Selects only the minimal relevant SHBT constants, laws, and no-go invariants for the active task/cycle
and enforces a hard <= 900-token budget slice inside `StatelessCycleBrief` (total brief <= 6,000 tokens).
Also supports zero-LLM Mode B instantiation of `ShbtLawEntry.mode_b_target_form_template`.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ...schemas.shbt_pack import ShbtConstantEntry, ShbtLawEntry, ShbtNoGoInvariant
from .loader import ShbtPack

__all__ = ["MAX_SHBT_BRIEF_TOKENS", "RoutedShbtSlice", "route_shbt_context", "instantiate_mode_b_form"]

MAX_SHBT_BRIEF_TOKENS = 900


def _est_tokens(text: str) -> int:
    return len(text) // 3 + 1


@dataclass(frozen=True)
class RoutedShbtSlice:
    domains: tuple[str, ...]
    constants: tuple[ShbtConstantEntry, ...]
    laws: tuple[ShbtLawEntry, ...]
    no_go_invariants: tuple[ShbtNoGoInvariant, ...]
    summary_text: str
    token_estimate: int
    pack_blake3: str


def route_shbt_context(
    pack: ShbtPack,
    *,
    goal_text: str,
    physical_regime: str,
    subsystems: Sequence[str] = (),
    bottleneck_text: str = "",
    infeasibility_reason: str = "",
    max_tokens: int = MAX_SHBT_BRIEF_TOKENS,
) -> RoutedShbtSlice:
    """Deterministically route only the minimal relevant SHBT slice within `max_tokens`."""
    haystack = " ".join([goal_text, physical_regime, " ".join(subsystems), bottleneck_text, infeasibility_reason]).lower()

    scored: list[tuple[int, str, Any]] = []
    for rule in pack.index:
        score = 0
        for kw in rule.keywords:
            if kw.lower() in haystack:
                score += 2
        for sig in rule.infeasibility_signatures:
            if sig.lower() in haystack:
                score += 4
        if score > 0:
            scored.append((score, rule.domain, rule))

    scored.sort(key=lambda t: (-t[0], t[1]))
    chosen_rules = [r for _, _, r in scored[:3]]
    if not chosen_rules:
        chosen_rules = [r for r in pack.index if r.domain == "foundations_uiipm"] or list(pack.index[:1])

    domains = tuple(r.domain for r in chosen_rules)
    const_syms: list[str] = []
    law_ids: list[str] = []
    nogo_ids: list[str] = []
    for r in chosen_rules:
        for s in r.constant_symbols:
            if s not in const_syms and s in pack.constants:
                const_syms.append(s)
        for lid in r.law_ids:
            if lid not in law_ids and lid in pack.laws:
                law_ids.append(lid)
        for nid in r.no_go_ids:
            if nid not in nogo_ids:
                nogo_ids.append(nid)

    nogo_by_id = {n.invariant_id: n for n in pack.no_go_invariants}
    constants = tuple(pack.constants[s] for s in const_syms[:12])
    laws = tuple(pack.laws[lid] for lid in law_ids[:6])
    nogos = tuple(nogo_by_id[nid] for nid in nogo_ids[:6] if nid in nogo_by_id)

    lines = [
        f"SHBT Conditional Extension Pack (shbt_pack.v1, 0x18 {pack.pack_blake3[:16]}, scope CONDITIONAL_SHBT_MODEL):",
        "Routed domains: " + ", ".join(domains),
    ]
    if constants:
        lines.append(
            "SHBT constants: "
            + "; ".join(f"{c.symbol}={c.value_f64:.8g} {c.unit_expr}" for c in constants)
        )
    if laws:
        lines.append("SHBT Mode-B laws:")
        for law in laws:
            lines.append(f"- {law.law_id} [{law.regime_tier}]: {law.description[:140]}")
    if nogos:
        lines.append(
            "Active SHBT No-Go gates: "
            + "; ".join(f"{n.invariant_id} ({n.predicate_expr} {n.comparator} {n.threshold:.6g})" for n in nogos)
        )

    # Hard cap enforcement <= max_tokens
    out_lines: list[str] = []
    for line in lines:
        cand = "\n".join(out_lines + [line])
        if _est_tokens(cand) > max_tokens:
            break
        out_lines.append(line)
    summary = "\n".join(out_lines)
    return RoutedShbtSlice(
        domains=domains,
        constants=constants,
        laws=laws,
        no_go_invariants=nogos,
        summary_text=summary,
        token_estimate=_est_tokens(summary),
        pack_blake3=pack.pack_blake3,
    )


def instantiate_mode_b_form(
    law: ShbtLawEntry,
    *,
    domain_overrides: Mapping[str, tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Deterministically instantiate a Falsum Mode B target form from a sealed ShbtLawEntry (0 LLM tokens)."""
    form = copy.deepcopy(law.mode_b_target_form_template)
    if domain_overrides:
        for item in form.get("searched") or ():
            name = item.get("name")
            if name in domain_overrides:
                lo, hi = domain_overrides[name]
                item["low"] = repr(float(lo))
                item["high"] = repr(float(hi))
        searched = form.get("searched") or ()
        conds = form.get("conditions") or ()
        form["source_quote"] = (
            "For every "
            + ", ".join(f"{s['name']} in [{s['low']}, {s['high']}]" for s in searched)
            + ", "
            + " and ".join(f"{c['lhs']} {c['op']} {c['rhs']}" for c in conds)
        )
    return form
