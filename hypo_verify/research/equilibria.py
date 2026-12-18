"""Stable-equilibrium claims: "there is a stable steady state (satisfying P) in this box".

Every part of the stated state box is either excluded by an outward-rounded residual enclosure or covered by a Krawczyk
box holding exactly one root. From that enumeration:

* ``FIXED_POINT_KRAWCZYK_HURWITZ`` (positive): one certified root lies inside the box, satisfies the claim on its whole
  enclosure and is certifiably asymptotically stable.
* ``FIXED_POINT_EXHAUSTIVE_ENCLOSURE`` (falsification): the enumeration is complete and every root (possibly none) is
  certifiably unstable or violates the claim.

An equation in residual form ``F(x) = 0`` is read as the steady state of ``dx/dt = F(x)``; a map form as the fixed point
of ``x -> G(x)``. Anything unresolved, marginal or partly outside the box ends without a certificate.
"""
from __future__ import annotations

import ast
import json
import math
import re
import time
from dataclasses import dataclass

from hypo_verify import _native
from . import meaningfulness as m
from .falsification import _claim_margin, _gate, _is_formula, _unroll_powers
from .meaningfulness import (EpistemicVerdict, FalsificationCertificate, FidelityAudit, IdentifiabilityAudit, IhcgGraph,
                             PositiveCertificate)

_MAX_BOXES = 8192
_BUDGET_S = 20.0
_ROOT_KINDS = {"FIXED_POINT_RESIDUAL", "FIXED_POINT_MAP"}


_UNIQUENESS = re.compile(r"(?i)\b(?:unique(?:ly|ness)?|exactly one|only one|one and only one|a single (?:stable )?"
                         r"(?:equilibri\w+|steady[- ]state|fixed[- ]point))\b")


def asks_uniqueness(prompt: str) -> bool:
    """The question wants one equilibrium, not merely some: existence alone does not answer it."""
    return bool(_UNIQUENESS.search(prompt or ""))


class _Refused(Exception):
    """The claim cannot be decided; the message is the certificate's machine-readable failure reason."""


def fixed_point_eligible(ihcg: IhcgGraph) -> bool:
    """A compiled existence claim about an equilibrium whose every unknown has a range the prompt states."""
    if (ihcg.archetype != "FIXED_POINT" or ihcg.quantifier_mode != "EXISTS" or ihcg.claimless or ihcg.claim_bounds is None
            or ihcg.forcing_schedule is not None or ihcg.uncovered_claim_inputs()):
        return False
    states = [s.symbol for s in ihcg.slots if s.role == "DYNAMIC_STATE"]
    roots = [e for e in ihcg.equations.values() if e.kind in _ROOT_KINDS]
    if (not states or len(roots) != len(states) or {e.state_symbol for e in roots} != set(states)
            or len({e.kind for e in roots}) != 1):
        return False
    if any(e.kind not in _ROOT_KINDS | {"ALGEBRAIC"} for e in ihcg.equations.values()):
        return False
    return all(name in ihcg.claim_bounds and ihcg.claim_bounds[name][0] < ihcg.claim_bounds[name][1] for name in states)


@dataclass
class _System:
    states: list[str]
    state_box: dict[str, tuple[float, float]]
    controls: dict[str, tuple[float, float]]
    parameters: list[str]
    residuals: list[ast.AST]
    definitions: list[tuple[str, ast.AST]]
    claim: ast.AST
    is_map: bool

    @property
    def pinned(self) -> bool:
        return all(lo == hi for lo, hi in self.controls.values())

    def values(self) -> dict[str, float]:
        return {name: lo / 2 + hi / 2 for name, (lo, hi) in self.controls.items()}


def _substitute(node: ast.AST, replacements: dict[str, ast.AST]) -> ast.AST:
    class Replace(ast.NodeTransformer):
        def visit_Name(self, current):
            return m._parse(ast.unparse(replacements[current.id])) if current.id in replacements else current

    return ast.fix_missing_locations(Replace().visit(m._parse(ast.unparse(node))))


def _system(ihcg: IhcgGraph) -> _System:
    states = sorted(s.symbol for s in ihcg.slots if s.role == "DYNAMIC_STATE")
    definitions: list[tuple[str, ast.AST]] = []
    pending = {name: m._parse(e.expression) for name, e in ihcg.equations.items() if e.kind == "ALGEBRAIC"}
    resolved: dict[str, ast.AST] = {}
    while pending:
        ready = sorted(name for name, node in pending.items() if not m._variables(node) & pending.keys())
        if not ready:
            raise _Refused("CYCLIC_MODEL_UNSUPPORTED")
        for name in ready:
            node = pending.pop(name)
            if _is_formula(node):
                raise _Refused("MODEL_NOT_AN_EXPLICIT_DEFINITION")
            definitions.append((name, node))
            resolved[name] = _substitute(node, resolved)
    by_state = {e.state_symbol: (name, e) for name, e in ihcg.equations.items() if e.kind in _ROOT_KINDS}
    residuals, is_map = [], False
    for state in states:
        _, equation = by_state[state]
        node = _substitute(m._parse(equation.expression), resolved)
        if equation.kind == "FIXED_POINT_MAP":
            is_map, node = True, ast.BinOp(left=node, op=ast.Sub(), right=ast.Name(id=state, ctx=ast.Load()))
        residuals.append(ast.fix_missing_locations(node))
    controls: dict[str, tuple[float, float]] = {}
    stated = ihcg.claim_bounds or {}
    for slot in ihcg.slots:
        name = slot.symbol
        if slot.role != "CONTROL_PARAM":
            continue
        lo, hi = ihcg.omega[name]
        if name in stated:
            controls[name] = stated[name]
        elif lo == hi:
            controls[name] = (lo, hi)
        else:
            raise _Refused(f"POSITIVE_DOMAIN_UNSTATED_INPUT:{name}")
    used = set().union(*(m._variables(node) for node in residuals))
    if not used <= set(states) | set(controls):
        raise _Refused("FIXED_POINT_RESIDUAL_BINDING_REQUIRED")
    parameters = [p for p in ihcg.mechanism_parameters if p in controls] or sorted(used & set(controls))
    claim = m._parse(m._and([o.expression for o in ihcg.obligations if o.obligation_class == "HYPOTHESIS_TARGET"]))
    return _System(states, {s: stated[s] for s in states}, controls, parameters, residuals, definitions, claim, is_map)


def _residual_values(system, box) -> list | None:
    try:
        return [m._iv(node, box) for node in system.residuals]
    except (ValueError, OverflowError, ZeroDivisionError):
        return None


def _krawczyk(system, controls, center, radius) -> dict | None:
    literals = {name: ast.Constant(value) for name, value in controls.items()}
    try:
        encoded = [m._json(m._csel(_unroll_powers(_substitute(node, literals)))) for node in system.residuals]
        report = json.loads(_native.py_certify_krawczyk_fixed_point(encoded, center, radius))
    except ValueError:
        return None  # singular preconditioner, domain error or an operator without a certified derivative
    return report if report.get("symbols") == system.states else None


def _refine(system, controls, report) -> dict:
    """Tighten the enclosure of the unique root certified in ``report``.

    Small cubes follow Newton steps (the midpoint of a small Krawczyk image is one). A small certified cube whose image
    lies inside the original cube encloses that same root; otherwise the original report stands.
    """
    outer = report["box_z"]
    center = [b["lo"] / 2 + b["hi"] / 2 for b in report["krawczyk_box"]]
    radius = 1e-7 * max(1.0, max(abs(c) for c in center))
    for _ in range(40):
        step = _krawczyk(system, controls, center, radius)
        if not step:
            break
        image = step["krawczyk_box"]
        if step["certified"] and all(o["lo"] <= k["lo"] and k["hi"] <= o["hi"] for o, k in zip(outer, image)):
            return step
        center = [min(o["hi"], max(o["lo"], k["lo"] / 2 + k["hi"] / 2)) for o, k in zip(outer, image)]
    return report


def _overlap(a, b) -> bool:
    return all(x["lo"] <= y["hi"] and y["lo"] <= x["hi"] for x, y in zip(a["krawczyk_box"], b["krawczyk_box"]))


def _enumerate(system, controls: dict[str, float]):
    """``(roots, complete, boxes, excluded)`` for point controls: all roots of the state box, each uniquely enclosed."""
    queue = [dict(system.state_box)]
    widths = {s: system.state_box[s][1] - system.state_box[s][0] for s in system.states}
    point_controls = {name: (value, value) for name, value in controls.items()}
    roots: list[dict] = []
    boxes = excluded = 0
    unresolved = 0
    deadline = time.monotonic() + _BUDGET_S
    while queue and boxes < _MAX_BOXES and time.monotonic() < deadline:
        box = queue.pop()
        boxes += 1
        values = _residual_values(system, {**box, **point_controls})
        if values is not None and any(v.lo > 0 or v.hi < 0 for v in values):
            excluded += 1
            continue
        center = [box[s][0] / 2 + box[s][1] / 2 for s in system.states]
        radius = max(box[s][1] - box[s][0] for s in system.states) / 2 * 1.25 + 1e-12 * max(1.0, max(map(abs, center)))
        report = _krawczyk(system, controls, center, radius) if values is not None else None
        if report and report["excluded"]:
            excluded += 1
            continue
        if report and report["certified"]:
            report = _refine(system, controls, report)
            if not any(_overlap(report, other) for other in roots):
                roots.append(report)
            continue
        split = max(system.states, key=lambda s: ((box[s][1] - box[s][0]) / widths[s], s))
        lo, hi = box[split]
        mid = lo / 2 + hi / 2
        if not lo < mid < hi or (hi - lo) <= 1e-9 * widths[split]:
            unresolved += 1
            continue
        queue.append({**box, split: (mid, hi)})
        queue.append({**box, split: (lo, mid)})
    return roots, not queue and not unresolved, boxes, excluded


def _excluded_everywhere(system):
    """Residual exclusion over states and swept controls together: ``(no_equilibrium, boxes, leaves)``."""
    full = {**system.state_box, **system.controls}
    widths = {name: hi - lo for name, (lo, hi) in full.items() if hi > lo}
    queue, boxes, leaves = [full], 0, 0
    deadline = time.monotonic() + _BUDGET_S
    while queue and boxes < _MAX_BOXES and time.monotonic() < deadline:
        box = queue.pop()
        boxes += 1
        values = _residual_values(system, box)
        if values is not None and any(v.lo > 0 or v.hi < 0 for v in values):
            leaves += 1
            continue
        split = max(widths, key=lambda s: ((box[s][1] - box[s][0]) / widths[s], s))
        lo, hi = box[split]
        mid = lo / 2 + hi / 2
        if not lo < mid < hi or (hi - lo) <= 1e-6 * widths[split]:
            return False, boxes, leaves
        queue.append({**box, split: (mid, hi)})
        queue.append({**box, split: (lo, mid)})
    return not queue, boxes, leaves


def _stability(report: dict, is_map: bool) -> tuple[str, str, float | None]:
    """``(STABLE | UNSTABLE | UNKNOWN, method, certified margin)`` from the interval Jacobian over the root enclosure."""
    matrix = report.get("krawczyk_jacobian") or report["interval_jacobian"]
    n = len(matrix)
    box = {f"j{i}_{k}": (matrix[i][k]["lo"], matrix[i][k]["hi"]) for i in range(n) for k in range(n)}
    iv = lambda text: m._iv(m._parse(text), box)
    magnitude = lambda name: max(abs(box[name][0]), abs(box[name][1]))
    if is_map:
        # the residual Jacobian is DG - I; a map is stable when a norm of DG is below one
        rows = [sum(magnitude(f"j{i}_{k}") if i != k else max(abs(box[f"j{i}_{i}"][0] + 1), abs(box[f"j{i}_{i}"][1] + 1))
                    for k in range(n)) for i in range(n)]
        norm = math.nextafter(max(rows), math.inf)
        if norm < 1:
            return "STABLE", "INTERVAL_MAP_CONTRACTION_INF_NORM", 1 - norm
        trace = iv(" + ".join(f"(j{i}_{i} + 1)" for i in range(n)))
        if trace.lo > n or trace.hi < -n:  # the eigenvalues sum to the trace, so one lies outside the unit circle
            return "UNSTABLE", "INTERVAL_MAP_TRACE", (trace.lo if trace.lo > n else -trace.hi) / n - 1
        return "UNKNOWN", "INTERVAL_MAP_UNDECIDED", None
    certificate = json.loads(_native.py_certify_interval_stability(m._json(matrix)))
    if certificate["certified"]:
        radius = max(box[f"j{i}_{i}"][1] + sum(magnitude(f"j{i}_{k}") for k in range(n) if k != i) for i in range(n))
        if radius < 0:
            return "STABLE", "INTERVAL_GERSHGORIN", -radius
        determinants = certificate.get("hurwitz_determinants") or []
        if determinants:
            return "STABLE", "INTERVAL_ROUTH_HURWITZ", min(d["lo"] for d in determinants)
        bound = (certificate.get("bauer_fike") or {}).get("spectral_abscissa_upper")
        return "STABLE", certificate["method"], -bound if bound is not None else None
    trace = iv(" + ".join(f"j{i}_{i}" for i in range(n)))
    if trace.lo > 0:  # the eigenvalues sum to a positive number
        return "UNSTABLE", "INTERVAL_POSITIVE_TRACE", trace.lo / n
    negative = [d["hi"] for d in certificate.get("hurwitz_determinants") or [] if d["hi"] < 0]
    if negative:
        # Hurwitz: asymptotic stability needs EVERY leading determinant of the characteristic polynomial strictly positive. One
        # whose outward-rounded enclosure is strictly negative over the whole root box (for n = 3, a1*a2 - a3 < 0) rules it out.
        # An enclosure that straddles zero proves nothing and falls through to UNKNOWN.
        return "UNSTABLE", "INTERVAL_ROUTH_HURWITZ_UNSTABLE", -max(negative)
    if n <= 4:
        def determinant(rows, columns) -> str:
            if len(rows) == 1:
                return f"(-j{rows[0]}_{columns[0]})"
            terms = [f"{'-' if index % 2 else ''}((-j{rows[0]}_{column}) * {determinant(rows[1:], columns[:index] + columns[index + 1:])})"
                     for index, column in enumerate(columns)]
            return "(" + " + ".join(terms) + ")"

        value = iv(determinant(list(range(n)), list(range(n))))
        if value.hi < 0:  # det(-J) < 0: the characteristic polynomial has a real positive root
            return "UNSTABLE", "INTERVAL_NEGATIVE_DETERMINANT", -value.hi
    return "UNKNOWN", "INTERVAL_UNDECIDED", None


def _root_box(system, report, controls) -> dict[str, tuple[float, float]] | None:
    box = {name: (value, value) for name, value in controls.items()}
    box.update({s: (b["lo"], b["hi"]) for s, b in zip(system.states, report["krawczyk_box"])})
    try:
        for name, node in system.definitions:
            value = m._iv(node, box)
            box[name] = (value.lo, value.hi)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None
    return box


def _claim_truth(system, box) -> bool | None:
    if box is None:
        return None
    try:
        return m._truth(system.claim, box)
    except (ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None


def _disjoint(a, b) -> bool:
    """The certified enclosures ``X`` of two roots (each holding exactly one root) are strictly separated on some state."""
    return any(x["hi"] < y["lo"] or y["hi"] < x["lo"] for x, y in zip(a["box_z"], b["box_z"]))


def _distinct_certified_roots(system, roots) -> list[dict]:
    """Greedily chosen pairwise-disjoint Krawczyk enclosures (K(X) in int(X)) lying inside the state box."""
    chosen: list[dict] = []
    for report in roots:
        if report.get("certified") and _inside(system, report) and all(_disjoint(report, other) for other in chosen):
            chosen.append(report)
    return chosen


def _inside(system, report) -> bool:
    return all(system.state_box[s][0] <= x["lo"] and x["hi"] <= system.state_box[s][1]
               for s, x in zip(system.states, report["box_z"]))


def _sensitivities(system, controls, point) -> tuple[dict[str, dict[str, float]], IdentifiabilityAudit]:
    """Implicit-function sensitivities of the equilibrium to the mechanism parameters, and the coupling verdict."""
    def value(node, assignment):
        interval = m._iv(node, {name: (v, v) for name, v in assignment.items()})
        return interval.lo / 2 + interval.hi / 2

    assignment = {**controls, **point}
    parameters = system.parameters
    if not parameters:
        return {}, IdentifiabilityAudit(coupling_passed=False)

    def derivative(node, name):
        step = 6e-6 * max(1.0, abs(assignment[name]))
        return (value(node, {**assignment, name: assignment[name] + step})
                - value(node, {**assignment, name: assignment[name] - step})) / (2 * step)

    jx = [[derivative(node, s) for s in system.states] for node in system.residuals]
    jtheta = [[derivative(node, p) for p in parameters] for node in system.residuals]
    identity = [[1.0 if i == k else 0.0 for k in range(len(system.states))] for i in range(len(system.states))]
    zeros = [[0.0] * len(parameters) for _ in system.states]
    report = json.loads(_native.py_compute_ift_equilibrium_sensitivity(jx, jtheta, identity, zeros))
    rows = report["dy_dtheta"]
    norms = {p: math.sqrt(sum(row[k] ** 2 for row in rows)) for k, p in enumerate(parameters)}
    floor = 1e-9 * max(1.0, max(abs(v) for v in point.values()))
    dead = tuple(p for p in parameters if not norms[p] > floor)
    # every declared (swept) mechanism parameter must move the equilibrium; among pinned constants at least one must
    declared = any(lo < hi for lo, hi in system.controls.values())
    passed = not dead if declared else len(dead) < len(parameters)
    audit = IdentifiabilityAudit(coupling_passed=passed, dead_parameters=dead, column_norms=norms)
    table = {s: {p: rows[i][k] for k, p in enumerate(parameters)} for i, s in enumerate(system.states)}
    return table, audit


def _residual_coupling(system) -> IdentifiabilityAudit:
    """For a refutation there may be no root to differentiate at: the residual itself must depend on the mechanism."""
    used = set().union(*(m._variables(node) for node in system.residuals))
    parameters = system.parameters
    dead = tuple(p for p in parameters if p not in used)
    passed = bool(used & set(system.states)) and not dead
    return IdentifiabilityAudit(coupling_passed=passed, dead_parameters=dead,
                                status="EXHAUSTIVE_RESIDUAL_ENCLOSURE")


@dataclass
class EquilibriumDecision:
    positive: PositiveCertificate | None
    falsification: FalsificationCertificate | None
    identifiability: IdentifiabilityAudit
    krawczyk: dict | None
    witness: dict[str, float] | None
    infeasible: bool = False  # certified: no equilibrium satisfies the claim


def stable_root(ihcg: IhcgGraph) -> tuple[dict[str, float], dict[str, float]] | None:
    """``(controls, state midpoint)`` of a certified stable claim-satisfying equilibrium, to seed the executed check."""
    try:
        system = _system(ihcg)
        controls = system.values()
        roots, _, _, _ = _enumerate(system, controls)
        for report in roots:
            if (_inside(system, report) and _claim_truth(system, _root_box(system, report, controls)) is True
                    and _stability(report, system.is_map)[0] == "STABLE"):
                return controls, {s: b["lo"] / 2 + b["hi"] / 2 for s, b in zip(system.states, report["krawczyk_box"])}
    except (_Refused, ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None
    return None


def _multiple_roots(ihcg, fidelity, system, distinct, judged, boxes, excluded) -> EquilibriumDecision:
    """``FIXED_POINT_MULTIPLE_ROOTS``: the sealed claim asks for a unique equilibrium and the box holds at least two."""
    stability = {id(report): (verdict, method) for report, _, _, (verdict, method, _) in judged}
    certificate = FalsificationCertificate(
        mode="FIXED_POINT_MULTIPLE_ROOTS", ihcg_digest=ihcg.h_ihcg, epsilon_total=fidelity.epsilon_total,
        fidelity_passed=fidelity.passed, reliability_passed=_gate(ihcg, fidelity) is None,
        boxes_evaluated=boxes, certified_subbox_count=excluded, effective_max_boxes=_MAX_BOXES,
        enclosure_method="INTERVAL_ROOT_ENUMERATION", epistemic_verdict=EpistemicVerdict.VERIFIED_FALSIFICATION,
        equilibria=tuple({
            "box": {s: [b["lo"], b["hi"]] for s, b in zip(system.states, report["box_z"])},
            "certified_unique_root": True, "inside_domain": True,
            "stability": stability[id(report)][0], "method": stability[id(report)][1],
        } for report in distinct))
    return EquilibriumDecision(None, certificate, _residual_coupling(system), distinct[0], None)


def certify_fixed_point(ihcg: IhcgGraph, fidelity: FidelityAudit, *, unique: bool = False) -> EquilibriumDecision:
    ihcg.assert_sealed()
    base = dict(mode="FIXED_POINT_KRAWCZYK_HURWITZ", certification_basis="DETERMINISTIC_FORMAL", ihcg_digest=ihcg.h_ihcg,
                epsilon_total=fidelity.epsilon_total, fidelity_passed=fidelity.passed,
                reliability_passed=_gate(ihcg, fidelity) is None)

    def refused(reason: str, audit: IdentifiabilityAudit | None = None) -> EquilibriumDecision:
        return EquilibriumDecision(PositiveCertificate(**base, failure_reason=reason), None,
                                   audit or IdentifiabilityAudit(coupling_passed=False), None, None)

    if reason := _gate(ihcg, fidelity):
        return refused(reason)
    if not fixed_point_eligible(ihcg):
        return refused("POSITIVE_VERIFICATION_NOT_APPLICABLE")
    try:
        system = _system(ihcg)
        controls = system.values()
        roots, complete, boxes, excluded = _enumerate(system, controls)
        judged = []
        for report in roots:
            box = _root_box(system, report, controls)
            judged.append((report, box, _claim_truth(system, box), _stability(report, system.is_map)))
        if unique and system.pinned:
            # Uniqueness is refuted by two disjoint certified roots alone; the enumeration need not be complete.
            distinct = _distinct_certified_roots(system, roots)
            if len(distinct) >= 2:
                return _multiple_roots(ihcg, fidelity, system, distinct, judged, boxes, excluded)
        for report, box, truth, (verdict, method, margin) in judged:
            if truth is True and verdict == "STABLE" and _inside(system, report):
                point = {s: b["lo"] / 2 + b["hi"] / 2 for s, b in zip(system.states, report["krawczyk_box"])}
                table, audit = _sensitivities(system, controls, point)
                if not audit.coupling_passed:
                    return refused("DEGENERATE_UNCOUPLED_STAGE", audit)
                # every enclosure that can touch the state box counts, stable or not
                in_box = sum(all(x["hi"] >= system.state_box[s][0] and x["lo"] <= system.state_box[s][1]
                                 for s, x in zip(system.states, other["krawczyk_box"])) for other in roots)
                if unique and not (system.pinned and complete and in_box == 1):
                    return refused("UNIQUE_EQUILIBRIUM_NOT_PROVEN", audit)
                matrix = report.get("krawczyk_jacobian") or report["interval_jacobian"]
                contraction = max(
                    (k["hi"] - k["lo"]) / (z["hi"] - z["lo"]) for k, z in zip(report["krawczyk_box"], report["box_z"]))
                certificate = PositiveCertificate(
                    **base, domain={**system.state_box, **system.controls},
                    witness_theta={**controls, **point},
                    equilibrium_box={s: (b["lo"], b["hi"]) for s, b in zip(system.states, report["krawczyk_box"])},
                    krawczyk_contraction_norm=contraction, stability_method=method, stability_margin=margin,
                    ift_sensitivities=table, boxes_evaluated=boxes, certified_subbox_count=excluded)
                krawczyk = {**report, "stability_jacobian": matrix}
                return EquilibriumDecision(certificate, None, audit, krawczyk, {**controls, **point})

        # no stable claim-satisfying equilibrium found: is that certain?
        if system.pinned:
            harmless = complete and all(truth is False or verdict == "UNSTABLE" for _, _, truth, (verdict, _, _) in judged)
        else:
            harmless, boxes, excluded = _excluded_everywhere(system)
        if not harmless:
            # the residual coupling is reported so the certificate names the real reason, not a missing sensitivity
            refusal = refused("NO_CERTIFIED_STABLE_EQUILIBRIUM_AND_ABSENCE_NOT_PROVEN", _residual_coupling(system))
            # A Krawczyk-certified root inside the box is a model point of the contract (it is not a verdict): carrying it lets the
            # contract audit see that the claim box and the residual equations are satisfiable without trusting a nominal run.
            inside = next((report for report in roots if _inside(system, report)), None)
            return EquilibriumDecision(refusal.positive, None, refusal.identifiability, inside, None)
        audit = _residual_coupling(system)
        certificate = FalsificationCertificate(
            mode="FIXED_POINT_EXHAUSTIVE_ENCLOSURE", ihcg_digest=ihcg.h_ihcg, epsilon_total=fidelity.epsilon_total,
            fidelity_passed=fidelity.passed, reliability_passed=True, certified_refuted_volume_fraction=1.0,
            boxes_evaluated=boxes, certified_subbox_count=excluded, effective_max_boxes=_MAX_BOXES,
            enclosure_method="INTERVAL_ROOT_ENUMERATION", epistemic_verdict=EpistemicVerdict.VERIFIED_FALSIFICATION,
            equilibria=tuple({
                "box": {s: [b["lo"], b["hi"]] for s, b in zip(system.states, report["krawczyk_box"])},
                "stability": verdict, "method": method, "claim_holds": truth,
            } for report, _, truth, (verdict, method, _) in judged))
        return EquilibriumDecision(None, certificate, audit, roots[0] if roots else None, None, infeasible=True)
    except _Refused as error:
        return refused(str(error))
    except (ValueError, KeyError, OverflowError, ZeroDivisionError) as error:
        return refused(f"POSITIVE_ENCODING_UNSUPPORTED:{type(error).__name__}")
