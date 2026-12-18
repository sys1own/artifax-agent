"""Final Verified Quantitative Research Report synthesis.

Deterministic (no LLM): every number is pulled directly from the verified
sandbox execution telemetry (``obs_<metric>`` observables published from the
blueprint ``variable_map`` plus the standard final-state telemetry), so the
report can never invent values.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple

from ..latex_normalizer import format_contract_constraint_math, normalize_report_latex
from ..schemas.research import ResearchBlueprint, SimulationResult
from .typography import math_inline, pretty_unit


_TITLE_TAIL_WORDS = frozenset({
    "and", "or", "of", "the", "a", "an", "to", "at", "in", "on", "for", "by", "with", "that", "such", "is", "are",
    "than", "then", "if", "as", "least", "most", "within", "whether", "any", "each", "every", "both", "not",
})


def concise_title(text: str, limit: int = 100) -> str:
    """A title that never ends mid-token, mid-formula or on a dangling connector word.

    Text that already fits is returned unchanged (whitespace collapsed). Longer text is cut at the last word boundary
    that leaves brackets and ``$`` balanced, trailing connectors/operators are dropped, and an ellipsis marks the cut."""
    import re
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    budget = max(8, limit - 3)
    window = clean[: budget + 1]
    cut = window.rfind(" ")
    candidates = [cut] if cut > 0 else []
    while candidates:
        head = window[: candidates[-1]].rstrip(" ,;:-+*/=<>")
        balanced = (head.count("(") == head.count(")") and head.count("[") == head.count("]")
                    and head.count("{") == head.count("}") and head.count("$") % 2 == 0)
        words = head.split(" ")
        while words and (words[-1].lower().strip(".,;:") in _TITLE_TAIL_WORDS or not re.search(r"[A-Za-z0-9)\]$]", words[-1])):
            words.pop()
        head = " ".join(words).rstrip(" ,;:-+*/=<>")
        if balanced and head:
            return head + "..."
        nxt = head.rfind(" ")
        if nxt <= 0:
            break
        window = head
        candidates = [nxt]
    return clean[:budget].rstrip(" ,;:-+*/=<>(") + "..."


def extract_observables(variable_map: Dict[str, int],
                        results: List[SimulationResult]) -> Dict[str, Dict[str, Any]]:
    """Collect ``obs_<name>`` telemetry values per verified result.

    Returns {metric_name: {"value": float, "contract_id": str, "stage": int, "status": str}}.
    Later (higher-stage) VERIFIED results win; a FALSIFIED result never
    downgrades a metric that was already VERIFIED.
    """
    if not variable_map:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for result in sorted(results, key=lambda r: (r.stage or 0)):
        if result.status != 'VERIFIED':
            continue
        for name in variable_map:
            if name.lower().endswith(('_positivity', '_nonnegative', '_nonneg', '_conservation', '_window', '_bound', '_finite', '_check')):
                continue
            key = f"obs_{name}"
            value = result.telemetry.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value):
                prev = out.get(name)
                if prev is not None and prev.get("status") == "VERIFIED" and result.status != "VERIFIED":
                    continue
                out[name] = {
                    "value": float(value),
                    "contract_id": result.contract_id,
                    "stage": result.stage or 0,
                    "status": result.status,
                }
    return out


def _fmt_value(value: float) -> str:
    if value != value or value in (float("inf"), float("-inf")):  # NaN/inf guard
        return "n/a"
    magnitude = abs(value)
    if magnitude != 0 and (magnitude >= 1e6 or magnitude < 1e-4):
        return f"{value:.6e}"
    return f"{value:.6g}"


def _stage_rows(state) -> List[str]:
    rows = []
    for h in state.blueprint.evolution_history:
        # Multi-line tracebacks / notes must never corrupt the Markdown table.
        note = (f" — {h.note[:120]}" if h.note else "")
        note = note.replace("\n", " ").replace("|", "/").replace("\r", " ")
        display_status = "INVARIANTS_HELD" if str(h.status or "").upper() == "VERIFIED" else h.status
        rows.append(f"| {h.stage} | {display_status} | `{h.bundle_hash[:16]}` |{note} |")
    return rows


def rank_literature_by_relevance(
    literature: List[Dict[str, Any]],
    *,
    prompt: str = "",
    title: str = "",
    hypothesis: str = "",
) -> List[Dict[str, Any]]:
    """Rank deduplicated literature hits by prompt/domain relevance and Stage 1 priority."""
    import re as _re
    stop = {
        "with", "from", "that", "this", "into", "over", "under", "between",
        "using", "model", "models", "system", "state", "stage", "stages",
        "verify", "verification", "simulate", "simulation", "sweep", "protocol",
        "across", "explicit", "euler", "step", "steps", "time", "initial",
        "final", "range", "values", "bound", "bounds", "finite", "nonneg",
    }
    ctx_tokens = {
        tok for tok in _re.findall(r"[a-z]{4,}", f"{prompt} {title} {hypothesis}".lower())
        if tok not in stop
    }
    off_re = _re.compile(
        r"\b(?:covid[- ]?19|sars[- ]?cov[- ]?2|burn\s+contracture|post[- ]?burn|"
        r"wound\s+healing|randomized\s+controlled\s+trial|case\s+report)\b",
        _re.I,
    )
    clinical_ctx = bool(off_re.search(prompt or "") or off_re.search(hypothesis or ""))
    scored: List[Tuple[float, int, Dict[str, Any]]] = []
    seen: set = set()
    for idx, item in enumerate(literature or []):
        if not isinstance(item, dict):
            continue
        title_s = str(item.get("title") or "untitled")
        source_s = str(item.get("source") or "?")
        url_s = str(item.get("url") or "").strip().lower().rstrip("/")
        norm_t = _re.sub(r"[^a-z0-9]+", " ", title_s.lower()).strip()
        key = ("url", url_s) if url_s else ("title", source_s, norm_t or title_s)
        if key in seen:
            continue
        seen.add(key)
        summary_s = str(item.get("summary") or "")
        t_toks = set(_re.findall(r"[a-z]{4,}", title_s.lower()))
        s_toks = set(_re.findall(r"[a-z]{4,}", summary_s.lower()))
        score = 3.0 * len(ctx_tokens & t_toks) + 1.0 * len(ctx_tokens & s_toks)
        if int(item.get("stage", 1) or 1) == 1:
            score += 4.0
        if item.get("equations"):
            score += 1.5
        if item.get("constants"):
            score += 1.0
        if not clinical_ctx and off_re.search(f"{title_s} {summary_s}"):
            score -= 8.0
        scored.append((score, -idx, item))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored]


def _literature_rows(
    literature: List[Dict[str, Any]],
    limit: int = 12,
    *,
    prompt: str = "",
    title: str = "",
    hypothesis: str = "",
) -> List[str]:
    ranked = rank_literature_by_relevance(
        literature, prompt=prompt, title=title, hypothesis=hypothesis
    )
    rows = []
    for item in ranked[:limit]:
        t = str(item.get("title") or "untitled")[:90]
        year = item.get("year") or "n/d"
        source = item.get("source") or "?"
        rows.append(f"| {source} | {t} | {year} |")
    return rows


def _fallback_variable_map(bp: ResearchBlueprint) -> Dict[str, int]:
    """Deterministic variable_map fallback without placeholder state_N slots."""
    mapping: Dict[str, int] = {}
    for contract in getattr(bp, "contracts", None) or []:
        for inv in getattr(contract, "invariants", None) or []:
            import re as _re
            text = f"{getattr(inv, 'variable_name', '')} {getattr(inv, 'assertion', '')}"
            m = _re.search(r"(?:state|initial|buf(?:\.data)?)\[(\d+)\]", text)
            vname = str(getattr(inv, "variable_name", "") or "")
            if m and vname and not _re.match(r"^state_\d+$", vname):
                mapping.setdefault(vname, int(m.group(1)))
    return dict(list(mapping.items())[:64])


def _number(value) -> str:
    return "n/a" if value is None else f"{float(value):.10g}"


def _values(table, units) -> str:
    """``x = 1.2 m, y = ...`` with each name's SI unit when the model declares one."""
    units = units or {}
    return ", ".join(f"`{k}` = {_number(v)}" + (f" {pretty_unit(units[k])}" if units.get(k) not in (None, "", "1") else "")
                     for k, v in sorted((table or {}).items())) or "n/a"


def _claim_slots(bp) -> set:
    from .reporter import obligation_slot_keys
    return obligation_slot_keys(bp)


def _endpoints(lo, hi) -> str:
    """``lo, hi`` at ten significant digits, or as many more as it takes to keep a narrow interval's two ends apart."""
    if lo is None or hi is None or float(lo) == float(hi):
        return f"{_number(lo)}, {_number(hi)}"
    for digits in range(10, 18):
        low, high = f"{float(lo):.{digits}g}", f"{float(hi):.{digits}g}"
        if low != high:
            break
    return f"{low}, {high}"


def _ranges(table) -> str:
    return ", ".join(f"`{k}` in [{_endpoints(lo, hi)}]" for k, (lo, hi) in sorted((table or {}).items())) or "n/a"


def statistical_mode(certificate) -> bool:
    """Whether the verdict rests on the finite-sample Clopper-Pearson certification rather than a deterministic proof."""
    return any(getattr(getattr(certificate, name, None), "mode", None) == "MC_CLOPPER_PEARSON"
               for name in ("positive_certificate", "falsification_certificate"))


def proof_lines(certificate, units=None) -> list:
    """What the closed (or attempted) proof object established, one block per proof mode. Empty for other routes."""
    positive = getattr(certificate, "positive_certificate", None)
    refutation = getattr(certificate, "falsification_certificate", None)
    mode = getattr(positive, "mode", None) or getattr(refutation, "mode", None)
    if mode == "MC_CLOPPER_PEARSON":
        data = positive.model_dump(mode="json") if positive is not None else dict(refutation.statistical or {})
        interval = data.get("clopper_pearson_interval") or (None, None)
        return ["**Statistical Certification (Finite-Sample Clopper-Pearson)** - a statistical statement, not a deterministic proof.",
                f"- **Claim:** `{data.get('statistical_claim')}` (threshold {_number(data.get('threshold'))})",
                f"- **Confidence level:** {_number(data.get('confidence_level'))}; common-random-number replicates: {data.get('sample_count')}",
                f"- **Observed contrast:** {_number(data.get('observed_estimate'))}",
                f"- **Exact confidence interval:** [{_number(interval[0])}, {_number(interval[1])}]"]
    if mode == "FIXED_POINT_EXHAUSTIVE_ENCLOSURE":
        lines = [f"**Proof mode:** `{mode}` - every part of the box is excluded or holds an enumerated root "
                 f"({refutation.boxes_evaluated} boxes)."]
        if not refutation.equilibria:
            lines.append("- No equilibrium exists in the box.")
        for root in refutation.equilibria:
            holds = {True: "holds", False: "is violated", None: "is undecided"}[root.get("claim_holds")]
            lines.append(f"- Root {_ranges(root.get('box'))}: {root.get('stability')} (`{root.get('method')}`), claim {holds}")
        return lines
    if mode == "FIXED_POINT_MULTIPLE_ROOTS":
        lines = [f"**Proof mode:** `{mode}` - the question asks for a unique equilibrium, and Krawczyk certifies "
                 f"{len(refutation.equilibria)} pairwise-disjoint boxes inside the state box, each holding exactly one equilibrium."]
        for index, root in enumerate(refutation.equilibria, 1):
            lines.append(f"- Equilibrium box X{index}: {_ranges(root.get('box'))} ({str(root.get('stability')).lower()}, `{root.get('method')}`)")
        lines.append("- The boxes share no point, so the equilibrium is not unique.")
        return lines
    if positive is None:
        return []
    lines = [f"**Proof mode:** `{positive.mode}` (deterministic formal certification)"
             + ("" if positive.passed else f" - not closed: `{positive.failure_reason}`")]
    if not positive.passed:
        return lines
    if positive.mode == "DUAL_MODE1_UNIVERSAL_UNSAT":
        lines += [f"- **Model consistency:** `{positive.model_consistency_status}` before refuting the negated claim",
                  f"- **Z3 tier:** `{positive.z3_tier_used}`; checker: `{positive.proof_checker}`; solver calls: {positive.solver_calls}",
                  "- **Minimal unsatisfiable core (MUS):** " + ", ".join(f"`{c}`" for c in positive.minimal_unsat_core)]
        lines += [f"  - `{name}`: {math_inline(positive.proof_constraints.get(name, ''))}" for name in positive.minimal_unsat_core]
        lines += [f"- **Proof digest:** `{positive.proof_digest}`", f"- **Domain:** {_ranges(positive.domain)}"]
    elif positive.mode == "DUAL_MODE2B_UNIVERSAL_INTERVAL":
        lines += [f"- **Certified margin lower bound over the whole domain:** {_number(positive.certified_margin_lower_bound)}",
                  f"- **Domain coverage:** {_number(100 * positive.domain_coverage) if positive.domain_coverage is not None else 'n/a'}% "
                  f"of the domain {_ranges(positive.domain)}",
                  f"- **Boxes evaluated:** {positive.boxes_evaluated}; certified sub-boxes: {positive.certified_subbox_count}"]
    elif positive.mode == "DUAL_MODE2A_EXISTENCE_WITNESS":
        lo, hi = positive.witness_margin_interval
        lines += [f"- **Witness x\\*:** {_values(positive.witness_theta, units)}",
                  f"- **Outward-rounded margin enclosure [m_lo, m_hi]:** [{_endpoints(lo, hi)}]",
                  f"- **Enclosed outputs:** {_ranges(positive.witness_enclosure)}",
                  f"- **Global-extremum enclosure:** {_ranges(positive.constant_enclosures) if positive.constant_enclosures else 'none used'}",
                  f"- **Domain:** {_ranges(positive.domain)}"]
    elif positive.mode == "FIXED_POINT_KRAWCZYK_HURWITZ":
        lines += [f"- **Equilibrium box X:** {_ranges(positive.equilibrium_box)}",
                  f"- **Krawczyk contraction norm:** {_number(positive.krawczyk_contraction_norm)}",
                  f"- **Stability:** `{positive.stability_method}`, certified margin {_number(positive.stability_margin)}",
                  "- **IFT sensitivities** $\\partial x^{*}/\\partial p$: " + ("; ".join(
                      f"`{state}`: " + ", ".join(f"`{p}` {_number(v)}" for p, v in sorted(row.items()))
                      for state, row in sorted((positive.ift_sensitivities or {}).items())) or "n/a")]
    return lines


def _has_sealed_hypothesis(state) -> bool:
    graph = getattr(state, "ihcg", None)
    return graph is not None and not graph.claimless


def render_meaningfulness_certificate(certificate, preserved=None, *, sealed_hypothesis=False) -> str:
    from .epistemic import TRUST_BOUNDARY, parse_run_certificate
    certificate = parse_run_certificate(certificate)
    if getattr(certificate, "schema_version", "") in ("computation_certificate.v1", "computation_no_claim.v1"):
        _v = getattr(certificate, "epistemic_verdict", None) or getattr(certificate, "verdict", None)
        _v_str = _v.value if hasattr(_v, "value") else str(_v)
        lines = [
            "## Computation Certificate (Compute-Only)",
            "",
            f"**Verdict:** `{_v_str}`",
            f"**BLAKE3 receipt:** `{certificate.blake3_receipt}`",
            "",
        ]
        if getattr(certificate, "quantities", ()):
            lines += ["| Quantity | Value | Interval [lo, hi] | Epsilon | Unit | Method |", "|---|---:|---|---:|---|---|"]
            for q in certificate.quantities:
                if q.method == "UNENCLOSED_KERNEL_VALUE":  # no certified bound exists; do not print a zero-width interval
                    lines.append(f"| `{q.name}` | {q.value:.6g} | unenclosed (no certified bound) | n/a | `{q.unit}` | `{q.method}` |")
                    continue
                lines.append(
                    f"| `{q.name}` | {q.value:.6g} | [{q.lo:.6g}, {q.hi:.6g}] | {q.epsilon_total:.3g} | `{q.unit}` | `{q.method}` |"
                )
        lines += ["", "**Trust Boundary (TCB):** " + "; ".join(TRUST_BOUNDARY) + "."]
        return "\n".join(lines)
    lines = ["## Epistemic Meaningfulness Certificate", "", f"**Epistemic verdict:** `{certificate.epistemic_verdict.value}`",
             f"**BLAKE3 receipt:** `{certificate.blake3_receipt}`", ""]
    if hasattr(certificate, "ihcg_anchor"):
        from .meaningfulness import meaningfulness_gates
        lines += ["| Gate | Passed |", "|---|---|"]
        lines += [f"| `{gate}` | {passed} |" for gate, passed in meaningfulness_gates(certificate).items()]
        if proof := proof_lines(certificate):
            lines += ["", *proof]
    elif sealed_hypothesis: lines += [f"Unverified: {certificate.failure_reason}. The sealed hypothesis was not evaluated to a verdict."]
    else: lines += [f"Unverified: {certificate.failure_reason}. No formal hypothesis was fabricated for this legacy run."]
    ident = getattr(certificate, "identifiability_audit", None)
    if ident is not None:
        status = getattr(ident, "status", None)
        if status == "NOT_APPLICABLE_DEDUCTIVE_CLOSURE":
            lines += ["", "**Identifiability audit:** not applicable — a deductive (Mode 1) refutation closed the claim, so "
                      "numerical sensitivity analysis was skipped (this is not a failed coupling check)."]
        elif status == "NOT_REQUIRED_FOR_REFUTATION":
            lines += ["", "**Identifiability audit:** not required — the parameters act only jointly (collinear, none dead). "
                      "The refutation is certified from the model and its box; this mechanism could not verify a claim."]
        else:
            lines += ["", f"**Identifiability audit:** coupling {'passed' if ident.coupling_passed else 'not established'}"
                      + (f"; dead parameters: {', '.join(ident.dead_parameters)}" if ident.dead_parameters else "")]
    audits = preserved or getattr(certificate, "preserved_vs_enforced", {})
    archetype = str(getattr(getattr(certificate, "ihcg_anchor", None), "archetype", "") or "")
    deductive = str(getattr(getattr(certificate, "falsification_certificate", None), "mode", "") or "").startswith("MODE1")
    if audits and archetype and archetype != "ODE_PDE":
        lines += ["", "_Purity audit of the kernel evaluations (static model: repeated algebraic evaluations, "
                  "no time-stepped trajectory; \"steps\" counts evaluations)._"]
    if audits and deductive:
        lines += ["", "_The deductive (Mode 1) proof closed the claim without a kernel trajectory: these counts are evaluations of "
                  "the preliminary kernel smoke execution that precedes the proof and do not enter the verdict._"]
    if audits:
        lines += ["", "| Stage/domain | Total | Preserved | Projected | Stabilized | Enforcement ratio |", "|---|---:|---:|---:|---:|---:|"]
        for domain, audit in sorted(audits.items()):
            lines.append(f"| {domain} | {audit.total_steps} | {audit.preserved_steps} | {audit.projected_steps} | {audit.stabilized_steps} | {audit.enforcement_ratio:.6g} |")
    ledger = getattr(certificate, "assumptions_ledger", None) or getattr(getattr(certificate, "ihcg_anchor", None), "assumptions_ledger", None) or ()
    if ledger:
        lines += ["", "### Formalization Assumptions Ledger", "", "| Kind | Symbol / Field | Value / Expression | Source | Rationale |", "|---|---|---|---|---|"]
        for item in ledger:
            kind = getattr(item, "kind", None) or (item.get("kind") if isinstance(item, dict) else "")
            sym = getattr(item, "symbol_or_field", None) or (item.get("symbol_or_field") if isinstance(item, dict) else "")
            val = str(getattr(item, "value_or_expr", None) or (item.get("value_or_expr") if isinstance(item, dict) else "")).replace("|", "/")
            src = getattr(item, "source", None) or (item.get("source") if isinstance(item, dict) else "")
            rat = str(getattr(item, "rationale", None) or (item.get("rationale") if isinstance(item, dict) else "")).replace("|", "/")
            lines.append(f"| `{kind}` | `{sym}` | `{val}` | `{src}` | {rat} |")
    lines += ["", "**Trust Boundary (TCB):** " + "; ".join(TRUST_BOUNDARY) + "."]
    lines += ["", "_Formal conclusions are conditional on the TCB. Rewrite sampling and differential/FD checks are empirical; libm bounds are assumed, and cooperative deadlines are not hard preemption. Unsupported interval operations fail closed._"]
    return "\n".join(lines)


def build_research_report(state) -> str:
    """Markdown Quantitative Research Report for a finished run (verdict-derived)."""
    import re as _re
    from .epistemic import compute_evidence_status, is_verified_epistemic_verdict

    bp: ResearchBlueprint = state.blueprint
    results: List[SimulationResult] = list(state.results)
    feasibility = bp.feasibility
    epistemic_verdict = getattr(state, "epistemic_verdict", None)
    if epistemic_verdict is None and getattr(state, "meaningfulness_certificate", None) is not None:
        epistemic_verdict = getattr(state.meaningfulness_certificate, "epistemic_verdict", None)
    is_certified = is_verified_epistemic_verdict(epistemic_verdict)
    variable_map = {
        k: v for k, v in dict(bp.variable_map or {}).items()
        if not _re.match(r"^state_\d+$", str(k))
    }
    if not variable_map:
        variable_map = _fallback_variable_map(bp)
    observables = extract_observables(variable_map, results)
    variable_map = {name: slot for name, slot in variable_map.items() if name in observables}

    lines: List[str] = []
    report_heading = (
        f"# Verified Quantitative Research Report — {bp.title}"
        if is_certified
        else f"# Quantitative Research Report (Unverified) — {bp.title}"
    )
    lines.append(report_heading)
    lines.append("")
    lines.append(f"**Blueprint:** `{bp.blueprint_id}`  ")
    lines.append(f"**Hypothesis:** {bp.falsifiable_hypothesis}")
    lines.append("")

    # 1. Executive summary & exact numerical results
    lines.append("## 1. Executive Summary & Numerical Results")
    lines.append("")
    if variable_map:
        lines.append("| Observable (units in name) | State slot | Value | Evidence Status | Source contract | Stage |")
        lines.append("|---|---:|---|---|---|---|")
        for name in sorted(variable_map):
            obs = observables.get(name)
            if obs is None:
                lines.append(f"| `{name}` | {variable_map[name]} | n/a | NOT_COMPUTED | - | - |")
            else:
                ev_status = compute_evidence_status(
                    epistemic_verdict,
                    obs["value"],
                    violated=(str(obs.get("status") or "").upper() == "FALSIFIED"),
                )
                lines.append(
                    f"| `{name}` | {variable_map[name]} | **{_fmt_value(obs['value'])}** | "
                    f"`{ev_status}` | `{obs['contract_id']}` | {obs['stage']} |")
        lines.append("")
    else:
        lines.append("_No named observables were mapped in this blueprint "
                     "(`variable_map` empty); see telemetry below._")
        lines.append("")
    invariants_held = [r for r in results if r.status == "VERIFIED"]
    if invariants_held:
        r = invariants_held[-1]
        tel_bits = ", ".join(
            f"{k}={_fmt_value(v)}" for k, v in sorted(r.telemetry.items())
            if isinstance(v, (int, float)) and math.isfinite(v)
            and (k.startswith('final_') or (k.startswith('obs_') and k[4:] in variable_map))
        )
        tel_label = "Final verified telemetry" if is_certified else "Final observed telemetry (unverified)"
        lines.append(f"**{tel_label}** ({r.contract_id}, "
                     f"{r.execution_time_ms:.1f} ms): {tel_bits or 'n/a'}")
        lines.append("")

    # 2. Feasibility & modelling regime
    lines.append("## 2. Feasibility & Modeling Regime")
    lines.append("")
    if feasibility is not None:
        lines.append(f"- **Verdict:** `{getattr(feasibility.verdict, 'value', feasibility.verdict)}`")
        lines.append(f"- **Rationale:** {feasibility.rationale}")
        if feasibility.violated_boundary:
            lines.append(f"- **Boundary:** {feasibility.violated_boundary}")
        if feasibility.reformulation:
            lines.append(f"- **Surrogate / reformulation:** {feasibility.reformulation}")
    else:
        lines.append("- No feasibility assessment recorded.")
    if getattr(bp, "contracts", None):
        lines.append("")
        lines.append("**Governing Contract Constraints:**")
        for c in bp.contracts:
            for inv in (getattr(c, "invariants", None) or []):
                math_expr = format_contract_constraint_math(inv.assertion, variable_map)
                lines.append(f"- `{c.contract_id}` / `{inv.variable_name}`: {math_expr} (`{inv.assertion}`)")
    if getattr(bp, "assumptions_ledger", None):
        lines.append("")
        lines.append("**Formalization Assumptions Ledger:**")
        lines.append("")
        lines.append("| Kind | Symbol / Field | Value / Expression | Source | Rationale |")
        lines.append("|---|---|---|---|---|")
        for item in bp.assumptions_ledger:
            kind = getattr(item, "kind", None) or (item.get("kind") if isinstance(item, dict) else "")
            sym = getattr(item, "symbol_or_field", None) or (item.get("symbol_or_field") if isinstance(item, dict) else "")
            val = str(getattr(item, "value_or_expr", None) or (item.get("value_or_expr") if isinstance(item, dict) else "")).replace("|", "/")
            src = getattr(item, "source", None) or (item.get("source") if isinstance(item, dict) else "")
            rat = str(getattr(item, "rationale", None) or (item.get("rationale") if isinstance(item, dict) else "")).replace("|", "/")
            lines.append(f"| `{kind}` | `{sym}` | `{val}` | `{src}` | {rat} |")
    lines.append("")

    # 3. Literature & governing equations used
    lines.append("## 3. Literature Retrieved")
    lines.append("")
    rows = _literature_rows(
        state.literature,
        prompt=getattr(bp, "research_prompt", "") or "",
        title=getattr(bp, "title", "") or "",
        hypothesis=getattr(bp, "falsifiable_hypothesis", "") or "",
    )
    if rows:
        lines.append("| Source | Title | Year |")
        lines.append("|---|---|---|")
        lines.extend(rows)
    else:
        lines.append("_No literature hits retrieved (offline cache or no hits)._")
    lines.append("")
    lines.append("Governing equations are those implemented in the "
                 + ("verified " if is_certified else "")
                 + "unified module (`unified_module_code`) and evaluated by the "
                 + "contracts below.")
    lines.append("")

    # 4. Computational verification & invariant audit
    lines.append("## 4. Computational Execution & Invariant Audit")
    lines.append("")
    lines.append(f"- **Run status:** `{state.status}` "
                 f"({len(state.blueprint.verified_layers)} stage(s) with invariants held of "
                 f"{bp.target_research_stages})")
    lines.append(f"- **Checkpoint:** `{state.checkpoint_path or 'n/a'}`")
    stage_rows = _stage_rows(state)
    if stage_rows:
        lines.append("")
        lines.append("| Stage | Status | Bundle hash | Note |")
        lines.append("|---|---|---|---|")
        lines.extend(stage_rows)
    lines.append("")
    if results:
        lines.append("| Contract | Nominal-point kernel status | Time (ms) | Telemetry (final) |")
        lines.append("|---|---|---|---|")
        for r in results[-6:]:
            tel = ", ".join(
                f"{k}={_fmt_value(v)}" for k, v in sorted(r.telemetry.items())
                if isinstance(v, (int, float)) and k.startswith(("final_", "obs_")) and k not in _claim_slots(bp)
            ) or "n/a"
            row_status = "INVARIANTS_HELD" if str(r.status or "").upper() == "VERIFIED" else r.status
            lines.append(f"| `{r.contract_id}` | {row_status} | "
                         f"{r.execution_time_ms:.1f} | {tel[:220]} |")
        lines.append("")
    lines.append("---")
    lines.append("_Generated deterministically from "
                 + ("certified " if is_certified else "sandbox ")
                 + "telemetry; no values are extrapolated._")
    certificate = getattr(state, "meaningfulness_certificate", None)
    if certificate is not None: lines += ["", render_meaningfulness_certificate(certificate, getattr(state, "preserved_vs_enforced", {}),
                                                                     sealed_hypothesis=_has_sealed_hypothesis(state))]
    return normalize_report_latex("\n".join(lines))
