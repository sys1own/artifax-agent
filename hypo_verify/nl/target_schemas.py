"""Target-conditioned Stage 2 projections (`nl`, layer 2; pure, no LLM, no I/O).

One small form per target family of `ir.capabilities`, lifted deterministically into `invar.intent_core.v2`, which the
unchanged assembler turns into `invar.intent.v1`. A form holds only what its target can express, so whole classes of
mistakes cannot be written: comparators are a closed enum, a probability contrast has no place for a hand-expanded pmf,
a fixed-value check has no place for a sweep.

What a form never does: choose the science. The quantifier, comparator, threshold, unit and quote are the model's own
fields and are copied verbatim, so the matched target selects the SHAPE of the question and can never flip a claim.
A model that finds the question does not fit answers `OUTSIDE_FORM` and the full `IntentCore` contract is used instead.
"""
from __future__ import annotations

import ast
import json
import re
from typing import Any, Literal

from pydantic import Field

from hypo_verify.ir.capabilities import get_manifest
from hypo_verify.nl.assemble import AssemblyError
from hypo_verify.nl.contracts import _Wire, to_portable_wire_schema
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.fidelity import _NUMBER, _SCI_TAIL_RE, _to_fraction, asks_boundary_discovery
from hypo_verify.nl.quote_anchor import reanchor_quote

FORM_PREFIX = "invar.form."
_STRICT_COMPARISON = re.compile(r"\s*([^<>=!]+)([<>])([^<>=!]+)\s*")
_NONZERO = re.compile(r"-?(?=[\d.]*[1-9])(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")

Comparator = Literal[">=", "<=", ">", "<"]
Sign = Literal["unspecified", "positive", "nonnegative"]
Origin = Literal["user_explicit", "literature_standard", "assumed_default", "derived"]
Domain = Literal["PHYSICS_THERMO", "BIOCHEM_SYSTEMS", "CLIMATE_EARTH", "ECOLOGY_EPIDEM", "FLUID_CONTINUUM",
                 "QUANTUM_STATMECH", "ENGINEERING_CTRL", "ECON_COMPLEX", "MATHEMATICS"]
FormVerdict = Literal["FORMALISED", "OUTSIDE_FORM", "NEEDS_CLARIFICATION", "REFUSED_UNSUITABLE", "REFUSED_IMPOSSIBLE"]


class OutsideForm(AssemblyError):
    """The model says the question needs a structure this form cannot hold."""


# ------------------------------------------------------------------ shared rows

class Given(_Wire):
    name: str
    unit: str = Field(..., description="Unit as the user wrote it; '1' if dimensionless")
    value: str = Field(..., description="The stated numeric value")
    sign: Sign = "unspecified"
    origin: Origin = "user_explicit"


class Searched(_Wire):
    name: str
    unit: str
    low: str = Field(..., description="Lower bound the prompt states, or ''")
    high: str = Field(..., description="Upper bound the prompt states, or ''")
    sign: Sign = "unspecified"


class Formula(_Wire):
    name: str = Field(..., description="The quantity this formula defines")
    unit: str
    expr: str = Field(..., description="ASCII infix over declared names")
    origin: Origin = "user_explicit"


class Condition(_Wire):
    lhs: str
    op: Comparator
    rhs: str


class Report(_Wire):
    quantity: str = Field(..., description="Declared name to report")
    source_quote: str = Field(..., description="Verbatim prompt text asking for it")


class Extremum(_Wire):
    name: str
    mode: Literal["global_max", "global_min"]
    of: str = Field(..., description="Name of the formula whose maximum / minimum over the searched box is meant")


class State(_Wire):
    name: str
    unit: str
    initial: str
    sign: Sign = "unspecified"


class Rate(_Wire):
    state: str
    expr: str = Field(..., description="Right-hand side of d(state)/dt")
    guard: str = Field(..., description="Regime guard such as '10 <= t and t < 30', or ''")


class Reduction(_Wire):
    name: str
    op: Literal["max", "min", "final", "abs_max"]
    of: str
    window_low: str = Field(..., description="'' for the whole horizon")
    window_high: str = Field(..., description="'' for the whole horizon")


class Draw(_Wire):
    name: str
    family: Literal["Binomial", "Normal", "Uniform", "LogNormal", "Exponential"]
    arg1: str = Field(..., description="Binomial n (integer literal) | Normal mean | Uniform low | LogNormal log-mean | rate")
    arg2: str = Field(..., description="Binomial p | Normal sd | Uniform high | LogNormal log-sd | '' for Exponential")


class Estimand(_Wire):
    name: str
    target: str = Field(..., description="Expression of declared draws / derived counts")
    level: str = Field(..., description="Exact number: the estimand is P(target > level)")
    event_quote: str = Field(..., description="Verbatim sentence that only defines this event, or ''")


class Contrast(_Wire):
    positive: str = Field(..., description="Estimand name")
    negative: str = Field(..., description="Estimand subtracted from it, or '' for a claim about one probability")
    op: Comparator
    threshold: str
    source_quote: str


# ------------------------------------------------------------------ forms

class _Form(_Wire):
    reasoning_notes: str = Field("", description="Free scratchpad; never compiled")
    verdict: FormVerdict = "FORMALISED"
    note: str = Field("", description="Why the verdict is not FORMALISED, or ''")
    problem_summary: str
    scientific_domain: Domain = "MATHEMATICS"


class SweepClaimForm(_Form):
    schema_version: Literal["invar.form.sweep.v1"]
    quantifier: Literal["exists_domain", "forall_domain"]
    parameters: list[Given]
    searched: list[Searched]
    formulas: list[Formula]
    extrema: list[Extremum]
    conditions: list[Condition]
    claim_unit: str
    source_quote: str


class OdeClaimForm(_Form):
    schema_version: Literal["invar.form.ode.v1"]
    time_name: str
    time_unit: str
    t_start: str
    t_end: str
    parameters: list[Given]
    searched: list[Searched]
    states: list[State]
    rates: list[Rate]
    formulas: list[Formula]
    functionals: list[Reduction]
    quantifier: Literal["forall_domain", "exists_domain", "at_final_time"]
    conditions: list[Condition]
    claim_unit: str
    source_quote: str


class BoundaryClaimForm(_Form):
    schema_version: Literal["invar.form.boundary.v1"]
    swept: Searched
    parameters: list[Given]
    formulas: list[Formula]
    requirement: Condition
    claim_unit: str
    source_quote: str
    report: list[Report]


class Unknown(_Wire):
    name: str
    unit: str
    low: str = Field(..., description="Lower end of the range the prompt states for this unknown, or ''")
    high: str = Field(..., description="Upper end of the range the prompt states for this unknown, or ''")


class Balance(_Wire):
    unknown: str
    kind: Literal["zero_balance", "fixed_point_map"] = Field(..., description="0 = expr, or unknown = expr")
    expr: str = Field(..., description="ASCII infix over declared names")


class FixedPointStabilityForm(_Form):
    schema_version: Literal["invar.form.fixed_point.v1"]
    parameters: list[Given]
    searched: list[Searched]
    unknowns: list[Unknown]
    balances: list[Balance]
    formulas: list[Formula]
    conditions: list[Condition]
    claim_unit: str
    source_quote: str


class MonteCarloContrastForm(_Form):
    schema_version: Literal["invar.form.mc_contrast.v1"]
    parameters: list[Given]
    draws: list[Draw]
    derived_counts: list[Formula]
    estimands: list[Estimand]
    contrast_claim: Contrast


class FixedValueForm(_Form):
    schema_version: Literal["invar.form.fixed_value.v1"]
    parameters: list[Given]
    formulas: list[Formula]
    claim: Condition
    claim_unit: str
    source_quote: str


class ComputeOnlyForm(_Form):
    schema_version: Literal["invar.form.compute.v1"]
    parameters: list[Given]
    formulas: list[Formula]
    requested: list[Report]


#: target_id -> form, 1:1 with every id of the capability manifest (certified and advisory).
FORM_BY_TARGET: dict[str, type[_Form]] = {
    "PARAM_SWEEP_EXISTENCE": SweepClaimForm,
    "PARAM_SWEEP_UNIVERSAL": SweepClaimForm,
    "PARAM_SWEEP_GLOBAL_EXTREMUM": SweepClaimForm,
    "ODE_TRAJECTORY_CLAIM": OdeClaimForm,
    "ODE_PARAM_THRESHOLD": OdeClaimForm,
    "FIXED_POINT_STABILITY": FixedPointStabilityForm,
    "FIXED_POINT_BOUNDARY": BoundaryClaimForm,
    "COMPUTE_ONLY": ComputeOnlyForm,
    "MONTE_CARLO_PROBABILITY_CONTRAST": MonteCarloContrastForm,
    "FIXED_VALUE_CLAIM_CHECK": FixedValueForm,
}

_FORM_BY_VERSION: dict[str, type[_Form]] = {
    m.model_fields["schema_version"].annotation.__args__[0]: m for m in FORM_BY_TARGET.values()  # type: ignore[union-attr]
}


def is_target_form_payload(payload: Any) -> bool:
    return isinstance(payload, dict) and str(payload.get("schema_version", "")).startswith(FORM_PREFIX)


def form_wire_schema(target_id: str) -> dict[str, Any]:
    return to_portable_wire_schema(FORM_BY_TARGET[target_id])


# ------------------------------------------------------------------ lifters

_SAMPLER = re.compile(r"\brand_\w+|\b(?:Normal|Uniform|LogNormal|Exponential|Binomial|Bernoulli)\s*\(")
_HAND_PMF = re.compile(r"\b(?:binom_pmf|comb)\s*\(")


def _q(name: str, unit: str, role: str, *, value: str = "", low: str = "", high: str = "", sign: str = "unspecified",
       origin: str = "user_explicit", distribution: str = "") -> dict[str, Any]:
    return dict(name=name, description=name, unit=unit, role=role, value_expr=value, domain_low=low, domain_high=high,
                sign=sign, distribution=distribution, origin=origin)


def _given(rows: list[Given]) -> list[dict[str, Any]]:
    return [_q(p.name, p.unit, "parameter", value=p.value, sign=p.sign, origin=p.origin) for p in rows]


def _searched(rows: list[Searched]) -> list[dict[str, Any]]:
    return [_q(s.name, s.unit, "sweep_param", low=s.low, high=s.high, sign=s.sign) for s in rows]


def _outputs(rows: list[Formula]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    quantities = [_q(f.name, f.unit, "observable", origin=f.origin) for f in rows]
    equations = [dict(name=f.name, form="algebraic_explicit", lhs=f.name, rhs=f.expr, solve_for="", guard="", origin=f.origin)
                 for f in rows]
    return quantities, equations


def _deterministic(*texts: str) -> None:
    for text in texts:
        if _SAMPLER.search(text):
            raise AssemblyError(f"E_FORM_RANDOM: this target has no random draws, but an expression reads one: {text[:80]!r}. "
                                "Answer verdict OUTSIDE_FORM if the question is about random draws.")


def _claim(name: str, conditions: list[Condition], quantifier: str, time_scope: str, unit: str, quote: str) -> dict[str, Any]:
    """One claim from its conditions, copied verbatim; several conditions hold at the SAME point (joined with `and`)."""
    if not conditions:
        raise AssemblyError("E_FORM_NO_CLAIM: give at least one condition {lhs, op, rhs}")
    if len(conditions) == 1:
        lhs, op, rhs = conditions[0].lhs, conditions[0].op, conditions[0].rhs
    else:
        lhs, op, rhs = " and ".join(f"({c.lhs} {c.op} {c.rhs})" for c in conditions), "", ""
    return dict(name=name, role="HYPOTHESIS_CLAIM", lhs=lhs, op=op, rhs=rhs, quantifier=quantifier, time_scope=time_scope,
                claim_unit=unit, config_key="none", source_quote=quote)


def _item(name: str, role: str, lhs: str, op: str, rhs: str, quote: str) -> dict[str, Any]:
    return dict(name=name, role=role, lhs=lhs, op=op, rhs=rhs, quantifier="none", time_scope="none", claim_unit="",
                config_key="none", source_quote=quote)


def _core(form: _Form, *, question_kind: str, archetype: str, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(
        schema_version="invar.intent_core.v2", feasibility_verdict="OPTIMAL_DIRECT", question_kind=question_kind,
        scientific_domain=form.scientific_domain, problem_summary=form.problem_summary, independent_var="",
        horizon_low="", horizon_high="", archetype_hint=archetype, quantities=[], equations=[], functionals=[], claims=[],
        families=[], conservation_pools=[], analyses=[], clarification_needed=[])
    body.update(over)
    return body


def _one_claim_unit(conditions: list[Condition], *declared: list) -> None:
    """A form states one claim unit. Numeric thresholds on quantities of different units cannot share it, and the unit of
    each is the model's to say, not ours to assume: leave the question to the full contract."""
    units = {x.name: x.unit for group in declared for x in group}
    found = {units[c.lhs.strip()] for c in conditions if c.lhs.strip() in units and _NONZERO.fullmatch(c.rhs.strip())}
    if len(found) > 1:
        raise OutsideForm(f"OUTSIDE_FORM: numeric thresholds in different units {sorted(found)} need one claim per unit")


def _lift_sweep(f: SweepClaimForm) -> dict[str, Any]:
    _deterministic(*(x.expr for x in f.formulas))
    _one_claim_unit(f.conditions, f.parameters, f.searched, f.formulas)
    outputs, equations = _outputs(f.formulas)
    box = [dict(symbol=s.name, low=s.low, high=s.high) for s in f.searched]
    functionals = [dict(name=e.name, op=e.mode, target=e.of, window_low="", window_high="", box=box, level="")
                   for e in f.extrema]
    return _core(f, question_kind="EXISTENTIAL" if f.quantifier == "exists_domain" else "UNIVERSAL", archetype="PARAM_SWEEP",
                 quantities=_given(f.parameters) + _searched(f.searched) + outputs, equations=equations,
                 functionals=functionals,
                 claims=[_claim("claim_1", f.conditions, f.quantifier, "none", f.claim_unit, f.source_quote)])


def _lift_ode(f: OdeClaimForm) -> dict[str, Any]:
    _deterministic(*(r.expr for r in f.rates), *(x.expr for x in f.formulas))
    time = f.time_name.strip() or "t"
    outputs, equations = _outputs(f.formulas)
    states = [_q(s.name, s.unit, "state", value=s.initial, sign=s.sign) for s in f.states]
    rates, seen = [], {}
    for r in f.rates:
        seen[r.state] = seen.get(r.state, 0) + 1
        rates.append(dict(name=f"d_{r.state}" if seen[r.state] == 1 else f"d_{r.state}_{seen[r.state]}", form="ode",
                          lhs=f"d({r.state})/dt", rhs=r.expr, solve_for="", guard=r.guard, origin="user_explicit"))
    functionals = [dict(name=x.name, op=x.op, target=x.of, window_low=x.window_low, window_high=x.window_high, box=[],
                        level="") for x in f.functionals]
    scope = "at_end" if f.quantifier == "at_final_time" else "always"
    return _core(f, question_kind="EXISTENTIAL" if f.quantifier == "exists_domain" else "UNIVERSAL", archetype="ODE_PDE",
                 independent_var=time, horizon_low=f.t_start, horizon_high=f.t_end,
                 quantities=[_q(time, f.time_unit, "independent_var", value=f.t_start)] + _given(f.parameters)
                 + _searched(f.searched) + states + outputs,
                 equations=rates + equations, functionals=functionals,
                 claims=[_claim("claim_1", f.conditions, f.quantifier, scope, f.claim_unit, f.source_quote)])


def _lift_boundary(f: BoundaryClaimForm) -> dict[str, Any]:
    _deterministic(*(x.expr for x in f.formulas))
    outputs, equations = _outputs(f.formulas)
    claims = [_claim("claim_1", [f.requirement], "boundary_threshold", "none", f.claim_unit, f.source_quote)]
    claims += [_item(f"report_{i}", "REQUESTED_QUANTITY", r.quantity, "", "", r.source_quote) for i, r in enumerate(f.report, 1)]
    return _core(f, question_kind="DESIGN", archetype="PARAM_SWEEP",
                 quantities=_searched([f.swept]) + _given(f.parameters) + outputs, equations=equations, claims=claims)


def _lift_fixed_point(f: FixedPointStabilityForm) -> dict[str, Any]:
    _deterministic(*(b.expr for b in f.balances), *(x.expr for x in f.formulas))
    if not f.unknowns or sorted(b.unknown for b in f.balances) != sorted(u.name for u in f.unknowns):
        raise AssemblyError("E_FORM_BALANCE: give exactly one balance for each unknown")
    outputs, equations = _outputs(f.formulas)
    states = []
    for u in f.unknowns:
        try:
            start = repr((float(u.low) + float(u.high)) / 2)  # the solver's initial guess; the search covers the whole range
        except ValueError:
            raise AssemblyError(f"E_FORM_RANGE: unknown {u.name!r} needs the numeric range the prompt states") from None
        states.append(_q(u.name, u.unit, "state", value=start, low=u.low, high=u.high))
    balances = [dict(name=f"balance_{b.unknown}", form="implicit_residual" if b.kind == "zero_balance" else "fixed_point_map",
                     lhs="0" if b.kind == "zero_balance" else b.unknown, rhs=b.expr, solve_for=b.unknown, guard="",
                     origin="user_explicit") for b in f.balances]
    return _core(f, question_kind="EXISTENTIAL", archetype="FIXED_POINT",
                 quantities=states + _given(f.parameters) + _searched(f.searched) + outputs, equations=balances + equations,
                 claims=[_claim("claim_1", f.conditions, "exists_domain", "none", _range_unit(f), f.source_quote)])


def _range_unit(f: FixedPointStabilityForm) -> str:
    """A range bound repeated as a condition is in the unknown's own unit, so a bare "1" on it labels nothing."""
    bounds = {u.name: {u.low.strip(), u.high.strip()} for u in f.unknowns}
    repeated = all(c.rhs.strip() in bounds.get(c.lhs.strip(), ()) for c in f.conditions)
    return "" if repeated and f.claim_unit.strip() == "1" else f.claim_unit


def _difference_event(target: str, level: str, declared: set[str]) -> tuple[str, str]:
    """`prob_exceed` takes a number: P(X > Y) is P(X - Y > 0), and so is P((X > Y) > 0). Exact identities, nothing added."""
    comparison = _STRICT_COMPARISON.fullmatch(target)
    if comparison and level.strip() == "0" and not re.search(r"\b(and|or|not)\b", target):
        left, op, right = comparison.group(1).strip(), comparison.group(2), comparison.group(3).strip()
        if op == "<":
            left, right = right, left
        return f"({left}) - ({right})", "0"
    if level.strip() in declared:
        return f"({target}) - ({level.strip()})", "0"
    return target, level


def _lift_mc(f: MonteCarloContrastForm) -> dict[str, Any]:
    if not f.draws or not f.estimands:
        raise AssemblyError("E_CONTRAST_DRAW: a probability contrast needs at least one entry in draws and in estimands")
    for text in [*(d.arg1 for d in f.draws), *(d.arg2 for d in f.draws), *(x.expr for x in f.derived_counts),
                 *(e.target for e in f.estimands)]:
        if _HAND_PMF.search(text):
            raise AssemblyError("E_CONTRAST_CLOSED_FORM: never expand a probability by hand (binom_pmf / comb): declare each "
                                "count as one Binomial draw and each probability as an estimand; the engine samples them.")
    quantities = _given(f.parameters)
    for d in f.draws:
        if d.family == "Binomial" and not d.arg1.strip().isdigit():
            raise AssemblyError(f"E_CONTRAST_DRAW: draw {d.name!r}: Binomial arg1 (n) must be an integer literal, got {d.arg1!r}")
        args = [d.arg1] if d.family == "Exponential" else [d.arg1, d.arg2]
        low, high = ("0", d.arg1.strip()) if d.family == "Binomial" else ("", "")
        quantities.append(_q(d.name, "1", "random_var", low=low, high=high, distribution=f"{d.family}({', '.join(args)})"))
    outputs, equations = _outputs(f.derived_counts)
    names = {e.name for e in f.estimands}
    c = f.contrast_claim
    unknown = [n for n in (c.positive, c.negative) if n and n not in names]
    if not c.positive or unknown:
        raise AssemblyError(f"E_CONTRAST_NO_CLAIM: contrast_claim must name declared estimands {sorted(names)}, "
                            f"got positive={c.positive!r} negative={c.negative!r}")
    declared = {q["name"] for q in quantities + outputs}
    events = {e.name: _difference_event(e.target, e.level, declared) for e in f.estimands}
    functionals = [dict(name=e.name, op="prob_exceed", target=events[e.name][0], window_low="", window_high="", box=[],
                        level=events[e.name][1]) for e in f.estimands]
    lhs = f"{c.positive} - {c.negative}" if c.negative else c.positive
    claims = [_claim("claim_1", [Condition(lhs=lhs, op=c.op, rhs=c.threshold)], "point_eval", "none", "1", c.source_quote)]
    claims += [_item(f"event_{e.name}", "DEFINITIONAL_IDENTITY", events[e.name][0], ">", events[e.name][1], e.event_quote)
               for e in f.estimands if e.event_quote.strip()]
    return _core(f, question_kind="POLAR", archetype="MONTE_CARLO", quantities=quantities + outputs, equations=equations,
                 functionals=functionals, claims=claims)


def _lift_fixed(f: FixedValueForm) -> dict[str, Any]:
    _deterministic(*(x.expr for x in f.formulas))
    outputs, equations = _outputs(f.formulas)
    return _core(f, question_kind="POLAR", archetype="ALGEBRAIC_CLOSURE", quantities=_given(f.parameters) + outputs,
                 equations=equations,
                 claims=[_claim("claim_1", [f.claim], "point_eval", "none", f.claim_unit, f.source_quote)])


def _lift_compute(f: ComputeOnlyForm) -> dict[str, Any]:
    _deterministic(*(x.expr for x in f.formulas))
    outputs, equations = _outputs(f.formulas)
    return _core(f, question_kind="COMPUTE", archetype="ALGEBRAIC_CLOSURE", quantities=_given(f.parameters) + outputs,
                 equations=equations,
                 claims=[_item(f"report_{i}", "REQUESTED_QUANTITY", r.quantity, "", "", r.source_quote)
                         for i, r in enumerate(f.requested, 1)])


_LIFTERS = {FixedPointStabilityForm: _lift_fixed_point, SweepClaimForm: _lift_sweep, OdeClaimForm: _lift_ode, BoundaryClaimForm: _lift_boundary,
            MonteCarloContrastForm: _lift_mc, FixedValueForm: _lift_fixed, ComputeOnlyForm: _lift_compute}


def _drop_unquoted_events(form: MonteCarloContrastForm, prompt: str, notes: list[str]) -> MonteCarloContrastForm:
    """`event_quote` is an optional annotation of what an event means. One that is not in the prompt (by the same matching
    the compiler applies before grounding) is left out, as if the model had written ''. No claim quote is touched, and the
    prompt's own clauses are still checked for coverage."""
    estimands = []
    for e in form.estimands:
        if e.event_quote.strip() and reanchor_quote(prompt, e.event_quote) is None:
            notes.append(f"dropped_unquoted_event:{e.name}")
            e = e.model_copy(update={"event_quote": ""})
        estimands.append(e)
    return form.model_copy(update={"estimands": estimands})


def target_form_to_intent_core(payload: dict[str, Any], *, prompt: str | None = None,
                               notes: list[str] | None = None) -> IntentCore:
    """Validate a target form and lift it. Raises pydantic `ValidationError`, `AssemblyError` or `OutsideForm`.

    With `prompt`, optional event quotes that are not in it are dropped and recorded in `notes`."""
    model = _FORM_BY_VERSION.get(str(payload.get("schema_version")))
    if model is None:
        raise AssemblyError(f"E_FORM_UNKNOWN: unknown form {payload.get('schema_version')!r}")
    # A refusal needs none of the model fields, so it is read before the form is validated.
    verdict = str(payload.get("verdict") or "FORMALISED").upper()
    if verdict == "OUTSIDE_FORM":
        raise OutsideForm(f"OUTSIDE_FORM: {' '.join(str(payload.get('note') or '').split())[:200]}")
    if verdict in ("NEEDS_CLARIFICATION", "REFUSED_UNSUITABLE", "REFUSED_IMPOSSIBLE"):
        note = " ".join(str(payload.get("note") or payload.get("problem_summary") or verdict).split())[:600]
        domain = str(payload.get("scientific_domain") or "MATHEMATICS").upper()
        shell = _Form(problem_summary=note, scientific_domain=domain if domain in Domain.__args__ else "MATHEMATICS")
        return IntentCore.model_validate(_core(shell, question_kind="MIXED", archetype="", feasibility_verdict=verdict,
                                               clarification_needed=[note] if verdict == "NEEDS_CLARIFICATION" else []))
    form = model.model_validate(payload)
    if prompt is not None and isinstance(form, MonteCarloContrastForm):
        form = _drop_unquoted_events(form, prompt, [] if notes is None else notes)
    return IntentCore.model_validate(_LIFTERS[model](form))


# ------------------------------------------------------------------ classification

_TARGET_LINE = re.compile(r"(?im)^\W*target\s*:\s*`?([A-Z][A-Z_]+)`?")
_ODE = re.compile(r"\bd\s*\(?\s*[A-Za-z]\w*\s*\)?\s*/\s*dt\b")
_STABLE_POINT = re.compile(r"(?i)\bstable\b[^.?!]{0,60}\b(?:equilibri|steady[- ]state|fixed[- ]point)")
_EXISTS = re.compile(r"(?i)\b(?:does there exist|is there (?:a|an|any)\b|there exists?\b|does a \w+ exist"
                     r"|does (?:this|the) [\w -]{0,40}?admit\b)")
_FORALL = re.compile(r"(?i)\bfor (?:every|all)\b")
_FORALL_PARAM = re.compile(r"(?i)\bfor (?:every|all)\s+(?!t\b)\$?\\?[A-Za-z]\w*\$?\s*(?:in\b|\\in|∈)\s*\$?\[")
_TIME = re.compile(r"(?i:\bfor all) t\b|(?i:\bover) t\b|\b[A-Za-z]\w*\(t\)|(?i:\binitiali[sz]ed\b|\breleased\b)|\bt\s*(?:\bin\b|\\in|∈)\s*\$?\[")
_BOX = re.compile(r"(?:\bin\b|\\in|∈)\s*\$?\[")
_EXTREMUM = re.compile(r"(?i)\b(?:maximum|minimum) of\b|_\{?[A-Za-z]*,?\\(?:max|min)\b|_[A-Za-z]*(?:max|min)\b")
_BOUNDARY = re.compile(r"(?i)\b(?:locate\b|fold bifurcation|saddle[- ]node|runaway|stops? (?:existing|holding)|onset)")
_RANDOM = re.compile(r"(?i)\bP\s*\(|\bprobabilit|\bGaussian\b|\brandom\b|\bbinomial\b|\bdistribut|\blognormal\b|\bnoise\b")
_TRIALS = re.compile(r"(?i)\bbinomial\b|\bcomparators?\b|\btrials?\b|\bindependent (?:sensors|detectors|devices)\b")
_GAUSS_TAIL = re.compile(r"(?is)\bGaussian\b.*\bprobability that\b")
_COMPUTE = re.compile(r"(?i)^\W*(?:compute|evaluate|calculate)\b")
_CLAIM_WORD = re.compile(r"(?i)\bclaim\b|[<>]=?|\bexceed|\bat least\b|\bat most\b|\bbelow\b|\babove\b|\\[lg]e\b")


def _lexical_target(prompt: str) -> str | None:
    """A target only when the wording admits one reading; None keeps the full `IntentCore` contract."""
    ode, random, boundary, box = (bool(r.search(prompt)) for r in (_ODE, _RANDOM, _BOUNDARY, _BOX))
    exists, forall = bool(_EXISTS.search(prompt)), bool(_FORALL.search(prompt))
    # An imperative to locate the boundary separating two sides of a requirement is read before the stochastic words:
    # "noise RMS" and "bit-error probability" name closed-form quantities here. `asks_boundary_discovery` already refuses
    # rates of change, random draws, trials and event probabilities.
    if asks_boundary_discovery(prompt):
        return "FIXED_POINT_BOUNDARY"
    if random:
        if _TRIALS.search(prompt) and re.search(r"\bP\s*\(", prompt) and not ode:
            return "MONTE_CARLO_PROBABILITY_CONTRAST"
        if _GAUSS_TAIL.search(prompt) and not (ode or box or exists or _TRIALS.search(prompt)):
            return "FIXED_VALUE_CLAIM_CHECK"
        return None
    if boundary:
        return "FIXED_POINT_BOUNDARY" if box else None
    if _STABLE_POINT.search(prompt):
        return "FIXED_POINT_STABILITY" if box and exists and not forall else None
    if ode:
        if _FORALL_PARAM.search(prompt):
            return "ODE_PARAM_THRESHOLD"
        return None if (exists or re.search(r"(?i)\bperiod\b|steady state", prompt)) else "ODE_TRAJECTORY_CLAIM"
    if _TIME.search(prompt):
        return None  # a time-dependent system not written as d/dt: not clearly one form
    if box and exists and not forall:
        return "PARAM_SWEEP_GLOBAL_EXTREMUM" if _EXTREMUM.search(prompt) else "PARAM_SWEEP_EXISTENCE"
    if box and forall and not exists:
        return "PARAM_SWEEP_UNIVERSAL"
    if _COMPUTE.search(prompt) and not _CLAIM_WORD.search(prompt):
        return "COMPUTE_ONLY"
    return None


#: wording that gives a start to integrate from: such a question is about a trajectory, whatever else it mentions
_INITIAL = re.compile(r"(?i)\binitial|\bstart(?:s|ing|ed)?\s+(?:from|at|with)\b|[\w}]\s*\(\s*0\s*\)|\bt\s*=\s*0\b")
_STATE_DERIVATIVE = re.compile(r"\s*d\s*\(?\s*([A-Za-z]\w*)\s*\)?\s*/\s*d\s*([A-Za-z]\w*)\s*")


def equilibrium_question(prompt: str) -> bool:
    """The wording asks for a stable equilibrium inside a box and gives no initial condition."""
    return _lexical_target(prompt) == "FIXED_POINT_STABILITY" and not _INITIAL.search(prompt)


def equilibrium_core(core: IntentCore, prompt: str) -> tuple[IntentCore, tuple[str, ...]]:
    """`dx/dt = f(x)` asked for a stable equilibrium in a box IS the balance `0 = f(x)`: restate it that way.

    An exact identity, applied only when nothing in the question or the model is about a trajectory: the wording is an
    equilibrium question with no initial condition, every equation in time is an unguarded autonomous rate of a state
    that has a range and no value, there is no horizon, functional or family, and every claim is a plain existence claim.
    Anything else is returned unchanged, so a trajectory model without its initial values still fails closed."""
    odes = [e for e in core.equations if e.form == "ode"]
    if not odes or not equilibrium_question(prompt):
        return core, ()
    states = {q.name: q for q in core.quantities if q.role == "state"}
    rates = [_STATE_DERIVATIVE.fullmatch(e.lhs) for e in odes]
    claims = [c for c in core.claims if c.role == "HYPOTHESIS_CLAIM"]
    clock = core.independent_var.strip() or "t"
    if (core.horizon_low.strip() or core.horizon_high.strip() or core.functionals or core.families or core.conservation_pools
            or not claims or any(c.quantifier != "exists_domain" or c.time_scope != "none" for c in claims)
            or any(m is None or m.group(2) != clock for m in rates) or any(e.guard.strip() for e in odes)
            or sorted(m.group(1) for m in rates if m) != sorted(states)
            or any(e.form not in ("ode", "algebraic_explicit") for e in core.equations)
            or any(q.value_expr.strip() or not (q.domain_low.strip() and q.domain_high.strip()) for q in states.values())
            or any(q.role == "input_signal" for q in core.quantities)):
        return core, ()
    reads = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(clock)}(?![A-Za-z0-9_])")
    if any(reads.search(e.rhs) for e in core.equations) or any(reads.search(f"{c.lhs} {c.rhs}") for c in core.claims):
        return core, ()
    balances = [e if e.form != "ode" else e.model_copy(update={
        "form": "implicit_residual", "lhs": "0", "solve_for": _STATE_DERIVATIVE.fullmatch(e.lhs).group(1)})
        for e in core.equations]
    restated = core.model_copy(update={
        "equations": balances, "quantities": [q for q in core.quantities if q.role != "independent_var"],
        "independent_var": "", "archetype_hint": "FIXED_POINT"})
    return restated, ("equilibrium_balances_from_rates:" + ",".join(sorted(states)),)


_MIRRORED = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}
#: a comparison with zero in the quoted words: the question itself is stated as a margin
_AGAINST_ZERO = re.compile(r"(?:[<>=≤≥]|\\(?:ge|le|gt|lt)q?(?![A-Za-z]))\s*0(?:\.0*)?(?![.\d])")


def _quoted_values(quote: str) -> set:
    """The numbers the quoted words state, ``5 \\times 10^{-6}`` read as one."""
    values = set()
    for match in _NUMBER.finditer(quote):
        value, tail = _to_fraction(match.group(0)), _SCI_TAIL_RE.match(quote, match.end())
        if value is not None and tail is not None:
            value *= _to_fraction("10") ** int(tail.group(1).replace("−", "-"))
        values.add(value)
    return values


def _split_margin(margin: str, constants: dict[str, str]) -> tuple[str, str, Any, bool] | None:
    """``(quantity, threshold, threshold value, mirrored)`` for ``quantity - threshold`` or ``threshold - quantity``, the
    threshold being a number or a named constant; None for any other expression."""
    text = margin.replace("^", "**").strip()
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)):
        return None

    def threshold(side: ast.expr):
        source = ast.get_source_segment(text, side) or ""
        value = _to_fraction(constants.get(source, source))
        return (source, value) if value is not None else None

    for side, other, mirrored in ((node.right, node.left, False), (node.left, node.right, True)):
        if (found := threshold(side)) and not threshold(other):
            return ast.get_source_segment(text, other) or "", found[0], found[1], mirrored
    return None


def threshold_core(core: IntentCore, prompt: str) -> tuple[IntentCore, tuple[str, ...]]:
    """A boundary or sweep claim drafted as a margin, ``S >= 0`` with ``S = Q - c``, IS ``Q >= c``: state it that way.

    An exact identity (in floating point too: a difference has the sign of its comparison), so every check then reads the
    threshold the user wrote. Applied only when the claim's quote states the number ``c`` and compares nothing with zero;
    a question that is itself put as a margin, any other expression and any other kind of claim are returned unchanged.
    A claim of several conditions joined by ``and`` is left alone."""
    constants = {q.name: q.value_expr.strip() for q in core.quantities if q.value_expr.strip()}
    defined = {e.lhs.strip(): e.rhs for e in core.equations if e.form == "algebraic_explicit"}

    claims, notes = [], []
    for claim in core.claims:
        static = core.archetype_hint == "PARAM_SWEEP" and claim.time_scope == "none"
        split = None
        if (claim.role == "HYPOTHESIS_CLAIM" and claim.op in _MIRRORED and _to_fraction(claim.rhs) == 0
                and not _AGAINST_ZERO.search(claim.source_quote)
                and (claim.quantifier == "boundary_threshold"
                     or static and claim.quantifier in ("forall_domain", "exists_domain"))):
            split = _split_margin(defined.get(claim.lhs.strip(), claim.lhs), constants)
        if split is not None and split[2] != 0 and split[2] in _quoted_values(claim.source_quote):
            quantity, threshold, _, mirrored = split
            notes.append(f"threshold_from_margin:{claim.name}")
            claim = claim.model_copy(update={"lhs": quantity, "op": _MIRRORED[claim.op] if mirrored else claim.op,
                                             "rhs": threshold})
        claims.append(claim)
    return (core.model_copy(update={"claims": claims}), tuple(notes)) if notes else (core, ())


def classify_target(prompt: str, matched_target_id: str | None = None, *, suggested: str | None = None) -> str | None:
    """The target whose form Stage 2 gets; None means the full `IntentCore` contract.

    `matched_target_id` is the caller's choice (Plan Mode, API) and wins, then a brief's `Target:` line. For a direct
    prompt the wording decides, and `suggested` (Stage 1's guess, which a model can get wrong) may only confirm it: when
    the two disagree, or only Stage 1 names a target, the prompt is ambiguous. An imperative to locate the boundary that
    separates two sides of a requirement is not ambiguous, whatever Stage 1 guessed."""
    known = get_manifest().known_target_ids
    if matched_target_id in known:
        return matched_target_id
    line = _TARGET_LINE.search(prompt)
    if line and line.group(1) in known:
        return line.group(1)
    lexical = _lexical_target(prompt)
    if asks_boundary_discovery(prompt) and lexical == "FIXED_POINT_BOUNDARY":
        return lexical
    # A trajectory form cannot hold an equilibrium question (it has no initial values to give), so that guess is no doubt.
    if suggested in ("ODE_TRAJECTORY_CLAIM", "ODE_PARAM_THRESHOLD") and equilibrium_question(prompt):
        return lexical
    return lexical if suggested not in known or suggested == lexical else None


# ------------------------------------------------------------------ prompt rendering

def _g(name: str, unit: str, value: str, sign: str = "unspecified") -> dict[str, Any]:
    return dict(name=name, unit=unit, value=value, sign=sign, origin="user_explicit")


def _s(name: str, unit: str, low: str, high: str) -> dict[str, Any]:
    return dict(name=name, unit=unit, low=low, high=high, sign="unspecified")


def _f(name: str, unit: str, expr: str) -> dict[str, Any]:
    return dict(name=name, unit=unit, expr=expr, origin="user_explicit")


def _c(lhs: str, op: str, rhs: str) -> dict[str, Any]:
    return dict(lhs=lhs, op=op, rhs=rhs)


def _head(version: str, summary: str, domain: str) -> dict[str, Any]:
    return dict(schema_version=version, reasoning_notes="", verdict="FORMALISED", note="", problem_summary=summary,
                scientific_domain=domain)


def _sweep_example(quantifier: str, searched: list, formulas: list, conditions: list, quote: str, extrema: list,
                   parameters: list, unit: str) -> dict[str, Any]:
    return dict(_head("invar.form.sweep.v1", "box question", "ENGINEERING_CTRL"), quantifier=quantifier, parameters=parameters,
                searched=searched, formulas=formulas, extrema=extrema, conditions=conditions, claim_unit=unit,
                source_quote=quote)


def _ode_example(searched: list, parameters: list, functionals: list, quantifier: str, conditions: list, quote: str,
                 unit: str) -> dict[str, Any]:
    return dict(_head("invar.form.ode.v1", "trajectory question", "PHYSICS_THERMO"), time_name="t", time_unit="s", t_start="0",
                t_end="40", parameters=parameters, searched=searched, states=[dict(name="T_b", unit="K", initial="350", sign="positive")],
                rates=[dict(state="T_b", expr="-h_c * (T_b - T_env)", guard="")], formulas=[], functionals=functionals,
                quantifier=quantifier, conditions=conditions, claim_unit=unit, source_quote=quote)


#: target_id -> (example user prompt, example answer). Every example compiles cleanly against its own prompt (tested).
EXAMPLES: dict[str, tuple[str, dict[str, Any]]] = {
    "PARAM_SWEEP_EXISTENCE": (
        "A rod has length L = a + b + h in dm with a in [2, 4] dm, b in [1, 3] dm and h = 5 dm. Does there exist (a, b) with "
        "L >= 9?",
        _sweep_example("exists_domain", [_s("a", "dm", "2", "4"), _s("b", "dm", "1", "3")], [_f("L", "dm", "a + b + h")],
                       [_c("L", ">=", "9")], "Does there exist (a, b) with L >= 9", [], [_g("h", "dm", "5")], "dm")),
    "PARAM_SWEEP_UNIVERSAL": (
        "For every u in [1, 5], w = u/(u + 2) <= 0.8.",
        _sweep_example("forall_domain", [_s("u", "1", "1", "5")], [_f("w", "1", "u / (u + 2)")], [_c("w", "<=", "0.8")],
                       "For every u in [1, 5], w = u/(u + 2) <= 0.8", [], [], "1")),
    "PARAM_SWEEP_GLOBAL_EXTREMUM": (
        "With g = x*(4 - x) and k = 4 - x for x in [0, 4], does there exist x in that box with k >= 2.5 and g >= 0.9 * "
        "(maximum of g over the box)?",
        _sweep_example("exists_domain", [_s("x", "1", "0", "4")], [_f("g", "1", "x * (4 - x)"), _f("k", "1", "4 - x")],
                       [_c("k", ">=", "2.5"), _c("g", ">=", "0.9 * g_max")],
                       "does there exist x in that box with k >= 2.5 and g >= 0.9 * (maximum of g over the box)",
                       [dict(name="g_max", mode="global_max", of="g")], [], "1")),
    "ODE_TRAJECTORY_CLAIM": (
        "A block cools as dT_b/dt = -h_c*(T_b - T_env) with T_b(0) = 350 K, h_c = 0.05 1/s and T_env = 290 K. Claim: T_b stays "
        "above 295 K for all t in [0, 40] s.",
        _ode_example([], [_g("h_c", "1/s", "0.05", "positive"), _g("T_env", "K", "290")],
                     [dict(name="T_low", op="min", of="T_b", window_low="", window_high="")], "forall_domain",
                     [_c("T_low", ">", "295")], "T_b stays above 295 K for all t in [0, 40] s", "K")),
    "ODE_PARAM_THRESHOLD": (
        "A block cools as dT_b/dt = -h_c*(T_b - T_env) with T_b(0) = 350 K and T_env = 290 K. For every h_c in [0.01, 0.04] 1/s, "
        "T_b at t = 40 s is at least 300 K.",
        _ode_example([_s("h_c", "1/s", "0.01", "0.04")], [_g("T_env", "K", "290")],
                     [dict(name="T_end", op="final", of="T_b", window_low="", window_high="")], "forall_domain",
                     [_c("T_end", ">=", "300")],
                     "For every h_c in [0.01, 0.04] 1/s, T_b at t = 40 s is at least 300 K", "K")),
    "FIXED_POINT_BOUNDARY": (
        "Equilibria satisfy p = 6*x - x^3 for x in [0.2, 2.4]. Locate the drive p at which the branch stops being stable, "
        "i.e. 6 - 3*x^2 > 0 fails.",
        dict(_head("invar.form.boundary.v1", "stability limit of an equilibrium branch", "MATHEMATICS"),
             swept=_s("x", "1", "0.2", "2.4"), parameters=[],
             formulas=[_f("p", "1", "6 * x - x^3"), _f("S", "1", "6 - 3 * x^2")], requirement=_c("S", ">", "0"), claim_unit="1",
             source_quote="6 - 3*x^2 > 0 fails",
             report=[dict(quantity="p", source_quote="Locate the drive p at which the branch stops being stable")])),
    "FIXED_POINT_STABILITY": (
        "Does there exist a stable equilibrium x in [0, 4] with x >= 1.5 of 0 = a*x - x^3, where a = 4?",
        dict(_head("invar.form.fixed_point.v1", "stable equilibrium question", "MATHEMATICS"), parameters=[_g("a", "1", "4")],
             searched=[], unknowns=[dict(name="x", unit="1", low="0", high="4")],
             balances=[dict(unknown="x", kind="zero_balance", expr="a * x - x^3")], formulas=[],
             conditions=[_c("x", ">=", "1.5")], claim_unit="1",
             source_quote="Does there exist a stable equilibrium x in [0, 4] with x >= 1.5")),
    "COMPUTE_ONLY": (
        "Compute the area A = pi*r^2 for r = 2.5 m.",
        dict(_head("invar.form.compute.v1", "disc area", "MATHEMATICS"), parameters=[_g("r", "m", "2.5", "positive")],
             formulas=[_f("A", "m^2", "pi * r^2")],
             requested=[dict(quantity="A", source_quote="Compute the area A = pi*r^2 for r = 2.5 m")])),
    "MONTE_CARLO_PROBABILITY_CONTRAST": (
        "24 detectors each fire with probability 0.3 in mode a and 0.5 in mode b, independently. Claim: P(count > 9) is higher in "
        "mode b than in mode a by at least 0.4.",
        dict(_head("invar.form.mc_contrast.v1", "detector count contrast", "ENGINEERING_CTRL"), parameters=[],
             draws=[dict(name="C_a", family="Binomial", arg1="24", arg2="0.3"),
                    dict(name="C_b", family="Binomial", arg1="24", arg2="0.5")], derived_counts=[],
             estimands=[dict(name="P_a", target="C_a", level="9", event_quote=""),
                        dict(name="P_b", target="C_b", level="9", event_quote="")],
             contrast_claim=dict(positive="P_b", negative="P_a", op=">=", threshold="0.4",
                                 source_quote="P(count > 9) is higher in mode b than in mode a by at least 0.4"))),
    "FIXED_VALUE_CLAIM_CHECK": (
        "A voltage divider gives v = 9*R2/(R1 + R2) volts with R1 = 2.0 kohm and R2 = 1.0 kohm. Claim: v is below 3.5 V.",
        dict(_head("invar.form.fixed_value.v1", "divider output", "PHYSICS_THERMO"),
             parameters=[_g("R1", "kohm", "2.0"), _g("R2", "kohm", "1.0"), _g("V_in", "V", "9")],
             formulas=[_f("v", "V", "V_in * R2 / (R1 + R2)")], claim=_c("v", "<", "3.5"), claim_unit="V",
             source_quote="v is below 3.5 V")),
}


_SHARED_RULES = """RULES
1. Project faithfully: numbers, units, comparators and thresholds exactly as the user wrote them; where the DERIVATION and
   the ORIGINAL USER PROMPT disagree, the prompt wins. Never invent a value or a bound.
2. Math is ASCII infix with * and ^; ln or log10, never log. Every name an expression reads is declared in this object.
   Units as written, "1" if dimensionless; "unknown" ONLY for an empirical coefficient with no stated unit (declare it).
3. source_quote is copied character for character from the ORIGINAL USER PROMPT and holds the claim wording and its numbers.
4. reasoning_notes is a free scratchpad that is never compiled: put side remarks and discarded detail there.
5. verdict is FORMALISED when the question fits this form; OUTSIDE_FORM when it needs a structure the form lacks;
   NEEDS_CLARIFICATION (only a value the user must supply) or REFUSED_UNSUITABLE / REFUSED_IMPOSSIBLE, with note."""

_TARGET_RULES: dict[str, str] = {
    "PARAM_SWEEP_EXISTENCE": "'Does there exist' is quantifier exists_domain. Every requirement of the one question goes in "
                             "conditions (they hold at the same point). extrema is [].",
    "PARAM_SWEEP_UNIVERSAL": "'For every' is quantifier forall_domain. extrema is [].",
    "PARAM_SWEEP_GLOBAL_EXTREMUM": "Each maximum or minimum over the box that the claim compares against is an entry of extrema "
                                   "(of = the formula name); only conditions read it, never a formula.",
    "ODE_TRAJECTORY_CLAIM": "A claim about a state reads a functional (abs_max for max |x|) with window_low / window_high copied "
                            "from the prompt. A piecewise rate is one rates entry per regime with its guard. searched is [].",
    "ODE_PARAM_THRESHOLD": "The parameter the claim ranges over is in searched, never in parameters. A claim about a state reads "
                           "a functional.",
    "FIXED_POINT_STABILITY": "unknowns are the quantities solved for, each with the range the prompt states; balances has one "
                             "entry per unknown. A system written dx/dt = f(x) has the balance kind zero_balance with expr f(x): "
                             "no time and no initial value. Stability is checked by the engine: never write it as a condition. If the question asks "
                             "only whether one exists inside those ranges, conditions repeat the range bounds, in the unknown's unit.",
    "FIXED_POINT_BOUNDARY": "swept is the one state or control with its stated interval. Parametrise the equilibrium family by "
                            "it (solve the balance for the control; for a current or speed report its square, unit squared). "
                            "Write margins as explicit algebra, never as d(...)/dx. requirement is the stability or existence "
                            "condition (e.g. S > 0). When the question instead separates two sides of a threshold on a computed "
                            "quantity, formulas compute that quantity from the swept control and requirement is the side the "
                            "question calls feasible or valid (e.g. y <= 5), with its stated number.",
    "COMPUTE_ONLY": "Nothing is asserted: requested lists each quantity to report.",
    "MONTE_CARLO_PROBABILITY_CONTRAST": "Each random count or reading is one draws entry. A count of n identical independent "
                                        "trials with success probability p in closed form is ONE Binomial draw (arg1 = n, arg2 = "
                                        "p in the stated numbers, e.g. 1 - normal_cdf((thr - s)/sd)). The engine samples: never "
                                        "write a formula for a probability. Each probability is one estimands entry "
                                        "P(target > level), one per setting; contrast_claim compares them.",
    "FIXED_VALUE_CLAIM_CHECK": "No random draw and no search: declare the inputs as parameters, the claimed quantity as one "
                               "formula, and one claim on it.",
}


def render_stage2_prompt(target_id: str) -> str:
    """The Stage 2 system prompt for one target: its contract, its rules, the allowed ops and one worked example."""
    m = get_manifest()
    spec = m.target(target_id)
    adv = m.advisory_target(target_id)
    target = spec or adv
    assert target is not None, target_id
    quant = "/".join(spec.quantifier_modes) if spec else f"ADVISORY, verdict {adv.verdict}"
    ops = f"\nFunctional ops: {', '.join(target.allowed_functional_ops)}." if target.allowed_functional_ops else ""
    example_prompt, answer = EXAMPLES[target_id]
    return (
        "You are the Intent Projector of Falsum. Convert the DERIVATION and the ORIGINAL USER PROMPT into exactly one json "
        "object in the form of the schema. Output the json object only.\n\n"
        f"CAPABILITY CONTRACT: Target {target_id} [{target.archetype}; {quant}]. Required inputs: "
        f"{'; '.join(target.required_inputs)}.\nFunctions: {', '.join(m.functions)}. Constants: {', '.join(m.constants)}.{ops}\n\n"
        f"{_SHARED_RULES}\n\nTHIS TARGET\n{_TARGET_RULES[target_id]}\n\n"
        "EXAMPLE (shape only; never copy its content)\n"
        f"USER: {example_prompt}\n{json.dumps(answer, separators=(',', ':'), ensure_ascii=True)}\n"
    )


__all__ = [
    "BoundaryClaimForm", "ComputeOnlyForm", "EXAMPLES", "FixedPointStabilityForm", "FixedValueForm", "FORM_BY_TARGET", "MonteCarloContrastForm",
    "OdeClaimForm", "OutsideForm", "SweepClaimForm", "classify_target", "equilibrium_core", "equilibrium_question",
    "threshold_core",
    "form_wire_schema", "is_target_form_payload",
    "render_stage2_prompt", "target_form_to_intent_core",
]
