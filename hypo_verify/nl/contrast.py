"""Probability estimands and contrast claims over them (`nl`, layer 2, pure: no I/O, no sampling).

The claim form for discrete-count Monte Carlo questions such as "does raising the noise raise ``P(C2 > C1)`` by at least 0.5".

* A **probability estimand** is a core functional ``prob_exceed``: ``P(target > level)``. ``target`` is an expression over
  declared quantities and ``level`` is an exact rational literal; ``P(C2 > C1)`` is ``target="C2 - C1", level="0"`` and the
  strict ``>`` is exact for any real-valued target. Its only lowering is the per-replicate 0/1 indicator
  ``1 - step(level - target)`` (``step(x) = 1`` iff ``x >= 0``, so the indicator is 1 iff ``target > level``).
* A **contrast claim** is a linear comparison over one or two estimands: ``P_a - P_b >= d`` (``>``, ``<=`` and ``<`` too, and any
  algebraically equivalent spelling such as ``P_a >= P_b + d``) or ``P_a >= d``. It is normalised to
  ``P_pos [- P_neg] (>=|>|<=|<) delta`` with ``delta`` an exact ``Fraction``.

A probability symbol is NOT a per-draw quantity: reading ``P_hi`` inside an ordinary claim would judge a probability on a single
replicate. This module therefore never produces a symbol a per-draw claim can read; it only parses and validates, and the caller
decides what may certify the contrast (``research/mc_contrast.py`` supplies the exact Clopper-Pearson evidence).
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Literal

from hypo_verify.nl.core_schema import CoreFunctional, IntentCore

Sense = Literal["ge", "le"]


class ContrastError(ValueError):
    """A probability estimand or contrast claim is malformed. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class ProbabilityEstimand:
    name: str
    target: str
    level: Fraction

    @property
    def indicator_expr(self) -> str:
        """Per-replicate 0/1 indicator of ``target > level`` (exact: ``step(x)`` is 1 iff ``x >= 0``)."""
        return f"1 - step(({self.level}) - ({self.target}))"


@dataclass(frozen=True)
class ContrastSpec:
    """The claim ``P_positive [- P_negative] OP delta``; ``sense`` ``ge`` means ``>=``/``>`` and ``le`` means ``<=``/``<``."""

    claim_name: str
    positive: str
    negative: str | None
    delta: Fraction
    sense: Sense
    strict: bool

    @property
    def span(self) -> tuple[Fraction, Fraction]:
        """The range the compared quantity can take: ``[-1, 1]`` for a difference, ``[0, 1]`` for one probability."""
        return (Fraction(-1) if self.negative else Fraction(0), Fraction(1))


@dataclass(frozen=True)
class ContrastPlan:
    estimands: tuple[ProbabilityEstimand, ...]
    contrasts: tuple[ContrastSpec, ...]


_FLIP = {ast.Gt: ast.Lt, ast.GtE: ast.LtE, ast.Lt: ast.Gt, ast.LtE: ast.GtE}
_NUMBER = re.compile(r"^\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\s*$")


def _exact(text: str, what: str) -> Fraction:
    if not _NUMBER.match(text or ""):
        raise ContrastError("E_CONTRAST_LITERAL", f"{what} must be an exact numeric literal, got {text!r}")
    return Fraction(text.strip())


def estimands_of(functionals: Iterable[CoreFunctional]) -> tuple[ProbabilityEstimand, ...]:
    """Validate every ``prob_exceed`` functional and return its estimand."""
    out: list[ProbabilityEstimand] = []
    for f in functionals:
        if f.op != "prob_exceed":
            continue
        if not f.target.strip():
            raise ContrastError("E_CONTRAST_TARGET", f"probability estimand {f.name!r} has an empty target expression")
        if f.window_low.strip() or f.window_high.strip() or f.box:
            raise ContrastError("E_CONTRAST_FORM", f"probability estimand {f.name!r} takes no window or box: it is a probability over replicates")
        out.append(ProbabilityEstimand(f.name, f.target.strip(), _exact(f.level, f"level of {f.name!r}")))
    return tuple(out)


class _Linear:
    """Exact linear form ``sum(coeff * name) + const`` over the estimand names."""

    def __init__(self, names: frozenset[str], source: str) -> None:
        self.names, self.source = names, source

    def of(self, node: ast.AST) -> tuple[dict[str, Fraction], Fraction]:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            segment = ast.get_source_segment(self.source, node) or str(node.value)
            return {}, _exact(segment, "a constant")
        if isinstance(node, ast.Name):
            if node.id not in self.names:
                raise ContrastError("E_CONTRAST_MIXED", f"{node.id!r} is not a probability estimand: a contrast claim may only compare probabilities")
            return {node.id: Fraction(1)}, Fraction(0)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            coeffs, const = self.of(node.operand)
            sign = -1 if isinstance(node.op, ast.USub) else 1
            return {k: sign * v for k, v in coeffs.items()}, sign * const
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            lc, lk = self.of(node.left)
            rc, rk = self.of(node.right)
            sign = 1 if isinstance(node.op, ast.Add) else -1
            merged = dict(lc)
            for k, v in rc.items():
                merged[k] = merged.get(k, Fraction(0)) + sign * v
            return merged, lk + sign * rk
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Div)):
            lc, lk = self.of(node.left)
            rc, rk = self.of(node.right)
            if isinstance(node.op, ast.Mult) and not lc and rc:
                lc, lk, rc, rk = rc, rk, lc, lk  # constant * probability
            if not rc and (rk != 0 or isinstance(node.op, ast.Mult)):
                if isinstance(node.op, ast.Div):
                    if rk == 0:
                        raise ContrastError("E_CONTRAST_FORM", "division by zero in a contrast claim")
                    return {k: v / rk for k, v in lc.items()}, lk / rk
                return {k: v * rk for k, v in lc.items()}, lk * rk
        raise ContrastError("E_CONTRAST_FORM", f"unsupported term in a contrast claim: {ast.unparse(node)!r}")


def parse_contrast_claim(claim_name: str, predicate: str, estimand_names: Iterable[str]) -> ContrastSpec:
    """Normalise ``predicate`` to ``P_pos [- P_neg] OP delta``; raises :class:`ContrastError` on anything else."""
    names = frozenset(estimand_names)
    try:
        tree = ast.parse(predicate.strip(), mode="eval").body
    except SyntaxError as exc:
        raise ContrastError("E_CONTRAST_FORM", f"claim {claim_name!r} is not a single comparison: {predicate!r}") from exc
    if not (isinstance(tree, ast.Compare) and len(tree.ops) == 1 and type(tree.ops[0]) in _FLIP):
        raise ContrastError("E_CONTRAST_FORM", f"claim {claim_name!r} must be one of >=, >, <=, < : {predicate!r}")
    lin = _Linear(names, predicate.strip())
    lc, lk = lin.of(tree.left)
    rc, rk = lin.of(tree.comparators[0])
    coeffs = {k: lc.get(k, Fraction(0)) - rc.get(k, Fraction(0)) for k in set(lc) | set(rc)}
    coeffs = {k: v for k, v in coeffs.items() if v != 0}
    const = lk - rk  # coeffs . P + const  OP  0
    op = type(tree.ops[0])
    # coeffs . P + const  OP  0, with unit coefficients only
    if sorted(coeffs.values()) == [Fraction(-1), Fraction(1)]:  # P_pos - P_neg + const OP 0  <=>  P_pos - P_neg OP -const
        pos = next(k for k, v in coeffs.items() if v == 1)
        neg: str | None = next(k for k, v in coeffs.items() if v == -1)
        delta = -const
    elif list(coeffs.values()) == [Fraction(1)]:  # P + const OP 0  <=>  P OP -const
        (pos,) = coeffs
        neg, delta = None, -const
    elif list(coeffs.values()) == [Fraction(-1)]:  # -P + const OP 0  <=>  P (flipped OP) const
        (pos,) = coeffs
        neg, delta, op = None, const, _FLIP[op]
    else:
        raise ContrastError("E_CONTRAST_FORM", f"claim {claim_name!r} must compare P_a - P_b or P_a with a constant (unit coefficients): {predicate!r}")
    sense: Sense = "ge" if op in (ast.Gt, ast.GtE) else "le"
    if neg is not None and sense == "le":  # P_a - P_b <= d  <=>  P_b - P_a >= -d: one canonical orientation for a difference
        pos, neg, delta, sense = neg, pos, -delta, "ge"
    spec = ContrastSpec(claim_name, pos, neg, Fraction(delta), sense, strict=op in (ast.Gt, ast.Lt))
    lo, hi = spec.span
    if not lo <= spec.delta <= hi:
        raise ContrastError("E_CONTRAST_THRESHOLD_OUT_OF_RANGE",
                            f"claim {claim_name!r} compares a quantity in [{lo}, {hi}] with {spec.delta}: it is decided by the range alone")
    return spec


def plan_contrast(core: IntentCore) -> ContrastPlan | None:
    """The probability estimands and contrast claims of ``core``, or ``None`` when it declares no ``prob_exceed`` functional."""
    estimands = estimands_of(core.functionals)
    if not estimands:
        return None
    names = [e.name for e in estimands]
    if len(names) != len(set(names)):
        raise ContrastError("E_CONTRAST_FORM", "duplicate probability estimand name")
    declared = {q.name for q in core.quantities}
    for e in estimands:
        if e.name in declared:
            raise ContrastError("E_CONTRAST_FORM", f"probability estimand {e.name!r} collides with a declared quantity")
    contrasts: list[ContrastSpec] = []
    for c in core.claims:
        if c.role != "HYPOTHESIS_CLAIM":
            continue
        predicate = f"{c.lhs.strip()} {c.op} {c.rhs.strip()}".strip() if c.op else c.lhs.strip()
        if not any(re.search(rf"\b{re.escape(n)}\b", predicate) for n in names):
            continue
        contrasts.append(parse_contrast_claim(c.name, predicate, names))
    if not contrasts:
        raise ContrastError("E_CONTRAST_NO_CLAIM", "a probability estimand is declared but no hypothesis claim compares it")
    return ContrastPlan(estimands, tuple(contrasts))


INDICATOR_PREFIX = "IND_"


def indicator_symbol(estimand: str) -> str:
    """Name of the per-replicate 0/1 observable that carries ``estimand`` (assembly adds it; the replicate runner reads it)."""
    return INDICATOR_PREFIX + estimand


def indicator_equations(plan: ContrastPlan) -> list[tuple[str, str]]:
    """``(symbol, expression)`` pairs the assembler must add so each estimand is a structural 0/1 observable."""
    return [(indicator_symbol(e.name), e.indicator_expr) for e in plan.estimands]


def is_statistical_claim(predicate: str) -> bool:
    """True when a claim reads ONLY probability-estimand indicators (``IND_<name>``): it is a statistical statement about the model's
    replicate distribution, not a deterministic obligation over one draw, so it is evaluated by `research/mc_replicates.py`
    and never lowered to a SciIR obligation (the Claim Lock still covers it through the intent blueprint)."""
    import re

    names = set(re.findall(r"(?<![A-Za-z0-9_.])[A-Za-z_][A-Za-z0-9_]*", predicate))
    return bool(names) and all(n.startswith(INDICATOR_PREFIX) for n in names)


_RAND_CALL = None


def sampled_names(equations: "list[tuple[str, str]]", seeds: "set[str] | frozenset[str]" = frozenset()) -> set[str]:
    """Names whose value depends on a random draw: ``seeds`` (declared random variables), every equation target whose right side
    contains a sampler call, and (to a fixed point) every target that reads a sampled name.

    ``equations`` is ``[(lhs, rhs_text)]``. Purely lexical and conservative: a name that merely appears in a right side counts, so a
    quantity is never wrongly treated as deterministic."""
    import re

    global _RAND_CALL
    if _RAND_CALL is None:
        _RAND_CALL = re.compile(r"\brand_(?:uniform01|normal01|exponential1|binomial)\b|\b(?:Normal|Uniform|Exponential|Binomial|Bernoulli)\s*\(")
    ident = re.compile(r"(?<![A-Za-z0-9_.])[A-Za-z_][A-Za-z0-9_]*")
    sampled = set(seeds)
    changed = True
    while changed:
        changed = False
        for lhs, rhs in equations:
            if lhs in sampled:
                continue
            if _RAND_CALL.search(rhs) or any(n in sampled for n in ident.findall(rhs)):
                sampled.add(lhs)
                changed = True
    return sampled


def claim_reads_sampled_quantity(predicate: str, sampled: "set[str]") -> list[str]:
    """Sampled names a comparison claim reads, unless it is a pure probability-estimand claim (those are certified statistically)."""
    import re

    if is_statistical_claim(predicate):
        return []
    names = set(re.findall(r"(?<![A-Za-z0-9_.])[A-Za-z_][A-Za-z0-9_]*", predicate))
    return sorted(names & sampled)
