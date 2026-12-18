"""Compile-in-the-loop adaptive Best-of-N Stage 2 sampler (`nl/sample.py`, layer 2).

Each draw is `IntentCore JSON -> assemble -> compile_blueprint`; the deterministic compiler is the oracle. Draws run in
small waves (default 1 then 2, capped at N=3): as soon as a draw compiles cleanly with full prompt-literal and clause
coverage the sampler stops, so a good first draw costs exactly one call. Among several clean draws the semantic
ranker `S(c)` picks the one with the best prompt fidelity. It never rewards raw quantity count (that favours bloated
models) and never names a provider or model: temperature / tier come from `llm.nl_routing` via the stage name.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import inspect
import re
from typing import Any, Awaitable, Callable, Iterable, NamedTuple

from pydantic import ValidationError

from hypo_verify.ir.provenance import _CLAIM, scan_quantitative_clauses
from hypo_verify.nl import CompileResult, compile_blueprint
from hypo_verify.nl.assemble import AssemblyError, AssemblyResult, assemble_blueprint, referenced_names
from hypo_verify.nl.contracts import IntentBlueprint, blueprint_from_wire
from hypo_verify.nl.core_schema import IntentCore, is_intent_core_payload
from hypo_verify.nl.fidelity import _collect_blueprint_numbers, _covered_spans, _span_overlaps_any, _to_fraction
from hypo_verify.nl.normalize import pre_normalize_raw_blueprint
from hypo_verify.nl.repair2 import Severity, severity
from hypo_verify.nl.target_schemas import (
    OutsideForm,
    equilibrium_core,
    threshold_core,
    equilibrium_question,
    is_target_form_payload,
    target_form_to_intent_core,
)

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[+\-]?(?:\d+\.\d+|\d+|\.\d+)(?:[eE][+\-]?\d+)?")
_TRIVIAL = frozenset({"0", "1", "2"})
_ERROR_LIMIT = 600
DIGEST_LIMIT = 1600
_CODE_RE = re.compile(r"\bE_[A-Z][A-Z_]+\b")
_OWNER_RE = re.compile(r"^(equation|claim|functional|random_var|draw|estimand) '([^']+)'")


class ErrorItem(NamedTuple):
    """One concrete reason a draw never reached the compiler."""

    code: str
    path: str
    message: str


def clip_words(text: str, limit: int) -> str:
    """Whitespace-collapsed `text`, cut at a word boundary so no name or number is left half written."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: limit - 2].rsplit(" ", 1)[0] + " \u2026"


def error_items(exc: Exception) -> tuple[ErrorItem, ...]:
    """Structured form of a schema / assembly failure (the first 12 entries)."""
    if isinstance(exc, ValidationError):
        out = []
        for e in exc.errors()[:12]:
            out.append(ErrorItem("E_SCHEMA", ".".join(str(x) for x in e.get("loc", ())), clip_words(e.get("msg", ""), 240)))
        return tuple(out)
    message = " ".join(str(exc).split())
    code = _CODE_RE.search(message)
    owner = _OWNER_RE.match(message)
    return (ErrorItem(code.group(0) if code else "E_ASSEMBLY", f"{owner.group(1)}:{owner.group(2)}" if owner else "",
                      clip_words(message, _ERROR_LIMIT)),)


def _declared_names(parsed: dict[str, Any] | None) -> list[str]:
    names: list[str] = []
    for key in ("quantities", "functionals", "parameters", "searched", "formulas", "states", "draws", "derived_counts",
                "estimands", "extrema"):
        rows = (parsed or {}).get(key)
        if isinstance(rows, list):
            names += [str(r.get("name")) for r in rows if isinstance(r, dict) and r.get("name")]
    return list(dict.fromkeys(names))


def structured_error_digest(candidates: "Iterable[Candidate]", limit: int = DIGEST_LIMIT) -> str:
    """The re-ask message body: the first concrete diagnostic per distinct error code (per field for schema errors) with its
    path, then the names the model declared. Whole lines only, never cut mid-token."""
    cands = list(candidates)
    seen: dict[tuple[str, str], tuple[ErrorItem, int]] = {}
    for c in cands:
        items = c.error_items or ((ErrorItem("E_DRAW", "", c.error),) if c.error else ())
        for it in items:
            field_name = re.sub(r"\.\d+(?=\.|$)", "", it.path) if it.code == "E_SCHEMA" else ""
            key = (it.code, field_name)
            first, count = seen.get(key, (it, 0))
            seen[key] = (first, count + 1)
    if not seen:
        return "No valid JSON object returned"
    lines = []
    for it, count in seen.values():
        where = f" at {it.path}" if it.path else ""
        more = f" (and {count - 1} more like it)" if count > 1 else ""
        lines.append(f"- {it.code}{where}: {it.message}{more}")
    names = next((n for n in (_declared_names(c.parsed) for c in cands) if n), [])
    if names:
        lines.append(clip_words("Names you declared (refer only to declared names): " + ", ".join(names[:48]), 500))
    out: list[str] = []
    for line in lines:
        if out and len("\n".join([*out, line])) > limit:
            break
        out.append(clip_words(line, limit))
    return "\n".join(out)


@dataclass(frozen=True)
class ScoreWeights:
    """Fidelity dominates; the rest only break ties (all documented, none provider- or prompt-specific)."""

    literal_fidelity: float = 4.0
    clause_coverage: float = 3.0
    unused_free_symbol: float = 1.5
    inferred_unit: float = 1.0
    claim_agreement: float = 1.0
    equation_agreement: float = 0.5
    size: float = 0.001


@dataclass(frozen=True)
class SamplerConfig:
    n_max: int = 3
    first_wave: int = 1
    wave_size: int = 2
    weights: ScoreWeights = field(default_factory=ScoreWeights)

    def waves(self) -> list[int]:
        out, left = [], max(1, self.n_max)
        for size in (self.first_wave, *([self.wave_size] * 16)):
            take = min(max(1, size), left)
            out.append(take)
            left -= take
            if left <= 0:
                break
        return out


@dataclass
class Candidate:
    index: int
    stage: str
    parsed: dict[str, Any] | None = None
    assembly: AssemblyResult | None = None
    blueprint: IntentBlueprint | None = None
    compile: CompileResult | None = None
    error: str = ""
    error_items: tuple[ErrorItem, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    recovery_steps: tuple[str, ...] = ()
    refused: str = ""
    tier_used: str = ""
    outside_form: bool = False
    score: float = float("-inf")
    literal_fidelity: float = 0.0
    clause_coverage: float = 0.0

    @property
    def unresolved(self) -> tuple[tuple[str, str], ...]:
        return self.assembly.unresolved_symbols if self.assembly else ()

    @property
    def clean(self) -> bool:
        return bool(self.compile and self.compile.ok and self.compile.early_verdict is None)

    @property
    def sealed_or_early(self) -> bool:
        return bool(self.compile and self.compile.ok)

    def failure_severity(self) -> Severity:
        return severity(self.compile) if self.compile else Severity(9, 99, 999, 0)


@dataclass(frozen=True)
class SampleOutcome:
    candidates: tuple[Candidate, ...]
    chosen: Candidate | None
    best_failed: Candidate | None
    waves: int
    input_tokens: int
    output_tokens: int
    early_exit: bool
    refusal: Candidate | None = None


# ------------------------------------------------------------------ evaluation

def _prompt_numbers(prompt: str) -> set[Any]:
    nums = set()
    for m in _NUM_RE.finditer(prompt):
        raw = m.group(0)
        if raw in _TRIVIAL:
            continue
        f = _to_fraction(raw)
        if f is not None:
            nums.add(abs(f))
    return nums


def fidelity_metrics(bp: IntentBlueprint, prompt: str) -> tuple[float, float]:
    """(share of the prompt's non-trivial numbers bound in the model, share of quantitative clauses covered by an item)."""
    pn = _prompt_numbers(prompt)
    bn = {abs(x) for x in _collect_blueprint_numbers(bp)}
    literal = (len(pn & bn) / len(pn)) if pn else 1.0
    # the same "testable clause" notion as the fidelity gate: claim-bearing, not owned by config / domain / identity spans
    excluded = _covered_spans(prompt, bp)
    clauses = [cl for cl in scan_quantitative_clauses(prompt)
               if not _span_overlaps_any(cl.start, cl.end, excluded) and _CLAIM.search(cl.quote) is not None]
    spans = [(prompt.find(it.source_quote), prompt.find(it.source_quote) + len(it.source_quote))
             for it in bp.intent_items if it.source_quote and it.source_quote in prompt]
    covered = sum(1 for cl in clauses if _span_overlaps_any(cl.start, cl.end, spans))
    return literal, (covered / len(clauses)) if clauses else 1.0


def _claim_signature(bp: IntentBlueprint) -> tuple:
    return tuple(sorted((c.role, " ".join(c.predicate_expr.split()), c.quantifier) for c in bp.intent_items
                        if c.role == "HYPOTHESIS_CLAIM"))


def _equation_signature(bp: IntentBlueprint) -> frozenset[str]:
    return frozenset(e.lhs.strip() for e in bp.equations)


def _unused_free_symbols(bp: IntentBlueprint) -> int:
    used: set[str] = set()
    for e in bp.equations:
        used |= referenced_names(f"{e.lhs} {e.rhs} {e.regime_condition}")
    for c in bp.intent_items:
        used |= referenced_names(c.predicate_expr)
    for f in bp.functionals:
        used.add(f.target)
    return sum(1 for s in bp.symbols if s.role in ("constant", "parameter") and s.name not in used)


def score_candidates(clean: list[Candidate], prompt: str, weights: ScoreWeights) -> None:
    """`S(c) = w1*F + w2*C - w3*free_unused - w4*|U| + w5*agree_claim + w6*agree_eq - w7*size` (higher is better)."""
    sigs = [(_claim_signature(c.blueprint), _equation_signature(c.blueprint)) for c in clean if c.blueprint]
    for i, c in enumerate(clean):
        bp = c.blueprint
        assert bp is not None
        c.literal_fidelity, c.clause_coverage = fidelity_metrics(bp, prompt)
        others = [s for j, s in enumerate(sigs) if j != i]
        claim_agree = (sum(1 for s in others if s[0] == sigs[i][0]) / len(others)) if others else 0.0
        eq_agree = (sum(1 for s in others if s[1] == sigs[i][1]) / len(others)) if others else 0.0
        inferred = sum(1 for n in (c.assembly.notes if c.assembly else ()) if n.startswith("unknown_unit:"))
        inferred += sum(1 for s in bp.symbols if s.unit.strip().lower() == "unknown")
        size = sum(len(e.rhs) for e in bp.equations)
        c.score = (weights.literal_fidelity * c.literal_fidelity + weights.clause_coverage * c.clause_coverage
                   - weights.unused_free_symbol * _unused_free_symbols(bp) - weights.inferred_unit * inferred
                   + weights.claim_agreement * claim_agree + weights.equation_agreement * eq_agree - weights.size * size)


def evaluate_payload(index: int, stage: str, parsed: dict[str, Any], *, prompt: str,
                     locked_symbols: frozenset[str] = frozenset()) -> Candidate:
    """parsed Stage 2 JSON -> (lift) -> (assemble) -> compile. Accepts a target form (`invar.form.*`),
    `invar.intent_core.v2` and legacy `invar.intent.v1`."""
    cand = Candidate(index=index, stage=stage, parsed=parsed)
    try:
        if is_target_form_payload(parsed) or is_intent_core_payload(parsed):
            notes: list[str] = []
            core = (target_form_to_intent_core(parsed, prompt=prompt, notes=notes) if is_target_form_payload(parsed)
                    else IntentCore.model_validate(parsed))
            core, restated = equilibrium_core(core, prompt)
            core, margins = threshold_core(core, prompt)
            cand.recovery_steps = tuple(notes) + restated + margins
            asm = assemble_blueprint(core, user_prompt=prompt)
            cand.assembly, cand.blueprint = asm, asm.blueprint
        else:
            cand.blueprint = blueprint_from_wire(pre_normalize_raw_blueprint(parsed), mode="research")
    except (ValidationError, ValueError, AssemblyError) as exc:
        cand.error, cand.error_items = clip_words(exc, _ERROR_LIMIT), error_items(exc)
        cand.outside_form = isinstance(exc, OutsideForm)
        return cand
    cand.compile = compile_blueprint(cand.blueprint, mode="research", user_prompt=prompt, locked_symbols=locked_symbols)
    if cand.compile.blueprint is not None:
        cand.blueprint = cand.compile.blueprint
    if _lost_equilibrium_claim(cand, prompt):
        cand.compile, cand.error = None, _NO_EQUILIBRIUM_CLAIM
        cand.error_items = (ErrorItem("E_UNGROUNDED_CLAIM", "claims", _NO_EQUILIBRIUM_CLAIM),)
    return cand


_NO_EQUILIBRIUM_CLAIM = (
    "the yes/no equilibrium question is left with no claim: a claim states only the user's own thresholds, and when there "
    "is none it repeats the box bounds with quantifier exists_domain, quoting the whole question sentence. Stability and "
    "uniqueness are proved by the engine: claim no Jacobian, trace or determinant.")


def _lost_equilibrium_claim(cand: Candidate, prompt: str) -> bool:
    """A draft that compiles but asserts nothing cannot answer "is there a stable equilibrium": it would end with values
    computed and the question open. It counts as a failed draw, so another one is taken and told why."""
    res = cand.compile
    if res is None or not res.ok or res.early_verdict is not None or res.blueprint is None:
        return False
    return (equilibrium_question(prompt)
            and not any(item.role == "HYPOTHESIS_CLAIM" for item in res.blueprint.intent_items))


# ------------------------------------------------------------------ the sampler

DrawFn = Callable[[int], Awaitable[Any] | Any]  # draw index -> StructuredResult-like


async def sample_stage2(
    draw: DrawFn,
    *,
    prompt: str,
    config: SamplerConfig = SamplerConfig(),
    locked_symbols: frozenset[str] = frozenset(),
    progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
) -> SampleOutcome:
    candidates: list[Candidate] = []
    next_index = 0
    waves = 0
    early = False
    refusal: Candidate | None = None

    async def one(i: int) -> Candidate:
        stage = "nl_stage2_core" if i == 0 else "nl_stage2_core_sample"
        try:
            res = draw(i)
            if inspect.isawaitable(res):
                res = await res
        except Exception as exc:  # a failing draw is a failed candidate, never a crashed run
            return Candidate(index=i, stage=stage, error=clip_words(f"draw failed: {type(exc).__name__}: {exc}", _ERROR_LIMIT))
        cand = Candidate(index=i, stage=stage, input_tokens=int(getattr(res, "input_tokens", 0) or 0),
                         output_tokens=int(getattr(res, "output_tokens", 0) or 0),
                         recovery_steps=tuple(getattr(res, "recovery_steps", ()) or ()),
                         tier_used=str(getattr(res, "tier_used", "") or ""))
        if getattr(res, "refused", False):
            cand.refused = str(getattr(res, "refusal_reason", "") or "Provider refused request")
            return cand
        parsed = getattr(res, "parsed", None)
        if not getattr(res, "ok", False) or parsed is None:
            cand.error = clip_words(getattr(res, "error", "") or "no valid JSON object returned", _ERROR_LIMIT)
            return cand
        ev = evaluate_payload(i, stage, parsed, prompt=prompt, locked_symbols=locked_symbols)
        ev.input_tokens, ev.output_tokens = cand.input_tokens, cand.output_tokens
        ev.recovery_steps, ev.tier_used = cand.recovery_steps + ev.recovery_steps, cand.tier_used
        return ev

    for size in config.waves():
        waves += 1
        batch = await asyncio.gather(*(one(next_index + k) for k in range(size)))
        next_index += size
        candidates.extend(batch)
        if progress_cb:
            progress_cb("nl_sample_wave", {"wave": waves, "draws": size, "clean": sum(1 for c in batch if c.clean)})
        refusals = [c for c in candidates if c.refused]
        if refusals and len(refusals) == len(candidates):
            refusal = refusals[0]
            break
        clean = [c for c in candidates if c.clean]
        if not clean and any(c.outside_form for c in candidates):
            break  # the form cannot hold the question: more draws of it would only repeat that
        if clean:
            score_candidates(clean, prompt, config.weights)
            if any(c.literal_fidelity >= 1.0 and c.clause_coverage >= 1.0 for c in clean):
                early = True
                break
        # A model's REFUSED_* feasibility verdict is honoured immediately (resampling until something seals would bias
        # towards gaming an infeasible prompt). NEEDS_CLARIFICATION is re-sampled: it is the common false early exit.
        if any(c.compile is not None and c.compile.ok and (c.compile.early_verdict or "").startswith("REFUSED")
               for c in candidates):
            break

    clean = [c for c in candidates if c.clean]
    score_candidates(clean, prompt, config.weights)
    chosen = min(clean, key=lambda c: (-c.score, c.index)) if clean else None
    if chosen is None:
        early_v = [c for c in candidates if c.sealed_or_early and not c.clean]
        if early_v:
            chosen = early_v[0]
    failed = [c for c in candidates if c.compile is not None and not c.compile.ok]
    best_failed = min(failed, key=lambda c: (c.failure_severity(), c.index)) if failed else None
    return SampleOutcome(tuple(candidates), chosen, best_failed, waves,
                         sum(c.input_tokens for c in candidates), sum(c.output_tokens for c in candidates),
                         early, refusal)
