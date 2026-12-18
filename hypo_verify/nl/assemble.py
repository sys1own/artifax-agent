"""Deterministic model assembly: `IntentCore` (`invar.intent_core.v2`) -> `IntentBlueprint` (`invar.intent.v1`).

Zero LLM calls. The assembler only ADDS mechanical structure the model used to hand-write (ids, assumptions ledger,
provenance, sign metadata, reference closure on equations) and never rewrites a claim: a claim's predicate is the
literal join of the model's `lhs`, `op`, `rhs`, and its quote, unit, quantifier and time scope are copied verbatim,
so the Claim Lock (`fidelity.compute_claim_lock`) of the assembled blueprint depends only on what the model wrote
about the claim. Soundness rules enforced here:

* no domain is ever invented: a bound the prompt did not give stays empty and surfaces as `E_DOMAIN_UNBOUND`;
* no symbol is invented for an undeclared name (only a UNIQUE case/underscore alias of a declared symbol is rewritten,
  and only inside equations and functionals, never inside a claim);
* no hidden constants are created to satisfy literal-fidelity checks.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from fractions import Fraction
import json
import re
import unicodedata

from pydantic import ValidationError

from hypo_verify.ir.constants import EXTREMUM_BOX, NL_AUTOBIND_CONSTANTS
from hypo_verify.ir.provenance import _CLAIM, _NUMBER, _decimal, normalize_latex_comparators
from hypo_verify.ir.unit_algebra import UnitAlgebraError, parse_unit_checked
from hypo_verify.nl.contracts import (
    RESERVED_NAMES,
    IntentAssumption,
    IntentBlueprint,
    IntentClaim,
    IntentEquation,
    IntentFunctional,
    IntentSymbol,
)
from hypo_verify.nl.core_schema import CoreEquation, CoreQuantity, IntentCore
from hypo_verify.nl.contrast import ContrastError, claim_reads_sampled_quantity, indicator_symbol, plan_contrast, sampled_names
from hypo_verify.nl.extrema import GLOBAL_OPS, ExtremumError, bind_global_functional
from hypo_verify.nl.quote_anchor import reanchor_quote
from hypo_verify.nl.sum_unroll import SumUnrollError, lower_combinatorics

_ROLE_MAP = {
    "parameter": "constant",
    "sweep_param": "parameter",
    "state": "state",
    "independent_var": "independent",
    "derived": "auxiliary",
    "observable": "output_metric",
    "random_var": "auxiliary",
    "input_signal": "input_signal",
}
# Functional ops the `invar.intent.v1` wire can carry today; `abs_max` is the wire's `peak_abs`.
_FUNCTIONAL_OP_MAP = {"max": "max", "min": "min", "final": "final", "abs_max": "peak_abs", "period": "period"}
_DIFFERENCE_WORDS = re.compile(r"\b(difference|delta|rise|drop|gradient|change|increment|excess|swing)\b", re.I)
_IDENT_TOKEN = re.compile(r"(?<![A-Za-z0-9_.\\])[A-Za-z][A-Za-z0-9_]*")
_FN_CALL = re.compile(r"(?<![A-Za-z0-9_.\\])([A-Za-z][A-Za-z0-9_]*)\s*\(")
_UNKNOWN_UNITS = frozenset({"unknown", "?", "tbd"})


class AssemblyError(ValueError):
    """The core cannot be lifted into a valid blueprint (reported as a schema-class failure, never swallowed)."""


@dataclass(frozen=True)
class AssemblyResult:
    blueprint: IntentBlueprint
    notes: tuple[str, ...] = ()
    alias_rewrites: tuple[tuple[str, str, str], ...] = ()  # (item, before, after)
    unresolved_symbols: tuple[tuple[str, str], ...] = ()  # (item, name): left for the compiler / typed repair


_ABS_TARGET = re.compile(r"^\s*(?:abs|fabs)\(\s*([A-Za-z_]\w*)\s*\)\s*$")


def _ident(raw: str, fallback: str) -> str:
    out = re.sub(r"[^A-Za-z0-9_]", "_", raw.strip())
    out = re.sub(r"_+", "_", out).strip("_")
    if not out or not out[0].isalpha():
        out = f"{fallback}_{out}" if out else fallback
    return out[:64]


def _unique(base: str, used: set[str]) -> str:
    cand, n = base, 2
    while cand in used:
        suffix = f"_{n}"
        cand, n = base[: 64 - len(suffix)] + suffix, n + 1
    used.add(cand)
    return cand


def _key(name: str) -> str:
    return re.sub(r"[_\s]", "", name).lower()


def _combined_draw_names(core: IntentCore) -> set[str]:
    """Names declared ``random_var`` without a supported distribution that ONE equation defines from other draws.

    A difference or other combination of draws has no distribution to declare: it is an observable computed from the
    random variables it reads (directly, or through another such name). The repair needs all of: the role is ``random_var``; its
    distribution does not parse; exactly one equation defines it; and that equation reads at least one random variable that does have
    a supported distribution (or another name already found). Anything else is left alone and fails as before."""
    drawn = {q.name for q in core.quantities if q.role == "random_var" and distribution_to_sampler(q.distribution) is not None}
    candidates = {q.name for q in core.quantities if q.role == "random_var" and q.name not in drawn}
    defining: dict[str, list[CoreEquation]] = {}
    for e in core.equations:
        defining.setdefault(e.lhs.strip(), []).append(e)
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name in sorted(candidates - found):
            eqs = defining.get(name, [])
            if len(eqs) == 1 and (referenced_names(eqs[0].rhs) - {name}) & (drawn | found):
                found.add(name)
                changed = True
    return found


def referenced_names(text: str) -> set[str]:
    """Plain identifiers an expression refers to (function-call names, reserved words and constants excluded)."""
    calls = {m.group(1) for m in _FN_CALL.finditer(text or "")}
    return {
        t for t in _IDENT_TOKEN.findall(text or "")
        if t not in calls and t not in RESERVED_NAMES and t not in NL_AUTOBIND_CONSTANTS
    }


def _sign_metadata(q: CoreQuantity) -> str:
    """'nonnegative' only where the SI dimension makes it a physical fact; never 'positive', never for differences."""
    if q.unit.strip().lower() in _UNKNOWN_UNITS:
        return "unspecified"
    try:
        parsed = parse_unit_checked(q.unit)
    except (UnitAlgebraError, ValueError, KeyError):
        return "unspecified"
    if getattr(parsed, "kind", "linear") != "linear" or getattr(parsed, "offset", 0) != 0:
        return "unspecified"
    dim = tuple(parsed.dim)
    mass = tuple(1 if i == 0 else 0 for i in range(7))
    kelvin = tuple(1 if i == 4 else 0 for i in range(7))
    if dim == mass:
        return "nonnegative"
    if dim == kelvin and not _DIFFERENCE_WORDS.search(q.description) and not q.name.lower().startswith(("d", "delta")):
        return "nonnegative"
    return "unspecified"


_DIST = re.compile(r"^\s*(Normal|Uniform|LogNormal|Exponential|Binomial)\s*\(\s*(.*?)\s*\)\s*$")


def _split_args(arg_text: str) -> list[str]:
    depth, cur, out = 0, "", []
    for ch in arg_text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def distribution_to_sampler(distribution: str) -> str | None:
    """`Normal(mu, sigma)` -> `(mu) + (sigma) * rand_normal01()`, `Binomial(n, p)` -> `rand_binomial(n, p)`; None when the family or arity is unsupported."""
    m = _DIST.match(distribution or "")
    if not m:
        return None
    args = _split_args(m.group(2))
    kind = m.group(1)
    if kind == "Normal" and len(args) == 2:
        return f"({args[0]}) + ({args[1]}) * rand_normal01()"
    if kind == "LogNormal" and len(args) == 2:
        return f"exp(({args[0]}) + ({args[1]}) * rand_normal01())"
    if kind == "Uniform" and len(args) == 2:
        return f"({args[0]}) + (({args[1]}) - ({args[0]})) * rand_uniform01()"
    if kind == "Exponential" and len(args) == 1:
        return f"rand_exponential1() / ({args[0]})"
    if kind == "Binomial" and len(args) == 2:
        # `n` must be an integer literal in [1, 4096]; the native parser, the interval layer and the kernel all fail closed otherwise.
        return f"rand_binomial({args[0]}, {args[1]})"
    return None


def _rewrite_word(text: str, before: str, after: str) -> str:
    return re.sub(rf"(?<![A-Za-z0-9_.\\]){re.escape(before)}(?![A-Za-z0-9_])", after, text)


_SENTENCE_SPLIT_RE = re.compile(r"(?:(?<!\d)[.?!](?:\s+|$)|\n+)")
_QUESTION_CUE_RE = re.compile(
    r"\?|\b(?:does|is\s+there|for\s+(?:every|all)|claim|hypothesis|whether|satisf(?:y|ies)|achieves?|prove|disprove|verify|falsify)\b",
    re.I,
)
_CMP_CUE_RE = re.compile(r"<=|>=|<|>|≤|≥|\b(?:at\s+least|at\s+most|no\s+(?:more|less)\s+than|exceed\w*|below|above)\b", re.I)


def _split_verbatim_sentences(prompt: str) -> list[str]:
    """Split ``prompt`` into verbatim non-empty sentences (every returned item is an exact substring of ``prompt``)."""
    if not prompt:
        return []
    out: list[str] = []
    start = 0
    for m in _SENTENCE_SPLIT_RE.finditer(prompt):
        end = m.start() + 1 if m.group(0)[0] in ".?!" else m.start()
        seg = prompt[start:end].strip()
        if seg and seg in prompt:
            out.append(seg)
        start = m.end()
    tail = prompt[start:].strip()
    if tail and tail in prompt:
        out.append(tail)
    return out


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"\\(?:text|mathrm|mathit|mathbf|operatorname)\{([^}]*)\}", r"\1", text or "")
    return {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9]*", cleaned) if len(t) >= 2}


def _ground_claim_source_quotes(claims, user_prompt: str, notes: list[str]) -> list:
    """Bind any non-verbatim or empty HYPOTHESIS_CLAIM ``source_quote`` to the exact verbatim prompt sentence
    containing the claim's threshold literal(s) and claim/comparator cue, without altering the claim predicate."""
    if not user_prompt:
        return list(claims)
    prompt_nfc = unicodedata.normalize("NFC", user_prompt)
    sentences = _split_verbatim_sentences(prompt_nfc)
    out: list = []
    for c in claims:
        if c.role != "HYPOTHESIS_CLAIM":
            out.append(c)
            continue
        raw_quote = unicodedata.normalize("NFC", c.source_quote or "").strip()
        if raw_quote and raw_quote in prompt_nfc:
            out.append(c)
            continue
        pred = f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
        pred_nums = {_decimal(m.group(0)) for m in _NUMBER.finditer(pred)} - {None}

        # 1. Try notation-modulo re-anchoring first when a non-empty quote was supplied and already carries a full claim cue.
        if raw_quote:
            anchored = reanchor_quote(prompt_nfc, raw_quote)
            if anchored and anchored in prompt_nfc and _CLAIM.search(anchored) and _QUESTION_CUE_RE.search(anchored):
                anchored_nums = {_decimal(m.group(0)) for m in _NUMBER.finditer(anchored)} - {None}
                if pred_nums <= anchored_nums:
                    notes.append(f"reanchored_source_quote:{c.name}")
                    out.append(c.model_copy(update={"source_quote": anchored}))
                    continue

        # 2. Fall back to deterministic verbatim sentence matching on threshold literals + claim cue.
        #    When a non-empty source_quote was provided, only ground it if it actually carries the claim's
        #    threshold literal(s) or a comparator cue (never auto-ground bogus pointers like "same as claim_9").
        if raw_quote:
            raw_nums = {_decimal(m.group(0)) for m in _NUMBER.finditer(raw_quote)} - {None}
            has_claim_thresh = bool(pred_nums) and (pred_nums <= raw_nums)
            has_cmp_cue = _CMP_CUE_RE.search(normalize_latex_comparators(raw_quote)) is not None
            if not (has_claim_thresh or has_cmp_cue):
                out.append(c)
                continue
        pred_toks = _norm_tokens(pred) | _norm_tokens(raw_quote)
        scored: list[tuple[int, int, str]] = []
        for idx, sent in enumerate(sentences):
            if _CLAIM.search(sent) is None:
                continue
            sent_nums = {_decimal(m.group(0)) for m in _NUMBER.finditer(sent)} - {None}
            if not (pred_nums <= sent_nums):
                continue
            sent_toks = _norm_tokens(sent)
            overlap = len(pred_toks & sent_toks)
            if not pred_nums and overlap == 0:
                continue
            norm_sent = normalize_latex_comparators(sent)
            score = overlap
            if _QUESTION_CUE_RE.search(norm_sent):
                score += 4
            if _CMP_CUE_RE.search(norm_sent):
                score += 2
            scored.append((score, idx, sent))

        if scored:
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_score, _, best_sent = scored[0]
            # Require either a unique top score or an explicit question/claim cue on the winning sentence.
            tied = len(scored) > 1 and scored[1][0] == best_score
            if not tied or _QUESTION_CUE_RE.search(best_sent):
                notes.append(f"grounded_source_quote:{c.name}")
                out.append(c.model_copy(update={"source_quote": best_sent}))
                continue
        out.append(c)
    return out


def _same_unit(a: str, b: str) -> bool:
    """Equal labels, or labels that parse to the same dimension, scale and offset (`Ohm` and `Ω`); unparseable never matches."""
    a, b = a.strip() or "1", b.strip() or "1"
    if a == b:
        return True
    try:
        pa, pb = parse_unit_checked(a), parse_unit_checked(b)
    except UnitAlgebraError:
        return False
    return (pa.dim, pa.scale, pa.offset, pa.kind) == (pb.dim, pb.scale, pb.offset, pb.kind)


def _clear_contradicted_claim_units(claims, notes: list[str], units: dict[str, str]) -> list:
    """`G >= 0.40` labelled `rad/s` (the unit of the swept control) over a dimensionless `G`, where the quote itself says
    "0.40, dimensionless": the label contradicts both the quantity and the user's words, so the claim names none. Without
    that wording, or over a dimensional quantity, the mismatch stays and fails closed."""
    out: list = []
    for c in claims:
        unit, name, threshold = c.claim_unit.strip(), c.lhs.strip(), c.rhs.strip()
        if (c.role == "HYPOTHESIS_CLAIM" and unit and c.op in ("<", "<=", ">", ">=")
                and units.get(name) in ("1", "dimensionless") and not _same_unit(unit, "1")
                and re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE]-?\d+)?", threshold)
                and re.search(rf"(?<![\d.]){re.escape(threshold)}[\s$,()\[\]]*(?:\\text\{{)?dimensionless", c.source_quote)):
            notes.append(f"contradicted_claim_unit_cleared:{c.name}")
            out.append(c.model_copy(update={"claim_unit": ""}))
        else:
            out.append(c)
    return out


def _clear_mixed_claim_units(claims, notes: list[str], units: dict[str, str]) -> list:
    """One claim carries one unit, but a conjunction may bound quantities of different units (`L_loss <= 1.03 * L_min and
    Z_0 >= 125 Ohm`): the model names the unit of one clause and the number of another is then judged in the wrong unit.
    When every conjunct compares a declared quantity, an absolute numeric threshold sits on a quantity whose unit is not the
    named one, and the named unit is that of another conjunct's quantity, the claim names none: each number is read in its
    own quantity's unit, exactly as `_merge_split_existence` does for a claim it joins. A claim that already carries the unit
    of its thresholds, a unit that is none of the bounded quantities', and any other shape are left as written."""
    out: list = []
    for c in claims:
        unit = c.claim_unit.strip()
        if c.role != "HYPOTHESIS_CLAIM" or not unit:
            out.append(c)
            continue
        text = f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
        try:
            node = ast.parse(re.sub(r"(?i)\band\b", "and", text).replace("^", "**"), mode="eval").body
        except SyntaxError:
            out.append(c)
            continue
        clauses = node.values if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And) else [node]
        bounded: list[tuple[str, bool]] = []  # (unit of the compared quantity, the other side is a bare numeric threshold)
        for clause in clauses:
            if not (isinstance(clause, ast.Compare) and len(clause.ops) == 1
                    and isinstance(clause.ops[0], (ast.Gt, ast.GtE, ast.Lt, ast.LtE))):
                break
            sides = (clause.left, clause.comparators[0])
            names = [x.id for x in sides if isinstance(x, ast.Name) and x.id in units]
            if len(names) != 1:
                break
            other = sides[1] if isinstance(sides[0], ast.Name) and sides[0].id in units else sides[0]
            bounded.append((units[names[0]], not any(isinstance(n, ast.Name) for n in ast.walk(other))))
        else:
            wrong = any(absolute and not _same_unit(u, unit) for u, absolute in bounded)
            if wrong and any(_same_unit(u, unit) for u, _ in bounded):
                notes.append(f"mixed_claim_units_cleared:{c.name}")
                out.append(c.model_copy(update={"claim_unit": ""}))
                continue
        out.append(c)
    return out


def _merge_split_existence(claims, notes: list[str], units: dict[str, str]) -> list:
    """`exists x: A(x) and B(x)` split into two `exists` claims over ONE quoted sentence is strictly weaker than the question
    (each could be witnessed by a different x). Claims that share a verbatim quote, quantifier and scope are rejoined with `and`.

    One claim carries one unit. When the parts differ and every part bounds a quantity in that quantity's own unit (`units`),
    the joined claim names none: each number is then read in its quantity's unit, as before. Otherwise it is "1", which
    lowering rejects rather than convert a number silently."""
    out: list = []
    groups: dict[tuple[str, str, str], int] = {}
    stated: dict[tuple[str, str, str], set[str]] = {}
    in_own_units: dict[tuple[str, str, str], bool] = {}
    for c in claims:
        key = (c.source_quote.strip(), c.quantifier, c.time_scope)
        if c.role != "HYPOTHESIS_CLAIM" or c.quantifier != "exists_domain" or not key[0] or c.config_key != "none":
            out.append(c)
            continue
        text = f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
        unit, name = c.claim_unit.strip(), c.lhs.strip()
        stated.setdefault(key, set()).add(unit)
        in_own_units[key] = in_own_units.get(key, True) and bool(c.op) and name in units and unit in ("", units[name])
        if key in groups:
            prev = out[groups[key]]
            prev_text = prev.lhs
            joined = next(iter(stated[key])) if len(stated[key]) == 1 else "" if in_own_units[key] else "1"
            out[groups[key]] = prev.model_copy(update={"lhs": f"({prev_text}) and ({text})", "op": "", "rhs": "", "claim_unit": joined})
            notes.append(f"existence_claims_rejoined:{prev.name}+{c.name}")
        else:
            groups[key] = len(out)
            out.append(c.model_copy(update={"lhs": text, "op": "", "rhs": ""}))
    return out


#: (extremum, which way the claim bounds it) -> the quantifier of the equivalent pointwise claim over the same box.
_POINTWISE = {("max", "from_below"): "exists_domain", ("max", "from_above"): "forall_domain",
              ("min", "from_above"): "exists_domain", ("min", "from_below"): "forall_domain"}


def _exact(text: str) -> Fraction | str:
    try:
        return Fraction(text.strip())
    except (ValueError, ZeroDivisionError):
        return text.strip()


def _pointwise_claim(claim, name: str, target: str, mode: str, constants: set[str], static: bool):
    """`claim` restated on the pointwise quantity, or None when it is not exactly `extremum <cmp> constant` in a matching sense."""
    text = f"{claim.lhs.strip()} {claim.op} {claim.rhs.strip()}".strip() if claim.op else claim.lhs.strip()
    try:
        node = ast.parse(text.replace("^", "**"), mode="eval").body
    except SyntaxError:
        return None
    if claim.role != "HYPOTHESIS_CLAIM" or not isinstance(node, ast.Compare) or len(node.ops) != 1 \
            or not isinstance(node.ops[0], (ast.Gt, ast.GtE, ast.Lt, ast.LtE)):
        return None
    sides = [node.left, node.comparators[0]]
    at = [i for i, side in enumerate(sides) if isinstance(side, ast.Name) and side.id == name]
    if len(at) != 1 or not {n.id for n in ast.walk(sides[1 - at[0]]) if isinstance(n, ast.Name)} <= constants:
        return None
    greater = isinstance(node.ops[0], (ast.Gt, ast.GtE))
    quantifier = _POINTWISE[mode, "from_below" if greater == (at[0] == 0) else "from_above"]
    if claim.quantifier != quantifier:  # "point_eval" asks about the extremum itself
        return None
    update = {"lhs": _rewrite_word(claim.lhs, name, target), "rhs": _rewrite_word(claim.rhs, name, target),
              "quantifier": quantifier}
    if static:
        update["time_scope"] = "none"
    return claim.model_copy(update=update)


def _reaches_state(name: str, states: set[str], defined: dict[str, str], depth: int = 0) -> bool:
    """Whether the quantity `name` is, or is defined through unguarded algebra from, an ODE state."""
    if name in states:
        return True
    if name not in defined or depth > 16:
        return False
    try:
        tree = ast.parse(defined[name].replace("^", "**").strip(), mode="eval")
    except SyntaxError:
        return False
    return any(_reaches_state(n.id, states, defined, depth + 1) for n in ast.walk(tree) if isinstance(n, ast.Name))


def _trajectory_global_extrema(core: IntentCore, notes: list[str]) -> IntentCore:
    """`global_max` over the swept box of a trajectory quantity IS the trajectory `max` functional under a universal claim.

    For an ODE system the peak of an observable over the horizon, taken over every swept parameter value, is exactly what a
    plain `max` / `abs_max` functional with a `forall_domain` claim asserts (`peak(theta) <= c` for all theta in the box). The
    static `global_max` oracle cannot read a trajectory, so Stage 2 writing it that way would end in
    `E_UNCERTIFIED_GLOBAL_EXTREMUM`. The rewrite is made only when it is an exact equivalence: the box is the whole declared
    range of every swept parameter, the target reaches an ODE state, and each claim that reads the extremum is a universal
    bound on the favourable side (`global_max <= c`, `global_min >= c`). A claim of the other side is an existential
    statement, a sub-box is a different claim, and an expression that is not a declared quantity or the absolute value of
    one is not a peak magnitude - all of those are left as written and still fail closed."""
    if not any(f.op in GLOBAL_OPS for f in core.functionals) or not any(e.form == "ode" for e in core.equations):
        return core
    swept = {q.name: (_exact(q.domain_low), _exact(q.domain_high)) for q in core.quantities if q.role == "sweep_param"}
    declared = {q.name for q in core.quantities}
    states = {q.name for q in core.quantities if q.role == "state"}
    defined = {e.lhs.strip(): e.rhs for e in core.equations if e.form == "algebraic_explicit" and not e.guard.strip()}
    guarded = {e.lhs.strip() for e in core.equations if e.form == "algebraic_explicit" and e.guard.strip()}
    rewritten: list = []
    changed = False
    for f in core.functionals:
        if f.op not in GLOBAL_OPS:
            rewritten.append(f)
            continue
        mode, target = GLOBAL_OPS[f.op], f.target.strip()
        folded = _ABS_TARGET.match(target)
        name = folded.group(1) if folded else target
        word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(f.name)}(?![A-Za-z0-9_])")
        readers = [c for c in core.claims if word.search(f"{c.lhs} {c.rhs}")]
        favourable = {"max": ("<=", "<"), "min": (">=", ">")}[mode]
        flipped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<"}

        def one_sided(c) -> bool:
            if c.role != "HYPOTHESIS_CLAIM" or c.quantifier != "forall_domain":
                return False
            if c.lhs.strip() == f.name and not word.search(c.rhs):
                return c.op in favourable
            return c.rhs.strip() == f.name and not word.search(c.lhs) and flipped.get(c.op) in favourable

        try:
            over = {b.symbol: (_exact(b.low), _exact(b.high)) for b in f.box}
        except (ValueError, ZeroDivisionError):
            over = {}
        elsewhere = any(word.search(f"{e.rhs} {e.guard}") for e in core.equations) \
            or any(word.search(g.target) for g in core.functionals if g is not f)
        exact = (
            name in declared and name not in guarded and over and over == swept and readers and all(one_sided(c) for c in readers)
            and not elsewhere and _reaches_state(name, states, defined) and (mode == "max" or not folded))
        if not exact:
            rewritten.append(f)
            continue
        op = "abs_max" if folded else mode
        rewritten.append(f.model_copy(update={"op": op, "target": name, "box": []}))
        notes.append(f"trajectory_global_extremum_as_{op}:{f.name}")
        changed = True
    return core.model_copy(update={"functionals": rewritten}) if changed else core


def _pointwise_extremum_claims(core: IntentCore, notes: list[str]) -> IntentCore:
    """`max over the box of X >= c` IS "some point has X >= c", and `max X <= c` IS "every point has X <= c" (dually for min).

    Stage 2 often writes a plain threshold question as a claim on an extremum of the searched box. Restating it pointwise is
    an exact equivalence and lets the pointwise proof routes (interval proof, witness, counterexample) judge it. On a static
    model a `max` / `min` functional windowed on the one searched quantity's whole range is the same thing. Anything else -
    a sub-box, a claim comparing the extremum with a model quantity, a quantifier that disagrees - is left as written."""
    if not any(c.role == "HYPOTHESIS_CLAIM" for c in core.claims):
        return core
    swept = {q.name: (_exact(q.domain_low), _exact(q.domain_high)) for q in core.quantities if q.role == "sweep_param"}
    static = not core.families and not any(e.form == "ode" for e in core.equations)
    if static:  # without dynamics the independent variable is one more searched coordinate
        for q in core.quantities:
            if q.role == "independent_var":
                horizon = (core.horizon_low.strip(), core.horizon_high.strip())
                low, high = horizon if all(horizon) else (q.domain_low.strip(), q.domain_high.strip())
                if low and high:
                    swept[q.name] = (_exact(low), _exact(high))
    constants = {q.name for q in core.quantities if q.role == "parameter" and q.value_expr.strip()} | {"pi", "e_euler"}
    outputs = {q.name for q in core.quantities if q.role in ("observable", "derived", "output_metric")}
    claims, kept = list(core.claims), []
    for f in core.functionals:
        mode, over = GLOBAL_OPS.get(f.op), {b.symbol: (_exact(b.low), _exact(b.high)) for b in f.box}
        if mode is None and static and f.op in ("max", "min") and f.window_low.strip() and len(swept) == 1:
            mode, over = f.op, {next(iter(swept)): (_exact(f.window_low), _exact(f.window_high))}
        word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(f.name)}(?![A-Za-z0-9_])")
        readers = [i for i, c in enumerate(claims) if word.search(f"{c.lhs} {c.rhs}")]
        elsewhere = any(word.search(f"{e.rhs} {e.guard}") for e in core.equations) \
            or any(word.search(g.target) for g in core.functionals if g is not f)
        if mode is None or not over or over != swept or elsewhere or f.target.strip() not in outputs:
            kept.append(f)
        elif not readers:
            notes.append(f"unread_extremum_dropped:{f.name}")
        else:
            new = _pointwise_claim(claims[readers[0]], f.name, f.target.strip(), mode, constants, static) if len(readers) == 1 else None
            if new is None:
                kept.append(f)
            else:
                claims[readers[0]] = new
                notes.append(f"extremum_claim_pointwise:{f.name}")
    if len(kept) == len(core.functionals):
        return core
    return core.model_copy(update={"functionals": kept, "claims": claims})


_PLAIN_NUMBER = re.compile(r"[+]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_STATE_RATE = re.compile(r"d\(\s*([A-Za-z_]\w*)\s*\)\s*/\s*dt")


def _linear_in_states(text: str, states: set[str], named: dict[str, str] | None = None
                      ) -> tuple[dict[str, Fraction], Fraction] | None:
    """`(coefficients, constant)` of an expression that is a constant-coefficient linear form of `states`, else None.

    `named` maps an intermediate observable to its defining expression, so `D = x2 - x1` and `E = 2*D` resolve through."""
    named = named or {}

    def walk(node: ast.AST, depth: int = 0) -> tuple[dict[str, Fraction], Fraction] | None:
        if depth > 16:
            return None
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return {}, Fraction(str(node.value))
        if isinstance(node, ast.Name):
            if node.id in states:
                return {node.id: Fraction(1)}, Fraction(0)
            if node.id in named:
                try:
                    return walk(ast.parse(named[node.id].replace("^", "**").strip(), mode="eval").body, depth + 1)
                except (SyntaxError, ValueError):
                    return None
            return None
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            inner = walk(node.operand, depth + 1)
            sign = -1 if isinstance(node.op, ast.USub) else 1
            return None if inner is None else ({k: sign * v for k, v in inner[0].items()}, sign * inner[1])
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            a, b = walk(node.left, depth + 1), walk(node.right, depth + 1)
            if a is None or b is None:
                return None
            if isinstance(node.op, (ast.Add, ast.Sub)):
                sign = 1 if isinstance(node.op, ast.Add) else -1
                merged = dict(a[0])
                for k, v in b[0].items():
                    merged[k] = merged.get(k, Fraction(0)) + sign * v
                return merged, a[1] + sign * b[1]
            if isinstance(node.op, ast.Mult):
                if a[0] and b[0]:
                    return None  # a product of two states is not linear
                (lin, scale) = (a, b[1]) if a[0] or not b[0] else (b, a[1])
                return {k: v * scale for k, v in lin[0].items()}, lin[1] * scale
            if b[0] or b[1] == 0:
                return None
            return {k: v / b[1] for k, v in a[0].items()}, a[1] / b[1]
        return None
    try:
        return walk(ast.parse(text.replace("^", "**").strip(), mode="eval").body)
    except (SyntaxError, ValueError):
        return None


def _lift_linear_trajectory_targets(core: IntentCore, notes: list[str]) -> IntentCore:
    """A peak / extremum of `D = a1 x1 + a2 x2 + c` is a peak of a state: `D` gets its own rate `a1 x1' + a2 x2'`.

    Certified trajectory extrema read a differentiated STATE. A derived observable that is a constant-coefficient linear
    form of ODE states (a relative displacement `x2 - x1`) is an exact state of the same system: `D(0)` is the form at
    the initial values and `D' = sum a_i x_i'` (the Runge-Kutta stages of `D` are the same combination of the stages of the
    `x_i`, so the integrated `D` is the combination of the integrated `x_i`). Nothing is lifted unless every state it reads has one
    unguarded rate and a plain numeric initial value; any other target stays as written and is refused as before."""
    rates = {}
    for e in core.equations:
        m = _STATE_RATE.fullmatch(e.lhs.strip()) if e.form == "ode" else None
        if m:
            rates.setdefault(m.group(1), []).append(e)
    states = {q.name: q for q in core.quantities if q.role == "state"}
    defined = {e.lhs.strip(): e for e in core.equations if e.form == "algebraic_explicit" and not e.guard.strip()}
    named = {name: e.rhs for name, e in defined.items()}
    # `max_t A(t)` with `A = abs(D)` is `max_t |D(t)|`, the peak magnitude of `D` (an exact identity, as `_ABS_TARGET`)
    functionals = []
    for f in core.functionals:
        folded = _ABS_TARGET.match(defined[f.target.strip()].rhs) if f.op in ("max", "abs_max") and f.target.strip() in defined else None
        functionals.append(f.model_copy(update={"op": "abs_max", "target": folded.group(1)}) if folded else f)
        if folded:
            notes.append(f"abs_observable_folded:{f.name}")
    lifted: dict[str, tuple[CoreEquation, str]] = {}
    for f in functionals:
        name = f.target.strip()
        if f.op not in ("max", "min", "abs_max") or name in states or name in lifted or name not in defined:
            continue
        form = _linear_in_states(defined[name].rhs, set(states), named)
        if form is None or not form[0] or any(len(rates.get(s, ())) != 1 or rates[s][0].guard.strip() for s in form[0]):
            continue
        try:
            initial = form[1] + sum(c * Fraction(states[s].value_expr.strip()) for s, c in form[0].items())
        except (ValueError, ZeroDivisionError):
            continue  # an initial value that is not a plain number (a parameter, an expression) is not lifted
        rhs = " + ".join(f"({c}) * ({rates[s][0].rhs.strip()})" for s, c in sorted(form[0].items()))
        rate = CoreEquation(name=f"d_{name}", form="ode", lhs=f"d({name})/dt", rhs=rhs, solve_for="", guard="", origin="derived")
        lifted[name] = (rate, repr(float(initial)))
    if not lifted:
        # the fold alone is the whole rewrite when the peaked quantity is already a state (`A = abs(x)`, `max_t A` -> `abs_max x`)
        if functionals == list(core.functionals):
            return core
        # the folded observable has no reader left unless a claim, an equation or another functional still names it
        orphans = set()
        for before, after in zip(core.functionals, functionals):
            name = before.target.strip()
            if before is after or name not in defined:
                continue
            word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")
            read = (any(word.search(f"{e.rhs} {e.guard}") for e in core.equations if e.lhs.strip() != name)
                    or any(word.search(g.target) for g in functionals) or any(word.search(f"{cl.lhs} {cl.rhs}") for cl in core.claims))
            if not read:
                orphans.add(name)
        if not orphans:
            return core.model_copy(update={"functionals": functionals})
        return core.model_copy(update={
            "functionals": functionals, "quantities": [q for q in core.quantities if q.name not in orphans],
            "equations": [e for e in core.equations if not (e.lhs.strip() in orphans and e.form == "algebraic_explicit")]})
    quantities = [q.model_copy(update={"role": "state", "value_expr": lifted[q.name][1]}) if q.name in lifted else q
                  for q in core.quantities]
    equations = [e for e in core.equations if e.lhs.strip() not in lifted or e.form != "algebraic_explicit"]
    equations += [rate for rate, _ in lifted.values()]
    notes.append("linear_trajectory_target_lifted_to_state:" + ",".join(sorted(lifted)))
    return core.model_copy(update={"quantities": quantities, "equations": equations, "functionals": functionals})


def _literal_assignments_to_parameters(core: IntentCore, notes: list[str]) -> IntentCore:
    """`t_start = 5.0` for a quantity in seconds is a fixed parameter with the value 5.0 s, not an equation.

    A bare number carries no unit, so the dimension check would read `t_start - 5.0` as a mixed-dimension equation and refuse
    the whole model. The unit belongs to the quantity: when a quantity that has a physical unit has exactly one definition, an unguarded
    explicit equation whose right side is a plain number, and no value of its own, it is declared a `parameter` holding that
    number in its unit and the equation is dropped. Same value, same unit, same readers; a dimensionless quantity (nothing to
    mismatch), or one with another definition, a guard, a stated value or a non-numeric right side, is left as written."""
    by_name = {q.name: q for q in core.quantities}
    defs: dict[str, list[CoreEquation]] = {}
    for e in core.equations:
        defs.setdefault(e.lhs.strip(), []).append(e)
    moved: dict[str, str] = {}
    for name, eqs in defs.items():
        q = by_name.get(name)
        if (q is None or q.role not in ("observable", "derived") or q.unit.strip() in ("", "1", "unknown")
                or q.value_expr.strip() or len(eqs) != 1):
            continue
        e = eqs[0]
        text = e.rhs.strip()
        if e.form == "algebraic_explicit" and not e.guard.strip() and _PLAIN_NUMBER.fullmatch(text):
            moved[name] = text
    if not moved:
        return core
    notes.extend(f"literal_assignment_is_parameter:{n}" for n in sorted(moved))
    return core.model_copy(update={
        "quantities": [q.model_copy(update={"role": "parameter", "value_expr": moved[q.name]}) if q.name in moved else q
                       for q in core.quantities],
        "equations": [e for e in core.equations if not (e.lhs.strip() in moved and e.form == "algebraic_explicit")]})


def assemble_blueprint(core: IntentCore, *, user_prompt: str = "") -> AssemblyResult:
    """Lift `core` into a validated `IntentBlueprint`. Deterministic; raises `AssemblyError` only on structural impossibility."""
    notes: list[str] = []
    alias_rewrites: list[tuple[str, str, str]] = []
    unresolved: list[tuple[str, str]] = []

    # ---- literal-bound sums and comb / binom_pmf become explicit exact terms (hoisted into derived quantities) ----
    try:
        core, comb_notes = lower_combinatorics(core)
    except SumUnrollError as exc:
        raise AssemblyError(str(exc)) from exc
    notes.extend(comb_notes)

    core = _trajectory_global_extrema(core, notes)
    core = _pointwise_extremum_claims(core, notes)
    core = _lift_linear_trajectory_targets(core, notes)
    core = _literal_assignments_to_parameters(core, notes)

    # ---- symbols ----
    symbols: list[IntentSymbol] = []
    ledger: list[IntentAssumption] = []
    used_asm: set[str] = set()

    def add_ledger(ref: str, text: str, why: str) -> None:
        asm_id = _unique(_ident(f"asm_{ref}", "asm"), used_asm)
        ledger.append(IntentAssumption(id=asm_id, symbol_or_eq_ref=ref, assumption_text=text, justification=why))

    horizon_low, horizon_high = core.horizon_low.strip(), core.horizon_high.strip()
    t0 = next((q.value_expr.strip() for q in core.quantities if q.role == "independent_var" and q.value_expr.strip()), "")
    try:
        starts_late = bool(t0 and horizon_low and Fraction(t0) < Fraction(horizon_low))
    except (ValueError, ZeroDivisionError):
        starts_late = False
    if starts_late and any(f.window_low.strip() or f.window_high.strip() for f in core.functionals):
        # The initial conditions are given at t0, so integration starts there; a horizon that begins at the window start is the
        # window written on the horizon. The window itself stays on the functional.
        notes.append(f"horizon_low_reset_to_initial_time:{horizon_low}->{t0}")
        horizon_low = t0

    declared: dict[str, CoreQuantity] = {}
    sampler_equations: list[IntentEquation] = []
    random_samplers: dict[str, str] = {}
    used_eq_ids: set[str] = set()
    combined_draws = _combined_draw_names(core)  # random_vars that are really functions of other draws (observables)
    for q in core.quantities:
        if q.name in combined_draws:
            # `D = C2 - C1` declared as a random_var: it has no distribution of its own, the draws are the quantities it is
            # computed from. It is an observable defined by its equation; its value is still sampled through those draws.
            q = q.model_copy(update={"role": "observable", "distribution": ""})
            notes.append(f"random_var_is_a_combination_of_draws:{q.name}")
        declared[q.name] = q
        unit = q.unit.strip() or "1"
        positivity = q.sign if q.sign != "unspecified" else _sign_metadata(q)
        domain_low, domain_high = q.domain_low.strip(), q.domain_high.strip()
        if (q.role == "independent_var" and horizon_low and horizon_high
                and (domain_low, domain_high) != (horizon_low, horizon_high) and (domain_low or domain_high)):
            # The horizon is the integration interval. A narrower independent-variable domain is a reporting WINDOW that was
            # written on the clock; it would move the initial time off the stated initial conditions. Windows live on functionals.
            notes.append(f"independent_var_domain_reset_to_horizon:{q.name}")
            domain_low, domain_high = horizon_low, horizon_high
        symbols.append(IntentSymbol(
            name=q.name, role=_ROLE_MAP[q.role], unit=unit, value_expr=q.value_expr.strip(),
            domain_low=domain_low, domain_high=domain_high, positivity=positivity,
            discrete_values=[], provenance=q.origin, description=q.description))
        if q.origin in ("literature_standard", "assumed_default"):
            add_ledger(q.name, f"{q.name} = {q.value_expr or 'unspecified'} [{unit}] is a {q.origin.replace('_', ' ')} quantity "
                               "supplied by the model, not stated in the prompt.",
                       f"origin={q.origin}")
        if positivity != "unspecified" and q.sign == "unspecified":
            add_ledger(q.name, f"{q.name} is recorded as nonnegative because its SI dimension is physically nonnegative.",
                       "sign metadata derived from the unit; no domain bound was invented")
        if unit.lower() in _UNKNOWN_UNITS:
            notes.append(f"unknown_unit:{q.name}: empirical coefficient without a stated unit (dimensional inference applies)")
        if q.role == "random_var":
            sampler = distribution_to_sampler(q.distribution)
            if sampler is None:
                raise AssemblyError(f"random_var {q.name!r} needs a supported distribution "
                                    f"(Normal, LogNormal, Uniform, Exponential, Binomial), got {q.distribution!r}")
            random_samplers[q.name] = re.sub(r"\s+", "", sampler)
            sampler_equations.append(IntentEquation(
                id=_unique(_ident(f"eq_{q.name}_sample", "eq"), used_eq_ids), form="monte_carlo_estimand", lhs=q.name,
                rhs=sampler, solve_for="", regime_condition="", provenance="derived"))
            notes.append(f"random_var:{q.name}~{q.distribution.strip()}")

    declared_names = set(declared) | {f.name for f in core.functionals}
    if core.independent_var.strip():
        declared_names.add(core.independent_var.strip())
    by_key: dict[str, list[str]] = {}
    for n in declared_names:
        by_key.setdefault(_key(n), []).append(n)

    def resolve_alias(item: str, text: str, *, allow_rewrite: bool) -> str:
        """Rewrite a name that is a UNIQUE case/underscore alias of a declared symbol; report everything else."""
        out = text
        for name in sorted(referenced_names(text)):
            if name in declared_names:
                continue
            candidates = by_key.get(_key(name), [])
            if allow_rewrite and len(candidates) == 1:
                out = _rewrite_word(out, name, candidates[0])
                alias_rewrites.append((item, name, candidates[0]))
            else:
                unresolved.append((item, name))
        return out

    # ---- equations ----
    equations: list[IntentEquation] = []
    for e in core.equations:
        if e.lhs.strip() in random_samplers:
            # a random_var is defined by its `distribution` alone; an equation that only restates that same distribution is
            # redundant, so it is absorbed (a DIFFERENT definition is kept and fails as a duplicate definition)
            restated = distribution_to_sampler(e.rhs)
            if restated is not None and re.sub(r"\s+", "", restated) == random_samplers[e.lhs.strip()]:
                notes.append(f"redundant_distribution_equation:{e.lhs.strip()}")
                continue
        eq_id = _unique(_ident(e.name if e.name.startswith("eq_") else f"eq_{e.name}", "eq"), used_eq_ids)
        lhs = e.lhs
        if e.form in ("algebraic_explicit", "fixed_point_map") and lhs.strip() not in declared_names:
            # an equation target that is not declared is a typed-repair matter, never silently declared here
            unresolved.append((eq_id, lhs.strip()))
        rhs = resolve_alias(eq_id, e.rhs, allow_rewrite=True)
        guard = resolve_alias(eq_id, e.guard, allow_rewrite=True) if e.guard.strip() else ""
        equations.append(IntentEquation(
            id=eq_id, form=e.form, lhs=lhs.strip(), rhs=rhs.strip(), solve_for=e.solve_for.strip(),
            regime_condition=guard.strip(), provenance=e.origin))
        if e.origin in ("literature_standard", "assumed_default"):
            add_ledger(eq_id, f"Equation {eq_id} ({e.name}) is a {e.origin.replace('_', ' ')} relation supplied by the model.",
                       f"origin={e.origin}")
    equations.extend(sampler_equations)

    # ---- probability estimands (`prob_exceed`): each becomes a structural 0/1 indicator observable `IND_<name>` ----
    # The claim is rewritten over the indicators, so the sealed model is self-describing: `research/mc_replicates.py` reads the
    # indicators and the contrast claims back out of it. A probability is never a per-draw quantity; the verdict path is unchanged
    # (a Monte Carlo claim over per-draw symbols ends as a computation with no claim) and the statistical evidence is advisory.
    estimand_rename: dict[str, str] = {}
    if any(f.op == "prob_exceed" for f in core.functionals):
        try:
            plan = plan_contrast(core)
        except ContrastError as exc:
            raise AssemblyError(str(exc)) from exc
        assert plan is not None
        unknown = sorted({n for e in plan.estimands for n in referenced_names(e.target)} - {q.name for q in core.quantities})
        if unknown:
            raise AssemblyError(f"E_CONTRAST_TARGET: probability estimand target references undeclared quantities {unknown}")
        if core.archetype_hint and core.archetype_hint != "MONTE_CARLO":
            raise AssemblyError("E_CONTRAST_ARCHETYPE: a probability estimand needs a MONTE_CARLO model")
        for est in plan.estimands:
            sym = indicator_symbol(est.name)
            estimand_rename[est.name] = sym
            declared_names.add(sym)
            symbols.append(IntentSymbol(
                name=sym, role=_ROLE_MAP["observable"], unit="1", value_expr="", domain_low="0", domain_high="1",
                positivity="unspecified", discrete_values=[], provenance="derived",
                description=f"per-replicate 0/1 indicator of {est.name} = P({est.target} > {est.level})"))
            equations.append(IntentEquation(
                id=_unique(_ident(f"eq_{sym}", "eq"), used_eq_ids), form="algebraic_explicit", lhs=sym, rhs=est.indicator_expr,
                solve_for="", regime_condition="", provenance="derived"))
            add_ledger(sym, f"{est.name} is the probability that {est.target} exceeds {est.level}; it is estimated from the mean of the "
                            f"0/1 indicator {sym} over seeded replicates with an exact Clopper-Pearson interval, never from one draw.",
                       "probability estimand")
        notes.append("probability_estimands:" + ",".join(e.name for e in plan.estimands))

    # ---- functionals ----
    functionals: list[IntentFunctional] = []
    global_functionals = [f for f in core.functionals if f.op in GLOBAL_OPS]
    for f in core.functionals:
        if f.op == "prob_exceed":
            continue  # carried as an indicator observable above
        if f.op in GLOBAL_OPS:
            continue  # certified and bound as a sealed constant below, once the claims that read it are known
        op = _FUNCTIONAL_OP_MAP.get(f.op)
        if op is None:
            raise AssemblyError(f"functional {f.name!r} op {f.op!r} is not carried by invar.intent.v1 yet")
        target = resolve_alias(f"functionals:{f.name}", f.target, allow_rewrite=True)
        folded = _ABS_TARGET.match(target.strip())
        if folded and f.op == "max":
            # max_t |x(t)| is exactly the peak-magnitude functional of x (an exact identity, so no semantics change)
            op, target = _FUNCTIONAL_OP_MAP["abs_max"], folded.group(1)
            notes.append(f"abs_target_folded:{f.name}")
        functionals.append(IntentFunctional(
            id=f.name, op=op, target=target.strip(), window_low=f.window_low.strip(), window_high=f.window_high.strip()))

    # ---- certified global extrema (bound as sealed constants; the claim picks the favourable end of the bracket) ----
    claim_predicates = [f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
                        for c in core.claims if c.role == "HYPOTHESIS_CLAIM"]
    for f in global_functionals:
        try:
            bound = bind_global_functional(core, f, claim_predicates)
        except ExtremumError as exc:
            raise AssemblyError(str(exc)) from exc
        symbols.append(IntentSymbol(
            name=f.name, role="constant", unit=bound.unit, value_expr=repr(bound.value), domain_low="", domain_high="",
            positivity="unspecified", discrete_values=[], provenance="derived",
            description=f"certified global {bound.mode} of {f.target.strip()}"))
        box_text = ", ".join(f"{n} in [{lo:g}, {hi:g}]" for n, lo, hi in bound.box)
        add_ledger(f.name, f"{f.name} is the global {bound.mode} of {f.target.strip()} over {box_text}: certified bracket "
                           f"[{bound.lower!r}, {bound.upper!r}] from interval branch-and-bound ({bound.boxes_evaluated} boxes); the {bound.side} "
                           f"bound {bound.value!r} is used because it is the end most favourable to the stated claim.",
                   "certified_global_extremum")
        for n, lo, hi in bound.box:  # structured, so lowering can hold each searched range against the prompt
            add_ledger(n, json.dumps([lo, hi]), EXTREMUM_BOX)
        notes.append(f"global_{bound.mode}:{f.name}:{bound.side}")

    # ---- claims (verbatim: the Claim Lock depends only on these fields) ----
    claims: list[IntentClaim] = []
    used_claim_ids: set[str] = set()
    grounded_claims = _ground_claim_source_quotes(core.claims, user_prompt, notes)
    claim_units = {q.name: q.unit.strip() for q in core.quantities}
    core_claims = _clear_mixed_claim_units(_merge_split_existence(grounded_claims, notes, claim_units), notes, claim_units)
    core_claims = _clear_contradicted_claim_units(core_claims, notes, claim_units)
    for c in core_claims:
        predicate = f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
        for est_name, est_symbol in estimand_rename.items():
            predicate = _rewrite_word(predicate, est_name, est_symbol)
        for name in sorted(referenced_names(predicate)):
            if name not in declared_names:
                unresolved.append((f"claim:{c.name}", name))
        claims.append(IntentClaim(
            id=_unique(_ident(c.name, "claim"), used_claim_ids), role=c.role, predicate_expr=predicate,
            quantifier=c.quantifier, time_scope=c.time_scope, unit=c.claim_unit, config_key=c.config_key,
            provenance="user_explicit" if c.source_quote.strip() else "derived_from_user", source_quote=c.source_quote))

    # ---- a comparison claim must not read a quantity that depends on a random draw (P1-8 / P1-7) ----
    # A per-draw obligation over a sampled quantity would be judged on ONE replicate, which is not evidence about the model. A
    # probability is stated with `prob_exceed` (certified statistically, never per draw). Refusing it here is a typed, repairable
    # message instead of a late solver timeout, and it holds whether the 0/1 indicators are hand-written or estimand-derived.
    if random_samplers or any(re.search(r"\brand_(?:uniform01|normal01|exponential1|binomial)\b|\b(?:Normal|Uniform|Exponential|Binomial|Bernoulli)\s*\(", e.rhs)
                              for e in equations):
        sampled = sampled_names([(e.lhs, e.rhs) for e in equations], seeds=set(random_samplers))
        for cl in claims:
            if cl.role == "HYPOTHESIS_CLAIM" and re.search(r"[<>=≤≥]", cl.predicate_expr):
                hit = claim_reads_sampled_quantity(cl.predicate_expr, sampled)
                if hit:
                    # kept under the 300 characters `nl/sample.py` forwards to the re-ask, so the instruction is not cut off
                    raise AssemblyError(
                        f"E_CLAIM_OVER_SAMPLED_QUANTITY: claim {cl.id!r} compares {hit} (random draws): judged on one replicate. "
                        "Use a prob_exceed functional and claim a bound on that probability or on a difference of two probabilities.")

    try:
        blueprint = IntentBlueprint(
            schema_version="invar.intent.v1", feasibility_verdict=core.feasibility_verdict,
            question_kind=core.question_kind, scientific_domain=core.scientific_domain,
            problem_summary=core.problem_summary, independent_var=core.independent_var,
            horizon_low=horizon_low, horizon_high=horizon_high, symbols=symbols, equations=equations,
            families=list(core.families), conservation_pools=list(core.conservation_pools), functionals=functionals,
            intent_items=claims, analyses=list(core.analyses), assumptions_ledger=ledger,
            clarification_needed=list(core.clarification_needed),
            quantity_aliases={a: o for a, o in core.quantity_aliases.items() if any(s.name == a for s in symbols)})
    except (ValidationError, ValueError) as exc:
        raise AssemblyError(f"assembled blueprint failed invar.intent.v1 validation: {exc}") from exc

    if core.archetype_hint:
        notes.append(f"archetype_hint:{core.archetype_hint}")
    return AssemblyResult(blueprint=blueprint, notes=tuple(notes), alias_rewrites=tuple(alias_rewrites),
                          unresolved_symbols=tuple(unresolved))


def assembled_claim_records(blueprint: IntentBlueprint) -> list[tuple[str, str, str, str, str, str]]:
    """The claim fields the Claim Lock covers, for monotonicity tests: (id, predicate, quantifier, scope, unit, quote)."""
    return [(c.id, c.predicate_expr, c.quantifier, c.time_scope, c.unit, c.source_quote)
            for c in blueprint.intent_items if c.role == "HYPOTHESIS_CLAIM"]
