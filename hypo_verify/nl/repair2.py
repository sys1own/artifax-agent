"""Typed, transactional, monotone repair (`nl/repair2.py`, layer 2).

Replaces raw-JSON blueprint patches (`PATCH_SCHEMA_INVALID`, `INVALID_VALUE_JSON`, `PATCH_TARGET_FORBIDDEN`, repeated
fingerprints) with:

* Tier 0: deterministic edits that spend zero LLM tokens and only ever resolve something unambiguous: a UNIQUE
  case/underscore alias, a prompt literal with ONE possible home, dangling / missing ledger bookkeeping, a bound the
  prompt itself states. Nothing is invented: no free variables, no hidden constants, no finite domain boxes.
* Tier 1: a closed algebra of typed edit operations (`DefineSymbol`, `SetDomain`, `RewriteEquation`,
  `AssignCoefficientUnit`, `BindFunctional`, `SelectArchetype`). The model fills one flat, wire-portable object; it is
  converted into a strict per-operation model whose targets are validated BEFORE anything is applied.
* Transactions: every edit set is applied to a copy, recompiled and scored. It is kept only if the severity vector
  strictly improves and the Claim Lock digest is unchanged; otherwise it is rolled back.
"""
from __future__ import annotations

from dataclasses import dataclass
import inspect
import json
import re
from typing import Any, Callable, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hypo_verify.nl import CompileResult, compile_blueprint
from hypo_verify.nl.contracts import (
    DiagnosticItem,
    IntentBlueprint,
    IntentFunctional,
    _check_symbol_name,
    _Wire,
    blueprint_from_wire,
    to_portable_wire_schema,
)
from hypo_verify.nl.core_schema import operator_aliases, rename_quantities
from hypo_verify.nl.fidelity import compute_claim_lock
from hypo_verify.nl.functional_spec import POINT_OPS, check_functional, parse_horizon
from hypo_verify.nl.literal_locus import candidate_bindings
from hypo_verify.nl.repair import compute_diagnostic_fingerprint

# ------------------------------------------------------------------ severity

_PASS_REMAINING = {"": 0, "lowering": 1, "fidelity": 2, "structure": 3, "schema": 4, "internal": 4}
_CLASS_WEIGHT: dict[str, int] = {
    **{c: 5 for c in ("E_PREDICATE_DRIFT", "E_UNGROUNDED_CLAIM", "E_GAMED_CLAIM_DEMOTION", "E_NUMERIC_LITERAL_LOST",
                      "E_CLAIM_UNIT_MISMATCH", "E_DROPPED_REGIME_BRANCH", "E_TEMPORAL_SCOPE_UNBOUND")},
    **{c: 3 for c in ("E_DIMENSIONAL_MISMATCH", "E_UNIT_INCOHERENT", "E_UNIT_UNKNOWN", "E_AFFINE_UNIT_CALCULUS",
                      "E_UNDERDETERMINED_SYSTEM", "E_OVERDETERMINED_SYSTEM", "E_ALGEBRAIC_LOOP", "E_CONSERVATION_MISMATCH",
                      "E_REGIME_GAP", "E_REGIME_OVERLAP")},
    **{c: 2 for c in ("E_PARSE_SYNTAX", "E_UNSUPPORTED_SYNTAX", "E_UNSUPPORTED_FUNCTIONAL", "E_UNSUPPORTED_ARCHETYPE",
                      "E_INVALID_FUNCTIONAL_WINDOW", "E_INVALID_FUNCTIONAL_SPEC",
                      "E_SCHEMA", "E_STATE_FAMILY_BUDGET", "E_RESERVED_IDENTIFIER", "E_AMBIGUOUS_LOG_BASE")},
    **{c: 1 for c in ("E_DANGLING_REFERENCE", "E_CONTRACT_VIOLATION", "E_UNDEFINED_SYMBOL", "E_DOMAIN_UNBOUND",
                      "E_ALIAS_COLLISION")},
}


class Severity(NamedTuple):
    """Lexicographic: compile stages still to clear, blocking diagnostics, weighted class sum, repeat penalty."""

    stages_left: int
    blocking: int
    weighted: int
    repeat: int


def severity(cres: CompileResult, *, seen_fingerprints: frozenset[str] = frozenset()) -> Severity:
    """`Z(V)`. The compile pipeline is staged, so clearing a whole stage is progress even when the next stage reports
    more diagnostics than the one before it; within a stage only fewer / lighter diagnostics count."""
    if cres.ok:
        return Severity(0, 0, 0, 0)
    diags = cres.diagnostics
    fp = compute_diagnostic_fingerprint(diags)
    return Severity(_PASS_REMAINING.get(cres.failed_pass, 2), len(diags),
                    sum(_CLASS_WEIGHT.get(d.error_code, 2) for d in diags), 1 if fp in seen_fingerprints else 0)


# ------------------------------------------------------------------ typed edit algebra

class _Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rationale: str = ""


class DefineSymbol(_Edit):
    operation: Literal["DefineSymbol"] = "DefineSymbol"
    name: str
    unit: str
    role: Literal["state", "parameter", "constant", "independent", "auxiliary", "input_signal", "output_metric"]
    value_expr: str = ""
    domain_low: str = ""
    domain_high: str = ""
    description: str = ""


class SetDomain(_Edit):
    operation: Literal["SetDomain"] = "SetDomain"
    symbol: str
    domain_low: str = ""
    domain_high: str = ""


class RewriteEquation(_Edit):
    operation: Literal["RewriteEquation"] = "RewriteEquation"
    target_id: str
    new_lhs: str | None = None
    new_rhs: str | None = None
    new_guard: str | None = None


class AssignCoefficientUnit(_Edit):
    operation: Literal["AssignCoefficientUnit"] = "AssignCoefficientUnit"
    symbol: str
    unit: str


class BindFunctional(_Edit):
    operation: Literal["BindFunctional"] = "BindFunctional"
    functional_id: str
    op: Literal["max", "min", "final", "peak_abs", "period"] | None = None  # None: keep the functional's op (new: "max")
    target: str = ""
    window_low: str = ""
    window_high: str = ""


class SelectArchetype(_Edit):
    operation: Literal["SelectArchetype"] = "SelectArchetype"
    equation_id: str
    form: Literal["ode", "algebraic_explicit", "implicit_residual", "fixed_point_map", "discrete_recurrence",
                  "monte_carlo_estimand"]


TypedEdit = DefineSymbol | SetDomain | RewriteEquation | AssignCoefficientUnit | BindFunctional | SelectArchetype
_EDIT_MODELS: dict[str, type[_Edit]] = {m.model_fields["operation"].default: m for m in
                                        (DefineSymbol, SetDomain, RewriteEquation, AssignCoefficientUnit, BindFunctional,
                                         SelectArchetype)}


class EditWire(_Wire):
    """Flat, union-free wire object (portable to every provider); converted into a strict `TypedEdit`."""

    operation: Literal["DefineSymbol", "SetDomain", "RewriteEquation", "AssignCoefficientUnit", "BindFunctional",
                       "SelectArchetype"]
    target_id: str = Field(..., description="Symbol name / equation id / functional id the operation acts on")
    unit: str = Field(..., description="DefineSymbol / AssignCoefficientUnit: the unit, else ''")
    role: str = Field(..., description="DefineSymbol: blueprint role (state, parameter, constant, independent, "
                                       "auxiliary, input_signal, output_metric), else ''")
    value_expr: str = Field(..., description="DefineSymbol: numeric value, else ''")
    domain_low: str = Field(..., description="DefineSymbol / SetDomain, else ''")
    domain_high: str = Field(..., description="DefineSymbol / SetDomain, else ''")
    new_lhs: str = Field(..., description="RewriteEquation: replacement left-hand side, '' to keep")
    new_rhs: str = Field(..., description="RewriteEquation: replacement right-hand side, '' to keep")
    new_guard: str = Field(..., description="RewriteEquation: replacement regime guard, '' to keep")
    functional_op: str = Field(..., description="BindFunctional: max, min, final, peak_abs or period; '' keeps the current op")
    functional_target: str = Field(..., description="BindFunctional: the symbol it reduces, else ''")
    window_low: str = Field(..., description="BindFunctional: window_low ('' keeps it, 'none' clears the window)")
    window_high: str = Field(..., description="BindFunctional: window_high ('' keeps it, 'none' clears the window)")
    form: str = Field(..., description="SelectArchetype: equation form to set, else ''")
    rationale: str


class EditScript(_Wire):
    schema_version: Literal["invar.edit_script.v1"]
    edits: list[EditWire]
    residual_clarification: list[str]


def edit_script_wire_schema() -> dict[str, Any]:
    return to_portable_wire_schema(EditScript)


class EditRejected(ValueError):
    """An edit failed target / soundness validation (nothing was applied)."""


_WINDOW_CLEAR = "none"


def _functional_is_malformed(bp: IntentBlueprint, cur: dict[str, Any]) -> bool:
    """True when the functional, as it stands, fails the spec check (its window / op may then be repaired)."""
    try:
        fn = IntentFunctional.model_validate(cur)
    except ValidationError:
        return True
    return check_functional(fn, parse_horizon(bp.horizon_low, bp.horizon_high), bp.independent_var) is not None


def to_typed_edit(w: EditWire) -> TypedEdit:
    try:
        op = w.operation
        r = w.rationale
        if op == "DefineSymbol":
            return DefineSymbol(name=w.target_id, unit=w.unit, role=w.role, value_expr=w.value_expr,
                                domain_low=w.domain_low, domain_high=w.domain_high, rationale=r)  # type: ignore[arg-type]
        if op == "SetDomain":
            return SetDomain(symbol=w.target_id, domain_low=w.domain_low, domain_high=w.domain_high, rationale=r)
        if op == "RewriteEquation":
            return RewriteEquation(target_id=w.target_id, new_lhs=w.new_lhs or None, new_rhs=w.new_rhs or None,
                                   new_guard=w.new_guard or None, rationale=r)
        if op == "AssignCoefficientUnit":
            return AssignCoefficientUnit(symbol=w.target_id, unit=w.unit, rationale=r)
        if op == "BindFunctional":
            return BindFunctional(functional_id=w.target_id, op=w.functional_op or None,  # type: ignore[arg-type]
                                  target=w.functional_target, window_low=w.window_low, window_high=w.window_high, rationale=r)
        return SelectArchetype(equation_id=w.target_id, form=w.form, rationale=r)  # type: ignore[arg-type]
    except ValidationError as exc:
        raise EditRejected(f"{w.operation} is malformed: {exc.errors()[0]['msg']}") from exc


def _word_sub(text: str, before: str, after: str) -> str:
    return re.sub(rf"(?<![A-Za-z0-9_.\\]){re.escape(before)}(?![A-Za-z0-9_])", after, text)


def _is_unknown_unit(u: str) -> bool:
    return u.strip().lower() in ("unknown", "?", "tbd", "")


def apply_edits(bp: IntentBlueprint, edits: list[TypedEdit], *, locked_equation_ids: frozenset[str] = frozenset(),
                prompt: str = "") -> IntentBlueprint:
    """Validate every target, then apply. Raises `EditRejected` (blueprint untouched) or returns the new blueprint."""
    data = bp.model_dump(mode="json")
    sym = {s["name"]: s for s in data["symbols"]}
    eqs = {e["id"]: e for e in data["equations"]}
    fns = {f["id"]: f for f in data["functionals"]}
    ledger_ids = {a["id"] for a in data["assumptions_ledger"]}

    def note(ref: str, text: str, why: str) -> None:
        base, n = f"asm_{ref}", 2
        aid = base
        while aid in ledger_ids:
            aid, n = f"{base}_{n}", n + 1
        ledger_ids.add(aid)
        data["assumptions_ledger"].append(dict(id=aid, symbol_or_eq_ref=ref, assumption_text=text, justification=why))

    for e in edits:
        if isinstance(e, DefineSymbol):
            try:
                _check_symbol_name(e.name)
            except ValueError as exc:
                raise EditRejected(f"DefineSymbol: {exc}") from exc
            if e.name in fns:
                raise EditRejected(f"DefineSymbol: {e.name!r} collides with a functional")
            if e.name in sym:  # fill-only: a declared symbol is never silently redefined
                cur = sym[e.name]
                changed = False
                for key, val in (("value_expr", e.value_expr), ("domain_low", e.domain_low), ("domain_high", e.domain_high)):
                    if val.strip() and not cur[key].strip():
                        cur[key], changed = val.strip(), True
                if _is_unknown_unit(cur["unit"]) and not _is_unknown_unit(e.unit):
                    cur["unit"], changed = e.unit.strip(), True
                if not changed:
                    raise EditRejected(f"DefineSymbol: {e.name!r} already declared and nothing empty to fill")
            else:
                if not e.unit.strip():
                    raise EditRejected(f"DefineSymbol: {e.name!r} needs a unit")
                new = dict(name=e.name, role=e.role, unit=e.unit.strip(), value_expr=e.value_expr.strip(),
                           domain_low=e.domain_low.strip(), domain_high=e.domain_high.strip(), positivity="unspecified",
                           discrete_values=[], provenance="assumed_default", description=e.description or e.name)
                data["symbols"].append(new)
                sym[e.name] = new
                note(e.name, f"{e.name} was declared by typed repair (not by the original model output).",
                     e.rationale or "typed repair DefineSymbol")
        elif isinstance(e, SetDomain):
            if e.symbol not in sym:
                raise EditRejected(f"SetDomain: unknown symbol {e.symbol!r}")
            cur = sym[e.symbol]
            for key, val in (("domain_low", e.domain_low), ("domain_high", e.domain_high)):
                if not val.strip():
                    continue
                if cur[key].strip() and cur[key].strip() != val.strip():
                    raise EditRejected(f"SetDomain: {e.symbol}.{key} is already {cur[key]!r}; stated bounds are never changed")
                if not cur[key].strip():
                    cur[key] = val.strip()
                    if val.strip() not in prompt:
                        note(e.symbol, f"{e.symbol}.{key} = {val.strip()} was chosen by typed repair; the prompt does not state it.",
                             e.rationale or "search box completed by repair; existence can be certified inside the box only")
        elif isinstance(e, RewriteEquation):
            if e.target_id not in eqs:
                raise EditRejected(f"RewriteEquation: unknown equation {e.target_id!r}")
            if e.target_id in locked_equation_ids:
                raise EditRejected(f"RewriteEquation: {e.target_id!r} is a locked vault/upload equation")
            if e.new_lhs is None and e.new_rhs is None and e.new_guard is None:
                raise EditRejected("RewriteEquation: no replacement given")
            if e.new_lhs is not None:
                eqs[e.target_id]["lhs"] = e.new_lhs.strip()
            if e.new_rhs is not None:
                eqs[e.target_id]["rhs"] = e.new_rhs.strip()
            if e.new_guard is not None:
                eqs[e.target_id]["regime_condition"] = e.new_guard.strip()
        elif isinstance(e, AssignCoefficientUnit):
            if e.symbol not in sym:
                raise EditRejected(f"AssignCoefficientUnit: unknown symbol {e.symbol!r}")
            if not _is_unknown_unit(sym[e.symbol]["unit"]) or sym[e.symbol]["unit"].strip() == "":
                raise EditRejected(f"AssignCoefficientUnit: {e.symbol!r} has a declared unit {sym[e.symbol]['unit']!r}; "
                                   "only unit 'unknown' empirical coefficients may be assigned")
            if _is_unknown_unit(e.unit):
                raise EditRejected("AssignCoefficientUnit: a concrete unit is required")
            sym[e.symbol]["unit"] = e.unit.strip()
            note(e.symbol, f"InferredCoefficientUnit: {e.symbol} was assigned unit {e.unit.strip()} by typed repair.",
                 e.rationale or "empirical coefficient without a stated unit")
        elif isinstance(e, BindFunctional):
            if e.functional_id in fns:
                cur = fns[e.functional_id]
                changed = False
                # A window that the compiler already rejected as malformed may be replaced or cleared; a well-formed
                # window is a stated bound and is never changed.
                malformed = _functional_is_malformed(bp, cur)
                if e.op is not None and e.op != cur["op"]:
                    if not malformed:
                        raise EditRejected(f"BindFunctional: {e.functional_id}.op is already {cur['op']!r} and its spec is valid")
                    cur["op"], changed = e.op, True
                wipe = _WINDOW_CLEAR in (e.window_low.strip().lower(), e.window_high.strip().lower())
                if wipe or (e.op in POINT_OPS and not e.window_low.strip() and not e.window_high.strip() and malformed):
                    if (cur["window_low"] or cur["window_high"]) and not malformed:
                        raise EditRejected(f"BindFunctional: {e.functional_id}'s window is valid; it is not cleared")
                    if cur["window_low"] or cur["window_high"]:
                        cur["window_low"], cur["window_high"], changed = "", "", True
                else:
                    for key, val in (("window_low", e.window_low), ("window_high", e.window_high)):
                        if val.strip() and not cur[key].strip():
                            cur[key], changed = val.strip(), True
                        elif val.strip() and cur[key].strip() != val.strip():
                            if not malformed:
                                raise EditRejected(f"BindFunctional: {e.functional_id}.{key} is already {cur[key]!r}")
                            cur[key], changed = val.strip(), True
                if e.target.strip() and e.target.strip() != cur["target"]:
                    if e.target.strip() not in sym:
                        raise EditRejected(f"BindFunctional: unknown target {e.target!r}")
                    cur["target"], changed = e.target.strip(), True
                if not changed:
                    raise EditRejected(f"BindFunctional: {e.functional_id!r} already bound; nothing to change")
            else:
                if e.target.strip() not in sym or e.functional_id in sym:
                    raise EditRejected(f"BindFunctional: cannot create {e.functional_id!r} over {e.target!r}")
                new_f = dict(id=e.functional_id, op=e.op or "max", target=e.target.strip(), window_low=e.window_low.strip(),
                             window_high=e.window_high.strip())
                data["functionals"].append(new_f)
                fns[e.functional_id] = new_f
        elif isinstance(e, SelectArchetype):
            if e.equation_id not in eqs:
                raise EditRejected(f"SelectArchetype: unknown equation {e.equation_id!r}")
            if e.equation_id in locked_equation_ids:
                raise EditRejected(f"SelectArchetype: {e.equation_id!r} is a locked vault/upload equation")
            eqs[e.equation_id]["form"] = e.form
    try:
        return blueprint_from_wire(data, mode="research")
    except (ValidationError, ValueError) as exc:
        raise EditRejected(f"edits produce an invalid invar.intent.v1 blueprint: {str(exc).splitlines()[0]}") from exc


# ------------------------------------------------------------------ Tier 0

_UNDEF_RE = re.compile(r"Undefined symbol\s+'([A-Za-z][A-Za-z0-9_]*)'")
_BRACKET_RE = re.compile(r"(?P<sym>[A-Za-z][A-Za-z0-9_]*)\s*(?:\\in|∈|in|from)\s*\[\s*(?P<lo>[+\-]?[\d.]+(?:[eE][+\-]?\d+)?)\s*,\s*(?P<hi>[+\-]?[\d.]+(?:[eE][+\-]?\d+)?)\s*\]")


def _key(name: str) -> str:
    return re.sub(r"[_\s]", "", name).lower()


def tier0_edits(bp: IntentBlueprint, diagnostics: tuple[DiagnosticItem, ...], prompt: str,
                locked_equation_ids: frozenset[str] = frozenset()) -> tuple[list[TypedEdit], list[str], list[Callable[[dict], None]]]:
    """Deterministic, zero-token edits. Returns (typed edits, notes, ledger-only mutators)."""
    edits: list[TypedEdit] = []
    notes: list[str] = []
    ledger_ops: list[Callable[[dict], None]] = []
    declared = {s.name for s in bp.symbols} | {f.id for f in bp.functionals}
    if bp.independent_var:
        declared.add(bp.independent_var)
    by_key: dict[str, list[str]] = {}
    for n in declared:
        by_key.setdefault(_key(n), []).append(n)
    eq_by_id = {e.id: e for e in bp.equations}
    taken: set[tuple[str, str]] = set()

    for d in diagnostics:
        if d.error_code == "E_UNDEFINED_SYMBOL" and d.offending_collection == "equations" and d.offending_id in eq_by_id \
                and d.offending_id not in locked_equation_ids:
            m = _UNDEF_RE.search(d.math_explanation)
            if not m:
                continue
            bad = m.group(1)
            cands = by_key.get(_key(bad), [])
            if len(cands) == 1 and cands[0] != bad:  # unique alias only; a typo is never turned into a new free variable
                eq = eq_by_id[d.offending_id]
                key = (eq.id, bad)
                if key in taken:
                    continue
                taken.add(key)
                edits.append(RewriteEquation(
                    target_id=eq.id, new_lhs=_word_sub(eq.lhs, bad, cands[0]), new_rhs=_word_sub(eq.rhs, bad, cands[0]),
                    new_guard=_word_sub(eq.regime_condition, bad, cands[0]),
                    rationale=f"tier0: {bad!r} is the unique case/underscore alias of declared {cands[0]!r}"))
                notes.append(f"alias:{eq.id}:{bad}->{cands[0]}")
        elif d.error_code == "E_NUMERIC_LITERAL_LOST" and d.offending_collection == "root":
            lit = d.offending_id
            found = {(c.target, c.value) for m in re.finditer(rf"(?<![\d.]){re.escape(lit)}(?![\d.])", prompt)
                     for c in candidate_bindings(bp, prompt, m.start(), m.end())}
            owners = {t.rsplit(".", 1)[0] for t, _ in found}
            if len(owners) == 1:
                owner = next(iter(owners))
                col, oid = owner.split(":", 1)
                vals = {t.rsplit(".", 1)[1]: v for t, v in found}
                if col == "symbols" and "value_expr" in vals:
                    edits.append(DefineSymbol(name=oid, unit="", role="parameter", value_expr=vals["value_expr"],
                                              rationale=f"tier0: literal {lit} is stated once in the prompt for {oid}"))
                    notes.append(f"literal:{lit}->symbols:{oid}.value_expr")
                elif col == "symbols" and "domain_low" in vals:
                    edits.append(SetDomain(symbol=oid, domain_low=vals["domain_low"], domain_high=vals["domain_high"],
                                           rationale="tier0: bracketed interval stated in the prompt"))
                    notes.append(f"literal:{lit}->symbols:{oid}.domain")
                elif col == "functionals":
                    edits.append(BindFunctional(functional_id=oid, window_low=vals.get("window_low", ""),
                                                window_high=vals.get("window_high", ""),
                                                rationale="tier0: time window stated in the prompt"))
                    notes.append(f"literal:{lit}->functionals:{oid}.window_low/window_high")
        elif d.error_code == "E_UNDERDETERMINED_SYSTEM" and d.offending_collection == "symbols":
            # A "fixed" symbol with a range and no value is the searched input written under the other role: nothing could
            # fix its value. Whether the prompt states that range is still decided downstream (LLM_DOMAIN_DEFAULT).
            s = next((s for s in bp.symbols if s.name == d.offending_id), None)
            low, high = (s.domain_low.strip(), s.domain_high.strip()) if s else ("", "")
            if s and s.role == "constant" and not s.value_expr.strip() and low and high and low != high:
                ledger_ops.append(lambda data, name=s.name: next(
                    row for row in data["symbols"] if row["name"] == name).update(role="parameter"))
                notes.append(f"role:{s.name}:constant->parameter")
        elif d.error_code == "E_DOMAIN_UNBOUND" and d.offending_collection == "symbols":
            for m in _BRACKET_RE.finditer(prompt):  # only a bound the PROMPT states fills the missing side
                if m.group("sym") == d.offending_id:
                    edits.append(SetDomain(symbol=d.offending_id, domain_low=m.group("lo"), domain_high=m.group("hi"),
                                           rationale="tier0: interval stated in the prompt"))
                    notes.append(f"domain:{d.offending_id}=[{m.group('lo')},{m.group('hi')}]")
                    break
        elif d.error_code == "E_DANGLING_REFERENCE" and d.offending_collection == "assumptions_ledger":
            ledger_ops.append(lambda data, oid=d.offending_id: data.__setitem__(
                "assumptions_ledger", [a for a in data["assumptions_ledger"] if a["id"] != oid]))
            notes.append(f"ledger:drop_dangling:{d.offending_id}")
        elif d.error_code == "E_CONTRACT_VIOLATION" and d.offending_collection == "assumptions_ledger":
            ref = d.offending_id
            ledger_ops.append(lambda data, ref=ref: data["assumptions_ledger"].append(dict(
                id=f"asm_{ref}"[:64], symbol_or_eq_ref=ref,
                assumption_text=f"{ref} carries a non-user provenance; recorded deterministically.",
                justification="ledger entry synthesized by tier-0 repair")) if not any(
                    a["symbol_or_eq_ref"] == ref for a in data["assumptions_ledger"]) else None)
            notes.append(f"ledger:add:{ref}")
    return edits, notes, ledger_ops


def _apply_ledger_ops(bp: IntentBlueprint, ops: list[Callable[[dict], None]]) -> IntentBlueprint:
    if not ops:
        return bp
    data = bp.model_dump(mode="json")
    for op in ops:
        op(data)
    used: set[str] = set()
    for a in data["assumptions_ledger"]:  # keep ids unique
        base, n = a["id"], 2
        while a["id"] in used:
            a["id"], n = f"{base}_{n}", n + 1
        used.add(a["id"])
    return blueprint_from_wire(data, mode="research")


# ------------------------------------------------------------------ orchestrator

@dataclass(frozen=True)
class RepairAttempt:
    tier: Literal[0, 1]
    description: str
    outcome: str  # accepted | rolled_back:<why> | rejected:<why> | no_progress
    before: Severity | None = None
    after: Severity | None = None
    # The diagnostics of the model this attempt was asked to fix.
    diagnostics: tuple[DiagnosticItem, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"tier": self.tier, "description": self.description, "outcome": self.outcome,
                "before": list(self.before) if self.before else None, "after": list(self.after) if self.after else None,
                "diagnostics": [f"{d.error_code}@{d.offending_collection}:{d.offending_id}" for d in self.diagnostics[:8]]}


@dataclass(frozen=True)
class Repair2Result:
    blueprint: IntentBlueprint
    compile_result: CompileResult
    attempts: tuple[RepairAttempt, ...] = ()
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    halt_reason: str = ""
    clarification: tuple[str, ...] = ()
    recovery_steps: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.compile_result.ok


MAX_LLM_EDIT_ROUNDS = 2
MAX_TIER0_ROUNDS = 6
LLMCall = Callable[[str, list[dict[str, str]], dict[str, Any] | None], Any]


# ------------------------------------------------------------------ valid ids, target guard, context slice

_SLICE_LIMIT = 4000
_INDICATOR = "IND_"


def valid_id_inventory(bp: IntentBlueprint) -> dict[str, list[str]]:
    """Every name an edit operation may act on, exactly as the compiled model spells it (assembly mints equation ids such as
    `eq_<name>`, so the model that repairs cannot derive them from what Stage 2 wrote)."""
    return {
        "equations": [e.id for e in bp.equations],
        "symbols": [s.name for s in bp.symbols],
        "functionals": [f.id for f in bp.functionals],
        "estimands": [s.name[len(_INDICATOR):] for s in bp.symbols if s.name.startswith(_INDICATOR)],
    }


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _lhs_name(lhs: str) -> str:
    """`d(q)/dt` -> `q`, `y` -> `y`: the quantity an equation defines ('' for an implicit residual)."""
    m = re.match(r"^\s*d\(\s*([A-Za-z]\w*)\s*\)\s*/", lhs) or re.match(r"^\s*([A-Za-z]\w*)\s*(?:\[.*\])?\s*$", lhs)
    return m.group(1) if m else ""


def _equation_alias(bp: IntentBlueprint, target: str) -> str | None:
    """The one equation an unknown id unambiguously means: the omitted `eq_` prefix, a case/underscore variant, or the
    equation that defines the named quantity. None when zero or several equations qualify."""
    stem = target[3:] if target.lower().startswith("eq_") else target
    for wanted in (lambda e: _key(e.id) == _key(target) or _key(e.id) == _key(f"eq_{target}"),
                   lambda e: bool(_lhs_name(e.lhs)) and _key(_lhs_name(e.lhs)) == _key(stem)):
        found = [e.id for e in bp.equations if wanted(e)]
        if found:
            return found[0] if len(found) == 1 else None
    return None


_NAME_FIELDS = ("name", "symbol", "target", "target_id", "equation_id", "new_lhs", "new_rhs", "new_guard")


def _use_operator_aliases(bp: IntentBlueprint, edits: list[TypedEdit]) -> tuple[list[TypedEdit], list[str], list[str]]:
    """The model reads `d_2` in the prompt and may write `d2`, the second-derivative operator, which assembly renamed. Edits
    take the same alias, and a `DefineSymbol` that then only redeclares the quantity is dropped rather than failing the script."""
    declared = {s.name: s for s in bp.symbols}
    aliases = {name: alias for name, alias in operator_aliases().items() if alias in declared and name not in declared}
    out: list[TypedEdit] = []
    notes: list[str] = []
    dropped: list[str] = []
    for e in edits:
        changes = {f: rename_quantities(v, aliases) for f in _NAME_FIELDS if isinstance(v := getattr(e, f, None), str)}
        changes = {f: v for f, v in changes.items() if v != getattr(e, f)}
        if not changes:
            out.append(e)
            continue
        renamed = e.model_copy(update=changes)
        if isinstance(renamed, DefineSymbol) and "name" in changes:
            cur = declared[renamed.name]
            if not any(getattr(renamed, k).strip() and not getattr(cur, k).strip()
                       for k in ("value_expr", "domain_low", "domain_high")):
                dropped.append(f"DefineSymbol: {e.name!r} is the declared {renamed.name!r}")
                continue
        out.append(renamed)
        notes.extend(f"operator_alias:{getattr(e, f)}->{v}" for f, v in changes.items() if f in ("name", "symbol", "target"))
    return out, notes, dropped


def resolve_edit_targets(bp: IntentBlueprint, edits: list[TypedEdit]) -> tuple[list[TypedEdit], list[str], list[str]]:
    """Tier-0 pre-validation of a model-written edit script, before anything is applied.

    Returns (edits to apply, notes for unique alias mappings, reasons for dropped operations). An operation whose target does
    not exist is mapped only when exactly one existing id qualifies, otherwise dropped with the list of valid ids. Nothing is
    created, and claims are not addressable by any operation.
    """
    edits, notes, dropped = _use_operator_aliases(bp, edits)
    ids = valid_id_inventory(bp)
    eq_ids, symbols = set(ids["equations"]), {_key(n): [] for n in ids["symbols"]}
    for n in ids["symbols"]:
        symbols[_key(n)].append(n)
    declared = set(ids["symbols"])
    out: list[TypedEdit] = []
    for e in edits:
        field_name = ("target_id" if isinstance(e, RewriteEquation) else "equation_id" if isinstance(e, SelectArchetype)
                      else "symbol" if isinstance(e, (SetDomain, AssignCoefficientUnit)) else None)
        if field_name is None:  # DefineSymbol creates a name; BindFunctional may create a functional (both validated on apply)
            out.append(e)
            continue
        target = getattr(e, field_name)
        if field_name in ("target_id", "equation_id"):
            if target in eq_ids:
                out.append(e)
                continue
            alias, kind, valid = _equation_alias(bp, target), "equation", ids["equations"]
        else:
            if target in declared:
                out.append(e)
                continue
            cands = symbols.get(_key(target), [])
            alias, kind, valid = (cands[0] if len(cands) == 1 else None), "symbol", ids["symbols"]
        if alias is None:
            dropped.append(f"{e.operation}: unknown {kind} {target!r}; valid {kind} ids: {', '.join(valid[:24]) or 'none'}")
            continue
        out.append(e.model_copy(update={field_name: alias}))
        notes.append(f"target_alias:{target}->{alias}")
    return out, notes, dropped


def _slice_context(bp: IntentBlueprint, cres: CompileResult) -> str:
    """Compact model for the repair call. The id inventory comes first and is never cut; detail is dropped row by row."""
    names: set[str] = set()
    for d in cres.diagnostics:
        names.add(d.offending_id)
        names.update(re.findall(r"'([A-Za-z][A-Za-z0-9_]*)'", d.math_explanation))

    def relevant(e: Any) -> bool:
        return e.id in names or any(re.search(rf"\b{re.escape(n)}\b", f"{e.lhs} {e.rhs}") for n in names)

    ctx: dict[str, Any] = {"valid_ids": valid_id_inventory(bp), "equations": [], "functionals": [], "symbols": []}

    def size() -> int:
        return len(json.dumps(ctx, separators=(",", ":"), ensure_ascii=True))

    rows: list[tuple[str, dict[str, Any]]] = []
    ordered = sorted(bp.equations, key=lambda e: not relevant(e))  # the equations named by a diagnostic first
    rows += [("equations", dict(id=e.id, form=e.form, lhs=e.lhs, rhs=_clip(e.rhs, 240), guard=e.regime_condition))
             for e in ordered]
    rows += [("functionals", f.model_dump()) for f in bp.functionals]
    rows += [("symbols", dict(name=s.name, role=s.role, unit=s.unit, value=s.value_expr, low=s.domain_low, high=s.domain_high))
             for s in sorted(bp.symbols, key=lambda s: s.name not in names)]
    for section, row in rows:
        ctx[section].append(row)
        if size() > _SLICE_LIMIT:
            ctx[section].pop()
    return json.dumps(ctx, separators=(",", ":"), ensure_ascii=True)


async def repair_blueprint(
    bp: IntentBlueprint,
    cres: CompileResult,
    *,
    prompt: str,
    llm_call: LLMCall | None,
    load_prompt: Callable[[str], str],
    locked_symbols: frozenset[str] = frozenset(),
    locked_equation_ids: frozenset[str] = frozenset(),
    progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
) -> Repair2Result:
    """Drive `cres` (a failed compile of `bp`) towards a clean compile through transactional edits."""
    attempts: list[RepairAttempt] = []
    seen: set[str] = set()
    llm_calls = in_tok = out_tok = 0
    recovery: list[str] = []
    lock0 = cres.claim_lock or compute_claim_lock(cres.blueprint or bp)
    cur_bp = cres.blueprint or bp
    cur = cres

    def recompile(candidate: IntentBlueprint) -> CompileResult:
        return compile_blueprint(candidate, mode="research", user_prompt=prompt, locked_symbols=locked_symbols)

    def transact(candidate: IntentBlueprint, desc: str, tier: Literal[0, 1]) -> bool:
        nonlocal cur_bp, cur
        before = severity(cur, seen_fingerprints=frozenset(seen))
        asked = cur.diagnostics
        if compute_claim_lock(candidate) != lock0:
            attempts.append(RepairAttempt(tier, desc, "rolled_back:CLAIM_LOCK_VIOLATION", before, None, asked))
            return False
        res = recompile(candidate)
        after = severity(res, seen_fingerprints=frozenset(seen))
        if res.ok or after < before:
            attempts.append(RepairAttempt(tier, desc, "accepted", before, after, asked))
            cur_bp, cur = (res.blueprint or candidate), res
            if not res.ok:
                seen.add(compute_diagnostic_fingerprint(res.diagnostics))
            return True
        attempts.append(RepairAttempt(tier, desc, "rolled_back:no strict improvement", before, after, asked))
        return False

    seen.add(compute_diagnostic_fingerprint(cur.diagnostics))

    # ---- Tier 0 ----
    for _ in range(MAX_TIER0_ROUNDS):
        if cur.ok:
            break
        edits, notes, ledger_ops = tier0_edits(cur_bp, cur.diagnostics, prompt, locked_equation_ids)
        if not edits and not ledger_ops:
            break
        try:
            cand = _apply_ledger_ops(apply_edits(cur_bp, edits, locked_equation_ids=locked_equation_ids, prompt=prompt)
                                     if edits else cur_bp, ledger_ops)
        except EditRejected as exc:
            attempts.append(RepairAttempt(0, "; ".join(notes), f"rejected:{exc}", diagnostics=cur.diagnostics))
            break
        if not transact(cand, "; ".join(notes), 0):
            break
    if progress_cb and attempts:
        progress_cb("nl_repair2_tier0", {"attempts": [a.to_dict() for a in attempts]})

    # ---- Tier 1 ----
    rounds = 0
    last_error = ""
    while not cur.ok and llm_call is not None and rounds < MAX_LLM_EDIT_ROUNDS:
        rounds += 1
        stage = "nl_repair_1" if rounds == 1 else "nl_repair_2"
        diag_lines = [f"- {d.error_code} @ {d.offending_collection}:{d.offending_id}: {' '.join(d.math_explanation.split())[:300]}"
                      + (f" options={d.valid_options[:6]}" if d.valid_options else "") for d in cur.diagnostics[:8]]
        user = (f"ORIGINAL USER PROMPT\n{prompt}\n\nDIAGNOSTICS\n" + "\n".join(diag_lines) +
                f"\n\nCURRENT MODEL (compact)\n{_slice_context(cur_bp, cur)}")
        if last_error:
            user += f"\n\nYour previous edit script was rejected: {last_error}\nSend a corrected edit script."
        res = llm_call(stage, [{"role": "system", "content": load_prompt("micro_repair_typed.txt")},
                               {"role": "user", "content": user}], edit_script_wire_schema())
        if inspect.isawaitable(res):
            res = await res
        llm_calls += 1
        in_tok += int(getattr(res, "input_tokens", 0) or 0)
        out_tok += int(getattr(res, "output_tokens", 0) or 0)
        recovery.extend(getattr(res, "recovery_steps", ()) or ())
        if not getattr(res, "ok", False) or getattr(res, "parsed", None) is None:
            last_error = str(getattr(res, "error", "") or "no valid edit script returned")[:160]
            attempts.append(RepairAttempt(1, f"{stage}: no usable script", f"rejected:{last_error}", diagnostics=cur.diagnostics))
            continue
        try:
            script = EditScript.model_validate(res.parsed)
            typed = [to_typed_edit(w) for w in script.edits]
        except (ValidationError, EditRejected) as exc:
            last_error = f"edit script invalid: {str(exc).splitlines()[0][:140]}"
            attempts.append(RepairAttempt(1, f"{stage}: invalid script", f"rejected:{last_error}", diagnostics=cur.diagnostics))
            continue
        if not typed:
            attempts.append(RepairAttempt(1, f"{stage}: empty script", "no_progress", diagnostics=cur.diagnostics))
            return Repair2Result(cur_bp, cur, tuple(attempts), llm_calls, in_tok, out_tok, "REPAIR_DECLINED",
                                 tuple(script.residual_clarification[:3]), tuple(recovery))
        desc = f"{stage}: " + ", ".join(f"{t.operation}" for t in typed)
        typed, alias_notes, dropped = resolve_edit_targets(cur_bp, typed)
        if alias_notes or dropped:
            desc += " [" + "; ".join([*alias_notes, *(d.split(";")[0] for d in dropped)]) + "]"
        if not typed:
            last_error = _clip("; ".join(dropped), 600)
            attempts.append(RepairAttempt(1, desc, f"rejected:{last_error}", diagnostics=cur.diagnostics))
            continue
        try:
            cand = apply_edits(cur_bp, typed, locked_equation_ids=locked_equation_ids, prompt=prompt)
        except EditRejected as exc:
            last_error = _clip(str(exc), 600)
            attempts.append(RepairAttempt(1, desc, f"rejected:{last_error}", diagnostics=cur.diagnostics))
            continue
        if transact(cand, desc, 1):
            last_error = ""
        else:
            last_error = "the edits did not strictly reduce the diagnostics (rolled back)"
        if progress_cb:
            progress_cb("nl_repair2_tier1", {"round": rounds, "attempt": attempts[-1].to_dict()})

    halt = ""
    if not cur.ok:
        halt = "MAX_REPAIRS_REACHED" if rounds >= MAX_LLM_EDIT_ROUNDS else "NO_PROGRESS"
    return Repair2Result(cur_bp, cur, tuple(attempts), llm_calls, in_tok, out_tok, halt, (), tuple(recovery))

