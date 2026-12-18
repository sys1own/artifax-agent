"""Deterministic declaration of intermediate quantities the model defined by an equation but never declared.

A derivation routinely writes ``P_in = I^2*R0*exp(gamma*(T - T_a))`` and forgets to list ``P_in`` as a symbol. The equation
already fixes everything a declaration needs: the target is a derived auxiliary, and its unit is the unit algebra's inference
over the right-hand side. The compiler declares it only when that inference is exact (a linear, SI-coherent, non-wildcard
unit); anything it cannot prove is left undeclared, so the usual ``E_UNDEFINED_SYMBOL`` diagnostic still fires.
Every auto-declaration is recorded in the assumptions ledger and as a ledger note, never silently.
"""
from __future__ import annotations

from fractions import Fraction
import re
from typing import Sequence

from hypo_verify.ir.unit_algebra import NodeUnit, UnitAlgebraError, _infer_expr, build_symbol_unit_map, parse_unit_checked
from hypo_verify.nl.contracts import RESERVED_NAMES, IntentAssumption, IntentEquation, IntentSymbol
from hypo_verify.nl.expressions import parse_and_validate_expr

# Dim order of `hypo_verify.ir.units` is (M, L, T, I, Theta, N, J) = (kg, m, s, A, K, mol, cd).
_BASE_UNITS = ("kg", "m", "s", "A", "K", "mol", "cd")
_NAMED_UNITS = ("W", "J", "N", "Pa", "V", "ohm", "C", "Hz")
_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def unit_label(unit: NodeUnit) -> str | None:
    """SI-base label for an exact, coherent, linear unit; ``None`` when a label would not round-trip."""
    if unit.wildcard or unit.kind != "linear" or unit.offset != 0 or unit.scale != 1:
        return None
    for name in _NAMED_UNITS:  # prefer the unit a reader would write (W, J, V, ohm...) over its SI-base expansion
        parsed = parse_unit_checked(name)
        if parsed.dim == unit.dim and parsed.scale == 1 and parsed.offset == 0:
            return name
    parts = []
    for base, exponent in zip(_BASE_UNITS, unit.dim):
        exponent = Fraction(exponent)
        if exponent == 0:
            continue
        parts.append(base if exponent == 1 else f"{base}^{exponent.numerator}" if exponent.denominator == 1
                     else f"{base}^({exponent.numerator}/{exponent.denominator})")
    return "*".join(parts) if parts else "1"


def autodeclare_equation_targets(
    symbols: Sequence[IntentSymbol],
    equations: Sequence[IntentEquation],
    assumptions: Sequence[IntentAssumption],
    *,
    independent_var: str = "",
) -> tuple[list[IntentSymbol], list[IntentAssumption], list[str]]:
    """Declare undeclared plain-identifier targets of ``algebraic_explicit`` equations. Returns (symbols, ledger, notes)."""
    out_symbols, out_ledger, notes = list(symbols), list(assumptions), []
    known = {s.name for s in out_symbols} | ({independent_var} if independent_var else set())
    candidates = {
        eq.lhs.strip(): eq for eq in equations
        if eq.form == "algebraic_explicit" and not eq.regime_condition.strip()
        and _IDENT.fullmatch(eq.lhs.strip()) and eq.lhs.strip() not in RESERVED_NAMES
    }
    # one equation per target, and a target defined piecewise (guarded) is left to the author
    counts: dict[str, int] = {}
    for eq in equations:
        counts[eq.lhs.strip()] = counts.get(eq.lhs.strip(), 0) + 1
    pending = {name: eq for name, eq in candidates.items() if name not in known and counts[name] == 1}
    used_ids = {a.id for a in out_ledger}

    progressed = True
    while pending and progressed:
        progressed = False
        for name, eq in list(pending.items()):
            units = {s.name: s.unit for s in out_symbols if s.unit.strip()}
            if independent_var and independent_var in known and independent_var not in units:
                continue
            parsed, diags = parse_and_validate_expr(
                eq.rhs, declared_symbols=frozenset(known), independent_var=independent_var,
                collection="equations", item_id=eq.id)
            if parsed is None or diags or not parsed.free_symbols <= known:
                continue
            try:
                inferred = _infer_expr(parsed.ast, build_symbol_unit_map(units), [])[1]
            except (UnitAlgebraError, ValueError, KeyError):
                continue
            label = unit_label(inferred)
            if label is None:
                continue
            out_symbols.append(IntentSymbol(
                name=name, role="auxiliary", unit=label, value_expr="", domain_low="", domain_high="",
                positivity="unspecified", discrete_values=[], provenance="derived",
                description=f"Auto-declared from its defining equation {eq.id}; unit {label} inferred from the right-hand side."))
            asm_id, suffix = f"asm_autodecl_{name}", 2
            while asm_id in used_ids:
                asm_id, suffix = f"asm_autodecl_{name}_{suffix}", suffix + 1
            used_ids.add(asm_id)
            out_ledger.append(IntentAssumption(
                id=asm_id, symbol_or_eq_ref=name,
                assumption_text=f"{name} was used as an equation target without a declaration; the compiler declared it as a derived auxiliary.",
                justification=f"unit {label} is the unit algebra's inference over equation {eq.id}"))
            known.add(name)
            notes.append(f"autodeclared_equation_target:{name}[{label}]")
            del pending[name]
            progressed = True
    return out_symbols, out_ledger, notes
