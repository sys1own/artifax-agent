"""`invar.intent_core.v2`: the minimal scientific-intent contract the Stage 2 model emits (layer 2).

The model states *what the science is*: quantities with units, equations, functionals, the claim with its
exact comparator and threshold. Everything mechanical (assumptions ledger, ids, provenance cross-links, reference
closure, sign metadata) is derived by `hypo_verify.nl.assemble`, which lifts an `IntentCore` into the unchanged
`invar.intent.v1` `IntentBlueprint`. Downstream passes, the Claim Lock and vault replay contracts therefore keep
their existing wire format.

Wire standard (same as `contracts.py`): closed objects, no unions, no optionals, no `$ref`: "" is an absent string
and [] an absent list, so the portable schema compiles for every provider.
"""
from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from hypo_verify.ir.schema import CALL_ONLY_OPERATORS, reserved_alias

from hypo_verify.nl.contracts import (
    IntentAnalysis,
    IntentFamily,
    IntentPool,
    _check_symbol_name,
    _Wire,
)
from hypo_verify.nl.extremum_fold import ExtremumFoldError, fold_extremum_equations

CORE_SCHEMA_VERSION = "invar.intent_core.v2"

Origin = Literal["user_explicit", "literature_standard", "assumed_default", "derived"]

# Roles: `parameter` is a FIXED given parameter; `sweep_param` is the quantity the question searches over.
CoreRole = Literal["parameter", "state", "independent_var", "sweep_param", "random_var", "derived", "observable",
                   "input_signal"]

CoreFunctionalOp = Literal[
    "max", "min", "final", "abs_max", "argmax", "integral", "crossing_time", "eval_at",
    "global_max", "global_min", "prob_exceed", "period",
]


def _restates_constant(quantity: dict) -> bool:
    """A declared ``pi`` / ``e`` that only repeats the built-in constant, not a quantity that reuses the name."""
    value = {"pi": math.pi, "e": math.e, "e_euler": math.e}.get(quantity.get("name"))
    if value is None or str(quantity.get("role", "")).lower() != "parameter":
        return False
    if quantity.get("domain_low") or quantity.get("domain_high") or str(quantity.get("unit", "")).strip() not in ("", "1", "dimensionless"):
        return False
    text = str(quantity.get("value_expr", "")).strip()
    if text in ("", "pi", "e", "e_euler", "exp(1)"):
        return True
    try:
        return abs(float(text) - value) <= 1e-9
    except ValueError:
        return False


def operator_aliases(declared: set[str] | None = None) -> dict[str, str]:
    """For each name in `declared` (default: every operator) that collides with a call-only operator, the alias it takes
    instead (`d2` -> `d_2`)."""
    names = CALL_ONLY_OPERATORS if declared is None else declared & CALL_ONLY_OPERATORS
    return {name: reserved_alias(name) for name in sorted(names)}


def rename_quantities(text: str, aliases: dict[str, str]) -> str:
    """Rewrite every non-call occurrence of the aliased names; `d2(x)` stays the operator."""
    if not aliases:
        return text
    pattern = rf"(?<![A-Za-z0-9_.\\])({'|'.join(aliases)})(?![A-Za-z0-9_])(?!\s*\()"
    return re.sub(pattern, lambda m: aliases[m.group(1)], text)


_SAME_AS = re.compile(r"(?i)\s*\(?\s*same(?:\s+quote)?\s+as\s+([A-Za-z]\w*)\s*\)?\s*")
_VERBATIM_KEYS = frozenset({"source_quote", "description", "problem_summary", "unit", "claim_unit", "clarification_needed"})


class CoreQuantity(_Wire):
    name: str = Field(..., description="ASCII identifier used in equations, e.g. V_m, R_L, k_cat")
    description: str
    unit: str = Field(..., description="Unit exactly as the user wrote it ('mV', 'W/(m^2*K)'), '1' if dimensionless, "
                                       "or 'unknown' for an empirical coefficient the prompt gives no unit for")
    role: CoreRole
    value_expr: str = Field(..., description="Fixed numeric value (or initial value of a state) in `unit`; '' if none")
    domain_low: str = Field(..., description="Lower bound stated by the prompt, in `unit`, or ''")
    domain_high: str = Field(..., description="Upper bound stated by the prompt, in `unit`, or ''")
    sign: Literal["unspecified", "positive", "nonnegative"] = Field(
        ..., description="Only when the PROMPT states a sign constraint ('R_L > 0' -> positive); never guess")
    distribution: str = Field(..., description="For random_var only, e.g. 'Normal(mu, sigma)' or 'Uniform(a, b)'; else ''")
    origin: Origin = Field(..., description="user_explicit when the prompt states it; literature_standard / "
                                            "assumed_default when you supplied it; derived when an equation defines it")

    _n = field_validator("name")(classmethod(lambda cls, v: _check_symbol_name(v)))


class CoreEquation(_Wire):
    name: str = Field(..., description="Short descriptive name, e.g. heat_balance")
    form: Literal["ode", "algebraic_explicit", "implicit_residual", "fixed_point_map",
                  "discrete_recurrence", "monte_carlo_estimand"]
    lhs: str = Field(..., description="'d(A)/dt', 'y[n]', a symbol name, or '0' for an implicit residual")
    rhs: str = Field(..., description="Canonical ASCII infix expression")
    solve_for: str = Field(..., description="Unknown of an implicit residual or fixed-point map, else ''")
    guard: str = Field(..., description="Boolean guard of this piecewise branch, or ''")
    origin: Origin


class CoreBound(_Wire):
    symbol: str
    low: str
    high: str


class CoreFunctional(_Wire):
    name: str = Field(..., description="New output symbol, e.g. A_max")
    op: CoreFunctionalOp
    target: str = Field(..., description="State symbol (or expression for global_*/prob_exceed) the functional reduces; prob_exceed is P(target > level) over replicates")
    window_low: str = Field(..., description="Time-window start for trajectory functionals, else ''")
    window_high: str = Field(..., description="Time-window end for trajectory functionals, else ''")
    box: list[CoreBound] = Field(..., description="Parameter box for global_max/global_min, else []")
    level: str = Field(..., description="Level for crossing_time / prob_exceed, else ''")

    _n = field_validator("name")(classmethod(lambda cls, v: _check_symbol_name(v)))


class CoreClaim(_Wire):
    name: str = Field(..., description="Short id, e.g. claim_1, cfg_steps")
    role: Literal["HYPOTHESIS_CLAIM", "OPERATING_DOMAIN", "SIMULATION_CONFIG", "DEFINITIONAL_IDENTITY",
                  "REQUESTED_QUANTITY"]
    lhs: str = Field(..., description="Left operand, numbers exactly as the user wrote them")
    op: Literal["", ">=", ">", "<=", "<", "==", "!="] = Field(
        ..., description="Comparator; '' when lhs already holds the whole boolean predicate or a requested quantity")
    rhs: str
    quantifier: Literal["forall_domain", "exists_domain", "boundary_threshold", "at_steady_state",
                        "at_final_time", "point_eval", "none"]
    time_scope: Literal["none", "always", "eventually", "at_end", "window"]
    claim_unit: str = Field(..., description="Unit of the threshold literal as written, or ''")
    config_key: Literal["none", "min_steps", "max_step_size", "rel_tol", "abs_tol", "mc_samples", "seed",
                        "grid_points", "confidence_alpha", "max_iterations"]
    source_quote: str = Field(..., description="Verbatim substring of the user prompt, including every threshold number")


class IntentCore(_Wire):
    schema_version: Literal["invar.intent_core.v2"]
    feasibility_verdict: Literal["OPTIMAL_DIRECT", "REFORMULATED_SURROGATE", "REFUSED_IMPOSSIBLE",
                                 "REFUSED_UNSUITABLE", "NEEDS_CLARIFICATION"]
    question_kind: Literal["POLAR", "EXISTENTIAL", "UNIVERSAL", "COMPUTE", "DESIGN", "MIXED"]
    scientific_domain: Literal["PHYSICS_THERMO", "BIOCHEM_SYSTEMS", "CLIMATE_EARTH", "ECOLOGY_EPIDEM",
                               "FLUID_CONTINUUM", "QUANTUM_STATMECH", "ENGINEERING_CTRL", "ECON_COMPLEX",
                               "MATHEMATICS"]
    problem_summary: str
    independent_var: str
    horizon_low: str
    horizon_high: str
    archetype_hint: Literal["", "ODE_PDE", "MONTE_CARLO", "FIXED_POINT", "PARAM_SWEEP", "ALGEBRAIC_CLOSURE"]
    quantities: list[CoreQuantity]
    equations: list[CoreEquation]
    functionals: list[CoreFunctional]
    claims: list[CoreClaim]
    families: list[IntentFamily]
    conservation_pools: list[IntentPool]
    analyses: list[IntentAnalysis]
    clarification_needed: list[str]
    #: compiled name -> the user's name, for quantities renamed away from a reserved name (set by the validator below)
    quantity_aliases: SkipJsonSchema[dict[str, str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _rename_operator_named_quantities(cls, data: Any) -> Any:
        """A prompt's `d_2` is often declared `d2`, which names the second-derivative operator. An operator is only ever a
        call, so every non-call occurrence is the user's quantity and takes a free alias. Quotes and units are not touched.

        `e` names Euler's number only while no quantity is called that: a user's charge or eccentricity takes an alias, and
        a declaration that merely restates a built-in constant is dropped."""
        if not isinstance(data, dict):
            return data
        # the rename map is the compiler's record, never something a model may supply
        data = {k: v for k, v in data.items() if k != "quantity_aliases"}
        if not isinstance(data.get("quantities"), list):
            return data
        restated = [q for q in data["quantities"] if isinstance(q, dict) and _restates_constant(q)]
        if restated:
            data = {**data, "quantities": [q for q in data["quantities"] if q not in restated]}
        declared = {str(q.get("name")) for q in data["quantities"] if isinstance(q, dict)}
        aliases = {name: alias for name, alias in operator_aliases(declared).items() if alias not in declared}
        if "e" in declared and reserved_alias("e") not in declared:
            aliases["e"] = reserved_alias("e")
        elif any(q.get("name") == "e" for q in restated):
            aliases["e"] = "e_euler"
        if not aliases:
            return data

        def walk(value: Any, key: str = "") -> Any:
            if isinstance(value, dict):
                return {k: walk(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [walk(v, key) for v in value]
            if isinstance(value, str) and key not in _VERBATIM_KEYS:
                return rename_quantities(value, aliases)
            return value

        return {**walk(data), "quantity_aliases": {alias: name for name, alias in aliases.items() if name in declared}}

    @model_validator(mode="before")
    @classmethod
    def _drop_functional_placeholders(cls, data: Any) -> Any:
        """A bare quantity that only repeats a functional's name (no equation, no value) is the functional's own output
        declared twice: the functional is its definition, so the empty duplicate is dropped. Anything else still collides."""
        if not isinstance(data, dict) or not isinstance(data.get("functionals"), list) or not isinstance(data.get("quantities"), list):
            return data
        fnames = {f.get("name") for f in data["functionals"] if isinstance(f, dict)}
        defined = {str(e.get("lhs", "")).strip() for e in data.get("equations", []) if isinstance(e, dict)}
        kept = [q for q in data["quantities"] if not (
            isinstance(q, dict) and q.get("name") in fnames and q.get("name") not in defined
            and not str(q.get("value_expr", "")).strip() and q.get("role") in ("observable", "derived", "output_metric"))]
        return data if len(kept) == len(data["quantities"]) else {**data, "quantities": kept}

    @model_validator(mode="before")
    @classmethod
    def _fold_extremum_equations(cls, data: Any) -> Any:
        """`X = global_min(T, box)` written as an equation is the functional `X`; an embedded call is hoisted to one (see
        `nl.extremum_fold`). Runs before the placeholder drop above (before-validators run last-defined first)."""
        try:
            return fold_extremum_equations(data)
        except ExtremumFoldError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="before")
    @classmethod
    def _resolve_quote_back_references(cls, data: Any) -> Any:
        """A second claim from one sentence sometimes quotes "same as claim_1": it takes the quote of the claim it names."""
        if not isinstance(data, dict) or not isinstance(data.get("claims"), list):
            return data
        quotes = {str(c.get("name")): c.get("source_quote") for c in data["claims"] if isinstance(c, dict)}
        claims = []
        for c in data["claims"]:
            ref = _SAME_AS.fullmatch(str(c.get("source_quote", ""))) if isinstance(c, dict) else None
            named = str(quotes.get(ref.group(1)) or "") if ref else ""
            claims.append({**c, "source_quote": named} if named and not _SAME_AS.fullmatch(named) else c)
        return {**data, "claims": claims}

    @model_validator(mode="after")
    def _unique_names(self) -> "IntentCore":
        for label, names in (
            ("quantities.name", [q.name for q in self.quantities]),
            ("equations.name", [e.name for e in self.equations]),
            ("functionals.name", [f.name for f in self.functionals]),
            ("claims.name", [c.name for c in self.claims]),
        ):
            if len(names) != len(set(names)):
                raise ValueError(f"duplicate name in {label}")
        clash = {f.name for f in self.functionals} & {q.name for q in self.quantities}
        if clash:
            raise ValueError(f"functional name collides with a declared quantity: {sorted(clash)}")
        return self


def is_intent_core_payload(payload: Any) -> bool:
    """True when a parsed Stage 2 payload declares the minimal-core wire format."""
    return isinstance(payload, dict) and payload.get("schema_version") == CORE_SCHEMA_VERSION


def intent_core_from_wire(payload: dict[str, Any]) -> IntentCore:
    return IntentCore.model_validate(payload)
