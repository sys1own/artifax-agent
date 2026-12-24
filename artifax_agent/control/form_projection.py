"""Mode B target-form synthesis helpers (Layer 4, zero LLM, pure).

Call 1 (`reasoning` tier) derives the physics in unconstrained Markdown. When the chosen verifier route is
MODE_B_STRUCTURED, Call 2 (`fast` tier) projects that derivation directly into Falsum's *target-conditioned micro-schema*
(`hypo_verify/nl/target_schemas.py`: SweepClaimForm, FixedPointStabilityForm, BoundaryClaimForm, ...) for the chosen
`falsum_target_id`. This module owns the deterministic half of that step:

* `target_schema(target_id)` / `form_guidance(target_id)`  the exact wire schema and a short structural primer;
* `preflight_form(form)`  the zero-token dry compile. It runs the very same lifters, assembler, normalizer, structure,
  fidelity/Claim-Lock and SciIR lowering that `run_structured_fastpath` runs (`hypo_verify.nl.sample.evaluate_payload`,
  on the question text Mode B renders), so a payload it accepts compiles in Falsum with zero Falsum LLM tokens, and a
  payload it rejects comes back as exact structured compiler diagnostics the cheap model can repair from.
"""
from __future__ import annotations

import copy
import json
import itertools
import math
import re
import shutil
import tempfile
from decimal import Decimal
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, Sequence

from hypo_verify.ir.expr_ast import render_expr
from hypo_verify.api.embedded import render_form_question, run_structured_fastpath
from hypo_verify.ir.units import UnitParse, parse_unit
from hypo_verify.nl.sample import evaluate_payload, structured_error_digest
from hypo_verify.nl.target_schemas import FORM_BY_TARGET, form_wire_schema, is_target_form_payload

from ..consistency.pinned_params import unlicensed_form_parameters
from ..composition.rhs_expr import RhsError, eval_rhs_ast, parse_rhs, rhs_ast, rhs_dimension
from ..composition.system_ir import expr_of
from ..schemas.engine_contract import RESERVED_SYMBOLS
from ..schemas.llm_io import TargetId
from ..sim.lowering import INTRINSICS
from .capability_preflight import divisor_floor_findings

__all__ = ["binding_from_inventory", "pinned_parameter_diagnostic", "target_schema", "expected_schema_version", "form_guidance", "preflight_form", "FormPreflightError",
    "FormDiagnostic", "CancellingFormula", "DenominatorProbe", "probe_denominators", "MODE_B_TARGETS", "disambiguate_case_collisions",
    "merge_repair_skeleton", "prune_unknown_form_fields", "sanitize_reserved_identifiers",
    "homogenise_zero_balances"]

MODE_B_TARGETS = tuple(t for t in TargetId.__args__ if t in FORM_BY_TARGET)  # type: ignore[attr-defined]

_COMMON = (
    "Encode ONLY what the engineer concluded; add no physics, numbers or names. ASCII infix over declared names; `pi` "
    "is built in (never declare `pi`/`e` or type 3.14159); operators + - * / ^; "
    "functions: {funcs}. "
    "Units are SI labels such as 'K', 'W', 'm', 'm^2', 'W/(m^2*K)', 'Pa', or '1' for dimensionless, and every formula's "
    "`unit` must be the unit its expression really has. Numeric fields are decimal strings in the stated unit. `source_quote` is ONE self-contained sentence that restates the claim with its "
    "numeric bound and every searched range; `claim_unit` is the claim bound's unit. Every `searched` input "
    "MUST feed a formula that the claim depends on (an unused searched input fails identifiability), and the quote states "
    "the single numeric bound only, never a value range of an output (no 'a <= pi <= b'). A claim is a "
    "bound TRUE on the whole box: evaluate the formulas at the box corners and state the tightest true bound, in one unit. Use identical plain decimals in `source_quote` and numeric fields (1000000000, never 10^9 or 1e9). Write a fractional exponent as a literal decimal (x^1.35), never "
    "a named parameter. A dimensional base to a rational power keeps an exact rational unit ((T_b - T_a)^1.25 is "
    "K^(5/4), coefficient 'W/(m^2*K^(5/4))'); keep such a base positive (dT_lo > 0). exp()/ln() take a dimensionless "
    "argument (alpha*dT, alpha in 'K^-1'). Intervals bound each occurrence of a variable INDEPENDENTLY: denominators "
    "written as correlated subtractions A(x) - B(x) must be factored into manifestly positive sums. Give every searched "
    "ratio a strictly positive floor. One quantity per `formulas` entry.")
_DIM_ARG_RE = re.compile(r"Function\s+(ln|log|exp|sin|cos|tan|tanh|sinh|cosh|log10|log2)\(\)\s+requires dimensionless argument",
                         re.IGNORECASE)
_PER_FORM = {
    "invar.form.sweep.v1": (
        "SweepClaimForm: `parameters` = fixed known constants {name, unit, value}; `searched` = every input swept over a "
        "box {name, unit, low, high}; `formulas` = ordered defining equations {name, unit, expr}, each over declared "
        "names; `conditions` = the claim as comparisons {lhs, op in >= <= > <, rhs} (a single inequality against a plain "
        "numeric bound is the most certifiable); `quantifier` forall_domain = 'for every point of the box', exists_domain "
        "= 'there is a point'. Leave `extrema` empty unless the claim is a global maximum/minimum."),
    "invar.form.fixed_point.v1": (
        "FixedPointStabilityForm (existence of a STABLE equilibrium of an implicit algebraic balance): `unknowns` = the "
        "solved quantity {name, unit, low, high} with a physically sound bracket (strictly wider than the claim bound so "
        "the claim is non-tautological); `balances` = one per unknown {unknown, kind, expr}. 'zero_balance' reads 0 = "
        "expr with expr the NET RATE of the unknown (inflow minus outflow, so d expr/d unknown < 0 at a stable root) and "
        "expr MUST carry exactly the unknown's own unit: divide a power or flux balance by the linear conductance/"
        "coefficient that converts it to that unit, and when the unknown's magnitude exceeds ~100 (e.g. temperature in K "
        "or pressure in Pa), multiply the balance by a dimensionless scale such as 0.001 so float64 residual reaches "
        "1e-13 (e.g. 0.001 * ((q_aero - eps*sigma*T_wall^4)*thick_w/k_w - (T_wall - T_c))). 'fixed_point_map' reads "
        "unknown = expr in the unknown's unit. Every other quantity is a `parameters` entry with a fixed value, except a "
        "design input the claim sweeps, which goes in `searched` {name, unit, low, high}. `conditions` = ONE comparison "
        "on the unknown against a plain number; `source_quote` = 'For every <input> in [lo, hi] <unit> there is a stable "
        "equilibrium <u> in [lo, hi] <unit> with <u> <op> <bound>' (drop the 'For every' clause when nothing is searched)."),
    "invar.form.boundary.v1": (
        "BoundaryClaimForm: `swept` = the one parameter whose critical value is located {name, unit, low, high}; "
        "`requirement` = the single condition {lhs, op, rhs} whose threshold crossing is sought; `report` lists "
        "quantities to report."),
}


# Domain-neutral worked skeletons (structure and unit discipline only; no physics is borrowed from them).
_EXAMPLES = {
    "invar.form.fixed_point.v1": (
        '{"schema_version":"invar.form.fixed_point.v1","scientific_domain":"PHYSICS_THERMO","problem_summary":"level of a '
        'driven tank","parameters":[{"name":"c","unit":"m^2/s","value":"0.2"},{"name":"k","unit":"1/m","value":"0.3"}],'
        '"searched":[{"name":"q_in","unit":"m^3/s","low":"0.01","high":"0.05"}],"unknowns":[{"name":"h","unit":"m","low":'
        '"0.0","high":"2.0"}],"balances":[{"unknown":"h","kind":"zero_balance","expr":"q_in/c - h - k*h^2"}],"formulas":'
        '[],"conditions":[{"lhs":"h","op":"<=","rhs":"1.0"}],"claim_unit":"m","source_quote":"For every q_in in [0.01, '
        '0.05] m^3/s there is a stable equilibrium h in [0.0, 2.0] m with h <= 1.0 m"}  (the '
        "balance has exactly the unknown's unit, m here: divide the flow balance by its conversion coefficient)"),
    "invar.form.sweep.v1": (
        '{"schema_version":"invar.form.sweep.v1","scientific_domain":"PHYSICS_THERMO","problem_summary":"drag of a body",'
        '"quantifier":"forall_domain","parameters":[{"name":"k","unit":"kg/m","value":"0.4"}],"searched":[{"name":"v","unit":'
        '"m/s","low":"1","high":"10"}],"formulas":[{"name":"F","unit":"N","expr":"k*v^2"}],"extrema":[],"conditions":'
        '[{"lhs":"F","op":"<=","rhs":"50"}],"claim_unit":"N","source_quote":"For every v in [1, 10] m/s, F <= 50 N"}'),
}


class FormPreflightError(ValueError):
    pass


class FormDiagnostic(str):
    """A dry-compile rejection: the repair text (a plain `str`, so every `is None` / substring caller is unchanged) that also
    carries the structured error path: the verifier's `code`, the JSON `field` of the offending entry (`formulas[2].expr`),
    the offending `expression` and a deterministic `hint`. The Mode B retry prompt prints all of it and the next cycle's
    brief keeps a bounded `fingerprint`, so neither repeats the identical invalid form."""
    code: str
    field: str
    expression: str
    hint: str
    symbols: tuple[str, ...]
    diagnosis: str

    def __new__(cls, text: str, *, code: str = "", field: str = "", expression: str = "", hint: str = "",
                symbols: tuple[str, ...] = (), diagnosis: str = "") -> "FormDiagnostic":
        obj = super().__new__(cls, text)
        obj.code, obj.field, obj.expression, obj.hint = code, field, expression, hint
        obj.symbols = symbols
        obj.diagnosis = diagnosis
        return obj

    def fingerprint(self, limit: int = 170) -> str:
        """Compact cross-cycle memory of this failure: code, diagnosis, entry, expression (never model prose)."""
        parts = [p for p in (self.code, self.diagnosis,
                             f"{self.field}={self.expression}" if self.expression else self.field) if p]
        return " ".join(" ".join(parts).split())[:limit]


def diagnostic_fields(problem: Any) -> dict[str, str]:
    """`{code, field, expression, hint}` of a preflight problem (empty strings for a plain-text diagnostic)."""
    return {k: str(getattr(problem, k, "") or "") for k in ("code", "field", "expression", "hint", "diagnosis")}


def render_repair_feedback(problem: Any, *, limit: int = 8000) -> str:
    """The exact structured diagnostic for the retry prompt: error code, offending field, offending expression, then the
    verifier's own text. Nothing is shortened below `limit` characters (the v1.6 loop cut it at 900 and dropped the path)."""
    f = diagnostic_fields(problem)
    head = [f"ERROR CODE: {f['code']}" if f["code"] else "", f"OFFENDING FIELD: {f['field']}" if f["field"] else "",
            f"OFFENDING EXPRESSION: {f['expression']}" if f["expression"] else ""]
    body = "\n".join(x for x in head if x)
    text = str(problem)
    return (body + ("\n" if body else "") + "VERIFIER DIAGNOSTIC: " + text)[:limit]


def merge_repair_skeleton(previous: Mapping[str, Any] | None, candidate: Mapping[str, Any], field_path: str,
                            implicated_symbols: Sequence[str] = (),
                            additional_repair_fields: Sequence[str] = ()) -> dict[str, Any]:
    """Preserve already accepted skeleton fields while a retry repairs only the verifier-named field.

    The merge is deliberately structural and domain-neutral: scalar/top-level sections not implicated by `field_path`
    come from the previous attempt; for a list entry diagnostic such as `formulas[2].expr`, every other list entry is
    preserved when the shape is unchanged, while the named entry remains the model's new repair. This prevents a Flash
    retry from regenerating (and often breaking) locked symbol/unit tables that the verifier did not reject."""
    merged = copy.deepcopy(dict(candidate))
    if not isinstance(previous, Mapping) or not field_path:
        return merged
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[([^\]]+)\])?", str(field_path))
    raw_root = m.group(1) if m else str(field_path).split(".", 1)[0].split("[", 1)[0]
    token = m.group(2) if m else None
    # Compiler diagnostics name lowered collections (`equations`, `intent_items`), while Call 2 authors the source
    # collections (`formulas`/`balances`, `conditions`). Translate the collection before deciding what is implicated;
    # otherwise preserving "everything except equations" would re-copy the broken source `formulas` wholesale.
    root = raw_root
    if root not in previous and root not in candidate:
        aliases = {
            "equations": ("formulas", "balances"),
            "intent_items": ("conditions",),
            "claims": ("conditions",),
        }
        for alias in aliases.get(root, ()):
            if alias in previous or alias in candidate:
                root = alias
                break

    def item_index(items: Any, tok: str | None) -> int | None:
        if tok is None or not isinstance(items, list):
            return None
        if str(tok).isdigit():
            return int(tok)
        stem = re.sub(r"^(eq|equation|claim|intent)_", "", str(tok))
        for i, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            names = {str(item.get(k)) for k in ("name", "target", "unknown", "lhs") if item.get(k) is not None}
            if str(tok) in names or stem in names:
                return i
        numbered = re.fullmatch(r"(?:claim|intent|item)_(\d+)", str(tok))
        if numbered:
            return max(0, int(numbered.group(1)) - 1)
        return None

    before_list, after_list = previous.get(root), candidate.get(root)
    implicated_index = item_index(after_list if isinstance(after_list, list) else before_list, token)
    def mentions_implicated_symbol(value: Any) -> bool:
        if not implicated_symbols:
            return False
        try:
            text = json.dumps(value, sort_keys=True, ensure_ascii=True)
        except (TypeError, ValueError):
            text = str(value)
        return any(re.search(r"(?<![A-Za-z0-9_])" + re.escape(str(sym)) + r"(?![A-Za-z0-9_])", text)
                   for sym in implicated_symbols if str(sym))

    extra_repair_fields = set(additional_repair_fields or ())
    for key, value in previous.items():
        # A repair that renames or removes a pinned symbol may coherently update expressions outside the named root.
        # Those referencing sections are part of the repair surface, not immutable skeleton, so keep the candidate's.
        if key != root and key not in extra_repair_fields and not mentions_implicated_symbol(value):
            merged[key] = copy.deepcopy(value)
    if root in previous and root in candidate and implicated_index is not None:
        before, after = before_list, after_list
        if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
            fixed = copy.deepcopy(after)
            for idx in range(len(fixed)):
                if idx != implicated_index:
                    fixed[idx] = copy.deepcopy(before[idx])
            merged[root] = fixed
    return merged


_RESERVED_FORM_SYMBOLS = RESERVED_SYMBOLS  # the one definition lives in schemas.engine_contract (shared with the lock)
_NO_RENAME_KEYS = frozenset({"schema_version", "unit", "claim_unit", "scientific_domain", "quantifier", "op", "kind"})


def _declared_names(node: Any, out: list[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("name", "unknown") and isinstance(v, str):
                out.append(v)
            else:
                _declared_names(v, out)
    elif isinstance(node, list):
        for v in node:
            _declared_names(v, out)


def _rename_in(node: Any, mapping: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {k: (v if k in _NO_RENAME_KEYS else _rename_in(v, mapping)) for k, v in node.items()}
    if isinstance(node, list):
        return [_rename_in(v, mapping) for v in node]
    if isinstance(node, str):
        out = node
        for old, new in mapping.items():
            out = re.sub(rf"(?<![A-Za-z0-9_.]){re.escape(old)}(?![A-Za-z0-9_])", new, out)
        return out
    return node


# --------------------------------------------------------------------------------------------- reserved identifiers
_PI_LITERAL = re.compile(r"(?<![A-Za-z0-9_.])3\.14159\d*(?![A-Za-z0-9_.])")


def _finite(text: Any) -> float | None:
    try:
        value = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def sanitize_reserved_identifiers(form: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Drop declarations of the built-in constants and rename any other use of a reserved name `pi` / `e`."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    notes: list[str] = []
    mapping: dict[str, str] = {}
    for key in ("parameters", "searched", "formulas", "unknowns"):
        items = out.get(key)
        if not isinstance(items, list):
            continue
        kept = []
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if name in ("pi", "e"):
                true_value = math.pi if name == "pi" else math.e
                value = _finite(item.get("value"))
                if key == "parameters" and value is not None and abs(value - true_value) <= 1e-4 * true_value:
                    notes.append(f"dropped built-in constant {name}")
                    if name == "e":
                        mapping["e"] = "e_euler"
                    continue
                mapping[name] = f"{name}_val"
            kept.append(item)
        out[key] = kept
    if mapping:
        out = _rename_in(out, mapping)
        notes.extend(f"renamed {a} -> {b}" for a, b in sorted(mapping.items()))
    for key in ("formulas", "balances"):
        for item in out.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("expr"), str):
                text = _PI_LITERAL.sub(lambda m: "pi" if abs(float(m.group(0)) - math.pi) < 5e-6 else m.group(0),
                                       item["expr"])
                if text != item["expr"]:
                    item["expr"] = text
                    notes.append("wrote a decimal approximation of pi as pi")
    return out, notes


def disambiguate_case_collisions(form: dict[str, Any], protected: set[str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Deterministic repair of the verifier's case-insensitive alias rule (E_ALIAS_COLLISION: `W`/`w`, `h`/`H`).

    Symbols of the projected form that differ only by letter case are renamed consistently everywhere in the form (names,
    formulas, conditions, quote); a symbol that is a locked task name (`protected`) is never renamed. Returns the
    (possibly unchanged) form and the rename map. Pure and semantics-preserving: both colliding symbols stay distinct."""
    names: list[str] = []
    _declared_names(form, names)
    uniq = list(dict.fromkeys(names))
    used = {n.lower() for n in uniq} | {n.lower() for n in protected}
    mapping: dict[str, str] = {}
    seen: dict[str, str] = {}
    for n in sorted(uniq, key=lambda x: (x not in protected, uniq.index(x))):
        key = n.lower()
        if key not in seen:
            seen[key] = n
            continue
        keep = seen[key]
        victim = n if n not in protected else keep
        if victim in protected:
            continue  # two locked names: the lock gate owns this
        new, i = f"{victim}_aux", 1
        while new.lower() in used:
            i += 1
            new = f"{victim}_aux{i}"
        used.add(new.lower())
        mapping[victim] = new
    if not mapping:
        return form, {}
    return _rename_in(form, mapping), mapping


def expected_schema_version(target_id: str) -> str:
    return FORM_BY_TARGET[target_id].model_fields["schema_version"].annotation.__args__[0]  # type: ignore[union-attr]


def target_schema(target_id: str) -> dict[str, Any]:
    return form_wire_schema(target_id)


def _annotation_model(annotation: Any) -> type | None:
    from pydantic import BaseModel
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _annotation_list_model(annotation: Any) -> type | None:
    from typing import get_args, get_origin
    if get_origin(annotation) is list and get_args(annotation):
        return _annotation_model(get_args(annotation)[0])
    return None


def _prune_model_extra(obj: Any, model: type, path: str, extra: list[str]) -> Any:
    if not isinstance(obj, Mapping):
        return obj
    fields = model.model_fields
    out: dict[str, Any] = {}
    for key, value in dict(obj).items():
        key = str(key)
        if key not in fields:
            extra.append(f"{path}.{key}" if path else key)
            continue
        info = fields[key]
        child_model = _annotation_model(info.annotation)
        list_model = _annotation_list_model(info.annotation)
        if child_model is not None:
            value = _prune_model_extra(value, child_model, f"{path}.{key}" if path else key, extra)
        elif list_model is not None and isinstance(value, list):
            value = [_prune_model_extra(v, list_model, f"{path}.{key}[]" if path else f"{key}[]", extra) for v in value]
        out[key] = value
    return out


_SCIENTIFIC_TOKEN = re.compile(r"(?<![A-Za-z0-9_.])((?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+)(?![A-Za-z0-9_.])")


def _plain_decimal(token: str) -> str:
    out = format(Decimal(token), "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or "0"


def canonicalize_scientific_literals(obj: Any) -> Any:
    """Expand scientific-notation tokens in every string of a target form to plain decimal notation.

    Mode B schemas carry numbers as strings and the frozen fidelity checker compares literals textually. Expanding both
    source quotes and numeric/expression fields to the same plain decimal representation removes a spurious fidelity
    mismatch without changing any numeric value (``5e-26`` and its expansion are exactly the same number).
    """
    if isinstance(obj, str):
        return _SCIENTIFIC_TOKEN.sub(lambda m: _plain_decimal(m.group(1)), obj)
    if isinstance(obj, list):
        return [canonicalize_scientific_literals(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(canonicalize_scientific_literals(v) for v in obj)
    if isinstance(obj, Mapping):
        return {k: canonicalize_scientific_literals(v) for k, v in obj.items()}
    return obj


def prune_unknown_form_fields(form: Mapping[str, Any], target_id: str) -> tuple[dict[str, Any], list[str]]:
    """Drop keys outside the target's wire schema before verifier preflight.

    Extra narrative metadata (for example `claim_unit_note`) carries no mathematical content; spending a metered retry
    only to delete it is pure yield loss. Fields that do carry form semantics are schema-declared and are never pruned.
    """
    model = FORM_BY_TARGET.get(target_id)
    if model is None or not isinstance(form, Mapping):
        return dict(form), []
    extra: list[str] = []
    return _prune_model_extra(dict(form), model, "", extra), sorted(set(extra))


def form_guidance(target_id: str) -> str:
    version = expected_schema_version(target_id)
    funcs = ", ".join(sorted(INTRINSICS))
    example = _EXAMPLES.get(version)
    return (f"Target {target_id} -> schema_version \"{version}\". " + _COMMON.format(funcs=funcs) + " "
            + _PER_FORM.get(version, "") + (f" STRUCTURE EXAMPLE (shape only): {example}" if example else ""))


_FRAC_POW_RE = re.compile(r"\^\s*\(?\s*[+-]?\d*\.\d+|\^\s*\(\s*[+-]?\d+\s*/\s*\d+\s*\)")


def _form_exprs(form: Any) -> list[str]:
    out: list[str] = []
    if isinstance(form, dict):
        for key in ("formulas", "balances"):
            for item in form.get(key) or []:
                if isinstance(item, dict) and isinstance(item.get("expr"), str):
                    out.append(item["expr"])
    return out


def _fractional_base_hint(form: Any) -> str:
    """Extra DERIVED_DOMAIN_UNBOUNDED guidance when a formula raises a difference to a fractional power."""
    if any(_FRAC_POW_RE.search(e) and "-" in e for e in _form_exprs(form)):
        return (". A base that can cancel to 0 under a fractional power is unbounded: name the difference "
                "(dT = T_b - T_a) as a `searched` input or formula whose box has a finite POSITIVE lower bound "
                "(dT_lo > 0) and raise that to the power; the exact rational SI unit (K^(5/4)) is preserved")
    return ""


def _form_symbol_units(form: Any) -> dict[str, tuple[Any, Any]]:
    """Declared units of a target form's parameters, searched inputs, formulas and unknowns (zero-token, tolerant)."""
    out: dict[str, tuple[Any, Any]] = {"pi": (tuple(Fraction(0) for _ in range(7)), Fraction(1)),
                                       "e": (tuple(Fraction(0) for _ in range(7)), Fraction(1))}
    if not isinstance(form, dict):
        return out
    for key in ("parameters", "searched", "formulas", "balances", "unknowns"):
        for item in form.get(key) or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("unknown")
            unit = item.get("unit")
            if not isinstance(name, str) or not isinstance(unit, str):
                continue
            try:
                u = parse_unit(unit)
            except Exception:
                continue
            out[name] = (u.dim, u.scale)
    return out


def homogenise_zero_balances(form: Any, locked: Mapping[str, Sequence[Any]]) -> tuple[Any, list[str]]:
    """Give a dimensionally consistent `0 = expr` balance the unknown's own unit, which the verifier requires.

    A power balance solved for a temperature is multiplied by the positive constant `T_ref / Q_ref` built from locked
    constants, which leaves every root unchanged. A balance whose terms do not share one dimension has no computable
    dimension here and is left exactly as written, so it still fails closed."""
    if not isinstance(form, dict) or form.get("schema_version") != "invar.form.fixed_point.v1":
        return form, []
    units = _form_symbol_units(form)
    anchors: list[tuple[str, float, str, tuple[Any, ...]]] = []       # positive locked constants, usable as factors
    for name, pair in sorted(locked.items()):
        try:
            value, unit = float(pair[0]), str(pair[1])
            parsed = parse_unit(unit)
        except Exception:  # noqa: BLE001 - an unreadable constant cannot anchor a scale
            continue
        units.setdefault(name, (parsed.dim, parsed.scale))
        if value > 0.0 and math.isfinite(value):
            anchors.append((name, value, unit, tuple(parsed.dim)))
    unknowns = {u.get("name"): u for u in form.get("unknowns") or [] if isinstance(u, dict)}
    out, notes = copy.deepcopy(form), []
    for balance in out.get("balances") or []:
        unknown = unknowns.get(balance.get("unknown")) if isinstance(balance, dict) else None
        if unknown is None or balance.get("kind") != "zero_balance" or unknown.get("name") not in units:
            continue
        try:
            have = tuple(rhs_dimension(rhs_ast(str(balance.get("expr") or "")), units)[0])
        except Exception:  # noqa: BLE001 - mixed units or a construct this check does not know: leave it to the verifier
            continue
        want = tuple(units[unknown["name"]][0])
        if have == want:
            continue
        top = next((a for a in anchors if a[3] == want), None)
        bottom = next((a for a in anchors if a[3] == have), None)
        if top is None or bottom is None:
            continue
        high = _finite(unknown.get("high"))
        damp = "0.001 * " if high is not None and abs(high) > 100.0 else ""
        balance["expr"] = f"{damp}({top[0]} / {bottom[0]}) * ({balance['expr']})"
        declared = {p.get("name") for p in out.get("parameters") or [] if isinstance(p, dict)}
        for name, value, unit, _dim in (top, bottom):
            if name not in declared:
                out.setdefault("parameters", []).append({"name": name, "unit": unit, "value": f"{value:.12g}"})
        notes.append(f"balance of {unknown['name']} scaled by {top[0]}/{bottom[0]} to carry {unknown.get('unit')}")
    return out, notes


def _canonical_dimension(dim: Any) -> str:
    try:
        return UnitParse(tuple(dim), Fraction(1)).canonical_si_unit()
    except Exception:
        return "[" + ", ".join(map(str, dim)) + "]"


def _source_entry_for_diagnostic(form: Any, collection: str, offending_id: str) -> tuple[str, str, str, str]:
    """`(source field, expression, symbol, declared unit)` for a verifier diagnostic, translating compiled collection names
    back to the exact TargetForm field the model authors."""
    if not isinstance(form, dict):
        return "", "", "", ""
    token = str(offending_id or "")
    stem = re.sub(r"^(eq|equation)_", "", token)
    if str(collection) in ("equations", "symbols"):
        for key in ("formulas", "balances"):
            for i, item in enumerate(form.get(key) or []):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("unknown") or "")
                if name and name in (token, stem):
                    return f"{key}[{i}].expr", str(item.get("expr") or ""), name, str(item.get("unit") or "")
    if str(collection) in ("intent_items", "claims", "conditions"):
        items = form.get("conditions") or []
        idx = None
        m = re.search(r"(\d+)$", token)
        if m:
            idx = max(0, int(m.group(1)) - 1)
        elif token.isdigit():
            idx = int(token)
        if idx is not None and 0 <= idx < len(items) and isinstance(items[idx], dict):
            item = items[idx]
            return f"conditions[{idx}].lhs", str(item.get("lhs") or ""), str(item.get("lhs") or ""), ""
    for key in ("parameters", "searched", "unknowns"):
        for i, item in enumerate(form.get(key) or []):
            if isinstance(item, dict) and str(item.get("name") or "") in (token, stem):
                return f"{key}[{i}]", "", str(item.get("name") or ""), str(item.get("unit") or "")
    return "", "", "", ""



def _valid_symbol_inventory_hint(form: Any, binding: Mapping[str, Any] | None) -> str:
    """Compact exact inventory of symbols a repair may legally reference (bounded; zero-token)."""
    def names(key: str) -> list[str]:
        if not isinstance(form, dict):
            return []
        out = []
        for item in form.get(key) or []:
            if isinstance(item, dict):
                n = item.get("name") or item.get("unknown")
                if isinstance(n, str):
                    out.append(n)
        return sorted(set(out))[:16]

    b = binding or {}
    locked = sorted(str(n) for n in (b.get("locked_constants") or {}).keys())[:16]
    design = sorted(str(n) for n in (b.get("design_variables") or ()))[:16]
    outputs = sorted(str(n) for n in (b.get("active_ports") or ()))[:16]
    return (" Valid symbols: locked constants " + repr(locked) + "; design variables " + repr(design)
            + "; certified upstream outputs " + repr(outputs) + "; form parameters " + repr(names("parameters"))
            + "; searched inputs " + repr(names("searched")) + "; formulas " + repr(names("formulas"))
            + "; unknowns " + repr(names("unknowns")) + ".")

def _dimensional_mismatch_detail(form: Any, source_field: str, expr: str, symbol: str, declared_unit: str) -> str:
    """A concrete dimensional repair: infer the expression's exact SI dimension under the declared symbol units and say
    whether the unit or the expression is the offending half."""
    if not expr or not declared_unit:
        return ""
    try:
        ast = parse_rhs(expr).model_dump(mode="json")
        dim, _scale = rhs_dimension(ast, _form_symbol_units(form))
        actual = _canonical_dimension(dim)
    except RhsError as exc:
        return (f" Hint: `{expr}` cannot be dimensionally evaluated: {exc.message}. Repair the mixed terms first; every "
                "operand of + or - must have the same SI unit, and dimensional powers need literal exponents.")
    except Exception:
        return ""
    if actual == declared_unit:
        return (f" Hint: `{expr}` already evaluates to {actual}; check downstream use of `{symbol}` or an affine-unit scale "
                "rather than changing this expression.")
    return (f" Hint: `{expr}` evaluates to {actual} under the declared symbol units, but `{source_field.rsplit('.', 1)[0]}.unit` "
            f"declares {declared_unit}. Either declare the unit as {actual} or repair the expression so it evaluates to "
            f"{declared_unit}; do not hide the conversion inside a dimensionless literal.")


def dimensional_repair_hint(diagnostic: str, form: Any = None) -> str:
    """Deterministic, zero-token repair hint for a dimensional-analysis rejection (appended to the diagnostic)."""
    m = _DIM_ARG_RE.search(diagnostic or "")
    if m:
        fn = m.group(1).lower()
        return (f" Hint: {fn}() takes a DIMENSIONLESS argument. Divide the argument by a reference constant of the same "
                f"unit declared in `parameters` (e.g. {fn}(dT/dT_ref)), or multiply by a coefficient whose unit is the "
                "inverse of the argument's unit (alpha*(T_b - T_a) with alpha in 'K^-1'), and recompute the formula's "
                "declared `unit` accordingly.")
    if "E_DIMENSIONAL_MISMATCH" in (diagnostic or "") and any(_FRAC_POW_RE.search(e) for e in _form_exprs(form)):
        return (" Hint: a fractional power of a dimensional base has an exact rational unit: (T_b - T_a)^1.25 is "
                "K^(5/4), so the coefficient must be declared in the matching unit (e.g. 'W/(m^2*K^(5/4))'); do not "
                "round the exponent into the unit or drop it.")
    return ""


def _planning_detail(raw: dict[str, Any]) -> str:
    """The compiler's own refusal text from a planning record (the envelope only carries the coarse code)."""
    vault = raw.get("vault_dir")
    if not vault:
        return ""
    try:
        meta = json.loads((Path(vault) / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    text = str(meta.get("planning_error") or "")
    return re.sub(r"\s+", " ", text.replace("\\n", " ")).strip()[:500]


_UNBOUNDED_NAME_RE = re.compile(r"finite domain for '([A-Za-z_][A-Za-z0-9_]*)'")
_CODE_IN_TEXT_RE = re.compile(r"\b(DERIVED_DOMAIN_UNBOUNDED|E_DIMENSIONAL_MISMATCH|ORACLE_DIMENSION_MISMATCH|"
                              r"NEWTON_CENTER_NOT_CONVERGED|IDENTIFIABILITY_FAILED|TAUTOLOGICAL_TARGET|E_SCHEMA|E_[A-Z_]{4,})\b")


def _formula_entry(form: Any, name: str) -> tuple[str, str]:
    """`(json path, expr)` of the formula/balance named `name` in a form, or ('', '')."""
    if isinstance(form, dict):
        for key in ("formulas", "balances"):
            for i, item in enumerate(form.get(key) or []):
                if isinstance(item, dict) and name in (item.get("name"), item.get("unknown")) and isinstance(item.get("expr"), str):
                    return f"{key}[{i}].expr", item["expr"]
    return "", ""


def _denominator_chain(form: Any, name: str, *, depth: int = 3) -> list[str]:
    """Return the formulas a quotient divides by, resolved up to `depth` levels, so the repair prompt shows where the
    zero-crossing denominator comes from (pure, never raises)."""
    from ..composition.rhs_expr import RhsError, rhs_ast

    out: list[str] = []
    seen: set[str] = set()

    def denominators(node: Any, acc: list[Any]) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "binary" and node.get("op") == "div":
                acc.append(node.get("rhs"))
            for v in node.values():
                denominators(v, acc)
        elif isinstance(node, list):
            for v in node:
                denominators(v, acc)

    def syms(node: Any) -> set[str]:
        if isinstance(node, dict):
            found = {str(node["name"])} if node.get("kind") == "sym" and "name" in node else set()
            for v in node.values():
                found |= syms(v)
            return found
        if isinstance(node, list):
            return set().union(*(syms(v) for v in node)) if node else set()
        return set()

    def walk(symbol: str, level: int) -> None:
        if level > depth or symbol in seen:
            return
        _field, expr = _formula_entry(form, symbol)
        if not expr:
            return
        try:
            ast = rhs_ast(expr)
        except RhsError:
            return
        dens: list[Any] = []
        denominators(ast, dens)
        for d in dens:
            for sym in sorted(syms(d)):
                f, e = _formula_entry(form, sym)
                if e and sym not in seen:
                    seen.add(sym)
                    out.append(f"{sym} = {e}")
                    walk(sym, level + 1)

    walk(name, 0)
    return out[:4]


@dataclass(frozen=True)
class DenominatorSample:
    expression: str
    formula_expression: str
    minimum: float
    maximum: float
    minimum_abs: float
    point: Mapping[str, float]
    points: int
    pole_value: float | None = None
    pole_point: Mapping[str, float] | None = None


@dataclass(frozen=True)
class DenominatorProbe:
    diagnosis: str
    denominators: tuple[DenominatorSample, ...]
    worst: DenominatorSample
    cancelling: tuple["CancellingFormula", ...] = ()
    inline: "CancellingFormula | None" = None


@dataclass(frozen=True)
class CancellingFormula:
    name: str
    expression: str
    naive_lo: float | None
    naive_hi: float | None
    sampled_min: float
    sampled_max: float
    depth: int
    naive_state: str = "bounded"


class _UnknownInterval:
    __slots__ = ()


_UNKNOWN_INTERVAL = _UnknownInterval()
_Interval = tuple[float, float]
_IntervalResult = _Interval | None | _UnknownInterval


def _ast_symbols(node: Any) -> set[str]:
    if isinstance(node, dict):
        found = {str(node["name"])} if node.get("kind") == "sym" and "name" in node else set()
        for value in node.values():
            found |= _ast_symbols(value)
        return found
    if isinstance(node, list):
        return set().union(*(_ast_symbols(value) for value in node)) if node else set()
    return set()


def _render_rhs_ast(node: Any) -> str:
    if not isinstance(node, Mapping):
        return "?"
    kind = node.get("kind")
    if kind == "sym":
        return str(node.get("name"))
    if kind == "const":
        num, den = str(node.get("num", "0")), str(node.get("den", "1"))
        return num if den == "1" else f"{num}/{den}"
    if kind == "unary":
        return f"-({_render_rhs_ast(node.get('arg'))})"
    if kind == "binary":
        operators = {"add": "+", "sub": "-", "mul": "*", "div": "/", "pow": "^"}
        return (f"({_render_rhs_ast(node.get('lhs'))} {operators.get(str(node.get('op')), '?')} "
                f"{_render_rhs_ast(node.get('rhs'))})")
    if kind == "call":
        return f"{node.get('fn')}({', '.join(_render_rhs_ast(v) for v in node.get('args') or ())})"
    return "?"


def _constant_fraction(node: Any) -> Fraction | None:
    if not isinstance(node, Mapping):
        return None
    kind = node.get("kind")
    if kind == "const":
        try:
            return Fraction(int(str(node["num"])), int(str(node.get("den", "1"))))
        except (KeyError, ValueError, ZeroDivisionError):
            return None
    if kind == "unary" and node.get("op") == "neg":
        value = _constant_fraction(node.get("arg"))
        return -value if value is not None else None
    if kind == "binary":
        lhs, rhs = _constant_fraction(node.get("lhs")), _constant_fraction(node.get("rhs"))
        if lhs is None or rhs is None:
            return None
        op = node.get("op")
        try:
            if op == "add":
                return lhs + rhs
            if op == "sub":
                return lhs - rhs
            if op == "mul":
                return lhs * rhs
            if op == "div":
                return lhs / rhs if rhs else None
            if op == "pow" and rhs.denominator == 1:
                return lhs ** rhs.numerator
        except (ArithmeticError, OverflowError, ValueError):
            return None
    return None


def _finite_interval(values: Sequence[float]) -> _Interval | None:
    if not values or not all(math.isfinite(value) for value in values):
        return None
    return min(values), max(values)


def _integer_power_interval(interval: _Interval, exponent: int) -> _Interval | None:
    low, high = interval
    if exponent == 0:
        return 1.0, 1.0
    if exponent < 0:
        if low <= 0 <= high:
            return None
        positive_power = _integer_power_interval(interval, -exponent)
        if positive_power is None or positive_power[0] <= 0 <= positive_power[1]:
            return None
        return _finite_interval((1.0 / positive_power[0], 1.0 / positive_power[1]))
    if exponent % 2:
        return _finite_interval((low ** exponent, high ** exponent))
    minimum = 0.0 if low <= 0 <= high else min(low ** exponent, high ** exponent)
    maximum = max(abs(low), abs(high)) ** exponent
    return _finite_interval((minimum, maximum))


def _naive_interval(node: Any, env: Mapping[str, _IntervalResult]) -> _IntervalResult:
    """Naive interval bounds for the supported RHS AST subset; unknown nodes stay explicitly unknown."""
    if not isinstance(node, Mapping):
        return _UNKNOWN_INTERVAL
    kind = node.get("kind")
    if kind == "const":
        value = _constant_fraction(node)
        if value is None:
            return _UNKNOWN_INTERVAL
        try:
            return _finite_interval((float(value),))
        except OverflowError:
            return None
    if kind == "sym":
        return env.get(str(node.get("name")), _UNKNOWN_INTERVAL)
    if kind == "unary":
        if node.get("op") != "neg":
            return _UNKNOWN_INTERVAL
        value = _naive_interval(node.get("arg"), env)
        return (-value[1], -value[0]) if isinstance(value, tuple) else value
    if kind != "binary":
        return _UNKNOWN_INTERVAL
    op = node.get("op")
    if op == "pow":
        base = _naive_interval(node.get("lhs"), env)
        exponent = _constant_fraction(node.get("rhs"))
        if exponent == 0:
            return 1.0, 1.0
        if not isinstance(base, tuple) or exponent is None:
            return _UNKNOWN_INTERVAL if base is _UNKNOWN_INTERVAL or exponent is None else None
        try:
            if exponent.denominator == 1:
                return _integer_power_interval(base, exponent.numerator)
            if base[0] <= 0:
                return _UNKNOWN_INTERVAL
            power = float(exponent)
            return _finite_interval((base[0] ** power, base[1] ** power))
        except (ArithmeticError, OverflowError, ValueError):
            return None
    if op not in ("add", "sub", "mul", "div"):
        return _UNKNOWN_INTERVAL
    lhs, rhs = _naive_interval(node.get("lhs"), env), _naive_interval(node.get("rhs"), env)
    if lhs is _UNKNOWN_INTERVAL or rhs is _UNKNOWN_INTERVAL:
        return _UNKNOWN_INTERVAL
    if lhs is None or rhs is None:
        return None
    if not isinstance(lhs, tuple) or not isinstance(rhs, tuple):
        return _UNKNOWN_INTERVAL
    a_low, a_high = lhs
    b_low, b_high = rhs
    try:
        if op == "add":
            return _finite_interval((a_low + b_low, a_high + b_high))
        if op == "sub":
            return _finite_interval((a_low - b_high, a_high - b_low))
        if op == "mul":
            return _finite_interval((a_low * b_low, a_low * b_high, a_high * b_low, a_high * b_high))
        if op == "div":
            if b_low <= 0 <= b_high:
                return None
            return _finite_interval((a_low / b_low, a_low / b_high, a_high / b_low, a_high / b_high))
    except (ArithmeticError, OverflowError, ValueError):
        return None
    return _UNKNOWN_INTERVAL


def _contains_zero_or_unbounded(interval: _IntervalResult) -> bool:
    return interval is None or (isinstance(interval, tuple) and interval[0] <= 0 <= interval[1])


def _strict_sample_range(values: Sequence[float], point_count: int) -> tuple[float, float] | None:
    if len(values) != point_count or not values or not all(math.isfinite(value) for value in values):
        return None
    minimum, maximum = min(values), max(values)
    return (minimum, maximum) if minimum > 0 or maximum < 0 else None


def _formula_interval_environment(formula_asts: Mapping[str, Mapping[str, Any]], parameters: Mapping[str, float],
                                  searched: Sequence[Mapping[str, Any]]) -> dict[str, _IntervalResult]:
    intervals: dict[str, _IntervalResult] = {name: (value, value) for name, value in parameters.items()}
    for item in searched:
        intervals[str(item["name"])] = (float(item["low"]), float(item["high"]))
    pending = dict(formula_asts)
    for _ in range(len(pending) + 1):
        progress = False
        for symbol, ast in tuple(pending.items()):
            if not _ast_symbols(ast) <= intervals.keys():
                continue
            intervals[symbol] = _naive_interval(ast, intervals)
            del pending[symbol]
            progress = True
        if not progress:
            break
    return intervals


def _cancelling_formulas(denominator: Mapping[str, Any], rendered: str,
                         formula_asts: Mapping[str, Mapping[str, Any]], formula_exprs: Mapping[str, str],
                         intervals: Mapping[str, _IntervalResult],
                         sampled_formulas: Mapping[str, Sequence[float]],
                         sampled_denominator: Sequence[tuple[float, Mapping[str, float]]],
                         point_count: int) -> tuple[tuple[CancellingFormula, ...], CancellingFormula | None]:
    is_formula_symbol = denominator.get("kind") == "sym" and str(denominator.get("name")) in formula_asts
    inline: CancellingFormula | None = None
    if not is_formula_symbol:
        inline_interval = _naive_interval(denominator, intervals)
        inline_sample = _strict_sample_range([value for value, _point in sampled_denominator], point_count)
        if inline_sample is not None:
            inline = CancellingFormula(
                name="", expression=rendered, naive_lo=inline_interval[0] if isinstance(inline_interval, tuple) else None,
                naive_hi=inline_interval[1] if isinstance(inline_interval, tuple) else None,
                sampled_min=inline_sample[0], sampled_max=inline_sample[1], depth=0,
                naive_state=("bounded" if isinstance(inline_interval, tuple) else
                             "unbounded" if inline_interval is None else "unknown"),
            )

    roots = [str(denominator.get("name"))] if is_formula_symbol else sorted(
        symbol for symbol in _ast_symbols(denominator) if symbol in formula_asts
    )
    depths: dict[str, int] = {}

    def walk(symbol: str, depth: int, ancestors: frozenset[str]) -> None:
        if depth > 4 or symbol in ancestors or symbol not in formula_asts:
            return
        depths[symbol] = max(depths.get(symbol, -1), depth)
        next_ancestors = ancestors | {symbol}
        for dependency in sorted(_ast_symbols(formula_asts[symbol])):
            if dependency in formula_asts:
                walk(dependency, depth + 1, next_ancestors)

    for root in roots:
        walk(root, 0 if is_formula_symbol else 1, frozenset())
    candidates: list[CancellingFormula] = []
    for symbol, depth in depths.items():
        sampled = _strict_sample_range(sampled_formulas.get(symbol, ()), point_count)
        interval = intervals.get(symbol, _UNKNOWN_INTERVAL)
        if sampled is None or not _contains_zero_or_unbounded(interval):
            continue
        candidates.append(CancellingFormula(
            name=symbol, expression=formula_exprs[symbol],
            naive_lo=interval[0] if isinstance(interval, tuple) else None,
            naive_hi=interval[1] if isinstance(interval, tuple) else None,
            sampled_min=sampled[0], sampled_max=sampled[1], depth=depth,
            naive_state="bounded" if isinstance(interval, tuple) else "unbounded",
        ))
    candidates.sort(key=lambda item: (-item.depth, item.name))
    return tuple(candidates[:3]), inline


def _probe_points(form: Mapping[str, Any], names: Sequence[str]) -> list[dict[str, float]]:
    bounds = [(float(next(item["low"] for item in form.get("searched") or () if item.get("name") == name)),
               float(next(item["high"] for item in form.get("searched") or () if item.get("name") == name)))
              for name in names]
    midpoint = {name: (low + high) / 2 for name, (low, high) in zip(names, bounds)}
    corners = [dict(zip(names, values)) for values in itertools.product(*[(low, high) for low, high in bounds])]
    if len(corners) + 1 <= 64:
        return corners + [midpoint]
    points = [midpoint]
    for ratio in (0.25, 0.75):
        points.append({name: low + (high - low) * ratio for name, (low, high) in zip(names, bounds)})
    for point in corners:
        if point not in points:
            points.append(point)
        if len(points) == 64:
            break
    return points


def probe_denominators(form: Any, name: str) -> DenominatorProbe | None:
    """Sample every denominator in one formula over a deterministic subset of its searched box."""
    if not isinstance(form, Mapping):
        return None
    try:
        parameter_values: dict[str, float] = {"pi": math.pi}
        for item in form.get("parameters") or ():
            value = float(item["value"])
            if not math.isfinite(value):
                return None
            parameter_values[str(item["name"])] = value
        searched = list(form.get("searched") or ())
        names = sorted(str(item["name"]) for item in searched)
        if len(names) != len(searched) or len(set(names)) != len(names) or any(not name for name in names):
            return None
        for item in searched:
            low, high = float(item["low"]), float(item["high"])
            if not (math.isfinite(low) and math.isfinite(high) and low <= high):
                return None
        points = _probe_points(form, names)
        formulas: dict[str, tuple[Mapping[str, Any], str]] = {}
        formula_names: set[str] = set()
        for key in ("formulas", "balances"):
            for item in form.get(key) or ():
                if not isinstance(item, Mapping) or not isinstance(item.get("expr"), str):
                    continue
                symbol = str(item.get("name") or item.get("unknown") or "")
                if not symbol:
                    continue
                formulas[symbol] = (rhs_ast(str(item["expr"])), str(item["expr"]))
                if key == "formulas":
                    formula_names.add(symbol)
        if name not in formulas:
            return None
        formula_asts = {symbol: formulas[symbol][0] for symbol in formula_names if symbol in formulas}
        formula_exprs = {symbol: formulas[symbol][1] for symbol in formula_names if symbol in formulas}
        offending_ast, _ = formulas[name]
        denominator_nodes: dict[str, Mapping[str, Any]] = {}

        def collect(node: Any) -> None:
            if not isinstance(node, Mapping):
                return
            if node.get("kind") == "binary" and node.get("op") == "div":
                denominator = node.get("rhs")
                rendered = _render_rhs_ast(denominator)
                denominator_nodes.setdefault(rendered, denominator)
            for value in node.values():
                if isinstance(value, Mapping):
                    collect(value)
                elif isinstance(value, list):
                    for child in value:
                        collect(child)

        collect(offending_ast)
        if not denominator_nodes:
            return None
        values_by_denominator: dict[str, list[tuple[float, dict[str, float]]]] = {
            rendered: [] for rendered in denominator_nodes
        }
        sampled_formulas: dict[str, list[float]] = {symbol: [] for symbol in formula_asts}
        for point in points:
            env = {**parameter_values, **point}
            pending = dict(formulas)
            for _ in range(len(pending) + 1):
                progress = False
                for symbol, (ast, _expr) in tuple(pending.items()):
                    if not _ast_symbols(ast) <= env.keys():
                        continue
                    try:
                        value = eval_rhs_ast(ast, env)
                    except (ArithmeticError, ValueError):
                        continue
                    env[symbol] = value
                    if symbol in sampled_formulas:
                        sampled_formulas[symbol].append(value)
                    del pending[symbol]
                    progress = True
                if not progress:
                    break
            for rendered, node in denominator_nodes.items():
                if not _ast_symbols(node) <= env.keys():
                    return None
                try:
                    value = eval_rhs_ast(node, env)
                except (ArithmeticError, ValueError):
                    value = math.nan
                values_by_denominator[rendered].append((value, dict(point)))

        samples: dict[str, DenominatorSample] = {}
        for rendered, sampled in values_by_denominator.items():
            finite = [(value, point) for value, point in sampled if math.isfinite(value)]
            if finite:
                minimum = min(value for value, _ in finite)
                maximum = max(value for value, _ in finite)
                min_value, min_point = min(
                    finite, key=lambda item: (abs(item[0]), tuple(item[1][key] for key in sorted(item[1])))
                )
                min_abs = abs(min_value)
            else:
                minimum = maximum = min_abs = math.nan
                min_value, min_point = math.nan, dict(points[0])
            pole = next(((value, point) for value, point in sampled
                         if not math.isfinite(value) or abs(value) <= 1e-300), None)
            sym = denominator_nodes[rendered].get("kind") == "sym"
            denominator_name = str(denominator_nodes[rendered].get("name")) if sym else ""
            _field, definition = _formula_entry(form, denominator_name) if denominator_name else ("", "")
            is_pole = (pole is not None or not finite or (minimum <= 0 <= maximum))
            samples[rendered] = DenominatorSample(
                expression=rendered[:120], formula_expression=definition,
                minimum=minimum, maximum=maximum, minimum_abs=min_abs, point=min_point, points=len(points),
                pole_value=pole[0] if pole is not None else (min_value if is_pole else None),
                pole_point=pole[1] if pole is not None else (min_point if is_pole else None),
            )
        worst_rendered, worst = min(samples.items(), key=lambda item: (item[1].pole_value is None,
                                                                       item[1].minimum_abs))
        intervals = _formula_interval_environment(formula_asts, parameter_values, searched)
        cancelling, inline = _cancelling_formulas(denominator_nodes[worst_rendered], worst_rendered, formula_asts,
                                                  formula_exprs, intervals, sampled_formulas,
                                                  values_by_denominator[worst_rendered], len(points))
        return DenominatorProbe("DENOMINATOR_POLE" if worst.pole_value is not None
                                else "INTERVAL_DEPENDENCY_OVERAPPROXIMATION", tuple(samples.values()), worst,
                                cancelling, inline)
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError, RhsError):
        return None


def _zero_reaching_divisors(form: Any, name: str) -> list[tuple[str, list[tuple[str, float, float]]]]:
    """`(denominator, [(symbol, lo, hi)])` for each divisor WITHOUT any subtraction whose symbols' boxes reach zero: there
    the cause is that box, not correlated cancellation. Formula references are expanded; pure, never raises."""
    if not isinstance(form, Mapping):
        return []
    ranges = _form_ranges(form)
    composed: dict[str, Any] = {}

    def expand(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("kind") == "sym" and node.get("name") in composed:
                return composed[node["name"]]
            return {k: expand(v) for k, v in node.items()}
        return [expand(v) for v in node] if isinstance(node, list) else node

    def nodes(node: Any):
        if isinstance(node, dict):
            yield node
            for v in node.values():
                yield from nodes(v)
        elif isinstance(node, list):
            for v in node:
                yield from nodes(v)

    for item in [*(form.get("formulas") or ()), *(form.get("balances") or ())]:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("name") or item.get("unknown") or "")
        try:
            composed[key] = expand(rhs_ast(str(item.get("expr") or "")))
        except RhsError:
            continue
    roots = [composed[name]] if name in composed else list(composed.values())
    out: list[tuple[str, list[tuple[str, float, float]]]] = []
    for node in (n for root in roots for n in nodes(root)):
        if node.get("kind") != "binary" or node.get("op") != "div":
            continue
        inner = list(nodes(node.get("rhs")))
        if any(n.get("kind") == "unary" or n.get("op") == "sub"
               or (n.get("kind") == "const" and str(n.get("num")).startswith("-")) for n in inner):
            continue
        zero = sorted({(str(n["name"]), *ranges[n["name"]]) for n in inner
                       if n.get("kind") == "sym" and n.get("name") in ranges
                       and ranges[n["name"]][0] <= 0.0 <= ranges[n["name"]][1]})
        if not zero:
            continue
        try:
            text = render_expr(expr_of(node["rhs"]))
        except (ValueError, TypeError):
            text = ", ".join(z[0] for z in zero)
        if all(text != seen for seen, _ in out):
            out.append((text, zero))
    return out[:4]


def _unbounded_diagnostic(form: Any, combined: str, detail: str, *, code: str = "DERIVED_DOMAIN_UNBOUNDED") -> FormDiagnostic:
    """DERIVED_DOMAIN_UNBOUNDED / nonzero-denominator diagnostic with offending formula, field path and denominator chain."""
    m = _UNBOUNDED_NAME_RE.search(combined)
    name = m.group(1) if m else ""
    if not name and isinstance(form, Mapping):
        for key in ("formulas", "balances"):
            for item in reversed(list(form.get(key) or ())):
                if isinstance(item, Mapping) and "/" in str(item.get("expr") or ""):
                    cand = str(item.get("name") or item.get("unknown") or "")
                    if cand:
                        name = cand
                        break
            if name:
                break
    field, expr = _formula_entry(form, name) if name else ("", "")
    chain = _denominator_chain(form, name) if name else []
    where = (f" The verifier names formula '{name}' ({field}: {expr})" + (f"; it divides by: {'; '.join(chain)}" if chain else "")
             + ".") if name and expr else (f" Verifier detail: {detail}." if detail else "")
    zero = _zero_reaching_divisors(form, name)
    if zero:
        named = {z[0]: z for _text, items in zero for z in items}
        boxes = "; ".join(f"`{n}` with box [{lo:.6g}, {hi:.6g}]" for n, lo, hi in named.values())
        hint = (f"DIVISOR_REACHES_ZERO: the divisor `{zero[0][0]}` has no subtraction, so this is not a cancellation: it "
                f"reaches zero because the searched box of {boxes} includes zero. Give each such input a strictly positive "
                "lower bound (for a certified upstream output, use exactly its certified range).")
        text = (f"the verifier could not bound an intermediate formula ({code}: division crosses zero over the "
                "searched box)." + where + " " + hint)
        return FormDiagnostic(text, code=code, field=field, expression=expr, hint=hint,
                              symbols=tuple(named), diagnosis="DIVISOR_REACHES_ZERO")
    probe = probe_denominators(form, name) if name else None
    if probe is not None:
        worst = probe.worst
        minimum, maximum = f"{worst.minimum:.4g}", f"{worst.maximum:.4g}"
        denominator = worst.expression
        if probe.diagnosis == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION":
            sign = "positive" if worst.minimum > 0 else "negative"
            hint = (f"INTERVAL_DEPENDENCY_OVERAPPROXIMATION: the denominator `{denominator}` is strictly {sign} at all "
                    f"{worst.points} sampled points of the box (sampled min {minimum}, max {maximum}), but naive interval "
                    "arithmetic bounds each occurrence of a repeated variable independently, so a correlated difference "
                    "A(x) - B(x) encloses 0. Rewrite it as a SUM of strictly positive terms over the box: factor differences "
                    "of powers/products (a^n - b^n = (a - b)*(a^(n-1) + a^(n-2)*b + ... + b^(n-1)); with "
                    "x_outer = x_inner + delta the difference becomes delta*(positive sum)), or introduce strictly positive "
                    "intermediate formulas whose interval lower bound is > 0. Keep the same physics, units and box.")
            for item in probe.cancelling:
                naive = ("unknown" if item.naive_state == "unknown" else
                         "unbounded" if item.naive_state == "unbounded" else
                         f"[{item.naive_lo:.4g}, {item.naive_hi:.4g}]")
                sampled = f"[{item.sampled_min:.4g}, {item.sampled_max:.4g}]"
                hint += (f" The cancelling difference is in `{item.name} = {item.expression}` "
                         f"(naive interval {naive}, sampled {sampled}).")
            if probe.inline is not None:
                item = probe.inline
                naive = ("unknown" if item.naive_state == "unknown" else
                         "unbounded" if item.naive_state == "unbounded" else
                         f"[{item.naive_lo:.4g}, {item.naive_hi:.4g}]")
                hint += (f" The inline denominator `{item.expression}` has naive interval {naive} and sampled values "
                         f"[{item.sampled_min:.4g}, {item.sampled_max:.4g}].")
            hint += (" Splitting the difference into named parts or adding/subtracting other terms does not help: "
                     "the SUBTRACTION itself must be eliminated algebraically so every term of the rewritten "
                     "expression is strictly positive on the box.")
        else:
            point = ", ".join(f"{key}={value:.4g}" for key, value in sorted((worst.pole_point or {}).items()))
            hint = (f"DENOMINATOR_POLE: the denominator `{denominator}` reaches {worst.pole_value:.4g} at {{{point}}} "
                    f"(sampled min {minimum}, max {maximum}): a genuine zero/sign change lies inside the searched box. "
                    "The design box is locked, so do not narrow it: factoring cannot remove a true pole, and a difference in "
                    "a denominator must go. State an equivalent closed form whose denominators are sums of strictly "
                    "positive terms (for a removable singularity, a formulation that never divides by the difference).")
    else:
        hint = ("keep every denominator strictly positive on the searched box and spell it as a SUM of strictly positive "
                "terms: interval arithmetic treats repeated variables independently, so a correlated difference A(x) - B(x) "
                "can enclose 0 even when it is strictly positive. Factor the difference into positive terms or introduce "
                "strictly positive intermediate formulas whose interval lower bound is > 0; verify every searched bound is "
                "finite" + _fractional_base_hint(form))
    if probe is not None:
        hint += _fractional_base_hint(form)
    text = (f"the verifier could not bound an intermediate formula ({code}: division crosses zero over the "
            "searched box)." + where + " " + hint)
    return FormDiagnostic(text, code=code, field=field, expression=expr, hint=hint,
                          diagnosis=probe.diagnosis if probe else "")


def _coded(text: str, form: Any, code: str = "") -> FormDiagnostic:
    """Attach the verifier error code (and, for a form-level code, nothing more) to a plain repair text."""
    if not code:
        m = _CODE_IN_TEXT_RE.search(text)
        code = m.group(1) if m else ""
    return FormDiagnostic(text, code=code)



def _form_ranges(form: Any) -> dict[str, tuple[float, float]]:
    """symbol -> (lo, hi) of a Mode B form: searched inputs by their box, parameters as sealed constants (lo == hi)."""
    out: dict[str, tuple[float, float]] = {}
    if not isinstance(form, dict):
        return out
    for key in ("searched", "parameters"):
        items = form.get(key) or []
        items = list(items.values()) if isinstance(items, dict) else items
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("name"), str):
                continue
            try:
                if "value" in it:
                    out[it["name"]] = (float(it["value"]), float(it["value"]))
                elif "low" in it and "high" in it:
                    out[it["name"]] = (float(it["low"]), float(it["high"]))
            except (TypeError, ValueError):
                continue
    return out


def _healing_floor_diagnostic(form: Any, why: str) -> str:
    """NATIVE_HEALING_DOMAIN_MISMATCH: name the swept divisors under the verifier's 1e-12 floor (zero tokens) and the repair."""
    formulas = {str(f["name"]): f["expr"] for f in (form.get("formulas") or []) if isinstance(f, dict) and isinstance(f.get("name"), str)
                and isinstance(f.get("expr"), str)} if isinstance(form, dict) else {}
    found = divisor_floor_findings(formulas, _form_ranges(form))
    head = f"the verifier could not certify this form ({why}): a swept divisor can fall below its absolute 1e-12 floor"
    if not found:
        return head + ". Rescale the model so every swept divisor stays above 1e-12 (micro-scale SI values such as b*h^2 are not)."
    return head + ". " + " ".join(f"{f.detail}." for f in found[:3]) + " " + found[0].hint


def _fastpath_dry_run(form: dict[str, Any], *, refutation_ok: bool = False, pins: Any = None) -> str | None:
    """`_fastpath_dry_run_text` with the verifier's error code / offending entry attached (`FormDiagnostic`)."""
    out = _fastpath_dry_run_text(form, refutation_ok=refutation_ok, pins=pins)
    if out is None or isinstance(out, FormDiagnostic):
        return out
    return _coded(out, form)


def _fastpath_dry_run_text(form: dict[str, Any], *, refutation_ok: bool = False, pins: Any = None) -> str | None:
    """Run the real Mode B fast path (zero LLM calls) in a throwaway workspace; None only when the claim is certified
    (a discovery). A refused plan, an inconclusive run or a falsified claim comes back as repair feedback instead of
    spending a verified cycle on a form that cannot certify a component."""
    scratch = Path(tempfile.mkdtemp(prefix="artifax_preflight_"))
    try:
        raw = run_structured_fastpath(json.loads(json.dumps(form)), workspace_root=scratch, budget_hook=None,
                                      allow_bounded_repair=False, max_wall_clock_s=90.0)
        verdict = str(raw.get("verdict", ""))
        if verdict in ("VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"):
            # a certified claim becomes an ADMITTED component, and Level 1 refuses an admitted component that pins an unlocked
            # dimensional parameter: reject it here, at zero verifier cost. A falsified claim is negative evidence (0x15
            # ledger), not a component, so it is never subject to this gate.
            return pins
        if verdict == "VERIFIED_FALSIFICATION" and refutation_ok:
            return None  # a hypothesis the engineer deliberately asserted: its refutation is evidence for the 0x15 ledger
        if verdict == "VERIFIED_FALSIFICATION":
            return FormDiagnostic(
                "the verifier FALSIFIED this claim: it fails at some point of the stated box. A law is certified by a "
                "bound that holds on the WHOLE box, not by a design limit; restate the condition with the tightest "
                "bound that is true everywhere (evaluate the formula at the box corners), keeping the formulas",
                code="VERIFIED_FALSIFICATION",
            )
        why = raw.get("reason_code") or raw.get("failure_reason") or verdict
        detail = _planning_detail(raw)
        combined = f"{why} {detail}"
        insensitive = str(why) == "IDENTIFIABILITY_FAILED" or "CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS" in combined
        if insensitive:
            return (f"the verifier could not certify this form ({why}): a `searched` input or a formula "
                    "is not exercised by the claim. Keep in `searched` ONLY the inputs the claimed quantity depends on, "
                    "move every other quantity to `parameters` with its fixed value, and make the claim a comparison on "
                    "one formula that uses every searched input. If a downstream quotient algebraically cancels the "
                    "searched input, do not claim a bound on that cancelled quotient: claim the upstream quantity that "
                    "still depends on the searched input and leave the quotient as a derived formula or locked definition. "
                    "For a product M=x*E, certify a bound on M itself using x (for example M <= x*E_limit), not on E=M/x "
                    "while sweeping x")
        if "DERIVED_DOMAIN_UNBOUNDED" in combined:
            return _unbounded_diagnostic(form, combined, detail, code="DERIVED_DOMAIN_UNBOUNDED")
        if "FORMAL_EVIDENCE_UNVERIFIED" in combined and "nonzero denominator" in combined.lower():
            return _unbounded_diagnostic(form, combined, detail, code="FORMAL_EVIDENCE_UNVERIFIED")
        if "NATIVE_HEALING_DOMAIN_MISMATCH" in combined:
            return _healing_floor_diagnostic(form, str(why))
        if "E_DIMENSIONAL_MISMATCH" in combined:
            return (f"dimensional mismatch ({detail or why}): check that every formula's declared `unit` matches the "
                    "exact SI dimension of its expression and that added/subtracted/compared terms share the same unit"
                    + dimensional_repair_hint(combined, form))
        if "ORACLE_DIMENSION_MISMATCH" in combined:
            return ("the verifier could not build a dimensionally consistent oracle (ORACLE_DIMENSION_MISMATCH): in a "
                    "fixed-point/implicit balance every term of `expr` must carry exactly the unknown's own unit. Divide "
                    "a power or flux balance by the conductance/coefficient that converts it to the unknown's unit, keep "
                    "T^4 radiation and exp() terms dimensionless-consistent (exp takes a dimensionless argument), and "
                    "declare each parameter in the SI unit its role needs (e.g. 'W/(m^2*K^(5/4))' for a (T_b - T_a)^1.25 "
                    "coefficient)")
        if "NEWTON_CENTER_NOT_CONVERGED" in combined:
            return ("the fixed-point Newton solver hit the float64 residual floor (NEWTON_CENTER_NOT_CONVERGED): multiply "
                    "the zero_balance expression by a small dimensionless factor (for example 0.001 * (...)) so the "
                    "residual magnitude is O(1) and converges below 1e-13 while keeping the exact same root and SI unit")
        if "exact rational exponent" in combined:
            return ("the verifier could not certify this form (dimensional power requires an exact rational exponent): "
                    "write the exponent as a literal decimal number inside the expression (x^1.35), not a named parameter "
                    "or an expression; a dimensional base is allowed (its unit becomes the exact rational power, e.g. "
                    "(T_b - T_a)^1.25 is K^(5/4)), so declare the coefficient in the matching unit and keep the base "
                    "strictly positive")
        if str(why) == "SI_OR_SEMANTIC_MISMATCH":
            names: list[str] = []
            _declared_names(form, names)
            bad = sorted({n for n in names if n in _RESERVED_FORM_SYMBOLS})
            if bad:
                return (f"the verifier could not certify this form (SI_OR_SEMANTIC_MISMATCH): `{', '.join(bad)}` is a symbol "
                        "the verifier reserves (the time axis / a constant). Rename it in EVERY entry of the form "
                        f"(`{bad[0]}_var`) and keep the physics, units and bounds unchanged")
        return f"the verifier could not certify this form ({why}){': ' + detail if detail else ''}"
    except Exception as exc:  # noqa: BLE001 - a dry run must never raise into the control loop
        return f"{type(exc).__name__}: {str(exc)[:300]}"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def binding_from_inventory(inventory: Mapping[str, Any]) -> dict[str, Any]:
    """The symbol-binding context of a projection call, taken from the same inventory the prompt already carries: the locked
    constants (name -> [value, unit]), the locked design variables, the certified upstream outputs and the epistemic scope."""
    if "locked_constant_values" not in inventory:
        return {}     # the caller did not state the locked symbol set: nothing can be judged unbound
    return {"locked_constants": {str(n): (v[0], v[1]) for n, v in (inventory.get("locked_constant_values") or {}).items()},
            "design_variables": sorted(str(n) for n in (inventory.get("design_variables") or ())),
            "active_ports": sorted(str(p) for p in (inventory.get("certified_outputs", inventory.get("active_ports")) or ())),
            "scope": str(inventory.get("epistemic_scope") or "STANDARD_PHYSICS"),
            "certified_ranges": dict(inventory.get("certified_output_ranges") or {})}


def pinned_parameter_diagnostic(form: Any, binding: Mapping[str, Any]) -> "FormDiagnostic | None":
    """Zero-cost Level-1 twin: a dimensional form `parameter` that is not a locked constant, a universal constant or a design
    variable is rejected HERE, naming every unbound symbol, the valid bound symbols and the three legal repairs, instead of
    after a paid Falsum run (`L1_UNBOUND_PINNED_PARAMETER`). `gate_l1_static` stays the strict defence in depth."""
    if not isinstance(form, Mapping):
        return None
    locked = {n: (v[0], v[1]) for n, v in (binding.get("locked_constants") or {}).items()}
    dvs = frozenset(binding.get("design_variables") or ())
    bad = unlicensed_form_parameters(form.get("parameters"), locked, dvs, str(binding.get("scope") or "STANDARD_PHYSICS"))
    if not bad:
        return None
    names = ", ".join(i.name for i in bad)
    pins = "; ".join(f"{i.name} = {i.value:g} {i.unit}" for i in bad)
    valid_c = "; ".join(f"{n} = {v[0]:g} {v[1]}" for n, v in sorted(locked.items())[:14]) or "(none)"
    ports = list(binding.get("active_ports") or ())
    hint = (f"UNBOUND PINNED PARAMETER(S): {names} ({pins}). DO NOT pin these as fixed numbers. Valid bound symbols: locked "
            f"constants [{valid_c}]; design variables {sorted(dvs)}; certified upstream outputs {ports[:12] or '(none)'}. "
            "Repair by ONE of: (a) replace the parameter by the locked constant of the same dimension (use its exact name "
            "and value); (b) if it is a dimensionless or derived quantity, write it as a numeric literal inside a formula "
            "or compute it from locked constants; (c) declare it in `searched` over a physically justified box (it is then "
            "an input wired from a design variable or an upstream certified output), never as a fixed parameter. Never "
            "invent endpoint parameters such as x_min/x_max: a searched design variable already owns its endpoints; use x "
            "itself in the formula whose endpoint bound is being certified.")
    return FormDiagnostic(f"L1_UNBOUND_PINNED_PARAMETER: {pins} is not a locked TaskSpec constant, a universal constant or a "
                          f"design variable. {hint}", code="L1_UNBOUND_PINNED_PARAMETER", field=f"parameters[{bad[0].name}]",
                          expression=f"{bad[0].name}={bad[0].value:g} {bad[0].unit}", hint=hint,
                          symbols=tuple(i.name for i in bad))


def _with_certified_ranges(problem: Any, binding: Mapping[str, Any] | None) -> Any:
    """Name the certified reachable range of each zero-reaching divisor that an upstream law produces."""
    if getattr(problem, "diagnosis", "") != "DIVISOR_REACHES_ZERO" or not binding:
        return problem
    ranges = binding.get("certified_ranges") or {}
    known = [f"{s} is certified to lie in [{float(ranges[s][0]):.6g}, {float(ranges[s][1]):.6g}] {ranges[s][2]}"
             for s in problem.symbols if s in ranges]
    if not known:
        return problem
    more = " Upstream certified ranges: " + "; ".join(known) + "."
    return FormDiagnostic(str(problem) + more, code=problem.code, field=problem.field, expression=problem.expression,
                          hint=problem.hint + more, symbols=problem.symbols, diagnosis=problem.diagnosis)


def preflight_form(form: Any, *, target_id: str | None = None, deep: bool = False,
                   refutation_ok: bool = False, binding: Mapping[str, Any] | None = None) -> str | None:
    """Zero-token dry compile. Returns None when the form compiles cleanly, else concise compiler diagnostics.

    `deep=True` additionally executes the real Mode B fast path in a scratch directory (still zero LLM tokens): it catches
    refusals only planning discovers, e.g. a claim already entailed by the declared brackets (TAUTOLOGICAL_TARGET).
    A falsified claim is repair feedback during projection; with `refutation_ok` (a hypothesis the engineer asserted
    verbatim) it is let through so its refutation reaches the 0x15 ledger."""
    if not is_target_form_payload(form):
        return "the payload is not an invar.form.*.v1 object (missing or wrong schema_version)"
    if target_id is not None and form.get("schema_version") != expected_schema_version(target_id):
        return f"schema_version must be exactly {expected_schema_version(target_id)!r} for target {target_id}"
    pins = pinned_parameter_diagnostic(form, binding) if binding else None
    if pins is not None and not (deep and refutation_ok):
        return pins
    try:
        question = render_form_question(form)
        cand = evaluate_payload(0, "artifax_preflight", json.loads(json.dumps(form)), prompt=question)
    except Exception as exc:  # noqa: BLE001 - a dry compile must never raise into the control loop
        return f"{type(exc).__name__}: {str(exc)[:300]}"
    if cand.clean:
        problem = _fastpath_dry_run(form, refutation_ok=refutation_ok, pins=pins) if deep else None
        return _with_certified_ranges(problem, binding)
    if cand.compile is not None and not cand.compile.ok:
        diags = "; ".join(f"{d.error_code} ({d.offending_collection}:{d.offending_id}): {d.math_explanation}"[:260]
                          for d in cand.compile.diagnostics[:4])
        if diags:
            first = cand.compile.diagnostics[0]
            extra = dimensional_repair_hint(diags, form)
            if str(first.error_code) == "E_UNDEFINED_SYMBOL":
                extra += (" Every symbol used in a condition/extremum must be declared exactly once as a `formula`, "
                          "`searched` input or `parameter` with that exact spelling. If it is a derived quantity, add a "
                          "formula entry for that exact name and unit before referencing it; do not reference "
                          "formula-name_min/name_max helper symbols unless you declare them as formulas too.")
                extra += _valid_symbol_inventory_hint(form, binding)
            source_field, source_expr, source_symbol, source_unit = _source_entry_for_diagnostic(
                form, str(first.offending_collection), str(first.offending_id))
            field = source_field or f"{first.offending_collection}[{first.offending_id}]"
            if str(first.error_code) == "E_DIMENSIONAL_MISMATCH":
                detail = _dimensional_mismatch_detail(form, source_field, source_expr, source_symbol, source_unit)
                if detail and detail.strip() not in extra:
                    extra += detail
            return FormDiagnostic(
                f"compile pass '{cand.compile.failed_pass}' rejected the form: {diags}" + extra,
                code=str(first.error_code), field=field, expression=source_expr,
                hint=extra.strip(), symbols=(source_symbol,) if source_symbol else ())
    if cand.compile is not None and cand.compile.early_verdict:
        return f"the form was classified {cand.compile.early_verdict}; it must be a formalised claim (verdict FORMALISED)"
    digest = structured_error_digest([cand])
    items = cand.error_items or ()
    first_item = items[0] if items else None
    return FormDiagnostic(digest, code=str(first_item.code) if first_item is not None else "",
                          field=str(first_item.path) if first_item is not None else "")
