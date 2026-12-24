"""One deterministic preflight pipeline between a drafted directive and `INIT_LOCK` (Layer 5, zero LLM, no network).

The same function is called by the lock pipeline (`lifecycle._validate_draft`, the revision check and the structured
`task_spec_raw` hand-off) and by the web Planner before it may call a directive "ready", so a draft the Planner accepts is a draft
the engine accepts. It only *reuses* the existing gate functions (nothing here relaxes a gate) and owns the contract object that
both sides read (`get_engine_contract`).

Stages: S0 unit/box/case/length, S1 symbol closure, S2 SI consistency (all inside `draft_to_task_spec`), S3 operator allow-list,
S4 reserved-symbol rename, S5 closed-box well-posedness, S6 self-infeasibility (planner only, wall-clock bounded), S7 divisor
floor, S8 unsupported-class advisory, S9 numeric / bound / placeholder fidelity against the drafted directive text, S10 round-trip
digest. S5 also refuses a hard constraint that depends on no design variable.
"""
from __future__ import annotations

import concurrent.futures
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict

from ..composition.engine_contract_build import build_engine_contract
from ..control.capability_preflight import blocking_findings, divisor_floor_findings, ranked_hints
from ..schemas.engine_contract import EngineContract, CLAIM_SYMBOL_MAX
from ..schemas.errors import ConfigError
from .design_dependence import describe_constraint, independent_constraints
from .lock import check_numeric_fidelity, draft_to_task_spec, placeholder_constants
from .lock_domain import check_domain_wellposedness, constraint_evidence, domain_diagnostic, rename_identifiers, \
    rename_reserved_symbols, shorten_long_symbols, \
    repair_auxiliary_bounds

__all__ = ["get_engine_contract", "Finding", "PreflightReport", "PreflightRun", "run_engine_preflight", "engine_preflight",
           "S6_HTTP_BUDGET_MS", "unsupported_cues", "format_blocking"]

#: wall-clock ceiling for the planner-side self-infeasibility proof (S6): an HTTP request must not hang on a hard nonlinear Z3
#: instance. `lifecycle.start_run` / cycle 0 keep the engine's own full prover budget.
S6_HTTP_BUDGET_MS = 6000

AutoFix = Literal["NONE", "RENAME", "TRIM_BOUND", "NORMALISE_UNIT", "REGEN_LLM", "ASK_USER"]


def get_engine_contract() -> EngineContract:
    """The single engine contract (cached). Re-exported here so Layer-5 consumers never import `composition` directly."""
    return build_engine_contract()


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    code: str
    severity: Literal["BLOCK", "WARN"]
    stage: str
    offenders: tuple[str, ...] = ()
    message: str
    auto_fix: AutoFix = "NONE"
    question: str | None = None
    detail: str = ""        # the full, un-clipped diagnostic the engine's own repair prompt uses


class PreflightReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ok: bool
    findings: tuple[Finding, ...] = ()
    repaired: tuple[str, ...] = ()
    task_spec_digest: str | None = None
    contract_digest: str = ""


@dataclass
class PreflightRun:
    report: PreflightReport
    draft: Any
    task: Any = None
    findings: list[Finding] = field(default_factory=list)
    shortened: dict[str, str] = field(default_factory=dict)     # identifiers abbreviated, old -> new
    renamed: dict[str, str] = field(default_factory=dict)       # reserved identifiers renamed, old -> new

    @property
    def blocks(self) -> list[Finding]:
        return [f for f in self.report.findings if f.severity == "BLOCK"]


def _clip(text: str, n: int = 220) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= n else t[: n - 1] + "\u2026"


def format_blocking(findings: list[Finding]) -> str:
    """The engine-style one-string diagnostic (code first) handed back to the translator for a bounded repair."""
    first = findings[0]
    return first.detail or f"{first.code}: {first.message}"


# ------------------------------------------------------------------------------------------------- S8 unsupported classes
#: classes whose cue phrases name a *structure of the problem* (a field, a recurrence, a dataset, a special function); the
#: remaining classes describe verifier claim shapes (functionals, expectations) and generic words such as "period" or "mean" are
#: legitimate design vocabulary, so they never raise a planner-side clarification
_CUE_CLASSES = frozenset({"SPATIAL_PDE_FEM", "DISCRETE_RECURRENCE_MAP", "EXTERNAL_DATASET_REQUIRED",
                          "UNSUPPORTED_SPECIAL_FUNCTIONS"})
_GENERIC_CUES = frozenset({"file", "fit", "lap", "ddx", "min", "final", "mean", "web lookups", "grid pdes"})


def unsupported_cues(contract: EngineContract) -> dict[str, tuple[str, ...]]:
    """Cue phrases per unsupported class, derived from the capability manifest's own title/example text (never hand-written)."""
    out: dict[str, tuple[str, ...]] = {}
    for u in contract.unsupported_classes:
        if u.class_id not in _CUE_CLASSES:
            continue
        cues: list[str] = []
        for chunk in re.split(r"[,;/]|\bor\b|\band\b|\(|\)", f"{u.title}, {u.example}".lower()):
            c = re.sub(r"^(?:a|an|the)\s+", "", " ".join(chunk.split()).strip(" .'\""))
            if c in _GENERIC_CUES:
                continue
            if len(c) >= 3 and re.fullmatch(r"[a-z0-9][a-z0-9 \-]*", c) and len(c.split()) <= 3:
                cues.append(c)
        cues += [w.lower() for w in re.findall(r"\b[A-Z]{3,}\b", u.title)]   # acronyms of the manifest title (PDE, CFD, FEM)
        out[u.class_id] = tuple(dict.fromkeys(cues))
    return out


def _matches(cue: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(cue) + r"s?(?![a-z0-9])", text) is not None


# ------------------------------------------------------------------------------------------------------------- helpers
def _expressions(draft: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for x in (*draft.objectives, *draft.constraints):
        for attr in ("definition_expr", "rhs_expr"):
            v = getattr(x, attr, None)
            if v:
                out.append((str(getattr(x, "objective_id", None) or getattr(x, "constraint_id", "")), str(v)))
    for g in getattr(draft, "governing_equations", ()) or ():
        out += [(str(g.equation_id), str(g.lhs_expr)), (str(g.equation_id), str(g.rhs_expr))]
    return out


def _normalise_units(draft: Any) -> tuple[Any, list[str]]:
    """Deterministic spelling fix: the micro sign (`\u00b5`, `\u03bc`) is not part of the unit grammar (`u`)."""
    data = draft.model_dump(mode="json")
    notes: list[str] = []

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            res = {}
            for k, v in node.items():
                if k == "unit_expr" and isinstance(v, str) and ("\u00b5" in v or "\u03bc" in v):
                    nv = v.replace("\u00b5", "u").replace("\u03bc", "u")
                    notes.append(f"unit {v} -> {nv}")
                    res[k] = nv
                else:
                    res[k] = walk(v)
            return res
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    new = walk(data)
    return (type(draft).model_validate(new), notes) if notes else (draft, notes)


def _s6_infeasibility(task: Any, budget_ms: int) -> list[str] | None:
    """Z3/interval proof over the TaskSpec alone, wall-clock bounded. None = undecided within the budget (a WARN, never a block)."""
    def work() -> list[str]:
        from ..consistency.infeasibility import prove_infeasibility
        cert = prove_infeasibility(None, task, z3_timeout_ms=min(4000, budget_ms), max_boxes=4000)
        if cert is None:
            return []
        mus = ", ".join(sorted(lb.split(":", 1)[-1] for lb in cert.mus))[:200]
        evidence = constraint_evidence(task)
        return [mus, "; ".join(evidence)]
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="s6")
    try:
        fut = pool.submit(work)
        try:
            res = fut.result(timeout=budget_ms / 1000.0)
        except concurrent.futures.TimeoutError:
            return None
        except Exception:  # noqa: BLE001 - an unavailable / failing prover must never block planning (the run re-checks)
            return []
        return res
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------------------------------------------- main
def run_engine_preflight(draft: Any, directive_text: str, contract: EngineContract | None = None, *,
                         profile: str = "STANDARD", epistemic_scope: str = "STANDARD_PHYSICS",
                         shbt_pack_blake3: str | None = None, user_goal: str | None = None,
                         last_user_text: str | None = None, auto_repair: bool = True, include_domain: bool = True, auto_trim: bool = False,
                         infeasibility_ms: int | None = None, delegated: bool = False, placeholders: bool = True,
                         revision_base: Mapping[str, Any] | None = None) -> PreflightRun:
    """Run S0-S10 on a `TaskSpecDraft` against the drafted `directive_text` (S9 compares the draft to THIS text, never to the user's
    original open-ended message). Returns the findings, the (possibly deterministically repaired) draft and the built TaskSpec."""
    contract = contract or get_engine_contract()
    findings: list[Finding] = []
    repaired: list[str] = []
    shortened: dict[str, str] = {}
    renamed: dict[str, str] = {}

    def add(code: str, severity: str, stage: str, message: str, *, offenders: tuple[str, ...] = (), fix: AutoFix = "NONE",
            question: str | None = None, detail: str = "") -> None:
        findings.append(Finding(code=code, severity=severity, stage=stage, offenders=tuple(str(o) for o in offenders)[:6],
                                message=_clip(message), auto_fix=fix, question=question, detail=detail or message))

    # S4 (first, so every later stage sees the renamed identifiers) and the unit-spelling normaliser
    if auto_repair:
        draft, renamed = rename_reserved_symbols(draft)
        if renamed:
            repaired.append("renamed reserved identifiers " + ", ".join(f"{a} -> {b}" for a, b in sorted(renamed.items())))
        draft, unit_notes = _normalise_units(draft)
        repaired.extend(unit_notes)
        draft, shortened = shorten_long_symbols(draft, CLAIM_SYMBOL_MAX, stated=user_goal or "")
        if shortened:
            directive_text = rename_identifiers(directive_text, shortened)
            repaired.append("shortened identifiers the verifier cannot read: "
                            + ", ".join(f"{a} -> {b}" for a, b in sorted(shortened.items())))

    # S0-S2
    task: Any = None
    try:
        task = draft_to_task_spec(draft, directive_text, physics_profile=profile, epistemic_scope=epistemic_scope,
                                  shbt_pack_blake3=shbt_pack_blake3)
    except ConfigError as exc:
        stage = "S1" if "UNDEFINED_SYMBOL" in exc.code else ("S2" if "DIMENSION" in exc.code or "UNIT" in exc.code else "S0")
        undefined: tuple[str, ...] = ()
        if stage == "S1":   # "... (constraint c rhs_expr: zeta, mu_x). Declare each of ..." names the offenders after the last colon
            listed = re.findall(r":\s*([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s*\)", exc.message)
            undefined = tuple(n.strip() for n in re.split(r",", listed[-1]))[:4] if listed else ()
        ask = None
        if stage == "S1":
            ask = ("What is the physical meaning and value (with an SI unit) of "
                   + (", ".join(undefined[:2]) or "the undefined quantity") + "?")
        add(exc.code, "BLOCK", stage, f"{exc.code}: {exc.message}", offenders=undefined, fix="REGEN_LLM",
            question=ask, detail=f"{exc.code}: {exc.message}")
    except ValueError as exc:
        add("TASK_INVALID", "BLOCK", "S0", str(exc)[:300], fix="REGEN_LLM", detail=str(exc)[:300])

    if task is not None:
        # S3 operator allow-list (objective/constraint definitions, constraint rhs, governing equations)
        found = [f for _, e in _expressions(draft) for f in blocking_findings(e)]
        if found:
            hints = " | ".join(ranked_hints(found))
            add("LOCK_UNSUPPORTED_OPERATOR", "BLOCK", "S3",
                "LOCK_UNSUPPORTED_OPERATOR: " + hints + " Allowed functions: " + ", ".join(contract.functions),
                offenders=tuple(sorted({f.code for f in found})), fix="REGEN_LLM",
                detail="LOCK_UNSUPPORTED_OPERATOR: " + hints)
        # S9 fidelity against the drafted directive text
        lost = check_numeric_fidelity(draft, directive_text)
        if lost:
            add("LOCK_NUMERIC_FIDELITY", "BLOCK", "S9",
                "LOCK_NUMERIC_FIDELITY: numbers of the directive missing or changed in the draft: " + "; ".join(lost),
                offenders=tuple(lost), fix="REGEN_LLM",
                detail=("LOCK_NUMERIC_FIDELITY: these numbers from the goal are missing or changed in the lock: "
                        + "; ".join(lost) + ". Copy every number of the goal exactly (convert only by the unit's "
                        "scale); do not round, rewrite fractions or invent values."))
        ph = placeholder_constants(draft, directive_text) if placeholders else []
        if ph:
            add("LOCK_PLACEHOLDER_CONSTANT", "BLOCK", "S9",
                "LOCK_PLACEHOLDER_CONSTANT: constants locked as the placeholder 1 but the directive states no such value: "
                + "; ".join(ph), offenders=tuple(ph), fix="REGEN_LLM",
                detail=("LOCK_PLACEHOLDER_CONSTANT: these constants were locked as the placeholder 1 but the goal states no "
                        "such value: " + "; ".join(ph) + ". Use the numeric value the goal states for each constant; never "
                        "invent a value or default to 1."))
        # S5 every hard limit must act on the design: one computed from constants alone is vacuous, never enforced
        vacuous = independent_constraints(draft)
        if vacuous:
            names = "; ".join(describe_constraint(c) for c in vacuous[:4])
            msg = (f"CONSTRAINT_INDEPENDENT_OF_DESIGN: hard constraint(s) {names} depend on no design variable, so no design "
                   "choice can satisfy or violate them")
            add("CONSTRAINT_INDEPENDENT_OF_DESIGN", "BLOCK", "S5", msg,
                offenders=tuple(c.constraint_id for c in vacuous), fix="REGEN_LLM",
                question=(f"The limit {_clip(names, 160)} applies to a fixed value, so no design choice affects it. "
                          "Which quantity computed from the design variables should it limit?"),
                detail=(msg + ". Apply each limit to a quantity that is computed from the design variables (define that "
                        "quantity by a governing equation or definition_expr), or delete a limit you invented yourself. "
                        "Never restate a fixed constant as the limited quantity."))
        # S5 closed-box well-posedness (always, not only for delegated requests)
        if include_domain:
            goal_for_domain = directive_text if user_goal is None else user_goal
            report = check_domain_wellposedness(draft, goal_for_domain)
            if report.issues:
                fixed, notes = repair_auxiliary_bounds(draft, goal_for_domain) if (auto_trim and auto_repair) else (draft, [])
                clean = fixed is not draft and not check_domain_wellposedness(fixed, goal_for_domain).issues
                if clean:
                    draft = fixed
                    repaired.extend(n.split(" (")[0] for n in notes)
                    try:
                        task = draft_to_task_spec(draft, directive_text, physics_profile=profile,
                                                  epistemic_scope=epistemic_scope, shbt_pack_blake3=shbt_pack_blake3)
                    except (ConfigError, ValueError):
                        pass
                else:
                    diag = domain_diagnostic(draft, goal_for_domain, report)
                    stated_hit = bool(report.residual)
                    add("LOCK_DOMAIN_PREFLIGHT", "BLOCK", "S5", diag,
                        offenders=tuple(sorted({n for i in report.issues for n, _s in i.endpoints})),
                        fix="ASK_USER" if stated_hit else "REGEN_LLM",
                        question=("A bound you stated makes the design box singular (" + _clip(report.residual[0].detail, 120)
                                  + "). May I move that bound inward?") if stated_hit else None, detail=diag)
            elif report.residual:
                add("LOCK_DOMAIN_RESIDUAL", "WARN", "S5", "; ".join(f"{i.kind} in {i.where}: {i.detail}" for i in report.residual[:2]))
        # S6 self-infeasibility: planner only (bounded wall clock); the engine proves again with its own full budget
        if infeasibility_ms is not None and not any(f.severity == "BLOCK" for f in findings):
            res = _s6_infeasibility(task, min(int(infeasibility_ms), S6_HTTP_BUDGET_MS))
            if res is None:
                add("INFEASIBILITY_UNDECIDED", "WARN", "S6", "self-infeasibility proof not decided within the HTTP time budget; "
                    "the engine re-checks with its full prover budget")
            elif res:
                mus, ev = res
                msg = (f"INFEASIBLE_AS_DRAFTED: constraints {mus} cannot all hold anywhere in the declared design box"
                       + (f" (evaluated: {ev})" if ev else ""))
                full = (msg + ". Re-derive the numbers: evaluate your own formulas at the box corners with your chosen constants, "
                        "make sure at least one design satisfies EVERY constraint with >= 25% margin, loosen the threshold the "
                        "box cannot reach (or widen the box), and check each assumed constant against its real-world order of "
                        "magnitude")
                add("INFEASIBLE_AS_DRAFTED", "BLOCK", "S6", msg, offenders=tuple(m.strip() for m in mus.split(",")),
                    fix="REGEN_LLM" if delegated else "ASK_USER",
                    question=None if delegated else (f"Constraints {mus} cannot all hold inside the stated design box"
                                                     + (f" ({_clip(ev, 140)})" if ev else "")
                                                     + ". Which one should give way, or may the box change?"), detail=full)
        # S7 divisor floor (advisory: the floor is part of the frozen verifier)
        try:
            defs = {str(getattr(o, "objective_id", None) or getattr(o, "constraint_id", "")): str(o.definition_expr)
                    for o in (*draft.objectives, *draft.constraints) if getattr(o, "definition_expr", None)}
            ranges = {d.name: (float(d.lo), float(d.hi)) for d in draft.design_variables}
            ranges.update({c.name: (float(c.value), float(c.value)) for c in draft.global_constants})
            for f in divisor_floor_findings(defs, ranges, floor=contract.divisor_floor)[:2]:
                add(f.code, "WARN", "S7", f.detail + " " + f.hint[:80])
        except Exception:  # noqa: BLE001 - advisory only
            pass
        # S10 round trip: the lock the engine seals from this draft is the lock this preflight built
        try:
            again = draft_to_task_spec(type(draft).model_validate(draft.model_dump(mode="json")), directive_text,
                                       physics_profile=profile, epistemic_scope=epistemic_scope,
                                       shbt_pack_blake3=shbt_pack_blake3)
            if again.task_lock_blake3 != task.task_lock_blake3:
                add("LOCK_ROUND_TRIP_DRIFT", "BLOCK", "S10", "the draft does not round-trip to the same TaskSpec digest",
                    fix="REGEN_LLM")
        except (ConfigError, ValueError):
            pass

    # S8 unsupported-class advisory: a cue the user's latest message names is a clarification; one only the draft names is a warning
    cues = unsupported_cues(contract)
    user_text = (last_user_text if last_user_text is not None else (user_goal or "")).lower()
    draft_text = (directive_text or "").lower()
    seen: set[str] = set()
    for u in contract.unsupported_classes:
        for cue in cues.get(u.class_id, ()):
            if u.class_id in seen:
                break
            in_user, in_draft = _matches(cue, user_text), _matches(cue, draft_text)
            if in_user or in_draft:
                seen.add(u.class_id)
                add("UNSUPPORTED_CLASS_" + u.class_id, "BLOCK" if in_user else "WARN", "S8",
                    f"the request mentions '{cue}' ({u.title}): Artifax certifies closed-form / lumped relations only",
                    offenders=(cue,), fix="ASK_USER" if in_user else "NONE",
                    question=(f"Your request mentions '{cue}' ({u.title}), which Artifax cannot certify. May I reduce it to a "
                              "lumped or closed-form model of the quantity of interest?") if in_user else None)

    blocking = [f for f in findings if f.severity == "BLOCK"]
    report = PreflightReport(ok=not blocking, findings=tuple(findings), repaired=tuple(repaired),
                             task_spec_digest=getattr(task, "task_lock_blake3", None) if not blocking else None,
                             contract_digest=contract.contract_digest)
    return PreflightRun(report=report, draft=draft, task=task, findings=findings, shortened=shortened, renamed=renamed)


def engine_preflight(draft: Any, directive_text: str, contract: EngineContract | None = None, **kw: Any) -> PreflightReport:
    return run_engine_preflight(draft, directive_text, contract, **kw).report
