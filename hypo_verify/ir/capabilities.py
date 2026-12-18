"""Single source of truth for what Falsum can lower, execute and certify end to end (layer 1).

Every front-end surface (feasibility gate, Plan Mode, NL Stage 1/2 prompts, `GET /api/v1/capabilities`, the UI and the
README table) renders its capability statements from this module, so none of them can drift from the engine.

Truthfulness rule: a target class is listed in :data:`SUPPORTED_TARGETS` only if `tests/test_capability_contract.py`
drives a deterministic fixture of it through compile -> seal -> execute -> 8-gate verdict and reaches the expected
non-error verdict (a false claim is certified `VERIFIED_FALSIFICATION`, a true claim is never falsified). Anything that
lowers or executes but does not reach a certified verdict is an :class:`UnsupportedClassSpec`, not a target.

This module imports only `ir.function_registry` (layer 1): no `nl`, `research`, `runtime` or `server` import.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal

from .function_registry import BUILTIN_CONSTANTS, FUNCTION_REGISTRY, prompt_function_vocabulary

CAPABILITY_CONTRACT_VERSION = "1.0.0"

Mode = Literal["planner", "feasibility", "compiler"]

#: Archetypes a supported target may use (mirrors `ir.schema.Archetype`; parity is asserted by the contract tests).
ARCHETYPES: tuple[str, ...] = ("ALGEBRAIC_CLOSURE", "PARAM_SWEEP", "FIXED_POINT", "ODE_PDE", "MONTE_CARLO")
QUANTIFIER_MODES: tuple[str, ...] = ("EXISTS", "FORALL", "BOUNDARY", "COMPUTE_ONLY")

#: Trajectory reductions the NL wire carries and the kernels execute (`nl.assemble._FUNCTIONAL_OP_MAP`, minus `period`).
TRAJECTORY_FUNCTIONAL_OPS: tuple[str, ...] = ("max", "min", "final", "abs_max")
#: Certified global extrema over a bounded parameter box (`nl.extrema.GLOBAL_OPS`, `_native/src/global_opt.rs`).
GLOBAL_FUNCTIONAL_OPS: tuple[str, ...] = ("global_max", "global_min")
#: Ops the core schema can spell but no lowering path carries; they fail closed with `E_UNSUPPORTED_FUNCTIONAL`.
UNSUPPORTED_FUNCTIONAL_OPS: tuple[str, ...] = ("period", "argmax", "integral", "crossing_time", "eval_at")
#: Ops that lower and execute but only feed ADVISORY statistical evidence (never a verified verdict): see `ADVISORY_TARGETS`.
ADVISORY_FUNCTIONAL_OPS: tuple[str, ...] = ("prob_exceed",)

# Shared wording (kept short: the rendered blocks must stay token-frugal).
_NUMERIC_CLAIM = "one claim with explicit comparator, threshold and unit"
_UNITS = "units for every quantity"


@dataclass(frozen=True)
class SupportedTargetSpec:
    target_id: str
    archetype: str
    quantifier_modes: tuple[str, ...]
    summary: str
    required_inputs: tuple[str, ...]
    allowed_functional_ops: tuple[str, ...]
    certifier_summary: str
    example_prompt_pattern: str
    expected_verdict_false_claim: str
    #: Stage 2 compilers that can express the target. `legacy` (`HYPO_NL_STAGE2=legacy`) cannot carry global extrema.
    nl_paths: tuple[str, ...] = ("core", "legacy")
    #: Verdict of a TRUE claim when a positive certificate closes, and the proof modes that can close it. Empty: a true claim
    #: of this target is never verified (it ends INCONCLUSIVE_UNVERIFIED).
    expected_verdict_true_claim: str | None = None
    proof_modes: tuple[str, ...] = ()

    @property
    def certified_outcomes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(v for v in (self.expected_verdict_true_claim, self.expected_verdict_false_claim) if v))

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id, "archetype": self.archetype, "quantifier_modes": list(self.quantifier_modes),
            "summary": self.summary, "required_inputs": list(self.required_inputs),
            "allowed_functional_ops": list(self.allowed_functional_ops), "certifier_summary": self.certifier_summary,
            "example_prompt_pattern": self.example_prompt_pattern, "nl_paths": list(self.nl_paths),
            "certified_outcomes": list(self.certified_outcomes), "proof_modes": list(self.proof_modes),
            "certification_basis": "DETERMINISTIC_FORMAL",
        }


@dataclass(frozen=True)
class AdvisoryTargetSpec:
    """A model that compiles and executes and gets certified STATISTICAL evidence, but can never reach a VERIFIED_* verdict.

    Deliberately not a :class:`SupportedTargetSpec`: the truthfulness rule above is unchanged. Everything a surface says about an
    advisory target must say that no verified verdict is produced.
    """

    target_id: str
    archetype: str
    summary: str
    required_inputs: tuple[str, ...]
    allowed_functional_ops: tuple[str, ...]
    evidence_summary: str
    example_prompt_pattern: str
    verdict: str  # the only epistemic verdict the run can end with
    # What each surface says about this target (kept with the spec so a second advisory target never inherits the first one's wording)
    result_phrase: str = "a certified statistical interval"
    prompt_line: str = ""   # planner / feasibility: what the request must look like
    planner_rule: str = ""  # planner only: how to write the brief
    compiler_line: str = ""  # Stage 1/2 compiler: what to declare
    evidence_note: str = ""  # appended to the compiled plan's advisories

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id, "archetype": self.archetype, "summary": self.summary,
            "required_inputs": list(self.required_inputs), "allowed_functional_ops": list(self.allowed_functional_ops),
            "evidence_summary": self.evidence_summary, "example_prompt_pattern": self.example_prompt_pattern,
            "verdict": self.verdict, "certified_verdict_possible": False,
        }


@dataclass(frozen=True)
class UnsupportedClassSpec:
    class_id: str
    title: str
    triggers: str
    refusal_guidance: str
    nearest_supported_target_id: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "class_id": self.class_id, "title": self.title, "triggers": self.triggers,
            "refusal_guidance": self.refusal_guidance, "nearest_supported_target_id": self.nearest_supported_target_id,
        }


SUPPORTED_TARGETS: tuple[SupportedTargetSpec, ...] = (
    SupportedTargetSpec(
        "PARAM_SWEEP_EXISTENCE", "PARAM_SWEEP", ("EXISTS",),
        "Does any point of a bounded box of searched quantities satisfy an algebraic claim?",
        ("algebraic definition of every output", "finite [low, high] for each searched quantity",
         "fixed parameter values", _NUMERIC_CLAIM, _UNITS),
        (), "True: a witness point with a strictly positive outward-rounded margin. False: Z3 QF_NRA deductive refutation "
            "(minimal unsat core) or exhaustive interval refutation; otherwise INCONCLUSIVE_UNVERIFIED",
        "Does there exist x in [a, b] and z in [c, d] with f(x, z) >= threshold?", "VERIFIED_FALSIFICATION",
        expected_verdict_true_claim="VERIFIED_DISCOVERY", proof_modes=("DUAL_MODE2A_EXISTENCE_WITNESS",)),
    SupportedTargetSpec(
        "PARAM_SWEEP_UNIVERSAL", "PARAM_SWEEP", ("FORALL",),
        "Does an algebraic claim hold for every point of a bounded box of searched quantities?",
        ("algebraic definition of every output", "finite [low, high] for each searched quantity",
         "fixed parameter values", _NUMERIC_CLAIM, _UNITS),
        (), "True: a satisfiable model with Z3 QF_NRA UNSAT of the negated claim (polynomial) or outward-rounded interval "
            "branch-and-bound with a strictly positive margin over the whole box. False: a certified counterexample",
        "For every x in [a, b], f(x) <= threshold.", "VERIFIED_FALSIFICATION",
        expected_verdict_true_claim="VERIFIED_DISCOVERY",
        proof_modes=("DUAL_MODE1_UNIVERSAL_UNSAT", "DUAL_MODE2B_UNIVERSAL_INTERVAL")),
    SupportedTargetSpec(
        "PARAM_SWEEP_GLOBAL_EXTREMUM", "PARAM_SWEEP", ("EXISTS",),
        "A claim that reads the certified global maximum or minimum of an output over a bounded parameter box.",
        ("algebraic definition of the output", "finite [low, high] box for each searched quantity",
         "the output whose max/min over the box the claim may reference (e.g. f >= 0.8 * f_max); no numeric extremum is needed", _NUMERIC_CLAIM, _UNITS),
        GLOBAL_FUNCTIONAL_OPS,
        "Interval branch-and-bound brackets the extremum; the claim-favourable end of the certified bracket is bound, so a "
        "loose or uncertified bracket can never manufacture a falsification",
        "Does a pair in the box reach g >= s while f >= 0.8 * (maximum of f over the box)?", "VERIFIED_FALSIFICATION",
        nl_paths=("core",), expected_verdict_true_claim="VERIFIED_DISCOVERY", proof_modes=("DUAL_MODE2A_EXISTENCE_WITNESS",)),
    SupportedTargetSpec(
        "ODE_TRAJECTORY_CLAIM", "ODE_PDE", ("FORALL",),
        "A claim about the min, max, peak magnitude or final value of a state of an autonomous ODE system, optionally in a window.",
        ("explicit d(state)/dt equations", "initial value of every state", "time horizon [t0, t1]",
         "fixed parameter values", "optional time window inside the horizon", _NUMERIC_CLAIM, _UNITS),
        TRAJECTORY_FUNCTIONAL_OPS,
        "Native adaptive integrator with certified trajectory reductions; falsification is checked by a second formal path",
        "State y obeys d(y)/dt = f(y, p), y(0) = y0. Claim: min (or max, final, peak |y|) of y over [t0, t1] compares to a threshold.",
        "VERIFIED_FALSIFICATION"),
    SupportedTargetSpec(
        "ODE_PARAM_THRESHOLD", "ODE_PDE", ("FORALL",),
        "An ODE trajectory claim that must hold for every value of one or more bounded parameters.",
        ("explicit d(state)/dt equations", "initial value of every state", "time horizon [t0, t1]",
         "finite [low, high] for each searched parameter", _NUMERIC_CLAIM, _UNITS),
        TRAJECTORY_FUNCTIONAL_OPS,
        "Native integrator over the parameter box with a formal counterexample check",
        "For every p in [a, b], the final value of y obeying d(y)/dt = f(y, p) compares to a threshold.", "VERIFIED_FALSIFICATION"),
    SupportedTargetSpec(
        "FIXED_POINT_STABILITY", "FIXED_POINT", ("EXISTS",),
        "Does a dynamical or algebraic system (dx/dt = f(x), F(x) = 0, or x = G(x)) admit a (unique) locally asymptotically stable equilibrium / fixed point inside a declared box x_i in [a_i, b_i]?",
        ("one balance F(x) = 0, dynamical rate dx/dt = f(x) (equilibria satisfy f(x) = 0), or map x = G(x) per unknown",
         "finite [low, high] box for every unknown",
         "fixed parameter values",
         "optional claim on the unknowns inside the box, or none when asking whether a unique/locally asymptotically stable equilibrium exists in the box",
         _NUMERIC_CLAIM, _UNITS),
        (), "Interval exclusion and Krawczyk enumeration of every root in the box, interval stability test (maps: "
            "contraction), implicit-function sensitivity; certified absence or instability of every root falsifies",
        "Does dx/dt = f(x) or F(x) = 0 admit a unique, locally asymptotically stable equilibrium in the box x_i in [a_i, b_i]?", "VERIFIED_FALSIFICATION",
        nl_paths=("core",), expected_verdict_true_claim="VERIFIED_DISCOVERY", proof_modes=("FIXED_POINT_KRAWCZYK_HURWITZ",)),
    SupportedTargetSpec(
        "FIXED_POINT_BOUNDARY", "PARAM_SWEEP", ("BOUNDARY",),
        "Where does a requirement stop holding as one control varies: a computed quantity crossing a stated threshold, or a "
        "stable equilibrium ceasing to exist (fold, saddle-node, onset)?",
        ("explicit formulas in the control, or a balance F(x, p) = 0 solvable for it",
         "finite domain of the state or control",
         "the requirement quoted as the claim: a threshold such as y <= 5, or a margin S = dF/dx > 0 as explicit algebra",
         _UNITS),
        (), "Algebraic equilibrium-family parametrisation; the boundary is located and certified, verdict VERIFIED_BOUNDARY_DISCOVERY",
        "Locate the control value at which the stability margin of an equilibrium branch stops being positive.",
        "VERIFIED_BOUNDARY_DISCOVERY"),
    SupportedTargetSpec(
        "COMPUTE_ONLY", "ALGEBRAIC_CLOSURE", ("COMPUTE_ONLY",),
        "Evaluate requested quantities from explicit formulas; nothing is asserted.",
        ("explicit formulas", "numeric value and unit of every input", "the quantities to report"),
        (), "Native evaluation with dimensional checks; verdict COMPUTED_NO_CLAIM", "Compute y = f(x) for x = x0.",
        "COMPUTED_NO_CLAIM"),
)

ADVISORY_TARGETS: tuple[AdvisoryTargetSpec, ...] = (
    AdvisoryTargetSpec(
        "MONTE_CARLO_PROBABILITY_CONTRAST", "MONTE_CARLO",
        "A probability over seeded random draws, or the difference of two such probabilities, compared with a threshold.",
        ("independent random draws, each Binomial(n, p) (n an integer 1..4096, p in [0, 1] a number or a closed form of constants "
         "such as normal_cdf((s - theta)/sigma)) or a standard Normal/Uniform/Exponential", "one or two probability estimands "
         "prob_exceed(expression of the draws, exact numeric level) = P(expression > level)",
         "one claim P_a - P_b >= d or P_a >= d with an explicit comparator and threshold", _UNITS),
        ADVISORY_FUNCTIONAL_OPS,
        "Seeded replicates of the sealed model, exact Clopper-Pearson intervals, a union bound over the estimands and alpha spent across "
        "a replicate schedule; reported as SUPPORTED, REFUTED or UNDECIDED statistical evidence",
        "n independent draws each succeed with probability p(x); P(count_b > count_a) differs between two settings by at least d.",
        "COMPUTED_NO_CLAIM",
        prompt_line=(f"Estimands {'/'.join(ADVISORY_FUNCTIONAL_OPS)}(expression of draws, level); claim P_a - P_b >= d (one estimand per "
                     "setting, so a contrast across settings fits) or P_a >= d; draws are independent; a count of identical trials is one "
                     "Binomial(n, p) draw. NOT for a probability with a closed form in stated constants (a Gaussian tail "
                     "1 - normal_cdf((x - mu)/sigma)): that is FIXED_VALUE_CLAIM_CHECK; never ask for a second estimand."),
        planner_rule=("each estimand is P(expression > level), one per setting with its numbers substituted. The contrast is only "
                      "the claim 'P_a - P_b >= d', d verbatim. Each count is one Binomial(n, p), p a closed form; give no formula for "
                      "a probability, the engine samples it."),
        compiler_line=(f"Advisory MONTE_CARLO_PROBABILITY_CONTRAST (no verified verdict): Binomial(n, p) random_var, n integer 1..4096; "
                       f"{'/'.join(ADVISORY_FUNCTIONAL_OPS)}(expression, exact level), no window; claim P_a - P_b >= d or P_a >= d."),
        evidence_note="The run reports a certified statistical interval (Clopper-Pearson, seeded replicates) but never a verified verdict."),
    AdvisoryTargetSpec(
        "FIXED_VALUE_CLAIM_CHECK", "ALGEBRAIC_CLOSURE",
        "A claim that a quantity fixed by its numeric inputs and explicit formulas (a closed-form probability, a ratio, a sum) is above, "
        "below or equal to a threshold.",
        ("explicit formulas with numeric inputs (no random draw, no sweep or search)", "the one quantity the claim is about",
         "one claim with an explicit comparator and a numeric threshold", _UNITS),
        (),
        "The fixed inputs of the sealed model are enclosed with outward-rounded interval arithmetic and the claim is reported as HOLDS, "
        "REFUTED or UNDECIDED with the enclosure; a claim the model entails is refused as tautological with the enclosure in the message",
        "y = f(a, b) at stated numbers; the claim says y is below a stated threshold.",
        "INCONCLUSIVE_UNVERIFIED",
        result_phrase="an advisory interval check of the claim (HOLDS, REFUTED or UNDECIDED)",
        prompt_line=("A claim about a value fixed by its inputs (a Gaussian tail 1 - normal_cdf((x - mu)/sigma), a ratio, a sum): state "
                     "the formula and the ONE claim; no random draws, no sweep, no other quantity."),
        planner_rule="state the formula once, then the ONE claim verbatim; no extra quantity, no random draws, no sweep.",
        compiler_line=("Advisory FIXED_VALUE_CLAIM_CHECK (no verified verdict): declare the inputs as parameters, the claimed quantity as "
                       "one observable with one equation, and the claim as one comparison over that observable; no random_var, no sweep, "
                       "no extra quantities."),
        evidence_note="The run reports an advisory interval check of the claim (HOLDS, REFUTED or UNDECIDED) but never a verified verdict."),
)

UNSUPPORTED_CLASSES: tuple[UnsupportedClassSpec, ...] = (
    UnsupportedClassSpec(
        "SPATIAL_PDE_FEM", "Spatial PDE / CFD / FEM fields",
        "Navier-Stokes, finite element or finite volume, 2D/3D fields, airfoils, meshes, coupled pressure-velocity systems, "
        "grid PDEs (lap/ddx)",
        "No certified spatial-field solver exists. Reduce to a lumped ODE model of the quantity of interest.",
        "ODE_TRAJECTORY_CLAIM"),
    UnsupportedClassSpec(
        "DISCRETE_RECURRENCE_MAP", "Discrete-time recurrence or iterated map",
        "y[n+1] = f(y[n]), logistic map, difference equations, cellular automata, iterated maps",
        "Research Mode refuses discrete recurrences. Use the continuous-time analogue.", "ODE_TRAJECTORY_CLAIM"),
    UnsupportedClassSpec(
        "EXTERNAL_DATASET_REQUIRED", "Needs an external dataset or file",
        "fit or test against measured data, a CSV or a database, web lookups",
        "The sandbox has no network or disk I/O. State the governing equations and constants explicitly.", None),
    UnsupportedClassSpec(
        "UNSPECIFIED_EMPIRICAL_MODEL", "No governing equations",
        "'model the effect of X on Y' with no formulas, black-box or machine-learned relations",
        "Give explicit governing equations or formulas with numeric parameters.", None),
    UnsupportedClassSpec(
        "UNSUPPORTED_SPECIAL_FUNCTIONS", "Function outside the registry",
        "Bessel, gamma, elliptic, hypergeometric, Lambert W, or any function not in the allowed list",
        "Rewrite with the allowed functions or an explicit series.", None),
    UnsupportedClassSpec(
        "UNSUPPORTED_FUNCTIONALS", "Functional outside max/min/final/abs_max",
        "period, frequency, settling or rise time, overshoot, FWHM, bandwidth, argmax, integral over time, "
        "crossing time, value at a time before the horizon end",
        "Restate the claim with a max, min, peak magnitude or final value, optionally in a window.", "ODE_TRAJECTORY_CLAIM"),
    UnsupportedClassSpec(
        "STATISTICAL_MONTE_CARLO_CLAIM", "Expectation or percentile claim",
        "expectation, mean, variance or percentile over random inputs, stochastic simulation of dynamics, a threshold on the value of one random draw (a probability over draws is NOT this class)",
        "Sampled claims other than a probability contrast execute but do not reach a certified verdict. Ask for a probability "
        "P(expression > level), or compute a closed-form probability with normal_cdf as a requested quantity, or ask a worst-case "
        "question over a bounded interval.", "COMPUTE_ONLY"),
    UnsupportedClassSpec(
        "INDEXED_SUMS_OR_COMBINATORICS", "Index products, factorials, symbolic-bound sums",
        "product over an index, factorials, a sum with a non-literal bound or more than 64 terms, vectors or matrices of unknown length",
        "An expression is one closed-form scalar formula. Sums with integer-literal bounds (sum_{i=1}^{16} (term), at most 64 terms) are "
        "unrolled and comb(n, k) / binom_pmf(k, n, p) with integer arguments are exact; index products, factorials and symbolic bounds "
        "are not expressible. Write a few explicit terms, or ask for the per-element probability instead. Size ceiling: an exact two-array "
        "binomial-pmf convolution is practical only up to about 11 trials per array (16 exceeds the expression size limit); for more, "
        "declare the draws as Binomial(n, p) and ask for the probability P(expression > level), which is sampled and certified.",
        "COMPUTE_ONLY"),
    UnsupportedClassSpec(
        "EQUILIBRIUM_VALUE_CLAIM", "Threshold/inequality claim on the numeric value of an implicit root",
        "a threshold or inequality comparison on the numeric value of an implicit/unnamed root itself (e.g. 'does the root x* of x = cos(x) satisfy x* >= 0.75?' or 'at steady state X exceeds t' without asking for a box-bounded stable equilibrium)",
        "Ask whether a (unique) locally asymptotically stable equilibrium exists within a declared box for every unknown "
        "(FIXED_POINT_STABILITY), or where the equilibrium stops existing or stops being stable (FIXED_POINT_BOUNDARY).",
        "FIXED_POINT_STABILITY"),
    UnsupportedClassSpec(
        "NON_QUANTITATIVE_OR_UNFALSIFIABLE", "Not a falsifiable quantitative claim",
        "opinion, literary, historical or ethical questions; claims no number can refute",
        "Recast as a measurable quantity with an explicit model.", None),
)

_TARGETS_BY_ID = {t.target_id: t for t in SUPPORTED_TARGETS}
_UNSUPPORTED_BY_ID = {u.class_id: u for u in UNSUPPORTED_CLASSES}


@dataclass(frozen=True)
class CapabilityManifest:
    version: str
    targets: tuple[SupportedTargetSpec, ...]
    unsupported: tuple[UnsupportedClassSpec, ...]
    advisory: tuple[AdvisoryTargetSpec, ...]
    functions: tuple[str, ...]
    trajectory_functional_ops: tuple[str, ...]
    global_functional_ops: tuple[str, ...]
    unsupported_functional_ops: tuple[str, ...]
    constants: tuple[str, ...] = field(default=BUILTIN_CONSTANTS)

    def target(self, target_id: str | None) -> SupportedTargetSpec | None:
        return _TARGETS_BY_ID.get(str(target_id or ""))

    def unsupported_class(self, class_id: str | None) -> UnsupportedClassSpec | None:
        return _UNSUPPORTED_BY_ID.get(str(class_id or ""))

    @property
    def target_ids(self) -> tuple[str, ...]:
        return tuple(t.target_id for t in self.targets)

    @property
    def advisory_ids(self) -> tuple[str, ...]:
        return tuple(a.target_id for a in self.advisory)

    @property
    def known_target_ids(self) -> tuple[str, ...]:
        """Every id a surface may name as the matched target: certified targets, then advisory ones."""
        return self.target_ids + self.advisory_ids

    def advisory_target(self, target_id: str | None) -> AdvisoryTargetSpec | None:
        return next((a for a in self.advisory if a.target_id == str(target_id or "")), None)

    @property
    def unsupported_ids(self) -> tuple[str, ...]:
        return tuple(u.class_id for u in self.unsupported)


#: Registry names the parser rejects on purpose: a bare `log` has no base (`E_AMBIGUOUS_LOG_BASE`); use `ln` or `log10`.
_AMBIGUOUS_FUNCTIONS = frozenset({"log"})


def _declarative_functions() -> tuple[str, ...]:
    """Registry functions a model may write in an equation. Stochastic draws (sampled claims are not a target) and names the
    parser refuses as ambiguous are excluded."""
    return tuple(n for n in prompt_function_vocabulary()
                 if not FUNCTION_REGISTRY[n].is_stochastic and n not in _AMBIGUOUS_FUNCTIONS)


@lru_cache(maxsize=1)
def get_manifest() -> CapabilityManifest:
    """The manifest. Functions come live from the registry that the lowerer, the formal gate and the kernels share."""
    return CapabilityManifest(
        version=CAPABILITY_CONTRACT_VERSION, targets=SUPPORTED_TARGETS, unsupported=UNSUPPORTED_CLASSES, advisory=ADVISORY_TARGETS,
        functions=_declarative_functions(), trajectory_functional_ops=TRAJECTORY_FUNCTIONAL_OPS,
        global_functional_ops=GLOBAL_FUNCTIONAL_OPS, unsupported_functional_ops=UNSUPPORTED_FUNCTIONAL_OPS)


#: Optional layout for a prompt typed directly (without Plan Mode): one line per part, in this order.
DIRECT_PROMPT_STRUCTURE: tuple[tuple[str, str], ...] = (
    ("Model", "the governing formulas or equations, one per quantity"),
    ("Parameters", "every fixed value with its unit, and initial values"),
    ("Domain", "a finite [low, high] for each searched quantity, or the time horizon"),
    ("Claim", "one sentence with the comparator, threshold and unit, stated once"),
)


STATISTICAL_CERTIFICATION_NOTE = ("Statistical Certification (Finite-Sample Clopper-Pearson): a verdict that is wrong with "
                                  "probability at most alpha, not a deterministic proof. Off unless "
                                  "HYPO_MC_STATISTICAL_CERTIFICATION is set.")


def _advisory_public(a: AdvisoryTargetSpec, statistical_certification: bool) -> dict[str, Any]:
    data = a.to_public_dict()
    if a.target_id == "MONTE_CARLO_PROBABILITY_CONTRAST":
        data["certified_verdict_possible"] = statistical_certification
        data["statistical_certification"] = {
            "enabled": statistical_certification, "proof_mode": "MC_CLOPPER_PEARSON",
            "certification_basis": "STATISTICAL_CLOPPER_PEARSON", "env": "HYPO_MC_STATISTICAL_CERTIFICATION",
            "note": STATISTICAL_CERTIFICATION_NOTE}
    return data


def manifest_to_public_dict(nl_path: str | None = None, *, statistical_certification: bool = False) -> dict[str, Any]:
    m = get_manifest()
    return {
        "version": m.version,
        "active_nl_path": nl_path,
        "available_target_ids": [t.target_id for t in m.targets if nl_path is None or nl_path in t.nl_paths],
        "supported_targets": [t.to_public_dict() for t in m.targets],
        "advisory_targets": [_advisory_public(a, statistical_certification) for a in m.advisory],
        "unsupported_classes": [u.to_public_dict() for u in m.unsupported],
        "functions": list(m.functions),
        "constants": list(m.constants),
        "functional_ops": {"trajectory": list(m.trajectory_functional_ops), "global": list(m.global_functional_ops),
                           "advisory": list(ADVISORY_FUNCTIONAL_OPS), "unsupported": list(m.unsupported_functional_ops)},
        "archetypes": list(ARCHETYPES),
        "quantifier_modes": list(QUANTIFIER_MODES),
        "direct_prompt_structure": [{"part": part, "hint": hint} for part, hint in DIRECT_PROMPT_STRUCTURE],
    }


_COMMON_INPUTS = (_NUMERIC_CLAIM, _UNITS)


def _own_inputs(t: SupportedTargetSpec) -> str:
    return "; ".join(i for i in t.required_inputs if i not in _COMMON_INPUTS)


def _short_triggers(u: UnsupportedClassSpec, limit: int = 4) -> str:
    return ", ".join(u.triggers.split(", ")[:limit])


def render_manifest_for_prompt(mode: Mode = "planner", target_id: str | None = None, nl_path: str | None = None,
                               *, statistical_certification: bool = False) -> str:
    """Compact, deterministic capability block for an LLM prompt (feasibility/planner ~600 tokens, compiler ~250).

    ``nl_path`` (``"core"`` or ``"legacy"``) restricts the block to what that Stage 2 compiler can express; ``None`` is the full contract.
    """
    m = get_manifest()
    fns = ", ".join(m.functions)
    available = [t for t in m.targets if nl_path is None or nl_path in t.nl_paths]
    withheld = [t for t in m.targets if t not in available]
    ops = ", ".join((*m.trajectory_functional_ops, *(m.global_functional_ops if not withheld else ())))
    spec = m.target(target_id)
    if mode == "compiler":
        lines = ["CAPABILITY CONTRACT (generated from the engine; never exceed it)",
                 f"Functions: {fns}. Constants: {', '.join(m.constants)}.",
                 f"Functional ops: {ops}. Never emit {', '.join(m.unsupported_functional_ops)}.",
                 "Out of scope: answer REFUSED_UNSUITABLE and name the id as 'Unsupported class' for: " + "; ".join(
                     f"{u.class_id} ({u.title})" for u in m.unsupported if u.class_id != "NON_QUANTITATIVE_OR_UNFALSIFIABLE") + "."]
        adv = m.advisory_target(target_id) or m.advisory[0]
        line = adv.compiler_line
        if statistical_certification and adv.target_id == "MONTE_CARLO_PROBABILITY_CONTRAST":
            line = line.replace("(no verified verdict)", "(statistical certification enabled)")
        lines.append(line)
        if spec is not None:
            lines.append(f"Target {spec.target_id} [{spec.archetype}; {'/'.join(spec.quantifier_modes)}]. Required inputs: "
                         + "; ".join(spec.required_inputs) + ". Leave a missing required input empty so the compiler asks.")
        else:
            lines.append("Targets: " + ", ".join(t.target_id for t in available) + ".")
        return "\n".join(lines)
    lines = ["CAPABILITY CONTRACT (generated from the engine; the complete list of what can be verified)",
             "SUPPORTED TARGETS (id [archetype; quantifier] ops: needs):"]
    for t in available:
        ops_t = f" ops={'/'.join(t.allowed_functional_ops)}" if t.allowed_functional_ops else ""
        lines.append(f"- {t.target_id} [{t.archetype}; {'/'.join(t.quantifier_modes)}]{ops_t}: {_own_inputs(t)}")
    for t in withheld:
        lines.append(f"- {t.target_id}: NOT available in this configuration (needs the core compiler, HYPO_NL_STAGE2=core)"
                     + ("; state any extremum the claim compares against as a number instead." if t.allowed_functional_ops else "."))
    for a in m.advisory:
        if statistical_certification and a.target_id == "MONTE_CARLO_PROBABILITY_CONTRAST":
            lines.append(f"- {a.target_id} [{a.archetype}] ACCEPTED: answer OPTIMAL_DIRECT; the verdict is a finite-sample "
                         f"Clopper-Pearson statistical certification, not a deterministic proof. {a.prompt_line}")
            continue
        lines.append(f"- {a.target_id} [{a.archetype}] ACCEPTED, ADVISORY: do NOT refuse it for lacking a verified verdict; answer "
                     f"OPTIMAL_DIRECT and state that the result is {a.result_phrase}, not a verified verdict. {a.prompt_line}")
    lines.append(f"Every claim target also needs: {_NUMERIC_CLAIM}; {_UNITS}.")
    lines.append(f"Allowed functions: {fns}. Constants: {', '.join(m.constants)}. Functional ops: {ops}.")
    lines.append("UNSUPPORTED CLASSES (refuse; name the class id):")
    lines += [f"- {u.class_id}: {_short_triggers(u)}" + (f" -> {u.nearest_supported_target_id}" if u.nearest_supported_target_id else "")
              for u in m.unsupported]
    if mode == "feasibility":
        lines.append("ROUTING: supported (or advisory) and complete -> OPTIMAL_DIRECT + matched_target_id. Supported but a required input is "
                     "missing -> NEEDS_CLARIFICATION + missing_required_inputs. Outside every target -> REFUSED_UNSUITABLE "
                     "(REFUSED_IMPOSSIBLE if physically impossible) + unsupported_class, naming the nearest target.")
    else:
        lines.append("PLANNING RULES: pick exactly one target_id and begin the brief with 'Target: <ID>'. Include every required "
                     "input (explicit SI units, finite bounds for every searched quantity, initial values, horizon, one unambiguous "
                     "claim). State the claim once as one plain sentence with comparators and numbers verbatim and no parenthetical "
                     "annotations inside it; put units in the quantity definitions. Never ask for an argmax, witness point, "
                     "time-to-threshold or period. Unless the target is PARAM_SWEEP_GLOBAL_EXTREMUM, never ask to report a maximum or minimum value or state a precomputed result. If the request is in an unsupported class do NOT write an uncompilable brief: refuse with "
                     "unsupported_class and, where scientifically valid, propose a reduced-order alternative for the nearest target. "
                     "If a required input is missing and cannot be assumed, use NEEDS_CLARIFICATION + missing_required_inputs. "
                     "Extra keys inside feasibility: matched_target_id, missing_required_inputs (list), unsupported_class.")
        for a in m.advisory:
            if a.planner_rule:
                lines.append(f"FOR {a.target_id}: {a.planner_rule}")
    return "\n".join(lines)


def infer_target_id(
    *, archetype: str, has_claim: bool, quantifiers: tuple[str, ...] = (), functional_ops: tuple[str, ...] = (),
    searched_params: int = 0, has_global_extremum: bool = False, has_statistical_claim: bool = False,
) -> str | None:
    """Deterministically map compiled structure to a target id (``None`` when it matches none).

    A Monte Carlo model whose claim is a probability statement matches the ADVISORY target (no verified verdict is possible).

    ``quantifiers`` are claim quantifiers as the compiler spells them (``exists_domain``, ``forall_domain``, ...).
    """
    qs = set(quantifiers)
    if archetype == "MONTE_CARLO":
        return ADVISORY_TARGETS[0].target_id if has_claim and has_statistical_claim else None
    if not has_claim:
        return "COMPUTE_ONLY" if archetype == "ALGEBRAIC_CLOSURE" else None
    if archetype == "ALGEBRAIC_CLOSURE":
        return ADVISORY_TARGETS[1].target_id  # a claim about a value fixed by its inputs: advisory interval check, never a verified verdict
    if "boundary_threshold" in qs and archetype in ("FIXED_POINT", "PARAM_SWEEP"):
        return "FIXED_POINT_BOUNDARY"  # the equilibrium family is parametrised by its state, so it seals as a sweep
    if archetype == "FIXED_POINT":
        return "FIXED_POINT_STABILITY" if "exists_domain" in qs else None
    if archetype == "ODE_PDE":
        if searched_params > 0:
            return "ODE_PARAM_THRESHOLD"
        return "ODE_TRAJECTORY_CLAIM"
    if archetype == "PARAM_SWEEP":
        if has_global_extremum or any(op in GLOBAL_FUNCTIONAL_OPS for op in functional_ops):
            return "PARAM_SWEEP_GLOBAL_EXTREMUM"
        if "forall_domain" in qs:
            return "PARAM_SWEEP_UNIVERSAL"
        if "exists_domain" in qs:
            return "PARAM_SWEEP_EXISTENCE"
    return None


def nearest_target_for(class_id: str | None) -> str | None:
    spec = _UNSUPPORTED_BY_ID.get(str(class_id or ""))
    return spec.nearest_supported_target_id if spec else None


__all__ = [
    "ADVISORY_FUNCTIONAL_OPS", "ADVISORY_TARGETS", "AdvisoryTargetSpec", "ARCHETYPES", "CAPABILITY_CONTRACT_VERSION", "CapabilityManifest", "GLOBAL_FUNCTIONAL_OPS", "QUANTIFIER_MODES",
    "SUPPORTED_TARGETS", "SupportedTargetSpec", "TRAJECTORY_FUNCTIONAL_OPS", "UNSUPPORTED_CLASSES",
    "UNSUPPORTED_FUNCTIONAL_OPS", "UnsupportedClassSpec", "get_manifest", "infer_target_id", "manifest_to_public_dict",
    "nearest_target_for", "render_manifest_for_prompt",
]
