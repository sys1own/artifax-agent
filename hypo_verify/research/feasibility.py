"""Epistemic self-awareness & feasibility gate for the Research Agent.

Runs before any blueprint is synthesised or simulated. Classifies every
research request into one of four verdicts:

- ``OPTIMAL_DIRECT`` — quantitative/mathematical/dynamical research suited for
  literature search + deterministic native compute verification.
- ``REFORMULATED_SURROGATE`` — target too large for local execution; the agent
  must define a rigorous reduced-order surrogate and explain the reduction.
- ``REFUSED_IMPOSSIBLE`` — mathematically/physically/logically impossible
  (conservation-law violations, undecidable problems, contradictory invariants).
- ``REFUSED_UNSUITABLE`` — subjective/qualitative/historical/clinical tasks
  without a falsifiable mathematical model, or tasks requiring forbidden
  sandbox operations; simulation would produce "math-washing".
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Optional

from ..config import mc_statistical_certification
from ..ir.capabilities import get_manifest, nearest_target_for, render_manifest_for_prompt
from ..schemas.research import FeasibilityAssessment, FeasibilityVerdict

FEASIBILITY_PROMPT = """You are the Epistemic Feasibility Gate of a deterministic computational
research engine. The engine can ONLY verify the capability contract below: it compiles the request to a typed
scientific IR, runs native Rust kernels / Z3 SMT / an isolated child process (no network, no disk I/O) and issues a
certified verdict. Judge the request against that contract, not against general plausibility.

{capabilities}

Classify the research request into EXACTLY ONE verdict:
- OPTIMAL_DIRECT: maps onto one SUPPORTED TARGET and states every required input of it.
  Note: asking whether a dynamical or algebraic system (dx/dt = f(x) or F(x) = 0) admits a (unique) locally
  asymptotically stable equilibrium within a declared box x_i in [a_i, b_i] is ALWAYS FIXED_POINT_STABILITY
  (OPTIMAL_DIRECT), NOT EQUILIBRIUM_VALUE_CLAIM; reserve EQUILIBRIUM_VALUE_CLAIM strictly for threshold/inequality
  comparisons on the numeric value of an implicit root itself (e.g. "does the root x* of x = cos(x) satisfy x* >= 0.75?").
- NEEDS_CLARIFICATION: maps onto a supported target but a required input is missing (domain bounds, initial state,
  horizon, claim threshold, units). List exactly the missing items in missing_required_inputs.
- REFORMULATED_SURROGATE: the request itself is outside the contract but a rigorous reduced-order model keeps the
  scientific question and maps onto a supported target (set matched_target_id and describe the reduction).
- REFUSED_IMPOSSIBLE: mathematically, physically or logically impossible (violates conservation laws while
  demanding gains, undecidable, or mutually contradictory invariants).
- REFUSED_UNSUITABLE: outside every supported target (set unsupported_class to its class id and name the nearest
  supported target in reformulation) or purely subjective/qualitative with no falsifiable equations.

Output strict JSON only: {"verdict": ..., "rationale": ..., "violated_boundary": ..., "reformulation": ...,
"matched_target_id": ..., "missing_required_inputs": [...], "unsupported_class": ...}. Use null / [] when not
applicable. No markdown fences.

Research request: {question}
"""

# -- deterministic heuristics (offline, fast, conservative) -------------------

_IMPOSSIBLE_PATTERNS = [
    (r"net positive energy", "demanding net energy gain"),
    (r"net positive (?:energy|work)", "demanding net energy/work gain"),
    (r"perpetual motion", "perpetual motion"),
    (r"overunity|over-unity|free energy device", "over-unity claim"),
    (r"100\s*%\s*efficien", "impossible efficiency bound"),
    # Explicit over-unity claims only: bare "efficiency"/"eta" would false-
    # positive on normal numbers (viscosity eta = 1.2e-3, speedup ratios).
    (r"\b(?:cop|coefficient\s+of\s+performance)\s*(?:=|>=|>|of)\s*"
     r"(?:1\.[0-9]+|[2-9][0-9]*(?:\.[0-9]+)?)",
     "coefficient of performance above unity"),
    (r"\b(?:thermal|heat[- ]transfer|energy|thermodynamic)\s+efficiency\s*"
     r"(?:=|>=|>|of)\s*(?:1\.[0-9]+|[2-9][0-9]*(?:\.[0-9]+)?)",
     "thermodynamic efficiency above unity"),
    (r"violat\w*\s+(energy\s+)?conservation", "conservation-law violation"),
    (r"create energy from nothing|energy from nothing", "energy creation"),
    (r"halting problem|undecidable", "undecidable problem"),
    (r"contradict\w*\s+(invariant|constraint|assumption)", "contradictory constraints"),
]

_CONSERVATION_WORDS = re.compile(r"conserv\w+|hamiltonian|energy", re.I)
_GAIN_WORDS = re.compile(r"gain|generat\w+|produc\w+|increas\w+|positive energy|net positive", re.I)

_UNSUITABLE_PATTERNS = [
    # NOTE: bare "literature"/"history"/"book"/"paper"/"reading" are
    # intentionally excluded — quantitative research routinely says "ingest
    # literature", "literature scaling constants", "historical atmospheric
    # density data" or "re-entry decelerations". Only strict non-computational
    # collocations refuse.
    (r"\bpoetry\b|\bpoem\b", "poetry/verse subject"),
    (r"\b(?:literary|romantic|victorian|renaissance)\s+"
     r"(?:criticism|poetry|literature|prose|novels?|drama)\b",
     "literary/humanities subject"),
    (r"\bliterary\s+(?:criticism|analysis|theory|review)\b", "literary criticism"),
    (r"\btheological\s+(?:debate|argument|doctrine|controversy)\b",
     "theological debate"),
    (r"\bmoral\s+(?:superiority|philosophy|debate|dilemma)\b", "moral philosophy"),
    (r"causal effect on|effect on .*legislation|influence on .*policy", "non-quantifiable causal claim"),
    (r"\bbeaut(y|iful)\b|\bmeaning of life\b|\bmorality\b|\bethics\b", "subjective value judgement"),
    (r"\bprove\b.*\b(poetry|art|music|culture|society)\b", "unfalsifiable cultural claim"),
]

_TASKS_REQUIRING_MODEL = [
    (r"\bclinical\b", "clinical/wet-lab task without a model"),
]

_SURROGATE_PATTERNS = [
    (r"\b3\s*-?\s*d\b[^.;]*\bturbulen", "3D turbulence simulation"),
    (r"3\s*-?\s*d(irect)?\s*(numerical\s+)?simulation of turbulence|dns turbulence", "3D DNS turbulence"),
    (r"ab\s*-?\s*initio", "ab-initio simulation"),
    (r"full[- ]scale|entire (atmosphere|ocean|climate|genome|brain)", "full-scale system"),
    (r"macro[- ]scale|planetary scale|whole[- ]genome", "macro-scale system"),
    (r"turbulent flow at high reynolds", "high-Reynolds turbulence"),
]

_QUANTITATIVE_HINTS = re.compile(
    r"\b(simulat\w+|model\w*|equation|dynamics?|oscillat\w+|soliton|wave|"
    r"converg\w+|algorithm\w+|numerical|analytic\w+|scaling|invariant|"
    r"conserv\w+|energy|entropy|rk4|euler|newton|lu decomposition|"
    r"pde|ode|spectrum|eigen\w+|matrix|tensor|field theory|quantum|"
    r"thermodynamic\w*|kinetic\w*|fluid\w*|acoustic\w*)\b", re.I)


def _heuristic_verdict(question: str) -> FeasibilityAssessment:
    q = question.lower()
    # Impossible: explicit pattern, or conservation + gain co-occurrence.
    # ARCH-011: Impossibility checks ALWAYS run before SHBT (SHBT NEVER overrides refusals).
    is_comp_bench = bool(_COMPUTATIONAL_BENCHMARK_HINTS.search(q))
    for pattern, what in _IMPOSSIBLE_PATTERNS:
        if what == "conservation-law violation" and is_comp_bench:
            continue
        if re.search(pattern, q):
            return FeasibilityAssessment(
                verdict="REFUSED_IMPOSSIBLE",
                rationale=(f"The request demands {what}, which is axiomatically "
                           "impossible for a conservative deterministic system."),
                violated_boundary="axiomatic impossibility (conservation laws / decidability)",
                reformulation=("Reformulate as a consistency check (e.g. verify that "
                               "invariants hold and bound the achievable gain) or ask "
                               "for the maximum permissible rate within the constraints."),
                assessed_by="heuristic_offline")
    if _CONSERVATION_WORDS.search(q) and _GAIN_WORDS.search(q) \
            and re.search(r"105%|>\s*100%|exceed\w*.*consumption|self[- ]sustain", q):
        return FeasibilityAssessment(
            verdict="REFUSED_IMPOSSIBLE",
            rationale=("The request simultaneously demands strict conservation of a "
                       "Hamiltonian/energy invariant and net energy gain beyond 100%, "
                       "which is a thermodynamic contradiction."),
            violated_boundary="contradictory SMT constraints (conservation vs. net gain)",
            reformulation=("Split into two verifiable sub-problems: (1) verify "
                           "conservation/invariant bounds, (2) maximise efficiency "
                           "subject to those bounds."),
            assessed_by="heuristic_offline")
    unsuitable = _UNSUITABLE_PATTERNS + ([] if _QUANTITATIVE_HINTS.search(q) else _TASKS_REQUIRING_MODEL)
    for pattern, what in unsuitable:
        if re.search(pattern, q):
            return FeasibilityAssessment(
                verdict="REFUSED_UNSUITABLE",
                rationale=(f"The request concerns {what}: it has no falsifiable "
                           "mathematical governing equations, so a deterministic "
                           "simulation would produce fabricated 'math-washing'."),
                violated_boundary="absence of falsifiable mathematical model",
                reformulation=("Recast as a quantitative proxy (e.g. a measurable "
                               "metric with an explicit mathematical model) or use "
                               "a qualitative analysis outside this tool."),
                assessed_by="heuristic_offline")
    for pattern, what in _SURROGATE_PATTERNS:
        if re.search(pattern, q):
            return FeasibilityAssessment(
                verdict="REFORMULATED_SURROGATE",
                rationale=(f"The target ({what}) exceeds what the isolated local "
                           "kernel runner can execute faithfully; a reduced-order surrogate "
                           "is required."),
                violated_boundary="compute envelope of the isolated kernel runner",
                reformulation=("Define a 1D/2D reduced-order or asymptotic model "
                               "(e.g. scaling laws, moment closures) and verify its "
                               "invariants instead of the full system."),
                assessed_by="heuristic_offline")
    unsupported = detect_unsupported_class(question)
    if unsupported:
        return unsupported_class_assessment(unsupported)
    from ..nl.target_schemas import equilibrium_question

    if equilibrium_question(question):
        return FeasibilityAssessment(
            verdict="OPTIMAL_DIRECT",
            rationale=(
                "Box-bounded equilibrium existence/uniqueness/stability query matches FIXED_POINT_STABILITY "
                "(Krawczyk + Hurwitz/eigenvalue certification)."
            ),
            matched_target_id="FIXED_POINT_STABILITY",
            assessed_by="heuristic_offline",
        )
    from ..nl.fidelity import asks_boundary_discovery

    if asks_boundary_discovery(question):
        return FeasibilityAssessment(
            verdict="OPTIMAL_DIRECT",
            rationale=_BOUNDARY_RATIONALE,
            matched_target_id="FIXED_POINT_BOUNDARY",
            assessed_by="heuristic_offline",
        )
    return FeasibilityAssessment(
        verdict="OPTIMAL_DIRECT",
        rationale=("Quantitative research question compatible with literature "
                   "search + deterministic native compute verification."),
        assessed_by="heuristic_offline")


# -- capability contract (ir.capabilities) -------------------------------------
# Offline pre-check for the unsupported classes that are recognisable from vocabulary alone. It is deliberately
# narrow: classes that need judgement (sampled claims, equilibrium value claims, unsupported functionals) are decided
# by the LLM against the rendered manifest, never by keywords.
_UNSUPPORTED_CLASS_PATTERNS = (
    ("SPATIAL_PDE_FEM", re.compile(
        r"navier[- ]stokes|\bcfd\b|finite[- ](?:element|volume)\b|\bfem\b|\bairfoil\b|\bnaca\s*\d{4}\b|"
        r"\b[23]\s*-?\s*d(?:imensional)?\b[^.;]{0,40}\b(?:pde|unsteady|flow\s+field|heat\s+equation|wave\s+equation)\b", re.I)),
    ("DISCRETE_RECURRENCE_MAP", re.compile(
        r"\b(?:logistic|henon|h\u00e9non)\s+map\b|\biterated\s+map\b|\bcellular\s+automat\w*|"
        r"\bdifference\s+equation\b|\brecurrence\s+(?:relation|map)\b|\b[a-z]\w*\[\s*n\s*[+-]\s*1\s*\]", re.I)),
    ("EXTERNAL_DATASET_REQUIRED", re.compile(
        r"\.csv\b|\bcsv\s+file\b|\.xlsx?\b|\bparquet\b|\bdownload\w*\b|\bscrap\w+\b|\bkaggle\b|"
        r"\b(?:attached|uploaded)\s+(?:file|dataset|spreadsheet)\b", re.I)),
)


def _active_nl_path() -> str:
    from ..nl.frontend_core import stage2_mode

    return stage2_mode()


def detect_unsupported_class(question: str) -> Optional[str]:
    """Return the id of an unsupported class recognisable from vocabulary alone, else ``None``."""
    text = str(question or "")
    for class_id, pattern in _UNSUPPORTED_CLASS_PATTERNS:
        if pattern.search(text):
            return class_id
    return None


def unsupported_class_assessment(class_id: str, *, assessed_by: str = "heuristic_offline") -> FeasibilityAssessment:
    spec = get_manifest().unsupported_class(class_id)
    nearest = nearest_target_for(class_id)
    guidance = spec.refusal_guidance if spec else "Outside the supported target classes."
    return FeasibilityAssessment(
        verdict="REFUSED_UNSUITABLE",
        rationale=f"The request falls in the unsupported class {class_id} ({spec.title if spec else class_id}). {guidance}",
        violated_boundary=f"unsupported target class {class_id}",
        reformulation=guidance + (f" Nearest supported target: {nearest}." if nearest else ""),
        unsupported_class=class_id, assessed_by=assessed_by)


def _clean_ids(value: Any, allowed: tuple[str, ...]) -> Optional[str]:
    text = str(value or "").strip().upper()
    return text if text in allowed else None


def apply_capability_routing(
    verdict: FeasibilityVerdict, *, matched_target_id: Optional[str], unsupported_class: Optional[str],
    missing: list[str], questions: list[str], reformulation: str, violated_boundary: Optional[str],
) -> Dict[str, Any]:
    """Deterministic routing of an LLM verdict against the contract (the model never overrides the manifest)."""
    out: Dict[str, Any] = {
        "verdict": verdict, "matched_target_id": matched_target_id, "unsupported_class": unsupported_class,
        "missing_required_inputs": list(missing), "questions": list(questions), "reformulation": reformulation,
        "violated_boundary": violated_boundary,
    }
    if unsupported_class:
        spec = get_manifest().unsupported_class(unsupported_class)
        nearest = nearest_target_for(unsupported_class)
        if not str(verdict.value).startswith("REFUSED"):
            out["verdict"] = FeasibilityVerdict.REFUSED_UNSUITABLE
        out["matched_target_id"] = None
        out["missing_required_inputs"] = []
        out["violated_boundary"] = violated_boundary or f"unsupported target class {unsupported_class}"
        text = reformulation or (spec.refusal_guidance if spec else "")
        if nearest and nearest not in text:
            text = f"{text} Nearest supported target: {nearest}.".strip()
        out["reformulation"] = text
        return out
    if str(verdict.value).startswith("REFUSED"):
        out["matched_target_id"] = None
        out["missing_required_inputs"] = []
        return out
    if missing and verdict in (FeasibilityVerdict.OPTIMAL_DIRECT, FeasibilityVerdict.REFORMULATED_SURROGATE,
                               FeasibilityVerdict.NEEDS_CLARIFICATION):
        out["verdict"] = FeasibilityVerdict.NEEDS_CLARIFICATION
        if not questions:
            out["questions"] = [f"Please specify: {item}" for item in missing[:8]]
    return out


def format_advisory_hint(heuristic: FeasibilityAssessment) -> str:
    """Format an offline heuristic pre-check as a non-binding advisory hint for the LLM interpreter."""
    verdict = str(getattr(heuristic.verdict, "value", heuristic.verdict))
    if verdict == "OPTIMAL_DIRECT":
        return ""
    if getattr(heuristic, "unsupported_class", None):
        return (f"\n\nADVISORY CAPABILITY PRE-CHECK (non-binding): vocabulary suggests the unsupported class "
                f"{heuristic.unsupported_class}. Confirm against the capability contract; if the request is really in that class, "
                "refuse it with unsupported_class set.")
    return (
        "\n\nADVISORY HEURISTIC PRE-CHECK (non-binding hint; you are the interpreter): "
        f"offline keyword check suggested verdict={verdict} ({heuristic.rationale}). "
        "If the user makes a concrete falsifiable mathematical/physical claim (even a potentially false or "
        "contradictory one like T>=500 and T<=300 or Carnot eta>=0.65), formalize it faithfully as "
        "OPTIMAL_DIRECT so the deterministic formal checker can prove or formally falsify it. "
        "Only issue REFUSED_UNSUITABLE for non-mathematical prose/gibberish or REFUSED_IMPOSSIBLE for "
        "undecidable/non-formalizable requests."
    )


# -- LLM refinement ------------------------------------------------------------

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*\n?(.*?)```", re.S)


def _iter_balanced(text: str, open_c: str, close_c: str, limit: int = 12):
    """Yield balanced open_c..close_c chunks, string-aware, left to right."""
    i, n, yielded = 0, len(text), 0
    while yielded < limit:
        start = text.find(open_c, i)
        if start == -1:
            return
        depth, in_str, esc, j = 0, False, False, start
        closed = False
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == open_c:
                depth += 1
            elif ch == close_c:
                depth -= 1
                if depth == 0:
                    yield text[start:j + 1]
                    yielded += 1
                    closed = True
                    break
            j += 1
        i = (j + 1) if closed else (start + 1)


def _extract_json(text: str) -> Optional[Any]:
    """Robust JSON extraction: strip think-blocks, unwrap fences, then take string-aware balanced objects so
    trailing prose (even prose containing braces) never breaks parsing. A dict that carries a
    ``feasibility`` or blueprint key outranks incidental objects; the first fenced block wins ties."""
    text = (text or "").strip()
    from ..latex_normalizer import repair_json_strings
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(document, (dict, list)) and document != {}:
            return repair_json_strings(document)
    text = _THINK_BLOCK.sub("", text).strip()
    if not text:
        return None
    candidates = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    candidates = [c for c in candidates if c] + [text]
    first_valid: Optional[Any] = None
    best: Optional[Dict[str, Any]] = None
    best_rank = 0
    for candidate in candidates:
        for open_c, close_c in (("{", "}"), ("[", "]")):
            for chunk in _iter_balanced(candidate, open_c, close_c):
                try:
                    parsed = json.loads(chunk)
                except json.JSONDecodeError:
                    try:
                        parsed = json.loads(re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', chunk))
                    except json.JSONDecodeError:
                        continue
                if first_valid is None and parsed != {}:
                    first_valid = parsed
                if isinstance(parsed, dict) and parsed:
                    blueprint = parsed.get("blueprint")
                    rank = (4 if isinstance(blueprint, dict) and (blueprint.get("blueprint_id") or blueprint.get("contracts")) else
                            3 if any(k in parsed for k in ("blueprint_id", "contracts", "code", "directives")) else
                            2 if "feasibility" in parsed else 1)
                    if rank > best_rank or (rank == best_rank == 1 and best is not None and len(parsed) > len(best)):
                        best, best_rank = parsed, rank
    chosen = best if best is not None else first_valid
    return repair_json_strings(chosen) if chosen is not None else None


def truncate_at_sentence(text: str, limit: int = 1200) -> str:
    """Bound ``text`` to ``limit`` chars, cutting at a complete sentence boundary.

    Mid-word/mid-sentence slicing produced truncated rationales like
    "...Sutton-Graves stagnation heating correlation. No" in reports; this
    prefers the last sentence end within the window, then a word boundary.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    window = text[:limit]
    cut = max(window.rfind(". "), window.rfind("! "), window.rfind("? "),
              window.rfind(".\n"), window.rfind("!\n"), window.rfind("?\n"))
    if cut > limit // 3:
        return window[:cut + 1].strip()
    space = window.rfind(" ")
    if space > limit // 3:
        return window[:space].strip()
    return window.strip()


def _assessment_from_llm(data: Dict[str, Any]) -> Optional[FeasibilityAssessment]:
    try:
        verdict = FeasibilityVerdict(str(data.get("verdict") or ""))
    except ValueError:
        return None
    reformulation = str(data.get("reformulation") or "").strip()
    if not reformulation and verdict != FeasibilityVerdict.OPTIMAL_DIRECT:
        reformulation = ("Reformulate as a falsifiable quantitative question "
                         "with explicit governing equations and measurable "
                         "invariants that a deterministic sandbox can verify.")
    questions = [str(x).strip() for x in (data.get("questions") or []) if str(x).strip()]
    missing_fields = [str(x).strip() for x in (data.get("missing_fields") or []) if str(x).strip()]
    smt_core = data.get("smt_unsat_core")
    if isinstance(smt_core, list):
        smt_core = [str(x).strip() for x in smt_core if str(x).strip()] or None
    else:
        smt_core = None
    manifest = get_manifest()
    missing_inputs = [str(x).strip() for x in (data.get("missing_required_inputs") or []) if str(x).strip()][:12]
    routed = apply_capability_routing(
        verdict, matched_target_id=_clean_ids(data.get("matched_target_id"), manifest.known_target_ids),
        unsupported_class=_clean_ids(data.get("unsupported_class"), manifest.unsupported_ids),
        missing=missing_inputs, questions=questions[:8], reformulation=reformulation,
        violated_boundary=str(data.get("violated_boundary") or "")[:400] or None)
    try:
        return FeasibilityAssessment(
            verdict=routed["verdict"],
            rationale=truncate_at_sentence(str(data.get("rationale") or ""), 1200) or "LLM assessment",
            violated_boundary=routed["violated_boundary"],
            reformulation=str(routed["reformulation"] or "")[:600] or None,
            questions=routed["questions"][:8],
            missing_fields=missing_fields[:12],
            smt_unsat_core=smt_core,
            matched_target_id=routed["matched_target_id"],
            missing_required_inputs=routed["missing_required_inputs"],
            unsupported_class=routed["unsupported_class"],
            assessed_by="llm")
    except Exception:  # noqa: BLE001
        return None


_COMPUTATIONAL_BENCHMARK_HINTS = re.compile(
    r"\b(integrat\w+|discrete\s+update|update\s+operator|ode|pde|"
    r"simulat\w+|invariant\w*|turbulen\w*|vorticity|hasegawa|wakatani|"
    r"drift[- ]wave|lindblad|kinetics|patankar|oregonator|cayley|"
    r"midpoint|crank[- ]nicolson|symplectic|poisson[- ]bracket|"
    r"casimir|enstrophy|hamiltonian|lyapunov|conservation|stiff\w*|"
    r"dynamical\s+system\w*|reaction\s+network|quantum|plasma|"
    r"seir\w*|epidemiolog\w*|pharmacokinetic\w*|hill\s+inhibition|"
    r"monte\s+carlo|2sls|instrumental\s+variable|cramer[- ]rao|cramér[- ]rao|"
    r"replicator|nash\s+regret|carbon\s+cycle|revelle|arrhenius)\b",
    re.I,
)


def is_computational_dynamical_benchmark(question: str) -> bool:
    """Return True when ``question`` asks for a numerical integrator / dynamical benchmark
    and is NOT a clear-cut heuristic refusal (perpetual motion, COP > 1, poetry, etc.)."""
    q = str(question or "")
    if _heuristic_verdict(q).verdict.startswith("REFUSED"):
        return False
    return bool(_COMPUTATIONAL_BENCHMARK_HINTS.search(q))


_DIRECT_CONTRADICTION_RE = re.compile(
    r"\b(contradict\w*|mutually\s+exclusive|empty\s+(?:feasible\s+)?set|"
    r"disjoint\s+intervals?|intersection\s+is\s+empty|infeasible\s+domain|"
    r"unsatisfiable|inconsistent\s+bounds|cannot\s+(?:both|simultaneously)|"
    r"logically\s+impossible|no\s+(?:real\s+|scalar\s+)?solution\s+exists|"
    r"simultaneously\s+satisfy)\b",
    re.I,
)
_SURROGATE_BENCHMARK_RESCUE_RE = re.compile(
    r"\b(hasegawa|wakatani|drift[- ]wave|triad|patankar|oregonator|stiff\w*|lindblad)\b",
    re.I,
)


def override_refusal_for_computational_benchmark(
    question: str,
    assessment: FeasibilityAssessment,
) -> FeasibilityAssessment:
    """Convert false-positive LLM refusals on dynamical/integrator benchmarks to
    ``REFORMULATED_SURROGATE`` with symmetric/compatible surrogate guidance.

    ARCH-011: SHBT activation NEVER overrides or elevates a feasibility refusal.
    """
    verdict_str = str(getattr(assessment.verdict, "value", assessment.verdict) or "").upper()
    if getattr(assessment, "unsupported_class", None):
        return assessment  # a capability-contract refusal is final: the surrogate rescue never converts it
    if verdict_str == "REFUSED_IMPOSSIBLE" and not _SURROGATE_BENCHMARK_RESCUE_RE.search(str(question or "")):
        refusal_text = f"{assessment.violated_boundary or ''} {assessment.rationale or ''}"
        if _DIRECT_CONTRADICTION_RE.search(refusal_text):
            return assessment
    if verdict_str in ("REFUSED_IMPOSSIBLE", "REFUSED_UNSUITABLE") and is_computational_dynamical_benchmark(question):
        return FeasibilityAssessment(
            verdict=FeasibilityVerdict.REFORMULATED_SURROGATE,
            rationale=(
                "Converted over-constrained ideal/triad tension to a compatible reduced-order "
                "surrogate dynamical system where all requested invariants hold cleanly. "
                + (assessment.rationale or "")
            )[:1200],
            reformulation=(
                "Adopt a symmetric/compatible reduced-order surrogate formulation (e.g. "
                "symmetric triad coupling satisfying exact conservation laws or regularized "
                "stiff production-destruction operator) so all stated invariants are "
                "mathematically consistent and falsifiable."
            ),
            assessed_by=assessment.assessed_by,
        )
    return assessment


def compile_ingest_ihcg(prompt, evidence, domain, archetype, *, question_kind="MIXED"):
    from .meaningfulness import IhcgCompiler, classify_contract_vacuity, verify_entailment_lock
    graph = IhcgCompiler().compile_from_prompt(prompt, evidence, domain, archetype, question_kind=question_kind)
    if graph.claimless:
        return graph
    obligations = [o.expression for o in graph.obligations if o.obligation_class != "AUXILIARY"]
    lock = verify_entailment_lock(graph, obligations)
    vacuity = classify_contract_vacuity(graph)
    # ARCH-008: Separate claim truth from model admissibility.
    # 1. If a subset of HYPOTHESIS_TARGET conjuncts are implied (redundant) while
    #    other targets remain non-trivial, demote only the implied conjuncts to
    #    CONSERVATION_GUARD rather than rejecting the entire claim set.
    hyp_obs = [o for o in graph.obligations if o.obligation_class == "HYPOTHESIS_TARGET"]
    if vacuity.redundant_conjuncts and len(vacuity.redundant_conjuncts) < len(hyp_obs):
        red_idxs = {int(i) for i in vacuity.redundant_conjuncts if str(i).isdigit()}
        new_obs = []
        hyp_i = 0
        for o in graph.obligations:
            if o.obligation_class == "HYPOTHESIS_TARGET":
                if hyp_i in red_idxs:
                    new_obs.append(o.model_copy(update={"obligation_class": "CONSERVATION_GUARD"}))
                else:
                    new_obs.append(o)
                hyp_i += 1
            else:
                new_obs.append(o)
        ev_copy = dict(evidence)
        ev_copy["obligations"] = [o.model_dump(mode="json") for o in new_obs]
        graph = IhcgCompiler().compile_from_prompt(prompt, ev_copy, domain, archetype, question_kind=question_kind)
        obligations = [o.expression for o in graph.obligations if o.obligation_class != "AUXILIARY"]
        lock = verify_entailment_lock(graph, obligations)
        vacuity = classify_contract_vacuity(graph)

    # 2. ARCH-008: Ingest checks ONLY model/domain satisfiability (Q1=SAT) and
    #    non-tautology (Q3!=UNSAT). A claim that is INFEASIBLE (Q2=UNSAT) or
    #    hard-nonlinear UNKNOWN (Q2=UNKNOWN) over a satisfiable model/domain
    #    MUST seal cleanly so it routes to Mode 1 / 2A / 2B falsification or verification.
    claim_admissible_for_testing = (
        vacuity.classification in ("INFEASIBLE", "UNKNOWN")
        and vacuity.queries.get("Q1") is not None
        and vacuity.queries["Q1"].status == "SAT"
        and (vacuity.queries.get("Q3") is None or vacuity.queries["Q3"].status != "UNSAT")
    )
    if not lock.entailment_locked or (not vacuity.passed and not claim_admissible_for_testing):
        extra = ""
        if vacuity.redundant_conjuncts:
            hyp_exprs = [o.expression for o in graph.obligations if o.obligation_class == "HYPOTHESIS_TARGET"]
            extra = f"; redundant_hint=remove or move to environmental_assumptions/CONSERVATION_GUARD any HYPOTHESIS_TARGET already implied by domain/environment; hypothesis_targets={hyp_exprs}"
        raise ValueError(f"IHCG_INGEST_REJECTED: {vacuity.classification}; entailment_locked={lock.entailment_locked}; redundant_conjuncts={vacuity.redundant_conjuncts}; query_statuses={dict((k,v.status) for k,v in vacuity.queries.items())}{extra}")
    return graph


_BOUNDARY_RATIONALE = (
    "Boundary-discovery query (locate the control value separating two sides of a requirement) routes to "
    "FIXED_POINT_BOUNDARY (certified bracket)."
)


# -- derived extrema: a symbol the request itself defines as the global max/min of an expression over a bounded box ----------

_EXTREMUM_DEFINITION = re.compile(
    r"(?P<sym>\$[^$]+\$|\b[A-Za-z][A-Za-z0-9_]*)\s+(?:be|denotes?|is|represents?)\s+the\s+(?:certified\s+|overall\s+)?"
    r"(?:global\s+|overall\s+)?(?P<mode>maximum|minimum|max|min)(?:\s+value)?\s+of\s+(?P<target>\$[^$]+\$|\b[A-Za-z][A-Za-z0-9_]*)"
    r"\s+(?:over|across|on|within)\s+(?P<box>.*?)(?:[.?](?:\s|$)|$)", re.I | re.S)
_BOUNDED_INTERVAL = re.compile(r"\[[^\[\]]*\d[^\[\]]*,[^\[\]]*\d[^\[\]]*\]")
_LATEX_WORDS = frozenset({"text", "mathrm", "mathbf", "mathit", "operatorname", "left", "right"})
_EXTREMUM_WORD = re.compile(r"\b(?:max(?:imum)?|min(?:imum)?|extrem\w*|optim\w*|supremum|infimum)\b", re.I)


def _symbol_chunks(latex: str) -> list[str]:
    r"""``P_{\text{net},\max}`` -> ``["p", "net", "max"]``: the alphanumeric parts of a symbol, typesetting commands dropped."""
    return [c for c in re.findall(r"[a-z0-9]+", latex.replace("$", "").lower()) if c not in _LATEX_WORDS]


def _symbol_pattern(chunks: list[str]) -> "re.Pattern[str]":
    parts = [re.escape(c) + ("(?:imum)?" if c in ("max", "min") else "") for c in chunks]
    return re.compile(r"(?<![a-z0-9])" + r"[\s_{},\\^]*".join(parts) + r"(?![a-z0-9])", re.I)


def derived_extremum_symbols(question: str) -> list[tuple[str, str, str]]:
    """``(symbol, mode, target)`` for every symbol the request defines as the global max/min of ``target`` over a bounded box.

    The box must state at least one finite ``[low, high]`` interval (one searched quantity or several), so a value defined
    over an unbounded or unstated range is never treated as derivable."""
    found: list[tuple[str, str, str]] = []
    for match in _EXTREMUM_DEFINITION.finditer(question or ""):
        if _BOUNDED_INTERVAL.search(match["box"]) and len(_symbol_chunks(match["sym"])) >= 1 and len("".join(_symbol_chunks(match["sym"]))) >= 2:
            found.append((match["sym"], "global_max" if match["mode"].lower().startswith("max") else "global_min", match["target"]))
    return found


def _names_derived_extremum(item: str, derived: list[tuple[str, str, str]]) -> bool:
    item = re.sub(r"\\(?:" + "|".join(sorted(_LATEX_WORDS)) + r")(?![A-Za-z])", "", item)  # `\text{net}` reads as `net`
    for symbol, _mode, target in derived:
        if _symbol_pattern(_symbol_chunks(symbol)).search(item):
            return True
        target_chunks = _symbol_chunks(target)
        if target_chunks and "".join(target_chunks) and _symbol_pattern(target_chunks).search(item) and _EXTREMUM_WORD.search(item):
            return True  # "the maximum value of P_net": the extremum of the very quantity the request defines
    return False


def resolve_derived_extremum_inputs(question: str, assessment: FeasibilityAssessment) -> FeasibilityAssessment:
    """A symbol the request defines as the global max/min of an expression over bounded swept quantities is derived by the engine
    (``PARAM_SWEEP_GLOBAL_EXTREMUM``), never a missing numerical input.

    Only the clarification items that name such a symbol are cleared. Every other missing item still asks the user, and an
    extremum defined over no stated finite box is left untouched, so a genuinely omitted parameter or domain interval is unchanged."""
    if assessment.verdict != FeasibilityVerdict.NEEDS_CLARIFICATION or assessment.unsupported_class:
        return assessment
    manifest = get_manifest()
    spec = manifest.target("PARAM_SWEEP_GLOBAL_EXTREMUM")
    if spec is None or _active_nl_path() not in spec.nl_paths:
        return assessment
    if assessment.matched_target_id and not str(assessment.matched_target_id).startswith("PARAM_SWEEP"):
        return assessment
    derived = derived_extremum_symbols(question)
    if not derived:
        return assessment
    keep = lambda items: [i for i in items if not _names_derived_extremum(i, derived)]  # noqa: E731
    # The missing inputs are the model's statement of what is absent; its questions are only their wording.
    asked = assessment.missing_required_inputs or [*assessment.questions, *assessment.missing_fields]
    remaining = keep(asked)
    if not asked or len(remaining) == len(asked):
        return assessment  # nothing names a derived extremum: the clarification stands as asked
    if remaining:
        return assessment.model_copy(update={"missing_required_inputs": keep(assessment.missing_required_inputs),
                                             "questions": keep(assessment.questions), "missing_fields": keep(assessment.missing_fields)})
    names = ", ".join(sorted({d[0].strip("$") for d in derived}))
    return assessment.model_copy(update={
        "verdict": FeasibilityVerdict.OPTIMAL_DIRECT, "matched_target_id": "PARAM_SWEEP_GLOBAL_EXTREMUM",
        "missing_required_inputs": [], "questions": [], "missing_fields": [],
        "rationale": truncate_at_sentence(
            f"{names} is defined by the request as a global extremum over a bounded box: the engine derives it as a certified "
            f"global_max/global_min functional, so no numerical value is missing.", 1200)})


def _route_boundary_question(question: str, assessment: FeasibilityAssessment) -> FeasibilityAssessment:
    """The wording of a boundary-discovery question decides its target; a model's refusal or question still stands."""
    from ..nl.fidelity import asks_boundary_discovery

    if not asks_boundary_discovery(question):
        return assessment
    if assessment.unsupported_class == "EQUILIBRIUM_VALUE_CLAIM":
        return FeasibilityAssessment(verdict=FeasibilityVerdict.OPTIMAL_DIRECT, rationale=_BOUNDARY_RATIONALE,
                                     matched_target_id="FIXED_POINT_BOUNDARY", assessed_by=assessment.assessed_by)
    if assessment.unsupported_class or assessment.verdict not in (
            FeasibilityVerdict.OPTIMAL_DIRECT, FeasibilityVerdict.REFORMULATED_SURROGATE):
        return assessment
    return assessment.model_copy(update={"matched_target_id": "FIXED_POINT_BOUNDARY"})


async def evaluate_research_feasibility(
        question: str,
        llm_complete: Optional[Callable[[str], Any]] = None,
        use_llm: bool = True, *, ihcg_input: Optional[Dict[str, Any]] = None) -> FeasibilityAssessment:
    """Classify a research request.

    When an LLM is configured (``llm_complete is not None and use_llm``), heuristic
    keyword checks are passed strictly as non-binding ADVISORY HINTS to the LLM
    interpreter. Offline heuristic refusals (``assessed_by='heuristic_offline'``)
    apply only when no LLM is configured.
    """
    if ihcg_input is not None:
        try: compile_ingest_ihcg(question, **ihcg_input)
        except ValueError as error:
            return FeasibilityAssessment(verdict="REFUSED_UNSUITABLE", rationale=str(error), violated_boundary="Phi_lock/Phi_nonvac")
    heuristic = _heuristic_verdict(question)
    if llm_complete is not None and use_llm:
        try:
            prompt = (FEASIBILITY_PROMPT.replace("{capabilities}", render_manifest_for_prompt(
                "feasibility", nl_path=_active_nl_path(), statistical_certification=mc_statistical_certification()))
                      .replace("{question}", question) + format_advisory_hint(heuristic))
            raw = await llm_complete(prompt)
            data = _extract_json(str(raw))
            if data is not None:
                llm_assessment = _assessment_from_llm(data)
                if llm_assessment is not None:
                    from ..nl.target_schemas import equilibrium_question

                    if (
                        getattr(llm_assessment, "unsupported_class", None) == "EQUILIBRIUM_VALUE_CLAIM"
                        and equilibrium_question(question)
                    ):
                        return FeasibilityAssessment(
                            verdict=FeasibilityVerdict.OPTIMAL_DIRECT,
                            rationale=(
                                "Box-bounded equilibrium existence/uniqueness/stability query routes to "
                                "FIXED_POINT_STABILITY (Krawczyk + interval stability certification)."
                            ),
                            matched_target_id="FIXED_POINT_STABILITY",
                            assessed_by=llm_assessment.assessed_by,
                        )
                    return _route_boundary_question(question, resolve_derived_extremum_inputs(
                        question, override_refusal_for_computational_benchmark(question, llm_assessment)))
        except Exception:  # noqa: BLE001 - offline heuristic stands on LLM failure
            pass
    return heuristic
