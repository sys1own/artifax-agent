"""Comprehensive Quantitative Research Report generation.

Deterministic (no LLM): every number is pulled directly from the verified
sandbox execution telemetry (``obs_<metric>`` observables published from the
blueprint ``variable_map`` plus the standard final-state telemetry), the
feasibility assessment, the literature ingest and the accretion history, so
the report can never invent values.
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

from ..schemas.research import ResearchBlueprint, SimulationResult
from .report import _fmt_value, concise_title, extract_observables
from .typography import math_inline, metric_label, pretty_unit

# Multi-character suffixes are checked first (longest match), case-insensitively.
# Single-letter SI suffixes are strictly case-sensitive so biological/state
# symbols like `sim_epi_S` (Susceptible) or `M_atm` never map to seconds/meters.
UNIT_SUFFIX_MAP = [
    ("_mw_m2", "MW/m²"),
    ("_mj_m2", "MJ/m²"),
    ("_w_m2", "W/m²"),
    ("_j_m2", "J/m²"),
    ("_kg_m3", "kg/m³"),
    ("_mol_m3_s", "mol/(m³·s)"),
    ("_mol_m3", "mol/m³"),
    ("_gtc_yr", "GtC/yr"),
    ("_j_per_bit", "J/bit"),
    ("_j_per_k", "J/K"),
    ("_m_s2", "m/s²"),
    ("_m_s", "m/s"),
    ("_ms", "m/s"),
    ("_km_s", "km/s"),
    ("_dimensionless", "dimensionless"),
    ("_bytes", "bytes"),
    ("_bits", "bits"),
    ("_nats", "nats"),
    ("_morgan", "Morgan"),
    ("_gtc", "GtC"),
    ("_pgc", "PgC"),
    ("_ppm", "ppm"),
    ("_ge", "g_E"),
    ("_km", "km"),
    ("_kg", "kg"),
    ("_kw", "kW"),
    ("_mw", "MW"),
    ("_ev", "eV"),
    ("_pa", "Pa"),
    ("_hz", "Hz"),
    ("_deg", "deg"),
    ("_rad", "rad"),
]

_SINGLE_LETTER_UNIT_SUFFIXES: Tuple[Tuple[str, str], ...] = (
    ("_m", "m"),
    ("_s", "s"),
    ("_W", "W"),
    ("_K", "K"),
    ("_J", "J"),
    ("_V", "V"),
    ("_g", "g_E"),
)


def _deduplicate_observables(observables: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Collapse case-insensitive and unit-suffixed aliases to one canonical row."""
    if not observables:
        return {}
    multi_stem_re = re.compile(r"_(?:kw|mw|pa|hz|ev|dimensionless|bytes|km|kg|deg|rad)$", re.I)
    single_stem_re = re.compile(r"_(?:W|K|J|V|s|m)$")
    groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for name, obs in observables.items():
        stem = single_stem_re.sub("", multi_stem_re.sub("", name)).lower()
        groups.setdefault(stem, []).append((name, obs))
    out: Dict[str, Dict[str, Any]] = {}
    for stem, items in groups.items():
        if len(items) == 1:
            out[items[0][0]] = items[0][1]
            continue
        # Prefer non-zero verified value, then unit-suffixed canonical name.
        best_name, best_obs = max(
            items,
            key=lambda kv: (
                1 if abs(float(kv[1].get("value") or 0.0)) > 0.0 else 0,
                1 if _unit_for(kv[0]) != "—" else 0,
                1 if kv[0] != kv[0].upper() else 0,
                len(kv[0]),
            ),
        )
        out[best_name] = best_obs
    return out


def _unit_for(name: str, blueprint: Optional[ResearchBlueprint] = None) -> str:
    stem_no_sym = re.sub(r"_[a-zA-Z]$", "", name.lower())
    if blueprint is not None:
        ev = getattr(blueprint, "structured_evidence", None)
        ev_params = ev.get("parameters") if isinstance(ev, dict) else getattr(ev, "parameters", None)
        if isinstance(ev_params, dict):
            key_low = name.lower()
            p = ev_params.get(name) or ev_params.get(key_low) or ev_params.get(stem_no_sym)
            if p is not None:
                u = (p.get("si_unit") or p.get("raw_unit")) if isinstance(p, dict) else (getattr(p, "si_unit", "") or getattr(p, "raw_unit", ""))
                return str(u) if u else "—"
    lowered = name.lower()
    for suffix, unit in UNIT_SUFFIX_MAP:
        if lowered.endswith(suffix):
            return unit
    _NON_TIME_S_WORDS = ("coefficient", "factor", "ratio", "index", "entropy", "susceptible", "selection", "score", "fraction", "state")
    for suffix, unit in _SINGLE_LETTER_UNIT_SUFFIXES:
        if name.endswith(suffix):
            if suffix == "_s" and any(w in lowered for w in _NON_TIME_S_WORDS):
                return "—"
            return unit
    return "—"


def _symbol_for(name: str) -> str:
    # peak_deceleration_g -> a_max is unknowable deterministically; use the
    # metric name itself as the symbol (honest, no invention).
    return name


def _nice_metric(name: str) -> str:
    return metric_label(name)


def _enum_value(value: Any) -> str:
    """``OPTIMAL_DIRECT`` for ``FeasibilityVerdict.OPTIMAL_DIRECT`` (and plain strings unchanged)."""
    return str(getattr(value, "value", value))


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _bracket_edges(lo: float, hi: float) -> str:
    """Both edges with just enough significant digits to tell them apart (a 1e-6 bracket must not print as [403.513, 403.513])."""
    for digits in range(6, 18):
        a, b = f"{lo:.{digits}g}", f"{hi:.{digits}g}"
        if a != b or lo == hi:
            return f"{a}, {b}"
    return f"{lo!r}, {hi!r}"


def _is_stepping_key(key: str) -> bool:
    """Telemetry that only describes a time-stepped trajectory (step size, step counts, per-step purity bookkeeping)."""
    return key in {"dt", "steps"} or (key.startswith("purity_") and key.endswith("_steps")) or key == "purity_enforcement_ratio"


def _num(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    return _fmt_value(float(value))


_STATE_REF = re.compile(r"\b(?:state|initial_state|initial)\[(\d+)\]")
_LOWERED_RATIONAL = re.compile(r"\((\d+)\.0 / (\d+)\.0\)")


def fold_rationals(text: str) -> str:
    """Show a lowered ``(21.0 / 20.0)`` as the decimal ``1.05``, for display only. A ratio without a finite decimal
    expansion stays as it is."""
    def decimal(match: "re.Match[str]") -> str:
        numerator, denominator = int(match[1]), int(match[2])
        if denominator:
            value = Fraction(numerator, denominator)
            digits = f"{float(value):.15g}"
            if Fraction(digits) == value:
                return digits
        return match[0]

    folded = _LOWERED_RATIONAL.sub(decimal, str(text))
    return re.sub(r"(?<![A-Za-z0-9_])\((\d+(?:\.\d+)?)\)", r"\1", folded) if folded != str(text) else folded


def obligation_slot_keys(bp: Any) -> set:
    """Telemetry names of the kernel's bookkeeping slots for claims: they are not physical quantities."""
    evidence = bp.ihcg_evidence if isinstance(getattr(bp, "ihcg_evidence", None), dict) else {}
    obligations = (evidence.get("evidence") or {}).get("obligations") or []
    return {f"obs_{ob.get('id')}" for ob in obligations if isinstance(ob, dict)}


def _sealed_equations(bp: Any) -> Dict[str, Dict[str, Any]]:
    evidence = bp.ihcg_evidence if isinstance(getattr(bp, "ihcg_evidence", None), dict) else {}
    equations = (evidence.get("evidence") or {}).get("equations") or {}
    return {str(k): v for k, v in equations.items() if isinstance(v, dict)}


def _equation_lines(ctx: "_ReportContext") -> List[str]:
    """The sealed governing equations, in the form each one has in the model."""
    out = []
    for name, equation in _sealed_equations(ctx.bp).items():
        text, kind, state = str(equation.get("expression") or ""), str(equation.get("kind") or ""), equation.get("state_symbol")
        if kind == "ODE_RHS":
            out.append(f"`d({state})/dt = {text}`")
        elif kind == "FIXED_POINT_RESIDUAL":
            out.append(f"`0 = {text}` (balance of `{state}`)")
        elif kind == "FIXED_POINT_MAP":
            out.append(f"`{state} = {text}` (fixed-point map)")
        elif kind.startswith("TRAJECTORY_"):
            out.append(f"`{name}` = {_reduction_words(ctx, equation)}")
        else:
            out.append(f"`{name} = {text}`")
    return out


def _reduction_words(ctx: "_ReportContext", equation: Dict[str, Any]) -> str:
    """"maximum of `x` over t in [0, 20]": the operator and window of a trajectory functional."""
    kind = str(equation.get("kind") or "").removeprefix("TRAJECTORY_")
    of = f"|{equation.get('state_symbol')}|" if equation.get("fold") == "abs" else str(equation.get("state_symbol"))
    word = {"MAX": "maximum", "MIN": "minimum", "FINAL": "final value", "PERIOD": "period"}.get(kind, kind.lower())
    window = equation.get("window")
    if kind == "FINAL":
        horizon = max((c.dt * c.steps for c in ctx.bp.contracts), default=0.0)
        return f"{word} of `{of}` (at t = {horizon:g})"
    if window:
        return f"{word} of `{of}` over t in [{float(window[0]):g}, {float(window[1]):g}]"
    horizon = max((c.dt * c.steps for c in ctx.bp.contracts), default=0.0)
    return f"{word} of `{of}` over t in [0, {horizon:g}]"


def _question_property(ctx: "_ReportContext") -> str:
    """What the hypothesis line alone does not say: uniqueness, stability, or the window and operator of a functional."""
    from .equilibria import asks_uniqueness

    prompt = getattr(ctx.bp, "research_prompt", "") or ""
    equations = _sealed_equations(ctx.bp)
    parts = [f"`{name}` = {_reduction_words(ctx, e)}" for name, e in equations.items()
             if str(e.get("kind") or "").startswith("TRAJECTORY_")]
    if any(str(e.get("kind") or "").startswith("FIXED_POINT_") for e in equations.values()):
        words = ["unique"] if asks_uniqueness(prompt) else []
        if re.search(r"(?i)asymptotically\s+stable", prompt):
            words.append("locally asymptotically stable")
        elif re.search(r"(?i)\bstable\b|\bstability\b", prompt):
            words.append("stable")
        if words:
            parts.append(f"asked of a {', '.join(words)} equilibrium")
    return "; ".join(parts)


def _plain_markdown(text: str) -> str:
    """Escape raw ``^`` and ``_`` in prose so they are not read as markup; code spans and ``$`` math are left alone."""
    pieces = re.split(r"(`[^`]*`|\$[^$]*\$)", str(text or ""))
    return "".join(piece if index % 2 else re.sub(r"(?<!\\)([_^])", r"\\\1", piece) for index, piece in enumerate(pieces))


def display_names(report: str, sci_ir: Optional[Dict[str, Any]]) -> str:
    """Show each quantity under the user's own name where the compiler had to rename it (a reserved word such as ``d``)."""
    from ..ir.schema import reserved_alias

    for entry in (sci_ir or {}).get("symbols") or []:
        name, shown = str(entry.get("name") or ""), str(entry.get("display_symbol") or "")
        if not shown or shown == name or reserved_alias(shown) != name:
            continue
        stem, _, suffix = name.partition("_")
        forms = [name, name.replace("_", "\\_")] + ([f"{stem}_{{{suffix}}}"] if suffix else [])
        pattern = r"(?<![A-Za-z0-9\\])(?:(?<=obs_)|(?<!_))(?:" + "|".join(map(re.escape, forms)) + r")(?![A-Za-z0-9_])"
        report = re.sub(pattern, lambda _: shown, report)
    return report


#: why a boundary question stays open, in words; neither says that no transition exists
_BOUNDARY_REASONS = {
    "OPPOSING_CERTIFIED_WITNESSES_REQUIRED":
        "The two ends of the searched interval could not be certified on opposite sides of the requirement, so no single "
        "boundary is certified. This does not show that there is no transition inside the interval.",
    "BOUNDARY_UNIQUENESS_UNPROVEN":
        "A change of side was located, but the requirement could not be proven to keep one side everywhere below it and the "
        "other everywhere above it, so it is not certified as the only boundary.",
}


def _claims_as_asked(bp: Any) -> List[str]:
    """The user's own wording of each tested claim, which keeps the window, operator and "unique" / "stable" that the
    lowered predicate does not show."""
    evidence = bp.ihcg_evidence if isinstance(getattr(bp, "ihcg_evidence", None), dict) else {}
    quotes = [str((ob.get("provenance") or {}).get("quote") or "").strip()
              for ob in (evidence.get("evidence") or {}).get("obligations") or []
              if isinstance(ob, dict) and ob.get("obligation_class") == "HYPOTHESIS_TARGET"]
    return list(dict.fromkeys(q for q in quotes if q))


_STATE_ROLES = frozenset({"state", "dynamic state"})
_CLOCK_ROLES = frozenset({"independent var", "clock"})
_DERIVED_ROLES = frozenset({"derived observable", "derived"})


def _symbol_line(row: Dict[str, str]) -> str:
    return (f"`{row['name']}` {row['value']}" + ("" if row["unit"] == "n/a" else f" {row['unit']}")
            + (f", initial value {row['initial']}" if row.get("initial") else ""))


class _ReportContext:
    """Everything the report needs that is not a simulation result, resolved once and deterministically."""

    def __init__(self, bp: ResearchBlueprint, certificate: Any, sci_ir: Optional[Dict[str, Any]], results: List[Any],
                 status: str) -> None:
        self.bp = bp
        self.cert = certificate
        self.results = results
        self.status = status
        self.slot_names: Dict[int, str] = {int(i): str(n) for n, i in (bp.variable_map or {}).items()}
        self.sym_meta: Dict[str, Dict[str, Any]] = {}
        archetype = _get(_get(certificate, "ihcg_anchor"), "archetype")
        for entry in (sci_ir or {}).get("symbols") or []:
            dim = entry.get("dimension") or {}
            self.sym_meta[str(entry.get("name"))] = {
                "role": str(entry.get("role") or ""), "unit": str(dim.get("unit_label") or "1"),
                "domain": entry.get("domain"), "default": entry.get("initial_or_default")}
        evidence = bp.ihcg_evidence if isinstance(bp.ihcg_evidence, dict) else {}
        self.domain: Dict[str, Any] = dict(evidence.get("domain") or {})
        self.archetype = str((sci_ir or {}).get("archetype") or archetype or evidence.get("archetype") or "")
        self.temporal = self.archetype == "ODE_PDE"
        falsification = _get(certificate, "falsification_certificate")
        self.mode = str(_get(falsification, "mode") or "")
        self.falsification = falsification
        self.engines = self._engines()
        self.symbols = self._symbol_rows()

    @classmethod
    def build(cls, bp, *, certificate=None, sci_ir=None, results=None, status="") -> "_ReportContext":
        return cls(bp, certificate, sci_ir, list(results or []), status)

    def readable(self, expression: str) -> str:
        """Replace opaque ``state[i]`` slot references with the symbol names of the sealed ``variable_map``."""
        return fold_rationals(_STATE_REF.sub(lambda m: self.slot_names.get(int(m.group(1)), m.group(0)), str(expression)))

    def _engines(self) -> List[str]:
        engines: List[str] = []
        verdict = str(_get(self.cert, "epistemic_verdict") or "")
        if self.mode.startswith("MODE1"):
            tier = str(_get(self.cert, "z3_tier_used") or "QF_NRA").lower()
            engines.append(f"z3_{tier}")
        elif self.mode.startswith("MODE2"):
            engines.append("native_rust")
        elif "BOUNDARY" in verdict or "DISCOVERY" in verdict:
            engines.append("native_rust")
        if self.results:
            engines.append("isolated_python")
        return engines

    def _symbol_rows(self) -> List[Dict[str, str]]:
        rows: List[Dict[str, str]] = []
        initial: List[float] = []
        for contract in self.bp.contracts:
            initial = list(contract.initial_state or [])
            break
        evidence = self.bp.ihcg_evidence if isinstance(self.bp.ihcg_evidence, dict) else {}
        slot_roles = {str(sl.get("symbol")): str(sl.get("role") or "")
                      for sl in (evidence.get("evidence") or {}).get("slots") or []}
        for name, slot in sorted((self.bp.variable_map or {}).items(), key=lambda kv: int(kv[1])):
            if re.match(r"^state_\d+$", str(name)):
                continue
            meta = self.sym_meta.get(name, {})
            bounds = self.domain.get(name)
            if bounds is None and isinstance(meta.get("domain"), dict):
                bounds = [meta["domain"].get("lo"), meta["domain"].get("hi")]
            value = initial[int(slot)] if int(slot) < len(initial) else meta.get("default")
            if "DERIVED" in str(meta.get("role") or "").upper() or str(name) in self._derived_names():
                shown = "derived (defined by the sealed equations)"
            elif isinstance(bounds, (list, tuple)) and len(bounds) == 2 and None not in bounds:
                lo, hi = float(bounds[0]), float(bounds[1])
                shown = f"{_num(lo)}" if lo == hi else f"in [{_num(lo)}, {_num(hi)}]"
                if lo == hi:
                    shown = f"= {shown}"
            elif value is not None:
                shown = f"= {_num(float(value))}"
            else:
                shown = "derived"
            role = meta.get("role") or slot_roles.get(str(name)) or ("PARAMETER" if bounds is not None else "DERIVED")
            unit = f"[{pretty_unit(meta['unit'])}]" if meta.get("unit") else "n/a"
            row = {"name": str(name), "role": role.lower().replace("_", " "), "unit": unit, "value": shown}
            if self.temporal and row["role"] in _STATE_ROLES and value is not None:
                row["initial"] = _num(float(value))
            rows.append(row)
        return rows

    def residual_states(self) -> set:
        """Unknowns whose kernel slot holds the value of their balance equation, not of the unknown itself."""
        return {str(e.get("state_symbol")) for e in _sealed_equations(self.bp).values()
                if e.get("kind") == "FIXED_POINT_RESIDUAL"}

    def shows_telemetry(self, key: str) -> bool:
        """Whether a telemetry entry describes something real for this model."""
        if key in obligation_slot_keys(self.bp):
            return False
        if not self.temporal and self.archetype and key in ("energy_drift", "max_abs_change"):
            return False  # nothing is stepped in time, so nothing drifts
        if self.temporal and key.removeprefix("obs_") in {r["name"] for r in self.symbols if r["role"] in _CLOCK_ROLES}:
            return False  # the clock is not an observation
        residual = self.residual_states()
        if residual and (key.startswith("final_") or key.removeprefix("obs_") in residual):
            return False
        return True

    def _derived_names(self) -> set:
        evidence = self.bp.ihcg_evidence if isinstance(self.bp.ihcg_evidence, dict) else {}
        slots = (evidence.get("evidence") or {}).get("slots") or []
        return {str(sl.get("symbol")) for sl in slots if str(sl.get("role") or "").upper() == "DERIVED_OBSERVABLE"}

    def parameter_lines(self, bp: ResearchBlueprint) -> List[str]:
        out = [_symbol_line(r) for r in self.symbols
               if r["role"] not in _STATE_ROLES | _CLOCK_ROLES | _DERIVED_ROLES and not r["value"].startswith("derived")]
        if not self.symbols:
            for contract in bp.contracts:
                if contract.initial_state:
                    out.append(f"`{contract.contract_id}` initial_state = "
                               f"[{', '.join(_fmt_value(float(v)) for v in contract.initial_state[:12])}"
                               f"{', …' if len(contract.initial_state) > 12 else ''}] (unnamed)")
        if self.temporal:
            for contract in bp.contracts:
                out.append(f"`{contract.contract_id}` dt = {contract.dt:g} s, steps = {contract.steps}")
        return out

    def contract_scheme(self, bp: ResearchBlueprint) -> List[str]:
        parts = []
        for c in bp.contracts:
            step = f"dt={c.dt:g}, steps={c.steps}, " if self.temporal else ""
            parts.append(f"`{c.contract_id}` ({step}timeout={c.timeout_seconds:g}s, mem={c.max_memory_mb}MB)")
        return parts


def _literature_section(bp: ResearchBlueprint, search_history: List[Dict[str, Any]]) -> List[str]:
    lines: List[str] = [""]
    hits = [h for h in (search_history or []) if isinstance(h, dict)]
    if not hits:
        lines.append("_No literature hits retrieved (offline cache or no hits)._")
        lines.append("")
        return lines
    from .report import rank_literature_by_relevance
    ranked = rank_literature_by_relevance(
        hits, prompt=getattr(bp, "research_prompt", "") or "", title=getattr(bp, "title", "") or "",
        hypothesis=getattr(bp, "falsifiable_hypothesis", "") or "")
    unique: List[Dict[str, Any]] = []
    seen = set()
    for item in ranked:
        key = (str(item.get("source") or "?"), str(item.get("title") or "untitled"))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    lines.append(f"**{len(unique)} sources retrieved** (top {min(len(unique), 12)} by relevance):")
    lines.append("")
    for item in unique[:12]:
        year = item.get("year") or "n/d"
        ref = str(item.get("url") or item.get("doi") or item.get("id") or "").strip()
        tail = f" — {ref}" if ref else ""
        lines.append(f"- **{item.get('source') or '?'}** — {str(item.get('title') or 'untitled').strip()} ({year}){tail}")
    lines.append("")
    return lines


def _constraint_lines(constraints: Dict[str, str], core: List[str]) -> List[str]:
    out = []
    for key in core:
        text = str(constraints.get(key, "")).strip()
        kind, _, rest = key.partition(":")
        label = {"model": "model", "domain": "domain", "env": "environment", "h_user": "hypothesis"}.get(kind, kind)
        out.append(f"  - ({label}) {math_inline(text) if text else f'`{key}`'}")
    return out


def _verdict_summary(ctx: _ReportContext, verdict_val: str) -> List[str]:
    """Section 1 lead: what was established, straight from the certificate (no extrapolation)."""
    cert, f = ctx.cert, ctx.falsification
    verdict = str(verdict_val or "")
    if cert is None:
        return []
    out: List[str] = []
    hypothesis = math_inline(fold_rationals(ctx.bp.falsifiable_hypothesis))
    from .report import proof_lines

    units = {name: meta.get("unit") for name, meta in ctx.sym_meta.items()}
    if verdict in {"VERIFIED_DISCOVERY", "VERIFIED_FALSIFICATION"} and (
            _get(cert, "positive_certificate") is not None and verdict == "VERIFIED_DISCOVERY"
            or ctx.mode in {"FIXED_POINT_EXHAUSTIVE_ENCLOSURE", "FIXED_POINT_MULTIPLE_ROOTS", "MC_CLOPPER_PEARSON"}):
        word = "Verified discovery" if verdict == "VERIFIED_DISCOVERY" else "Falsified"
        return [f"**{word}** for {hypothesis}.", "", *proof_lines(cert, units), ""]
    if verdict == "VERIFIED_FALSIFICATION" and f is not None:
        if ctx.mode.startswith("MODE1"):
            consistency = _get(f, "model_consistency_status") or "SAT"
            out.append(f"**Falsified deductively.** The sealed model and domain are consistent (`{consistency}`), but the "
                       f"hypothesis {hypothesis} is unsatisfiable together with them: no point of the domain meets it.")
            out.append("")
            out.append(f"- **Proof method:** `{_get(f, 'proof_checker') or 'z3_quickxplain'}` "
                       f"(Z3 `{_get(cert, 'z3_tier_used') or 'QF_NRA'}`); solver calls: {_get(f, 'solver_calls')}; "
                       f"core minimal: {'yes' if _get(f, 'core_minimal') else 'no'}; "
                       f"external checker: `{_get(f, 'external_checker_status') or 'NOT_REQUESTED'}`")
            out.append(f"- **Proof digest:** `{_get(f, 'proof_digest')}`")
            core = list(_get(f, "minimal_unsat_core") or [])
            if core:
                out.append("- **Minimal unsatisfiable core** (removing any one constraint makes the rest satisfiable):")
                out.extend(_constraint_lines(dict(_get(f, "proof_constraints") or {}), core))
        elif ctx.mode.startswith("MODE2A"):
            out.append(f"**Falsified by a certified counterexample** to {hypothesis}.")
            out.append("")
            out.append(f"- **Witness:** {_theta(_get(f, 'counterexample_theta'))}")
            out.append(f"- **Signed margin at the witness:** {_num(_get(f, 'signed_margin_at_witness'))} (negative violates the claim)")
            out.append(f"- **Certified error bound ε_total:** {_num(_get(f, 'epsilon_total'))}")
        else:
            out.append(f"**Falsified by exhaustive enclosure** of {hypothesis} over the whole domain.")
            out.append("")
            out.append(f"- **Certified whole-domain upper bound of the margin:** {_num(_get(f, 'certified_sup_upper_bound'))}")
            out.append(f"- **Boxes evaluated:** {_get(f, 'boxes_evaluated')}; certified sub-boxes: {_get(f, 'certified_subbox_count')}; "
                       f"refuted volume fraction: {_num(_get(f, 'certified_refuted_volume_fraction'))}")
            out.append(f"- **ε_total:** {_num(_get(f, 'epsilon_total'))}; method: `{_get(f, 'enclosure_method')}`")
        out.append("")
    elif verdict == "VERIFIED_BOUNDARY_DISCOVERY":
        b = _get(cert, "boundary_certificate")
        if b is not None:
            valid, fals = _get(b, "valid_witness_theta") or {}, _get(b, "falsified_witness_theta") or {}
            param = _get(b, "boundary_parameter") or (next(iter(valid), ""))
            lo, hi = valid.get(param), fals.get(param)
            if lo is not None and hi is not None:
                lo, hi = sorted((float(lo), float(hi)))
                out.append(f"**Critical boundary located** for `{param}` in the certified bracket [{_bracket_edges(lo, hi)}] "
                           f"(width {_num(_get(b, 'bracket_width'))} ≤ tolerance {_num(_get(b, 'target_tolerance'))}).")
            out.append("")
            out.append(f"- **Valid-side witness:** {_theta(valid)} (margin ≥ {_num(_get(b, 'valid_margin_lower'))})")
            out.append(f"- **Falsified-side witness:** {_theta(fals)} (margin ≤ {_num(_get(b, 'falsified_margin_upper'))})")
            out.append(f"- **Separation margin:** {_num(float(_get(b, 'valid_margin_lower')) - float(_get(b, 'falsified_margin_upper')))}; "
                       f"ε_total: {_num(_get(b, 'epsilon_total'))}; evaluations: {_get(b, 'evaluations')}")
            bits = _get(cert, "domain_compression_bits")
            if bits is not None:
                out.append(f"- **Domain compression:** {_num(bits)} bits")
            out.append("")
    elif verdict == "VERIFIED_DISCOVERY":
        sig = _get(cert, "significance_audit")
        fid = _get(cert, "fidelity_audit")
        out.append(f"**Verified discovery** for {hypothesis}.")
        out.append("")
        if sig is not None:
            out.append(f"- **Significance:** `{_get(sig, 'method')}`; effect size {_num(_get(sig, 'effect_size_estimate'))} "
                       f"(relative {_num(_get(sig, 'relative_effect_size'))}); certified lower margin {_num(_get(sig, 'certified_lower_margin'))}")
            if _get(sig, "confidence_level") is not None:
                out.append(f"- **Confidence level:** {_num(_get(sig, 'confidence_level'))}"
                           + (f"; win-rate interval {_get(sig, 'win_rate_interval')}" if _get(sig, "win_rate_interval") else ""))
        if fid is not None:
            out.append(f"- **Numerical uncertainty:** ε_total {_num(_get(fid, 'epsilon_total'))}, ε_disc {_num(_get(fid, 'epsilon_disc'))}, "
                       f"GCI {_num(_get(fid, 'gci_fine_abs'))}")
        out.append("")
    elif verdict == "COMPUTED_NO_CLAIM":
        methods = {str(_get(q, "method")) for q in (_get(cert, "quantities") or ())}
        if "UNENCLOSED_KERNEL_VALUE" in methods:
            out.append("**Computed without a hypothesis**: the values below are kernel results"
                       + (" (those marked `ALGEBRAIC_INTERVAL` carry a certified enclosure; the rest are unenclosed floats)"
                          if len(methods) > 1 else " without a certified enclosure")
                       + " and carry no verdict on a claim.")
        else:
            out.append("**Computed without a hypothesis**: the values below carry certified enclosures but no verdict on a claim.")
        out.append("")
    elif verdict:
        reason = _get(cert, "failure_reason") or _get(f, "failure_reason")
        out.append("**Inconclusive.** No verdict was established" + (f" (`{reason}`)." if reason else "."))
        if explanation := _BOUNDARY_REASONS.get(str(reason)):
            out.extend(["", explanation])
        out.append("")
    return out


def _theta(theta: Any) -> str:
    if not theta:
        return "n/a"
    return ", ".join(f"`{k}` = {_num(v)}" for k, v in sorted(dict(theta).items()))


def _audit_lines(ctx: _ReportContext, results: List[Any], bp: ResearchBlueprint, status: str, is_certified: bool) -> List[str]:
    out: List[str] = []
    f = ctx.falsification
    if ctx.mode.startswith("MODE1"):
        out.append(f"- **SMT/Z3 consistency:** `{_get(f, 'model_consistency_status') or 'n/a'}` "
                   f"(model and domain are satisfiable; the hypothesis conjunction is not)")
        out.append("- **Numerical execution:** not required — the deductive proof closed the claim "
                   "with zero heals, so no kernel trajectory decides the verdict.")
        out.append("- **Identifiability / sensitivity analysis:** not applicable (deductive closure), not a failed check.")
    else:
        smt = "PASSED" if (is_certified or results) else "n/a"
        out.append(f"- **SMT/Z3 consistency:** {smt}")
        times = [r.execution_time_ms for r in results if r.execution_time_ms]
        if times:
            out.append(f"- **Kernel execution:** {len(results)} contract run(s), total kernel time {sum(times):.1f} ms, "
                       f"max single run {max(times):.1f} ms; memory budget ≤ "
                       f"{max((c.max_memory_mb for c in bp.contracts), default=0)} MB per contract.")
        else:
            out.append("- **Kernel execution:** no contract runs recorded.")
    if bp.verified_layers:
        detail = f" ({len(bp.verified_layers)} pinned layer(s))"
    elif ctx.mode.startswith("MODE1"):
        detail = " (deductively closed)"
    else:
        detail = ""
    out.append(f"- **Run status:** `{status or 'n/a'}`{detail}")
    return out


def generate_comprehensive_research_report(
    blueprint: ResearchBlueprint,
    telemetry: Dict[str, Any],
    search_history: List[Dict[str, Any]],
    *,
    results: Optional[List[SimulationResult]] = None,
    status: str = "",
    checkpoint_path: Optional[str] = None,
    epistemic_verdict: Optional[str] = None,
    certificate: Any = None,
    sci_ir: Optional[Dict[str, Any]] = None,
) -> str:
    """Publication-grade Markdown report for a finished research run.

    ARCH-002: Headings, metric statuses, and telemetry labels are derived
    strictly from ``epistemic_verdict``. ``Verified`` appears only when
    ``epistemic_verdict`` starts with ``VERIFIED_``. Stage statuses use
    ``INVARIANTS_HELD`` rather than ``VERIFIED``. Placeholder ``state_N``
    slots are omitted.
    """
    from .epistemic import compute_evidence_status, is_verified_epistemic_verdict

    results = list(results or [])
    bp = blueprint
    feasibility = bp.feasibility
    verdict_val = epistemic_verdict if epistemic_verdict is not None else status
    is_certified = is_verified_epistemic_verdict(verdict_val)
    filtered_vmap = {
        k: v for k, v in (bp.variable_map or {}).items()
        if not re.match(r"^state_\d+$", str(k))
    }
    observables = extract_observables(filtered_vmap, results) if results else {}
    # Fall back to flat telemetry obs_* entries when no SimulationResult list
    # is available (e.g. direct calls from tests or partial states).
    if not observables and telemetry:
        for key, value in telemetry.items():
            if (
                key.startswith("obs_")
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and not re.match(r"^state_\d+$", key[4:])
            ):
                observables[key[4:]] = {"value": float(value), "contract_id": "final",
                                        "stage": bp.current_stage or 1,
                                        "status": status or "OBSERVED_UNVERIFIED"}
    observables = _deduplicate_observables(observables)

    lines: List[str] = []
    ctx = _ReportContext.build(bp, certificate=certificate, sci_ir=sci_ir, results=results, status=status)
    lines.append(f"# Quantitative Research Report: {_plain_markdown(concise_title(bp.title, 100))}")
    lines.append("")
    lines.append(f"**Blueprint:** `{bp.blueprint_id}`  ")
    asked_property = _question_property(ctx)
    lines.append(f"**Hypothesis:** {math_inline(fold_rationals(bp.falsifiable_hypothesis))}"
                 + (f" — {asked_property}" if asked_property else ""))
    for quote in _claims_as_asked(bp):
        lines.append(f"  \n**Claim as asked:** “{quote}”")
    from .report import statistical_mode
    from .meaningfulness import STATISTICAL_CERTIFICATION_LABEL

    statistical_suffix = f" - {STATISTICAL_CERTIFICATION_LABEL}" if statistical_mode(certificate) else ""
    lines.append("")

    # -- 1. Executive summary & numerical findings ---------------------------
    findings_heading = (
        "## 1. Executive Summary & Verified Numerical Findings" + statistical_suffix
        if is_certified
        else "## 1. Executive Summary & Observed Numerical Findings (Unverified)"
    )
    lines.append(findings_heading)
    lines.append("")
    lines.extend(_verdict_summary(ctx, verdict_val))
    residual = ctx.residual_states()
    bookkeeping = {key.removeprefix("obs_") for key in obligation_slot_keys(bp)} | residual
    if ctx.temporal:
        bookkeeping |= {row["name"] for row in ctx.symbols if row["role"] in _CLOCK_ROLES}
    observables = {name: obs for name, obs in observables.items() if name not in bookkeeping}
    if residual:
        lines.append("*The nominal kernel point of a balance model holds the residual of each balance equation, not a value of "
                     + ", ".join(f"`{name}`" for name in sorted(residual)) + ", so none is tabulated for them.*")
        lines.append("")
    if observables:
        sealed_units = {str(row["name"]): str(row["unit"]).removeprefix("[").removesuffix("]") for row in ctx.symbols if str(row.get("unit") or "") not in ("", "n/a", "—")}
        at_boundary = verdict_val in ("VERIFIED_BOUNDARY_DISCOVERY", "VERIFIED_DISCOVERY")
        if at_boundary:
            lines.append("*Values below are the nominal execution point of the sealed model, not the certified witnesses above.*")
            lines.append("")
        lines.append("| Metric Name | Symbol | Computed Value | Unit | Evidence Status |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for name in sorted(observables):
            obs = observables[name]
            ev_status = "NOMINAL_POINT" if at_boundary else compute_evidence_status(
                verdict_val,
                obs.get("value"),
                violated=(str(obs.get("status") or "").upper() == "FALSIFIED"),
            )
            unit = pretty_unit(sealed_units.get(name) or _unit_for(name, blueprint=bp))
            lines.append(
                f"| {_nice_metric(name)} | `{_symbol_for(name)}` | "
                f"**{_fmt_value(obs['value'])}** | {unit} | `{ev_status}` |")
        lines.append("")
    elif ctx.symbols:
        lines.append("**Sealed model symbols** (from the compiled `variable_map`; no numerical trajectory was needed):")
        lines.append("")
        lines.append("| Symbol | Role | Unit | Value / domain |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for sym in ctx.symbols:
            lines.append(f"| `{sym['name']}` | {sym['role']} | {sym['unit']} | {sym['value']} |")
        lines.append("")
    invariants_held = [r for r in results if r.status == "VERIFIED"]
    if invariants_held:
        r = invariants_held[-1]
        tel_bits = ", ".join(
            f"{k}={_fmt_value(v)}" for k, v in sorted(r.telemetry.items())
            if isinstance(v, (int, float)) and k.startswith(("final_", "obs_"))
            and not re.match(r"^obs_state_\d+$", k) and ctx.shows_telemetry(k)
        )
        tel_heading = "Final verified telemetry" if is_certified else "Final observed telemetry (unverified)"
        lines.append(f"**{tel_heading}** ({r.contract_id}, "
                     f"{r.execution_time_ms:.1f} ms): {tel_bits or 'n/a'}")
        lines.append("")
    elif telemetry:
        tel_bits = ", ".join(
            f"{k}={_fmt_value(v)}" for k, v in sorted(telemetry.items())
            if isinstance(v, (int, float)) and (ctx.temporal or not _is_stepping_key(k)) and ctx.shows_telemetry(k)
        )
        if tel_bits:
            lines.append(f"**Final telemetry:** {tel_bits}")
            lines.append("")

    # -- 2. Epistemic feasibility & governing modeling regime ---------------
    lines.append("## 2. Epistemic Feasibility & Governing Modeling Regime")
    lines.append("")
    if feasibility is not None:
        lines.append(f"- **Verdict:** `{_enum_value(feasibility.verdict)}`")
        lines.append(f"- **Rationale & Assumptions:** {_plain_markdown(feasibility.rationale)}")
        if feasibility.violated_boundary:
            lines.append(f"- **Violated boundary:** {_plain_markdown(feasibility.violated_boundary)}")
        if feasibility.reformulation:
            lines.append(f"- **Surrogate formulation:** {_plain_markdown(feasibility.reformulation)}")
    else:
        lines.append("- No feasibility assessment recorded.")
    lines.append("")
    lines.append("- **Governing equations & verified constraints** (as encoded in "
                 "the verification contracts and checked by Z3 and the isolated kernel runner):")
    for equation in _equation_lines(ctx):
        lines.append(f"  - {equation}")
    inv_count = 0
    for contract in bp.contracts:
        for inv in contract.invariants:
            inv_count += 1
            lines.append(f"  - `{inv.variable_name}`: `{ctx.readable(inv.assertion)}` "
                         f"(tolerance {inv.tolerance:g})")
    if inv_count == 0:
        lines.append("  - _No explicit invariants recorded._")
    lines.append("")

    # -- 3. Literature ingest & parameter extraction -------------------------
    lines.append("## 3. Literature Ingest & Parameter Extraction")
    lines.extend(_literature_section(bp, search_history))
    param_bits = ctx.parameter_lines(bp)
    if param_bits:
        lines.append("- **Parameters used in the sealed model:**")
        for bit in param_bits:
            lines.append(f"  - {bit}")
        lines.append("")
    if derived := [row for row in ctx.symbols if row["role"] in _DERIVED_ROLES or row["value"].startswith("derived")]:
        lines.append("- **Quantities the model computes** (not inputs):")
        for row in derived:
            lines.append(f"  - {_symbol_line(row)}")
        lines.append("")
    if states := [row for row in ctx.symbols if row["role"] in _STATE_ROLES]:
        lines.append("- **State variables** (unknowns the model solves for; a range bounds the unknown and is not a parameter):")
        for row in states:
            lines.append(f"  - {_symbol_line(row)}")
        lines.append("")

    # -- 4. Computational implementation ---------------------------------------
    lines.append("## 4. Computational Implementation")
    lines.append("")
    lines.append(f"- **Execution engine:** {', '.join(f'`{e}`' for e in ctx.engines) or 'n/a'}")
    lines.append(f"- **Model archetype:** `{ctx.archetype or 'n/a'}`"
                 f" ({'time-integrated' if ctx.temporal else 'static algebraic evaluation, no time stepping'})")
    scheme = "; ".join(ctx.contract_scheme(bp))
    lines.append(f"- **Contracts:** {scheme or 'n/a'}")
    module = bp.unified_module_code or bp.code_template or ""
    lines.append(f"- **Kernel module:** {len(module)} chars.")
    if bp.verified_layers or bp.evolution_history:
        lines.append(f"- **Pinned layers:** {len(bp.verified_layers)}; recorded stages: {len(bp.evolution_history)}.")
    lines.append("")
    if bp.evolution_history:
        lines.append("| Stage | Status | Bundle hash | Note |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for h in bp.evolution_history:
            # Full note text: mid-word slicing corrupted accretion records.
            note = f" — {h.note}" if h.note else ""
            h_status = "INVARIANTS_HELD" if str(h.status or "").upper() == "VERIFIED" else h.status
            lines.append(f"| {h.stage} | {h_status} | `{h.bundle_hash[:16]}` |{note} |")
        lines.append("")

    # -- 5. Formal invariant audit & precision shield audit ------------------
    lines.append("## 5. Formal Invariant Audit & Precision Shield" + statistical_suffix)
    lines.append("")
    lines.append(f"- **Total invariants tested:** {inv_count}")
    lines.extend(_audit_lines(ctx, results, bp, status, is_certified))
    if checkpoint_path:
        lines.append(f"- **Checkpoint:** `{checkpoint_path}`")
    lines.append("")
    if results:
        lines.append("| Contract | Nominal-point kernel status | Time (ms) | Telemetry (final) |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for r in results[-8:]:
            tel = ", ".join(
                f"{k}={_fmt_value(v)}" for k, v in sorted(r.telemetry.items())
                if isinstance(v, (int, float)) and k.startswith(("final_", "obs_")) and ctx.shows_telemetry(k)
            ) or "n/a"
            row_st = "INVARIANTS_HELD" if str(r.status or "").upper() == "VERIFIED" else r.status
            if residual:
                row_st = "NOT_APPLICABLE (balance residuals)"
            lines.append(f"| `{r.contract_id}` | {row_st} | "
                         f"{r.execution_time_ms:.1f} | {tel} |")
        lines.append("")

    # -- 6. Process notes & execution log ------------------------------------
    lines.append("## 6. Process Notes & Execution Log")
    lines.append("")
    lines.append("1. **Ingest** — bounded literature retrieval for the sanitized search queries; "
                 "hits are cached under `.hypo/literature_cache/`.")
    lines.append("2. **Plan** — the natural-language compiler lowers the request to a sealed SciIR "
                 "blueprint; every claim keeps its verbatim prompt quote.")
    lines.append("3. **SMT** — Z3 consistency check of every contract invariant set before execution.")
    if ctx.mode.startswith("MODE1"):
        lines.append("4. **Execute** — skipped as the deciding step: the deductive proof closed the claim. Any kernel "
                     "evaluation passes an AST allow-list and runs in an isolated child process, never in-process.")
    else:
        lines.append("4. **Execute** — the candidate kernel passes an AST allow-list and runs in an "
                     "isolated child process with a resource limit; it is never executed in-process.")
    lines.append("5. **Epistemic gates** — eight fail-closed gates decide the verdict; falsified or "
                 "diverged candidates are rolled back and only passing layers are pinned.")
    lines.append("")
    lines.append("---")
    lines.append("_Generated deterministically from "
                 + ("certified " if is_certified else "kernel ")
                 + "telemetry; no values are extrapolated._")
    return "\n".join(lines)


def report_markdown_title(markdown: str) -> str:
    """First heading of a report, for chat display fallbacks."""
    for line in markdown.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return "Research Report"
