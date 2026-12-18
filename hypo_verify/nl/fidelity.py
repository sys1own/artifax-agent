"""Line 2: Prompt-to-model fidelity checks and cryptographic Claim Lock (Sections 7.2–7.3)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import ast
from typing import Mapping
import re
import unicodedata

from hypo_verify.ir.ihcg_bridge import domain_commit_raw, jcs_canonicalize
from hypo_verify.ir.provenance import (
    _CLAIM,
    _NUMBER,
    _decimal,
    bind_obligation_provenance,
    collapse_exact_decimal_ratios,
    normalize_latex_comparators,
    scan_quantitative_clauses,
)
from hypo_verify.nl.contracts import DiagnosticItem, IntentBlueprint, IntentClaim
from hypo_verify.nl.literal_locus import option_strings

DOMAIN_CLAIM_LOCK = 0x07

_EXPLICIT_PROMPT_RE = re.compile(
    r"(?:<=|>=|<|>|==|≤|≥|=|"
    r"\b\d+(?:\.\d+)?(?:[eE][+\-]?\d+)?\s*(?:mM|mol|mV|V|kJ|J|Hz|kHz|MHz|Pa|kPa|MPa|degC|°C|K|s|ms|min|hr|h|m|cm|mm|kg|g|W|A|C|L|uF)\b|"
    r"\bfor\s+\d|\bover\s+[A-Za-z]\s+in\s*\[)",
    re.IGNORECASE,
)

# Attached numbers in prompt: number next to comparator, '=', unit, interval bracket, or time word
_ATTACHED_NUM_RE = re.compile(
    r"(?:(?:<=|>=|<|>|==|≤|≥|=|\[|\bfor\b|\bover\b|\bto\b|\bat\b|\bof\b)\s*([+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?))"
    r"|(?:([+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?)\s*(?:mM/s|mM|mol|mV|V|kJ/mol|kJ|J/mol|J|Hz|kHz|Pa|degC|°C|K|s\b|ms\b|min\b|steps\b|bits\b|m\^-2|m/s|kg/m\^3))"
)

# v1.1: a thousands-grouped integer (`10,000`) is ONE literal. Without this the attached-number scan below sees the
# fragments `10` (after `to`) and `000` (before a unit) and demands them in the blueprint. A decimal tail (`1,000.5`)
# or a preceding digit/comma/dot (`3.1,000`) is never a thousands group, so decimal commas are untouched.
_THOUSANDS_RE = re.compile(r"(?<![\d.,])[+\-]?\d{1,3}(?:,\d{3})+(?!\d|\.\d|,\d)")

# Scientific notation written as a product: backslash-times 10^{-8}, "× 10^-8", "x 10^8", "* 10^{8}"
_SCI_TAIL_RE = re.compile(r"\s*(?:\\times|\\cdot|×|⋅|\*|x)\s*10\s*\^\s*\{?\s*([+\-−]?\d+)\s*\}?")

# Interval phrases like `10 <= t < 30`, `for t < 10`, `for t >= 30`
_CHAINED_INTERVAL_RE = re.compile(
    r"([+\-]?(?:\d+(?:\.\d+)?))\s*(<=|<)\s*([A-Za-z][A-Za-z0-9_]*)\s*(<=|<)\s*([+\-]?(?:\d+(?:\.\d+)?))"
)
_ONE_SIDED_INTERVAL_RE = re.compile(
    r"\bfor\s+([A-Za-z][A-Za-z0-9_]*)\s*(<=|<|>=|>)\s*([+\-]?(?:\d+(?:\.\d+)?))"
)

_IDENT_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*)\b")
_CMP_IN_PRED_RE = re.compile(r"(<=|>=|==|!=|<|>)")

_GE_PHRASES = re.compile(r">=|≥|\b(?:at\s+least|no\s+less\s+than|remains?\s+>=|stays?\s+>=)\b", re.I)
_LE_PHRASES = re.compile(r"<=|≤|\b(?:at\s+most|no\s+more\s+than|never\s+exceeds?|does\s+not\s+exceed)\b", re.I)
_GT_PHRASES = re.compile(r"(?<![<>!=])>(?!=)|\b(?:strictly\s+greater\s+than|exceeds?|above|more\s+than)\b", re.I)
_LT_PHRASES = re.compile(r"(?<![<>!=])<(?!=)|\b(?:strictly\s+less\s+than|below|under|less\s+than)\b", re.I)


@dataclass(frozen=True)
class FidelityResult:
    ok: bool
    blueprint: IntentBlueprint
    diagnostics: tuple[DiagnosticItem, ...]
    advisories: tuple[str, ...]
    claim_lock: str


def _to_fraction(s: str) -> Fraction | None:
    try:
        d = Decimal(s.strip().replace("−", "-"))
        return Fraction(d)
    except (InvalidOperation, ValueError):
        return None


def _collect_blueprint_numbers(bp: IntentBlueprint) -> set[Fraction]:
    nums: set[Fraction] = set()

    def _scan(text: str) -> None:
        for m in _NUMBER.finditer(text or ""):
            f = _to_fraction(m.group(0))
            if f is not None:
                nums.add(f)
                nums.add(abs(f))

    _scan(bp.horizon_low)
    _scan(bp.horizon_high)
    for s in bp.symbols:
        _scan(s.value_expr)
        _scan(s.domain_low)
        _scan(s.domain_high)
        for dv in s.discrete_values:
            _scan(dv)
    for eq in bp.equations:
        _scan(eq.rhs)
        _scan(eq.regime_condition)
    for fam in bp.families:
        _scan(fam.rhs_expr)
        for ax in fam.axes:
            nums.add(Fraction(ax.grid_points))
            _scan(ax.bc_low_value)
            _scan(ax.bc_high_value)
    for p in bp.conservation_pools:
        _scan(p.total_expr)
        for c in p.coefficients:
            _scan(c)
    for fn in bp.functionals:
        _scan(fn.window_low)
        _scan(fn.window_high)
    for it in bp.intent_items:
        _scan(it.predicate_expr)
    return nums


def _quoted_directions(quote: str) -> tuple[str, ...] | None:
    """The comparators the quoted words allow; None when they state no direction."""
    q = normalize_latex_comparators(quote or "")
    above, below = (">=", ">"), ("<=", "<")
    # Explicit symbols in quote take precedence; a multi-clause quote may carry both >= and <=.
    for has_above, has_below in (
            (">=" in q or "≥" in q, "<=" in q or "≤" in q),
            (bool(_GE_PHRASES.search(q)), bool(_LE_PHRASES.search(q))),
            (bool(_GT_PHRASES.search(q)), bool(_LT_PHRASES.search(q)))):
        if has_above or has_below:
            return (above if has_above else ()) + (below if has_below else ())
    return None


_COMPARATORS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
_MIRRORED = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}


def _conditions(predicate: str) -> list[tuple[str, str, str]]:
    """``(left, comparator, right)`` for every comparison in the predicate; the operands are '' where it cannot be parsed."""
    text = predicate.replace("^", "**")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError:
        return [("", op, "") for op in _CMP_IN_PRED_RE.findall(predicate)]
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [ast.get_source_segment(text.strip(), x) or "" for x in (node.left, *node.comparators)]
            found += [(left, _COMPARATORS.get(type(op), "?"), right)
                      for left, op, right in zip(operands, node.ops, operands[1:])]
    return found


def _restates_range(left: str, op: str, right: str, ranges: Mapping[str, tuple[Fraction | None, Fraction | None]]) -> bool:
    """``x <= 2`` for ``x`` declared in [1, 2]: true at every point of the box, so it cannot change a verdict."""
    if left not in ranges:
        left, op, right = right, _MIRRORED.get(op, "?"), left
    low, high = ranges.get(left, (None, None))
    bound = _to_fraction(right)
    if bound is None:
        return False
    if op in ("<=", "<"):
        return high is not None and (high <= bound if op == "<=" else high < bound)
    if op in (">=", ">"):
        return low is not None and (low >= bound if op == ">=" else low > bound)
    return False


def _comparators_beside(quote: str, bound: Fraction) -> set[str]:
    """The comparators the quoted words put next to the number ``bound``, each read as ``quantity <comparator> bound``."""
    q = normalize_latex_comparators(quote or "")
    found: set[str] = set()
    for match in _NUMBER.finditer(q):
        if match.start() and (q[match.start() - 1].isalnum() or q[match.start() - 1] in "_{."):
            continue  # part of a name such as x_1, not a threshold
        value, end = _to_fraction(match.group(0)), match.end()
        if value is not None and (tail := _SCI_TAIL_RE.match(q, end)):
            value, end = value * Fraction(10) ** int(tail.group(1).replace("−", "-")), tail.end()
        if value != bound:
            continue
        if before := re.search(r"(<=|>=|≤|≥|<|>)\s*$", q[:match.start()]):
            found.add(before.group(1).replace("≤", "<=").replace("≥", ">="))
        if after := re.match(r"\s*(<=|>=|≤|≥|<|>)", q[end:]):
            found.add(_MIRRORED[after.group(1).replace("≤", "<=").replace("≥", ">=")])
    return found


def _check_comparator_polarity(item: IntentClaim,
                               ranges: Mapping[str, tuple[Fraction | None, Fraction | None]] | None = None) -> bool:
    """Check that no comparator in predicate_expr contradicts source_quote.

    Every condition of a compound claim counts, and each one is held to the comparators the quote puts beside its own
    threshold: a question using both directions does not allow either direction for every quantity."""
    conditions = _conditions(item.predicate_expr)
    allowed = _quoted_directions(item.source_quote)
    if not conditions or allowed is None:
        return True
    compound = len(conditions) > 1

    def agrees(left: str, op: str, right: str) -> bool:
        if compound and op in ("<", "<=", ">", ">="):
            bound, direction = _to_fraction(right), op
            if bound is None:
                bound, direction = _to_fraction(left), _MIRRORED[op]
            stated = _comparators_beside(item.source_quote, bound) if bound is not None else set()
            if stated:
                return any(direction[0] == beside[0] for beside in stated)  # same side; strictness is not compared
        return op in allowed

    return all(agrees(*c) or compound and _restates_range(*c, ranges or {}) for c in conditions)


_SIGN_CONSTRAINT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<sym>[A-Za-z][A-Za-z0-9]*(?:_(?:\{[^}]*\}|[A-Za-z0-9]+))*)\s*(?P<op>>=|≥|\\geq?(?![A-Za-z])|>)\s*0(?![\d.])"
)


def _symbol_key(name: str) -> str:
    return re.sub(r"[\\_{}$\s]", "", name or "")


def _sign_constraint_spans(prompt: str, bp: IntentBlueprint) -> list[tuple[int, int]]:
    """Spans of ``X > 0`` / ``X >= 0`` restatements that the blueprint already encodes as ``positivity``.

    ``R_L > 0`` is carried by the symbol's ``positivity`` field (``positive`` / ``nonnegative``), not by a numeric
    literal or a claim; ``>`` needs ``positive`` while ``>=`` is satisfied by either.
    """
    positivity = {_symbol_key(s.name): s.positivity for s in bp.symbols}
    spans: list[tuple[int, int]] = []
    for m in _SIGN_CONSTRAINT_RE.finditer(prompt):
        declared = positivity.get(_symbol_key(m.group("sym")), "unspecified")
        strict = m.group("op") == ">"
        if declared == "positive" or (declared == "nonnegative" and not strict):
            spans.append((m.start(), m.end()))
    return spans


_RANGE_OF_SYMBOL_RE = re.compile(
    r"(?P<sym>[A-Za-z](?:_\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}|_[A-Za-z0-9]+)?)\s*(?:\\in|∈)\s*(?P<rng>\[[^\[\]]*\])"
)


def _symbol_root(token: str) -> str:
    """``I_{\\text{crit}}`` -> ``I``; ``T_a`` -> ``T``: the base letter a quantity is known by."""
    return re.sub(r"[^A-Za-z].*$", "", token.strip())


def _derived_range_spans(prompt: str, bp: IntentBlueprint) -> list[tuple[int, int]]:
    """Spans of ``Q \\in [lo, hi]`` where ``Q`` is a derived quantity that is reported, not an input.

    For a derived ``output_metric`` (the control located along an equilibrium family, e.g. ``I_crit in [8, 22] A``) the
    normalizer deliberately clears any domain: an invented output range would make claims tautological. The stated
    search interval therefore cannot live in the blueprint, and its bounds are not silently dropped input literals.
    """
    derived = {_symbol_root(s.name) for s in bp.symbols if s.role == "output_metric"}
    for it in bp.intent_items:
        if it.role == "REQUESTED_QUANTITY":
            derived.update(_symbol_root(t) for t in re.findall(r"[A-Za-z][A-Za-z0-9_]*", it.predicate_expr))
    derived.discard("")
    spans: list[tuple[int, int]] = []
    for m in _RANGE_OF_SYMBOL_RE.finditer(prompt):
        if _symbol_root(m.group("sym")) in derived:
            spans.append((m.start("rng"), m.end("rng")))
    return spans


def _covered_spans(prompt: str, bp: IntentBlueprint) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    # Spans of non-hypothesis item quotes
    for it in bp.intent_items:
        if it.role in (
            "SIMULATION_CONFIG",
            "OPERATING_DOMAIN",
            "DEFINITIONAL_IDENTITY",
            "BUILDER_SOFTWARE_REQUIREMENT",
        ) and it.source_quote:
            q = unicodedata.normalize("NFC", it.source_quote)
            idx = prompt.find(q)
            if idx >= 0:
                spans.append((idx, idx + len(q)))
    # Spans of explicit regime interval phrases and time-horizon phrases in prompt
    for pat in (_CHAINED_INTERVAL_RE, _ONE_SIDED_INTERVAL_RE):
        for m in pat.finditer(prompt):
            spans.append((m.start(), m.end()))
    for m in re.finditer(r"\bover\s+\$?[A-Za-z][A-Za-z0-9_]*\s+(?:in|\\in|∈)\s*\[[^\]]+\]\$?", prompt):
        spans.append((m.start(), m.end()))
    for m in re.finditer(r"\bover\s+\d+(?:\.\d+)?\s*(?:s|ms|min|hr|h|seconds?|minutes?|hours?|days?|steps?)\b", prompt, re.I):
        spans.append((m.start(), m.end()))
    # "over the box x in [0, 2]" / "over the search region z in [1, 3]": the same quantification domain with a noun phrase.
    for m in re.finditer(r"\bover\s+(?:the|a|an)\s+(?:[A-Za-z-]+\s+){0,3}?[A-Za-z][A-Za-z0-9_]*\s+(?:in|∈)\s*\[[^\]]+\]", prompt):
        spans.append((m.start(), m.end()))
    # "... maximum power over $R_L > 0$": a quantification domain written as a math relation after "over".
    # (A threshold such as "over $100$" starts with a digit and is deliberately not matched.)
    for m in re.finditer(r"\bover\s+\$(?!\s*[-+−]?\s*\d)[^$]*\$", prompt):
        spans.append((m.start(), m.end()))
    spans.extend(_sign_constraint_spans(prompt, bp))
    # Spans of definitional equation assignments like `u(t) = 0.5 mM/s`, `T_C = 37`, `A(0) = 8.0`
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_]*(?:\([^)]*\))?\s*=\s*[^,.;\n]+", prompt):
        spans.append((m.start(), m.end()))
    return spans


def _span_overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(not (end <= s or start >= e) for s, e in spans)


# "Locate the critical tension boundary separating feasible from excess length": an imperative naming a boundary (or a
# critical value) and the two sides it separates. A period inside a number does not end the sentence.
_BOUNDARY_DISCOVERY = re.compile(
    r"(?is)\b(?:locate|find|determine|identify)\b(?:[^.?!]|\.(?=\d)){0,80}?\b(?:boundary|critical)\b"
    r"(?:[^.?!]|\.(?=\d)){0,240}?\b(?:separat|divid)(?:e|es|ing)\b"
)
_SEARCH_BOX = re.compile(r"(?:\bin\b|\\in|∈)\s*\$?\[")
# What makes a question stochastic or dynamic, not algebraic: a rate of change, a random draw, trials, an event probability
# (`P(...)`, "the probability that ..."). The bare word "probability" does not: "the bit-error probability is
# P_e = 1 - normal_cdf(Q)" is a closed-form function of the control, and so is its boundary.
_NOT_ALGEBRAIC = re.compile(
    r"(?i)\bd\s*\(?\s*[a-z]\w*\s*\)?\s*/\s*dt\b|\brandom\b|\bbinomial\b|\btrials?\b|\bmonte[- ]carlo\b|\bprobability\s+(?:that|of\s+(?:an?|the)\s+event)\b"
    r"|(?-i:\bP\s*\()"
)


def asks_boundary_discovery(prompt: str) -> bool:
    """True when the question asks for the control value, inside a box, where a stated requirement changes sides."""
    return bool(_BOUNDARY_DISCOVERY.search(prompt) and _SEARCH_BOX.search(prompt)) and not _NOT_ALGEBRAIC.search(prompt)


_COMPLEMENT = {"<=": ">", "<": ">=", ">=": "<", ">": "<="}
_CLAUSE_OP = {"≤": "<=", "≥": ">=", "<=": "<=", ">=": ">=", "<": "<", ">": ">"}
_PREDICATE_RE = re.compile(r"^\s*(?P<lhs>.+?)\s*(?P<op><=|>=|<|>)\s*(?P<rhs>[^<>=]+?)\s*$")
_TEXT_WRAPPER_RE = re.compile(r"\\(?:text|mathrm|mathit|operatorname)\b")


def _observable_key(text: str) -> str:
    return re.sub(r"[\\_{}$\s]", "", _TEXT_WRAPPER_RE.sub("", text or ""))


def _clause_relation(prompt: str, cl) -> tuple[str, str, Decimal] | None:
    """`(observable key, comparator, threshold)` of a scanned clause written `lhs <op> number`, else None."""
    op = _CLAUSE_OP.get(normalize_latex_comparators(cl.comparator).strip())
    value = _decimal(cl.number_text)
    if op is None or value is None:
        return None
    before = prompt[:cl.start]
    segment = before.rsplit("$", 1)[-1] if before.count("$") % 2 == 1 else before.split()[-1] if before.split() else ""
    key = _observable_key(segment)
    return (key, op, value) if key else None


def _partition_cover(prompt: str, cl, claims: list[tuple[int, int, IntentClaim]]) -> list[IntentClaim]:
    """The boundary claims that account for an otherwise uncovered clause of a two-sided partition.

    A boundary question names the two sides of one requirement: `X <= c` (acceptable) and `X > c` (unacceptable). The single
    canonical `boundary_threshold` claim states that requirement once, so the other side, or the same side quoted
    elsewhere in the sentence, is that claim, not a dropped one. Only the exact relation counts: the same observable,
    the same threshold value, and the same comparator or its exact complement (`<=`/`>`, `<`/`>=`). A different
    observable, threshold or direction (`Q >= 3.0` beside `P_e <= 0.01`) is not accounted for and stays uncovered."""
    relation = _clause_relation(prompt, cl)
    if relation is None:
        return []
    key, op, value = relation
    accounted = []
    for _, _, item in claims:
        if item.quantifier != "boundary_threshold":
            continue
        m = _PREDICATE_RE.match(collapse_exact_decimal_ratios(item.predicate_expr))
        claim_value = _decimal(m["rhs"]) if m else None
        if m and claim_value is not None and claim_value == value and _observable_key(m["lhs"]) == key \
                and (m["op"] == op or _COMPLEMENT[m["op"]] == op):
            accounted.append(item)
    return accounted


def compute_claim_lock(blueprint: IntentBlueprint) -> str:
    """Compute domain-separated BLAKE3 claim lock `0x07 || JCS([...])` (Section 7.3)."""
    sym_units = {s.name: s.unit for s in blueprint.symbols}
    func_targets = {f.id: f.target for f in blueprint.functionals}
    records = []
    for it in sorted(
        (c for c in blueprint.intent_items if c.role == "HYPOTHESIS_CLAIM"),
        key=lambda c: c.id,
    ):
        referenced_units = {}
        for name in sorted(set(_IDENT_RE.findall(it.predicate_expr))):
            if name in sym_units:
                referenced_units[name] = sym_units[name]
            elif name in func_targets and func_targets[name] in sym_units:
                referenced_units[name] = sym_units[func_targets[name]]
        records.append({
            "id": it.id,
            "predicate_expr": it.predicate_expr,
            "quantifier": it.quantifier,
            "time_scope": it.time_scope,
            "unit": it.unit,
            "source_quote": it.source_quote,
            "symbol_units": referenced_units,
        })
    canon = jcs_canonicalize(json.dumps(records, ensure_ascii=False))
    return domain_commit_raw(DOMAIN_CLAIM_LOCK, canon.encode("utf-8"))


def check_fidelity(
    blueprint: IntentBlueprint,
    *,
    user_prompt: str,
    mode: str = "research",
) -> FidelityResult:
    """Run Line 2 prompt-to-model fidelity checks (1–5) and compute Claim Lock."""
    prompt = unicodedata.normalize("NFC", user_prompt or "")
    diags: list[DiagnosticItem] = []
    advisories: list[str] = []

    is_explicit = bool(_EXPLICIT_PROMPT_RE.search(prompt))
    excluded_spans = _covered_spans(prompt, blueprint)
    raw_clauses = scan_quantitative_clauses(prompt)

    # Identify testable clauses not owned by config, domain, identity, or regime guards
    testable_clauses = [
        cl for cl in raw_clauses
        if not _span_overlaps_any(cl.start, cl.end, excluded_spans)
        and _CLAIM.search(cl.quote) is not None
    ]

    updated_items: list[IntentClaim] = []
    bound_hypothesis_spans: list[tuple[int, int]] = []
    bound_hypothesis_claims: list[tuple[int, int, IntentClaim]] = []

    # Check 1 & Check 4 on every intent item
    for item in blueprint.intent_items:
        quote = unicodedata.normalize("NFC", item.source_quote or "")
        quote_in_prompt = bool(quote) and (quote in prompt)

        if item.role == "HYPOTHESIS_CLAIM":
            if not quote_in_prompt:
                diags.append(
                    DiagnosticItem(
                        error_code="E_PREDICATE_DRIFT",
                        offending_collection="intent_items",
                        offending_id=item.id,
                        math_explanation=f"Hypothesis claim {item.id!r} source_quote is not a verbatim substring of the user prompt.",
                        valid_options=[],
                    )
                )
                updated_items.append(item)
                continue

            bound = bind_obligation_provenance(
                prompt,
                {
                    "id": item.id,
                    "expression": item.predicate_expr,
                    "provenance": {
                        "origin": "USER_PROMPT",
                        "quote": quote,
                        "thresholds": [],
                    },
                },
                question_kind=blueprint.question_kind,
            )
            if bound["obligation_class"] != "HYPOTHESIS_TARGET":
                # Section 7.2.1: if an uncovered testable clause exists, emit E_UNGROUNDED_CLAIM;
                # otherwise demote to REQUESTED_QUANTITY with advisory.
                if testable_clauses:
                    diags.append(
                        DiagnosticItem(
                            error_code="E_UNGROUNDED_CLAIM",
                            offending_collection="intent_items",
                            offending_id=item.id,
                            math_explanation=f"Hypothesis claim {item.id!r} cannot be bound to its quote (missing claim wording or threshold number in quote).",
                            valid_options=[],
                        )
                    )
                    updated_items.append(item)
                else:
                    advisories.append(
                        f"Claim {item.id!r} demoted to REQUESTED_QUANTITY: interpreted question, not a user claim."
                    )
                    updated_items.append(item.model_copy(update={"role": "REQUESTED_QUANTITY"}))
                continue

            # Check 4: Comparator & sign polarity
            ranges = {s.name: (_to_fraction(s.domain_low), _to_fraction(s.domain_high)) for s in blueprint.symbols}
            if not _check_comparator_polarity(item, ranges):
                diags.append(
                    DiagnosticItem(
                        error_code="E_PREDICATE_DRIFT",
                        offending_collection="intent_items",
                        offending_id=item.id,
                        math_explanation=f"Predicate comparator in {item.predicate_expr!r} contradicts source quote {quote!r}.",
                        valid_options=[],
                    )
                )
            else:
                sp = bound.get("prompt_span")
                if sp:
                    span_t = (int(sp[0]), int(sp[1]))
                    bound_hypothesis_spans.append(span_t)
                    bound_hypothesis_claims.append((span_t[0], span_t[1], item))
            updated_items.append(item)
        else:
            if quote and not quote_in_prompt:
                diags.append(
                    DiagnosticItem(
                        error_code="E_PREDICATE_DRIFT",
                        offending_collection="intent_items",
                        offending_id=item.id,
                        math_explanation=f"Item {item.id!r} source_quote is not a verbatim substring of the user prompt.",
                        valid_options=[],
                    )
                )
            updated_items.append(item)

    # Check 2 (explicit prompts only): numeric literal preservation
    if is_explicit and mode == "research":
        bp_nums = _collect_blueprint_numbers(blueprint)
        # Skip approximate order-of-magnitude prose like `~10^122` or `~ 6e-10`
        approx_spans = [
            (m.start(), m.end())
            for m in re.finditer(r"~\s*[+\-]?(?:\d+(?:\.\d+)?(?:[eE][+\-]?\d+|\^\d+)?)", prompt)
        ]
        sign_spans = _sign_constraint_spans(prompt, blueprint) + _derived_range_spans(prompt, blueprint)
        thousands = [(t.start(), t.end(), t.group(0).replace(",", "")) for t in _THOUSANDS_RE.finditer(prompt)]
        seen_thousands: set[tuple[int, int]] = set()
        for m in _ATTACHED_NUM_RE.finditer(prompt):
            if _span_overlaps_any(m.start(), m.end(), approx_spans + sign_spans):
                continue
            raw_num = m.group(1) or m.group(2)
            if not raw_num:
                continue
            grp = 1 if m.group(1) else 2
            grouped = next((t for t in thousands if t[0] <= m.start(grp) and m.end(grp) <= t[1]), None)
            if grouped is not None:
                if (grouped[0], grouped[1]) in seen_thousands:
                    continue  # the fragments of one grouped literal are checked once, as the whole value
                seen_thousands.add((grouped[0], grouped[1]))
                raw_num = grouped[2]
            frac = _to_fraction(raw_num)
            if frac is not None:
                # `5.670374419 \\times 10^{-8}` is one literal: compare the product, not its mantissa
                sci = _SCI_TAIL_RE.match(prompt, m.end())
                if sci is not None:
                    frac = frac * Fraction(10) ** int(sci.group(1).replace("−", "-"))
                    raw_num = f"{raw_num}e{sci.group(1)}"
            if frac is None or frac in bp_nums:
                continue
            # Also ignore standalone index `0` in `A(0)` or `2-pool`
            if raw_num in ("0", "1", "2") and "(" in prompt[max(0, m.start() - 3):m.end() + 2]:
                continue
            ctx = " ".join(prompt[max(0, m.start() - 40):m.end() + 20].split())
            diags.append(
                DiagnosticItem(
                    error_code="E_NUMERIC_LITERAL_LOST",
                    offending_collection="root",
                    offending_id=raw_num,
                    math_explanation=(f"Numeric literal {raw_num!r} from the user prompt does not appear in the blueprint "
                                      f"(prompt context: ...{ctx}...)."),
                    valid_options=option_strings(blueprint, prompt, m.start(m.lastindex or 0), m.end(m.lastindex or 0)),
                )
            )

    # Check 3 (explicit prompts only): interval phrases match regime breakpoints
    if is_explicit and blueprint.equations:
        per_eq_guard_nums = [
            {_to_fraction(m.group(0)) for m in _NUMBER.finditer(e.regime_condition)}
            for e in blueprint.equations
            if e.regime_condition
        ]
        all_guard_nums = set().union(*per_eq_guard_nums) if per_eq_guard_nums else set()
        for m in _CHAINED_INTERVAL_RE.finditer(prompt):
            lo_f = _to_fraction(m.group(1))
            hi_f = _to_fraction(m.group(5))
            if not any(lo_f in gn and hi_f in gn for gn in per_eq_guard_nums):
                diags.append(
                    DiagnosticItem(
                        error_code="E_DROPPED_REGIME_BRANCH",
                        offending_collection="equations",
                        offending_id=blueprint.equations[0].id,
                        math_explanation=f"Prompt regime interval {m.group(0)!r} is missing from equation regime_condition guards.",
                        valid_options=[],
                    )
                )
        for m in _ONE_SIDED_INTERVAL_RE.finditer(prompt):
            val_f = _to_fraction(m.group(3))
            if val_f not in all_guard_nums:
                diags.append(
                    DiagnosticItem(
                        error_code="E_DROPPED_REGIME_BRANCH",
                        offending_collection="equations",
                        offending_id=blueprint.equations[0].id,
                        math_explanation=f"Prompt regime branch {m.group(0)!r} is missing from equation regime_condition guards.",
                        valid_options=[],
                    )
                )

    # Check 5: Anti-gaming — uncovered testable clauses in Research mode
    if mode == "research":
        for cl in testable_clauses:
            covering = [
                it for s, e, it in bound_hypothesis_claims
                if not (cl.end <= s or cl.start >= e)
            ]
            if not covering:
                covering = _partition_cover(prompt, cl, bound_hypothesis_claims)
            if not covering:
                diags.append(
                    DiagnosticItem(
                        error_code="E_GAMED_CLAIM_DEMOTION",
                        offending_collection="intent_items",
                        offending_id="root",
                        math_explanation=f"Testable quantitative clause {cl.quote!r} in user prompt is not covered by any bound HYPOTHESIS_CLAIM.",
                        valid_options=[],
                    )
                )
                continue
            cl_val = _decimal(cl.number_text)
            sci = _SCI_TAIL_RE.match(prompt, cl.end)
            if cl_val is not None and sci is not None:
                # `5.5 \times 10^{-6}` is one threshold: compare the product, not its mantissa
                cl_val = cl_val.scaleb(int(sci.group(1).replace("−", "-")))
            if cl_val is not None and not re.search(r"\bP\s*\([^)]*$", prompt[:cl.start]):
                const_vals = {
                    s.name: _decimal(s.value_expr)
                    for s in blueprint.symbols
                    if s.role == "constant" and s.value_expr.strip()
                }
                eq_by_lhs = {}
                for eq_item in blueprint.equations:
                    eq_by_lhs.setdefault(eq_item.lhs.strip(), []).append(eq_item.rhs)
                covering_nums: set = set()
                seen_syms: set[str] = set()
                queue: list[str] = []
                for it in covering:
                    collapsed = collapse_exact_decimal_ratios(it.predicate_expr)
                    for m_num in _NUMBER.finditer(collapsed):
                        dv = _decimal(m_num.group(0))
                        if dv is not None:
                            covering_nums.add(dv)
                    queue.extend(_IDENT_RE.findall(it.predicate_expr))
                while queue:
                    sym_name = queue.pop()
                    if sym_name in seen_syms:
                        continue
                    seen_syms.add(sym_name)
                    cv = const_vals.get(sym_name)
                    if cv is not None:
                        covering_nums.add(cv)
                    for rhs_text in eq_by_lhs.get(sym_name, ()):
                        for m_num in _NUMBER.finditer(rhs_text):
                            dv = _decimal(m_num.group(0))
                            if dv is not None:
                                covering_nums.add(dv)
                        queue.extend(_IDENT_RE.findall(rhs_text))
                if cl_val not in covering_nums:
                    diags.append(
                        DiagnosticItem(
                            error_code="E_GAMED_CLAIM_DEMOTION",
                            offending_collection="intent_items",
                            offending_id="root",
                            math_explanation=(
                                f"Testable quantitative clause {cl.quote!r} (threshold {cl.number_text}) in user prompt "
                                "was dropped from the covering HYPOTHESIS_CLAIM predicate(s)."
                            ),
                            valid_options=[],
                        )
                    )

    # Check 6: a boundary-discovery question is never answered without its boundary claim
    if mode == "research" and asks_boundary_discovery(prompt) and not any(
        it.role == "HYPOTHESIS_CLAIM" and it.quantifier == "boundary_threshold" for it in updated_items
    ):
        diags.append(
            DiagnosticItem(
                error_code="E_GAMED_CLAIM_DEMOTION",
                offending_collection="intent_items",
                offending_id="root",
                math_explanation=("The question asks to locate a boundary: the requirement that separates its two sides "
                                  "must be a HYPOTHESIS_CLAIM with quantifier boundary_threshold over the swept control."),
                valid_options=[],
            )
        )

    updated_bp = blueprint.model_copy(update={"intent_items": updated_items})
    lock = compute_claim_lock(updated_bp)
    return FidelityResult(
        ok=(len(diags) == 0),
        blueprint=updated_bp,
        diagnostics=tuple(diags),
        advisories=tuple(advisories),
        claim_lock=lock,
    )
