"""Sound positive verification of static sweep claims: proof, never inferred from a failed refutation.

Three modes, the duals of the falsification modes:

* ``DUAL_MODE1_UNIVERSAL_UNSAT``: exact real arithmetic. ``SAT(model and domain)`` first, then
  ``UNSAT(model and domain and not claim)`` with a minimal core (polynomial and rational models only).
* ``DUAL_MODE2B_UNIVERSAL_INTERVAL``: outward-rounded branch-and-bound in the native kernel certifies that the claim
  margin is strictly positive on the whole stated domain.
* ``DUAL_MODE2A_EXISTENCE_WITNESS``: a concrete point whose outward-rounded enclosure has a strictly positive margin.

The domain is only what the prompt states (plus pinned constants and certified extremum brackets), never a range the
model derived or assumed. Anything undecided, partial or unsupported ends without a certificate.
"""
from __future__ import annotations

import ast
import itertools
import math
import time
from typing import Mapping

import z3

from hypo_verify import _native
from . import meaningfulness as m
from .falsification import (
    _claim_margin, _ExactTranslator, _gate, _is_formula, _mode1_budget_s, _mode1_call_ms, _native_refute,
    dimension_scaled_box_budget,
)
from .meaningfulness import FidelityAudit, IhcgGraph, PositiveCertificate

_GRID_LIMIT = 729
_SEARCH_BUDGET_S = 10.0
_MAX_SOLVER_CALLS = 64


class _Refused(Exception):
    """The claim cannot be certified; the message is the certificate's machine-readable failure reason."""


def static_sweep_eligible(ihcg: IhcgGraph) -> bool:
    """A static algebraic sweep claim whose swept inputs all carry a range the prompt states."""
    if (ihcg.archetype != "PARAM_SWEEP" or ihcg.quantifier_mode not in {"FORALL", "EXISTS"} or ihcg.claimless
            or ihcg.claim_bounds is None or ihcg.forcing_schedule is not None or ihcg.uncovered_claim_inputs()):
        return False
    if any(e.kind != "ALGEBRAIC" for e in ihcg.equations.values()):
        return False
    controls = {s.symbol for s in ihcg.slots if s.role == "CONTROL_PARAM"}
    swept = any(lo < hi for name, (lo, hi) in ihcg.claim_bounds.items() if name in controls)
    return swept and any(o.obligation_class == "HYPOTHESIS_TARGET" for o in ihcg.obligations)


def claim_domain(ihcg: IhcgGraph) -> dict[str, tuple[float, float]]:
    """The quantified inputs and their ranges: the stated range, a certified bracket, or a pinned value."""
    constants = ihcg.constant_enclosures or {}
    stated = ihcg.claim_bounds or {}
    domain: dict[str, tuple[float, float]] = {}
    for slot in ihcg.slots:
        name = slot.symbol
        if name in ihcg.equations:
            continue
        lo, hi = ihcg.omega[name]
        if name in constants:
            domain[name] = constants[name]
        elif name in stated:
            domain[name] = stated[name]
        elif lo == hi:
            domain[name] = (lo, hi)
        else:
            raise _Refused(f"POSITIVE_DOMAIN_UNSTATED_INPUT:{name}")
    return domain


def _definitions(ihcg: IhcgGraph) -> list[tuple[str, ast.AST]]:
    """Explicit acyclic definitions of every derived quantity, in evaluation order."""
    symbols = {s.symbol for s in ihcg.slots}
    pending = {}
    for name, equation in ihcg.equations.items():
        node = m._parse(equation.expression)
        if name not in symbols or _is_formula(node) or name in m._variables(node):
            raise _Refused("MODEL_NOT_AN_EXPLICIT_DEFINITION")
        pending[name] = node
    ordered: list[tuple[str, ast.AST]] = []
    while pending:
        ready = [name for name, node in pending.items() if not m._variables(node) & pending.keys()]
        if not ready:
            raise _Refused("CYCLIC_MODEL_UNSUPPORTED")
        ordered.extend((name, pending.pop(name)) for name in sorted(ready))
    return ordered


def _enclose(definitions, box: Mapping[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
    """Outward-rounded enclosure of every derived quantity over ``box``; refuses where the model is not defined."""
    full = dict(box)
    for name, node in definitions:
        try:
            value = m._iv(node, full)
        except (ValueError, OverflowError, ZeroDivisionError) as error:
            raise _Refused("MODEL_UNDEFINED_ON_DOMAIN") from error
        if not (math.isfinite(value.lo) and math.isfinite(value.hi)):
            raise _Refused("MODEL_UNDEFINED_ON_DOMAIN")
        full[name] = (value.lo, value.hi)
    return full


def _claims(ihcg: IhcgGraph) -> list[str]:
    def conjuncts(node):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            return [part for child in node.values for part in conjuncts(child)]
        return [ast.unparse(node)]
    return [part for o in ihcg.obligations if o.obligation_class == "HYPOTHESIS_TARGET"
            for part in conjuncts(m._parse(o.expression))]


def _margin(ihcg: IhcgGraph, claim: str | None = None) -> ast.AST:
    """Signed margin of one claim (or of all of them) with the model substituted: positive means the claim holds."""
    if claim is None:
        return _claim_margin(ihcg)
    target = next(o for o in ihcg.obligations if o.obligation_class == "HYPOTHESIS_TARGET")
    local = ihcg.model_copy(update={"obligations": (target.model_copy(update={"expression": claim}),)})
    return _claim_margin(local)


def _guards_hold(ihcg: IhcgGraph, box) -> bool:
    guards = [*ihcg.environmental_assumptions,
              *(o.expression for o in ihcg.obligations if o.obligation_class == "CONSERVATION_GUARD")]
    try:
        return all(m._truth(m._parse(text), box) is True for text in guards)
    except (ValueError, KeyError, OverflowError, ZeroDivisionError):
        return False


def _value(node: ast.AST, point: Mapping[str, float]) -> float | None:
    try:
        value = m._iv(node, {name: (v, v) for name, v in point.items()})
    except (ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None
    mid = value.lo / 2 + value.hi / 2
    return mid if math.isfinite(mid) else None


def _samples(domain) -> list[dict[str, float]]:
    """A deterministic grid (corners, midpoints and interior points) over the non-degenerate inputs."""
    swept = sorted(name for name, (lo, hi) in domain.items() if lo < hi)
    fixed = {name: lo / 2 + hi / 2 for name, (lo, hi) in domain.items() if name not in swept}
    if not swept:
        return [fixed]
    per_axis = max(2, min(33, int(_GRID_LIMIT ** (1 / len(swept)))))
    axes = [[domain[n][0] + (domain[n][1] - domain[n][0]) * i / (per_axis - 1) for i in range(per_axis - 1)]
            + [domain[n][1]] for n in swept]
    return [{**fixed, **dict(zip(swept, combo))} for combo in itertools.islice(itertools.product(*axes), _GRID_LIMIT * 4)]


def _require_sensitive(values: list[float]) -> None:
    """A claim whose margin never moves with the inputs proves nothing about the model's mechanism."""
    if not values:
        raise _Refused("MODEL_UNDEFINED_ON_DOMAIN")
    # v1.5 (audit v1.5, R1): the floor is RELATIVE to the margin's own magnitude. The former `max(1.0, ...)` made it an absolute
    # 1e-12, which refused every claim whose whole margin is physically tiny (Landauer 1e-26 J, picometre metrology) even when
    # it moves by O(1) of itself with the inputs. A constant margin (range 0) and a round-off-flat one (relative range
    # <= 1e-12, e.g. 1e-26 * (1 + 1e-15 x)) are still refused; so is an identically zero margin (0 <= 0).
    scale = max(abs(max(values)), abs(min(values)))
    if max(values) - min(values) <= 1e-12 * scale:
        raise _Refused("CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS")


def _climb(node, domain, point, value, deadline):
    """Deterministic coordinate search for a larger value of ``node`` inside ``domain``; returns ``(value, point)``."""
    swept = sorted(name for name, (lo, hi) in domain.items() if lo < hi)
    best, best_value = dict(point), value
    steps = {name: (domain[name][1] - domain[name][0]) / 4 for name in swept}
    for _ in range(400):
        if time.monotonic() >= deadline or all(
                step <= (domain[name][1] - domain[name][0]) * 1e-9 for name, step in steps.items()):
            break
        moved = False
        for name in swept:
            for sign in (1.0, -1.0):
                lo, hi = domain[name]
                trial = {**best, name: min(hi, max(lo, best[name] + sign * steps[name]))}
                score = _value(node, trial)
                if score is not None and score > best_value:
                    best, best_value, moved = trial, score, True
                    break
        if not moved:
            steps = {name: step / 2 for name, step in steps.items()}
    return best_value, best


def _midpoints(ihcg, domain):
    """The domain with every certified constant bracket held at its midpoint (uncertainty, not an input)."""
    return {**domain, **{n: ((lo + hi) / 2,) * 2 for n, (lo, hi) in (ihcg.constant_enclosures or {}).items()}}


def seek_violation(ihcg: IhcgGraph) -> dict[str, float] | None:
    """A candidate input point that violates a universal claim. Only a proposal: Mode 2A must still certify it."""
    if ihcg.quantifier_mode != "FORALL" or not static_sweep_eligible(ihcg):
        return None
    try:
        searched = _midpoints(ihcg, claim_domain(ihcg))
        node = ast.UnaryOp(op=ast.USub(), operand=_margin(ihcg))
        scored = [(value, i, point) for i, point in enumerate(_samples(searched))
                  if (value := _value(node, point)) is not None]
        deadline = time.monotonic() + _SEARCH_BUDGET_S
        for value, _, point in sorted(scored, key=lambda item: (-item[0], item[1]))[:4]:
            value, point = _climb(node, searched, point, value, deadline)
            if value > 0:
                return {name: point[name] for name, (lo, hi) in searched.items() if lo < hi}
    except (_Refused, ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None
    return None


def certify_positive_sweep(ihcg: IhcgGraph, fidelity: FidelityAudit) -> PositiveCertificate:
    """The dual-polarity positive certifier for a static sweep claim; a failed certificate carries its reason."""
    ihcg.assert_sealed()
    mode = "DUAL_MODE2A_EXISTENCE_WITNESS" if ihcg.quantifier_mode == "EXISTS" else "DUAL_MODE2B_UNIVERSAL_INTERVAL"
    base = dict(mode=mode, certification_basis="DETERMINISTIC_FORMAL", ihcg_digest=ihcg.h_ihcg,
                epsilon_total=fidelity.epsilon_total, fidelity_passed=fidelity.passed,
                reliability_passed=_gate(ihcg, fidelity) is None)

    def refused(reason: str, **extra) -> PositiveCertificate:
        return PositiveCertificate(**{**base, **extra}, failure_reason=reason)

    if reason := _gate(ihcg, fidelity):
        return refused(reason)
    if not static_sweep_eligible(ihcg):
        return refused("POSITIVE_VERIFICATION_NOT_APPLICABLE")
    try:
        domain = claim_domain(ihcg)
        definitions = _definitions(ihcg)
        if ihcg.quantifier_mode == "EXISTS":
            return _existence(ihcg, fidelity, domain, definitions, base)
        return _universal(ihcg, fidelity, domain, definitions, base)
    except _Refused as error:
        return refused(str(error))
    except (ValueError, KeyError, OverflowError, ZeroDivisionError) as error:
        return refused(f"POSITIVE_ENCODING_UNSUPPORTED:{type(error).__name__}")


# ---------------------------------------------------------------- universal claims

def _universal(ihcg, fidelity, domain, definitions, base) -> PositiveCertificate:
    eps = fidelity.epsilon_total
    whole = _enclose(definitions, domain)  # the model is defined on every point of the stated domain
    claims = _claims(ihcg)
    margins = [_margin(ihcg, claim) for claim in claims]
    samples = _samples(_midpoints(ihcg, domain))
    sampled: list[list[float]] = [[] for _ in claims]
    consistency_witness = None
    for point in samples:
        for i, node in enumerate(margins):
            if (value := _value(node, point)) is not None:
                sampled[i].append(value)
        if consistency_witness is None:
            box = {name: (v, v) for name, v in point.items()}
            try:
                if _guards_hold(ihcg, _enclose(definitions, box)):
                    consistency_witness = dict(point)
            except _Refused:
                continue
    for values in sampled:
        _require_sensitive(values)
    if consistency_witness is None:
        raise _Refused("MODEL_ENVIRONMENT_INCONSISTENT")

    if exact := _mode1_universal(ihcg, domain, definitions, whole, claims, consistency_witness, base):
        return exact

    lower_bounds, boxes, leaves = [], 0, 0
    for node, values in zip(margins, sampled):
        names = m._variables(node)
        if not names:
            raise _Refused("CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS")
        if min(values) <= eps:
            raise _Refused("CLAIM_NOT_STRICTLY_SATISFIED_AT_A_SAMPLE_POINT")
        limit = dimension_scaled_box_budget(len(names))
        negated = ast.UnaryOp(op=ast.USub(), operand=node)
        try:
            result = _native_refute(negated, domain, eps, limit)  # closed: margin > eps everywhere
        except ValueError:
            raise _Refused("NATIVE_INTERVAL_EXTENSION_UNSUPPORTED") from None
        boxes += result["boxes_evaluated"]
        leaves += result["certified_subbox_count"]
        if not result["refuted"] or result["budget_exhausted"]:
            raise _Refused("BUDGET_EXHAUSTED" if result["budget_exhausted"] else "UNRESOLVED_NATIVE_ENCLOSURE")
        certified = eps
        for fraction in (0.5, 0.01):  # tighten the reported bound; failing to tighten leaves the plain one standing
            floor = fraction * min(values)
            tighter = ast.BinOp(left=ast.Constant(floor), op=ast.Sub(), right=node)
            try:
                attempt = _native_refute(tighter, domain, eps, limit)
            except ValueError:
                break
            if attempt["refuted"] and not attempt["budget_exhausted"]:
                certified = floor + eps
                break
        lower_bounds.append(certified)
    return PositiveCertificate(**base, domain=domain, consistency_witness=consistency_witness,
                               certified_margin_lower_bound=max(0.0, min(lower_bounds)), domain_coverage=1.0,
                               boxes_evaluated=boxes, certified_subbox_count=leaves)


def _exact_polynomial(node: ast.AST) -> bool:
    """True when the exact SMT translation of ``node`` is faithful: rational arithmetic and comparisons only."""
    for child in ast.walk(node):
        if isinstance(child, (ast.Call, ast.IfExp)):
            return False
        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Pow):
            exponent = m._fraction(child.right)
            if exponent is None or exponent.denominator != 1 or not 0 <= exponent <= 16:
                return False
        elif isinstance(child, ast.BinOp) and not isinstance(child.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            return False
    return True


def _mode1_universal(ihcg, domain, definitions, whole, claims, consistency_witness, base) -> PositiveCertificate | None:
    """Exact refutation of the negated claim; None when the fragment is unsupported or the solver is undecided."""
    claim_text = m._and(claims)
    if not all(_exact_polynomial(node) for _, node in definitions) or not _exact_polynomial(m._parse(claim_text)):
        return None
    sources = {f"model:{name}": f"({name}) == ({ast.unparse(node)})" for name, node in definitions}
    for name, (lo, hi) in sorted(domain.items()):
        sources[f"domain:{name}:lo"] = f"{name} >= {lo!r}"
        sources[f"domain:{name}:hi"] = f"{name} <= {hi!r}"
    sources["not_h_user"] = f"not ({claim_text})"
    from ..runtime.isolation import run_on_z3_thread

    outcome = run_on_z3_thread(_solve_mode1, sources, dict(whole), time.monotonic() + _mode1_budget_s())
    if outcome is None:
        return None
    status, core, calls, smt2 = outcome
    mode1 = {**base, "mode": "DUAL_MODE1_UNIVERSAL_UNSAT"}
    if status != "PROVED":
        return PositiveCertificate(**mode1, failure_reason=status, domain=domain, solver_calls=calls)
    constraints = {name: sources[name] for name in core}
    digest = _native.py_compute_certificate_receipt(m._json({"ihcg": ihcg.h_ihcg, "constraints": constraints, "smt2": smt2}))
    return PositiveCertificate(**mode1, domain=domain, model_consistency_status="SAT",
                               consistency_witness=consistency_witness, minimal_unsat_core=tuple(core),
                               proof_checker="z3_quickxplain", proof_digest=digest, proof_smt2=smt2,
                               proof_constraints=constraints, z3_tier_used="QF_NRA", solver_calls=calls)


def _solve_mode1(sources, box, deadline):
    """``(status, core, solver_calls, smt2)`` on the Z3 thread; None when undecided or not encodable."""
    translator = _ExactTranslator(box, False)
    calls = 0
    try:
        formulas = {name: translator.bounded_formula(m._parse(text)) for name, text in sources.items()}
    except (ValueError, z3.Z3Exception):
        return None

    class Undecided(Exception):
        pass

    def check(names) -> bool:
        nonlocal calls
        remaining = int((deadline - time.monotonic()) * 1000)
        if calls >= _MAX_SOLVER_CALLS or remaining <= 0:
            raise Undecided
        calls += 1
        solver = z3.Solver()
        solver.set(timeout=max(1, min(_mode1_call_ms(), remaining)), rlimit=5_000_000)
        solver.add(*[formulas[name] for name in names])
        result = solver.check()
        if result == z3.unknown:
            raise Undecided
        return result == z3.sat

    try:
        premises = [name for name in formulas if name != "not_h_user"]
        if not check(premises):  # an inconsistent model would prove anything
            return "MODEL_ENVIRONMENT_INCONSISTENT", [], calls, ""
        if check(list(formulas)):
            return "CLAIM_HAS_A_COUNTEREXAMPLE", [], calls, ""

        def quickxplain(background, candidates):
            if not candidates or not check(background):
                return []
            if len(candidates) == 1:
                return candidates
            middle = len(candidates) // 2
            left, right = candidates[:middle], candidates[middle:]
            first = quickxplain(background + right, left)
            return first + quickxplain(background + first, right)

        core = sorted(quickxplain([], sorted(formulas)))
        if "not_h_user" not in core or not any(name.startswith("model:") for name in core):
            return "CLAIM_ENTAILED_WITHOUT_THE_MODEL", [], calls, ""
        replay = z3.Solver()
        replay.add(*[formulas[name] for name in core])
        return "PROVED", core, calls, "(set-logic QF_NRA)\n" + replay.to_smt2()
    except (Undecided, z3.Z3Exception):
        return None
    finally:
        translator.vars.clear()
        translator.constraints.clear()


# ---------------------------------------------------------------- existence claims

def _existence(ihcg, fidelity, domain, definitions, base) -> PositiveCertificate:
    eps = fidelity.epsilon_total
    node = _margin(ihcg)
    constants = ihcg.constant_enclosures or {}
    searched = _midpoints(ihcg, domain)
    scored = [(value, i, point) for i, point in enumerate(_samples(searched)) if (value := _value(node, point)) is not None]
    _require_sensitive([value for value, _, _ in scored])
    scored.sort(key=lambda item: (-item[0], item[1]))
    deadline = time.monotonic() + _SEARCH_BUDGET_S
    candidates = [(value, point) for value, _, point in scored[:4]]
    for value, point in list(candidates):
        candidates.append(_climb(node, searched, point, value, deadline))
    candidates.sort(key=lambda item: -item[0])
    for value, point in candidates:
        if value <= eps:
            break
        box = {name: constants[name] if name in constants else (point[name], point[name]) for name in domain}
        try:
            full = _enclose(definitions, box)
            margin = m._iv(node, box)
        except (_Refused, ValueError, OverflowError, ZeroDivisionError):
            continue
        within_stated = all(lo <= full[name][0] and full[name][1] <= hi
                            for name, (lo, hi) in (ihcg.claim_bounds or {}).items() if name in ihcg.equations)
        if not (math.isfinite(margin.lo) and margin.lo > eps and within_stated and _guards_hold(ihcg, full)):
            continue
        witness = {name: (ihcg.omega[name][0] if name in constants else point[name]) for name in domain}
        return PositiveCertificate(**base, domain=domain, witness_theta=witness, witness_enclosure=full,
                                   witness_margin_interval=(margin.lo, margin.hi),
                                   constant_enclosures=constants or None, boxes_evaluated=1)
    raise _Refused("NO_CERTIFIED_EXISTENCE_WITNESS")
