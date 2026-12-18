"""Opt-in statistical certification of a Monte Carlo probability contrast (``MC_CLOPPER_PEARSON``).

This is NOT a deterministic proof. A verdict here states that an exact finite-sample Clopper-Pearson interval, over seeded
replicates of the sealed model, lies strictly on one side of the stated threshold; it is wrong with probability at most
``alpha``. It is enabled only by ``HYPO_MC_STATISTICAL_CERTIFICATION`` (see ``hypo_verify.config``) and still has to pass the
same eight gates as every other verified certificate. Anything short of that is ``INCONCLUSIVE_UNVERIFIED``.

* lock: the claim is the prompt's own sentence, verbatim, with its threshold number and comparator direction;
* nonvac / nontrivial: the threshold is neither implied nor excluded by probabilities lying in [0, 1], and the two
  estimands are not the same indicator;
* pure: the model is executed by the seeded native evaluator alone (no dynamics, projections or pools);
* fid: indicators are structural 0/1 observables, a replay reproduces every count, and independent replicate blocks pass
  the reliability audit;
* active: every estimand responds, under common random numbers, to a perturbation of the model's sampling mechanism;
* novel: the usual Vault signature and reference checks.
"""
from __future__ import annotations

import ast
import copy
import json
import re
import unicodedata
from fractions import Fraction
from typing import Mapping

from hypo_verify import _native
from hypo_verify.ir.provenance import bind_obligation_provenance
from hypo_verify.nl.contrast import INDICATOR_PREFIX
from hypo_verify.nl.fidelity import _check_comparator_polarity

from . import meaningfulness as m
from .mc_contrast import ContrastError, clopper_pearson, indicator_counts_from_native
from .mc_replicates import BOUNDARY_SLACK, DEFAULT_SCHEDULE, plan_from_blueprint, run_contrast_claims
from .meaningfulness import (EpistemicVerdict, FalsificationCertificate, PositiveCertificate, PurityAudit)

DEFAULT_ALPHA = 0.01
_BLOCKS = 8
_CONFIDENCE = re.compile(r"(\d{2}(?:\.\d+)?)\s*%\s*(?:statistical\s+)?confidence|confidence\s+(?:level\s+)?(?:of\s+)?(\d{2}(?:\.\d+)?)\s*%", re.I)
_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-−]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def claim_alpha(prompt: str) -> float:
    """The confidence the prompt asks for (between 90% and 99.999%), else 99%."""
    if found := _CONFIDENCE.search(prompt or ""):
        level = float(found.group(1) or found.group(2))
        if 90 <= level <= 99.999:
            return round(1 - level / 100, 10)
    return DEFAULT_ALPHA


def _locked_claim(prompt: str, blueprint: Mapping, delta: Fraction) -> tuple[str, str] | None:
    """``(predicate, quote)`` of the single probability claim when the prompt itself states it, else ``None``."""
    items = [i for i in blueprint.get("intent_items", [])
             if i.get("role") == "HYPOTHESIS_CLAIM" and INDICATOR_PREFIX in str(i.get("predicate_expr", ""))]
    if len(items) != 1:
        return None
    item = items[0]
    quote = unicodedata.normalize("NFC", str(item.get("source_quote") or ""))
    text = unicodedata.normalize("NFC", prompt or "")
    if not quote or quote not in text:
        return None
    predicate = str(item["predicate_expr"])
    bound = bind_obligation_provenance(text, {"id": item.get("id"), "expression": predicate,
                                              "provenance": {"origin": "USER_PROMPT", "quote": quote, "thresholds": []}},
                                       question_kind=str(blueprint.get("question_kind", "")))
    if bound["obligation_class"] != "HYPOTHESIS_TARGET":
        return None

    class Claim:
        predicate_expr, source_quote = predicate, quote

    if not _check_comparator_polarity(Claim):
        return None
    stated = set()
    for token in _NUMBER.findall(quote):
        stated.add(abs(Fraction(token.replace("−", "-"))))
    if delta != 0 and abs(delta) not in stated and f"{float(abs(delta)) * 100:g}%" not in quote:
        return None
    return predicate, quote


def _claim_graph(graph: m.IhcgGraph, predicate: str, quote: str) -> m.IhcgGraph:
    """The sealed model with the probability claim as its target. The indicator symbols stand for probabilities in [0, 1];
    the graph is used for the model-free vacuity checks and the certificate anchor, never for a per-draw evaluation."""
    obligation = m.Obligation(id="statistical_claim", expression=predicate, obligation_class="HYPOTHESIS_TARGET", prompt_quote=quote)
    child = graph.model_copy(update={"claimless": False, "obligations": (obligation,), "parent_ihcg_digest": graph.h_ihcg,
                                     "h_ihcg": ""})
    return child.model_copy(update={"h_ihcg": _native.py_compute_ihcg_digest(child.model_dump_json())})


# sampler -> (code, number of distribution parameters); a trailing stream id is only a seed label
_SAMPLERS = {"rand_uniform01": (2, 0), "rand_normal01": (3, 0), "rand_exponential1": (4, 0), "rand_binomial": (5, 2)}


class _Canonical(ast.NodeTransformer):
    """Algebraic stand-ins for the two constructs the Vault canonicalizer cannot read: a sampler and a threshold indicator.

    The stand-ins only identify a model for duplicate detection; no verdict is ever evaluated on them. A sampler keeps its
    distribution and parameters (not its stream label, which is a seed), an indicator keeps the sign-tested expression.
    """

    def visit_IfExp(self, node):
        self.generic_visit(node)
        if isinstance(node.test, ast.Compare) and len(node.test.ops) == 1:
            gap = ast.BinOp(left=node.test.left, op=ast.Sub(), right=node.test.comparators[0])
            return ast.Call(func=ast.Name(id="erf", ctx=ast.Load()), args=[gap], keywords=[])
        raise ContrastError("CONTRAST_MODEL_NOT_CANONICAL")

    def visit_Call(self, node):
        self.generic_visit(node)
        name = node.func.id
        if not name.startswith("rand_"):
            return node
        if name not in _SAMPLERS:
            raise ContrastError("CONTRAST_MODEL_NOT_CANONICAL")
        code, parameters = _SAMPLERS[name]
        term: ast.expr = ast.Constant(code)
        for index, argument in enumerate(node.args[:parameters]):
            scaled = ast.BinOp(left=ast.Constant(index + 1), op=ast.Mult(), right=argument)
            term = ast.BinOp(left=term, op=ast.Add(), right=ast.Call(func=ast.Name(id="exp", ctx=ast.Load()), args=[scaled], keywords=[]))
        return ast.Call(func=ast.Name(id="erf", ctx=ast.Load()), args=[term], keywords=[])


def _signature_graph(claim: m.IhcgGraph) -> m.IhcgGraph:
    equations = {}
    for name, equation in claim.equations.items():
        tree = _Canonical().visit(ast.parse(equation.expression, mode="eval"))
        equations[name] = equation.model_copy(update={"expression": ast.unparse(ast.fix_missing_locations(tree).body)})
    child = claim.model_copy(update={"equations": equations, "h_ihcg": ""})
    return child.model_copy(update={"h_ihcg": _native.py_compute_ihcg_digest(child.model_dump_json())})


def _inline(node, defined: Mapping[str, object], depth: int = 0):
    if depth > 32:
        raise ContrastError("CONTRAST_MODEL_TOO_DEEP")
    if isinstance(node, dict):
        name = node.get("name") or node.get("symbol")
        if node.get("kind") in {"sym", "symbol", "var", "slot"} and name in defined:
            return _inline(defined[name], defined, depth + 1)
        return {k: _inline(v, defined, depth + 1) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline(v, defined, depth + 1) for v in node]
    return node


def _mechanism_sites(ir: dict) -> list[tuple]:
    """Paths to the numbers that generate the random quantities (not the indicators' thresholds), plus every declared scalar
    parameter of the sealed model."""
    sites: list[tuple] = []

    def walk(node, path):
        if isinstance(node, dict):
            if node.get("kind") == "const":
                sites.append((*path, "value"))
            for key, value in node.items():
                walk(value, (*path, key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, (*path, index))

    for index, observable in enumerate(ir.get("observables", [])):
        if not str(observable.get("target", "")).startswith(INDICATOR_PREFIX):
            walk(observable.get("expr"), ("observables", index, "expr"))
    walk(ir.get("let_bindings", []), ("let_bindings",))
    for index, symbol in enumerate(ir.get("symbols", [])):
        if symbol.get("role") in {"CONTROL_PARAM", "CONSTANT_PARAM"}:
            sites.append(("symbols", index, "initial_or_default"))
    return sites


def _perturbed(ir: dict, path: tuple, scale: float) -> dict:
    changed = copy.deepcopy(ir)
    target = changed
    for key in path[:-1]:
        target = target[key]
    value = float(target[path[-1]])
    target[path[-1]] = value * scale if value != 0 else 1 - scale
    return changed


def _coupling(ir: dict, observables: list[str], counts: Mapping[str, int]) -> m.IdentifiabilityAudit:
    """Common-random-number sensitivity of each estimand's success count to the sampling mechanism."""
    moved = {name: 0 for name in observables}
    dead: list[str] = []
    for path in _mechanism_sites(ir):
        responded = False
        for scale in (0.9, 1.1):
            try:
                _, other = indicator_counts_from_native(json.dumps(_perturbed(ir, path, scale)), observables)
            except (ContrastError, ValueError):
                continue
            for name in observables:
                if other[name] != counts[name]:
                    moved[name] += 1
                    responded = True
        if path[0] == "symbols" and not responded:
            dead.append(str(ir["symbols"][path[1]]["name"]))
    passed = all(moved.values()) and not dead
    return m.IdentifiabilityAudit(coupling_passed=passed, dead_parameters=tuple(dead),
                                  column_norms={name: float(n) for name, n in moved.items()},
                                  status="COMMON_RANDOM_NUMBER_SENSITIVITY")


def _reliability(ir: dict, observables: list[str], replicates: int, seed: int) -> m.StatisticalReliabilityAudit:
    """Split-half audit over equal replicate blocks, recovered from prefix counts of the same seeded stream."""
    half = replicates // (2 * _BLOCKS)
    prefix = {name: [0] for name in observables}
    for step in range(1, 2 * _BLOCKS + 1):
        run = copy.deepcopy(ir)
        run["config"].update(replicates=step * half, base_seed=seed)
        _, counts = indicator_counts_from_native(json.dumps(run), observables)
        for name in observables:
            prefix[name].append(counts[name])
    keys = [(seed, block * 2 * half, 0) for block in range(_BLOCKS)]
    audits = []
    for name in observables:
        halves = [prefix[name][i + 1] - prefix[name][i] for i in range(2 * _BLOCKS)]
        values = [[1.0] * k + [0.0] * (half - k) for k in halves]
        audits.append(m.statistical_reliability([values[2 * b] + values[2 * b + 1] for b in range(_BLOCKS)], keys))
    return next((a for a in audits if not a.passed), max(audits, key=lambda a: a.variance_ratio))


def certify_statistical(*, graph: m.IhcgGraph, sci_ir_json: str, blueprint: Mapping, prompt: str, run_id: str, vault,
                        preserved: Mapping[str, PurityAudit], executable_digest: str,
                        schedule=DEFAULT_SCHEDULE):
    """``(certificate, signature)`` for the run's probability claim, or ``None`` when there is nothing to certify."""
    if graph.archetype != "MONTE_CARLO" or not graph.claimless:
        return None  # a model with a deterministic obligation is judged by the deterministic route only
    plan = plan_from_blueprint(dict(blueprint))
    if plan is None or len(plan.contrasts) != 1:
        return None
    spec = plan.contrasts[0]
    locked = _locked_claim(prompt, blueprint, spec.delta)
    if locked is None:
        return None
    claim = _claim_graph(graph, *locked)
    alpha = claim_alpha(prompt)
    ir = json.loads(sci_ir_json)
    seed = int(ir.get("config", {}).get("base_seed", 0))
    certificate = run_contrast_claims(sci_ir_json, plan, alpha=alpha, schedule=schedule, base_seed=seed)[0]
    count = certificate.provenance.replicates
    ir["config"].update(replicates=count, base_seed=seed)
    names = [n for n in (spec.positive, spec.negative) if n]
    observables = [f"{INDICATOR_PREFIX}{n}" for n in names]
    _, counts = indicator_counts_from_native(json.dumps(ir), observables)
    replayed = all(counts[o] == certificate.estimates[n].successes for o, n in zip(observables, names))
    expressions = {o["target"]: o.get("expr") for o in ir.get("observables", [])}
    bodies = {json.dumps(_inline(expressions[o], expressions), sort_keys=True) for o in observables}
    distinct = len(bodies) == len(observables)

    reliability = _reliability(ir, observables, count, seed)
    lo, hi = certificate.lo - BOUNDARY_SLACK, certificate.hi + BOUNDARY_SLACK
    half_width = (hi - lo) / 2
    failure = ("IMPLEMENTATION_REPLAY_MISMATCH" if not replayed else reliability.failure_reason)
    fidelity = m.FidelityAudit(
        passed=failure is None, algebraic_equiv_passed=replayed, si_and_semantic_tag_passed=True, convergence_passed=True,
        physical_checks_passed=True, epsilon_disc=0.0, epsilon_stat=half_width, epsilon_round=BOUNDARY_SLACK,
        epsilon_total=half_width + BOUNDARY_SLACK, statistical_audit=reliability, failure_reason=failure)
    identifiability = _coupling(ir, observables, counts)

    static = not (ir.get("dynamics_or_residuals") or ir.get("conservation_pools"))
    purity = PurityAudit(static_purity_passed=static, violations=() if static else ("MODEL_NOT_A_PURE_SAMPLER",),
                         total_steps=count, preserved_steps=count, domain_tag="native/sciir_mc")
    audits = {purity.domain_tag: purity}
    for domain, audit in preserved.items():
        # as on the deterministic route: an arena run is acceptable unless it enforced (projected or stabilized) something
        enforced = audit.projected_steps > 0 or audit.stabilized_steps > 0
        audits[domain] = audit.model_copy(update={"static_purity_passed": static and not enforced,
                                                  "violations": ("RUNTIME_ENFORCEMENT",) if enforced else ()})

    nontrivial = m.verify_claim_nontriviality(claim, (locked[0],))
    classification = nontrivial.contract_audit.classification
    if not distinct:
        classification = "TAUTOLOGICAL"
    contract = m.ContractAudit(entailment_locked=True, classification=classification,
                               z3_logic_tier=nontrivial.contract_audit.z3_tier_used)

    supported, refuted = certificate.verdict == "SUPPORTED", certificate.verdict == "REFUTED"
    strict = (lo > spec.delta) if spec.sense == "ge" else (hi < spec.delta)
    common = dict(confidence_level=1 - alpha, sample_count=count, clopper_pearson_interval=(certificate.lo, certificate.hi),
                  observed_estimate=certificate.estimates[spec.positive].point
                  - (certificate.estimates[spec.negative].point if spec.negative else 0.0),
                  threshold=float(spec.delta), statistical_claim=locked[0])
    positive = proof = None
    reason = fidelity.failure_reason
    if reason is None and not identifiability.coupling_passed:
        reason = "DEGENERATE_UNCOUPLED_STAGE"
    if reason is None and not distinct:
        reason = "ESTIMANDS_ARE_THE_SAME_EVENT"
    if refuted:
        proof = FalsificationCertificate(
            mode="MC_CLOPPER_PEARSON", ihcg_digest=claim.h_ihcg, epsilon_total=fidelity.epsilon_total,
            fidelity_passed=fidelity.passed, reliability_passed=reliability.passed, failure_reason=reason,
            epistemic_verdict=EpistemicVerdict.VERIFIED_FALSIFICATION if reason is None else EpistemicVerdict.INCONCLUSIVE_UNVERIFIED,
            statistical={**common, "sense": spec.sense, "certification_basis": "STATISTICAL_CLOPPER_PEARSON"})
    else:
        positive = PositiveCertificate(
            mode="MC_CLOPPER_PEARSON", certification_basis="STATISTICAL_CLOPPER_PEARSON", ihcg_digest=claim.h_ihcg,
            epsilon_total=fidelity.epsilon_total, fidelity_passed=fidelity.passed, reliability_passed=reliability.passed,
            failure_reason=reason or (None if supported and strict else "STATISTICAL_INTERVAL_DOES_NOT_CLEAR_THRESHOLD"),
            **common)

    verdict = EpistemicVerdict.INCONCLUSIVE_UNVERIFIED
    if purity.passed and classification == "CONSTRAINING" and fidelity.passed and identifiability.coupling_passed and nontrivial.passed:
        if positive is not None and positive.passed:
            verdict = EpistemicVerdict.VERIFIED_DISCOVERY
        elif proof is not None and proof.passed:
            verdict = EpistemicVerdict.VERIFIED_FALSIFICATION

    signed = _signature_graph(claim)
    formal = {"equations": {k: e.expression for k, e in signed.equations.items()}}
    from .epistemic import seal_meaningfulness
    return seal_meaningfulness(
        verdict, graph=signed, formal_uast=formal, vault=vault,
        kwargs=dict(run_id=run_id, ihcg=claim, contract_audit=contract, nontriviality_audit=nontrivial, purity_audit=purity,
                    fidelity_audit=fidelity, identifiability_audit=identifiability, falsification_certificate=proof,
                    positive_certificate=positive, uast_digest=executable_digest, preserved_vs_enforced=audits))
