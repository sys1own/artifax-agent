"""Deterministic zero-LLM SHBT context router (Layer 2).

Selects only the minimal relevant SHBT constants, laws, and no-go invariants for the active task/cycle
and enforces a hard <= 900-token budget slice inside `StatelessCycleBrief` (total brief <= 6,000 tokens).
Also supports zero-LLM Mode B instantiation of `ShbtLawEntry.mode_b_target_form_template`.
"""
from __future__ import annotations

import copy
import re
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

    generic_signature_tokens = {
        "classical", "infeasibility", "deficit", "violation", "constraint", "ceiling", "limit", "floor",
        "conflict", "exceeded", "sub", "thermal", "energy", "power",
    }
    haystack_tokens = set(re.findall(r"[a-z0-9]+", haystack))

    def signature_tokens(text: str) -> list[str]:
        return [t for t in re.findall(r"[a-z0-9]+", text.lower())
                if len(t) >= 4 and t not in generic_signature_tokens]

    scored: list[tuple[int, str, Any]] = []
    for rule in pack.index:
        score = 0
        for kw in rule.keywords:
            if kw.lower() in haystack:
                score += 2
        for sig in rule.infeasibility_signatures:
            if sig.lower() in haystack:
                score += 4
                continue
            specific = signature_tokens(sig)
            if specific and all(t in haystack_tokens for t in specific):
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

    def metric_tokens(name: str) -> tuple[str, ...]:
        return tuple(re.findall(r"[a-z0-9]+", name.lower()))

    conflict_metrics = {
        metric_tokens(m.group(1))
        for m in re.finditer(r"(?:^|\s)(?:law|definition):[^\s.]+\.([A-Za-z_][A-Za-z0-9_]*)", infeasibility_reason)
    }

    def port_metric_affinity(port_name: str) -> bool:
        port = metric_tokens(port_name)
        return bool(port) and any(
            port == metric or (len(metric) > 1 and port[:len(metric)] == metric)
            for metric in conflict_metrics
        )

    def law_relevance(law: ShbtLawEntry) -> tuple[int, int, str]:
        output_hits = sum(1 for pt in law.ports if pt.role == "output_port" and port_metric_affinity(pt.name))
        input_hits = sum(1 for pt in law.ports if pt.role == "input_port" and port_metric_affinity(pt.name))
        searchable = " ".join(
            [law.law_id, law.description, law.domain, law.regime_tier, str((law.mode_b_target_form_template or {}).get("scientific_domain") or "")]
            + [pt.name for pt in law.ports]
            + [str(x) for x in ((law.mode_b_target_form_template or {}).get("formulas") or ())]
        ).lower()
        overlap = sum(1 for tok in set(re.findall(r"[a-z0-9]+", searchable)) if len(tok) >= 4 and tok in haystack_tokens)
        return (20 * output_hits + 8 * input_hits, overlap, law.law_id)

    nogo_by_id = {n.invariant_id: n for n in pack.no_go_invariants}
    constants = tuple(pack.constants[s] for s in const_syms[:12])
    selected_laws = [pack.laws[lid] for lid in law_ids if lid in pack.laws]
    selected_laws.sort(key=lambda law: (-law_relevance(law)[0], -law_relevance(law)[1], law.law_id))
    laws = tuple(selected_laws[:6])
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
        for idx, law in enumerate(laws):
            if idx < 3:
                tpl = law.mode_b_target_form_template or {}
                searched = "; ".join(
                    f"{it.get('name')}[{it.get('unit')}]=({it.get('low')},{it.get('high')})"
                    for it in (tpl.get("searched") or ())[:8])
                params = "; ".join(
                    f"{it.get('name')}[{it.get('unit')}]={it.get('value')}"
                    for it in (tpl.get("parameters") or ())[:8])
                formulas = "; ".join(
                    f"{it.get('name')}[{it.get('unit')}]={it.get('expr')}"
                    for it in (tpl.get("formulas") or ())[:8])
                conds = "; ".join(
                    f"{it.get('lhs')}{it.get('op')}{it.get('rhs')}"
                    for it in (tpl.get("conditions") or ())[:6])
                ports = "; ".join(f"{pt.name}[{pt.unit_expr}]" for pt in law.ports[:8])
                lines.append(
                    f"- {law.law_id} [{law.regime_tier}] claim_unit={tpl.get('claim_unit')}; "
                    f"ports: {ports}; searched: {searched}; parameters: {params}; formulas: {formulas}; "
                    f"conditions: {conds}. Use shbt_law_id={law.law_id}; narrow only inside these searched boxes.")
            else:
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
            continue  # a long exact-binding line must not hide shorter law ids/no-go gates that still fit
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
