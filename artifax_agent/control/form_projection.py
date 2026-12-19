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

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping

from hypo_verify.api.embedded import render_form_question, run_structured_fastpath
from hypo_verify.nl.sample import evaluate_payload, structured_error_digest
from hypo_verify.nl.target_schemas import FORM_BY_TARGET, form_wire_schema, is_target_form_payload

from ..consistency.pinned_params import unlicensed_form_parameters
from ..schemas.llm_io import TargetId
from ..sim.lowering import INTRINSICS

__all__ = ["binding_from_inventory", "pinned_parameter_diagnostic", "target_schema", "expected_schema_version", "form_guidance", "preflight_form", "FormPreflightError",
           "FormDiagnostic", "MODE_B_TARGETS", "disambiguate_case_collisions"]

MODE_B_TARGETS = tuple(t for t in TargetId.__args__ if t in FORM_BY_TARGET)  # type: ignore[attr-defined]

_COMMON = (
    "Encode ONLY what the engineer concluded; add no physics, numbers or names. ASCII infix expressions over declared "
    "names; operators + - * / ^ (fractional exponents such as (M_0 - 1)^1.35 are fine); functions: {funcs}. "
    "Units are SI labels such as 'K', 'W', 'm', 'm^2', 'W/(m^2*K)', 'Pa', or '1' for dimensionless, and every formula's "
    "`unit` must be the unit its expression really has. Numeric fields are plain decimal strings in the stated unit "
    "(never '1e5' or '10,000'). `source_quote` is ONE self-contained sentence that restates the claim with its "
    "numeric bound and every searched range; `claim_unit` is the claim bound's unit. Every `searched` input "
    "MUST feed a formula that the claim depends on (an unused searched input fails identifiability), and the quote states "
    "the single numeric bound only, never a value range of an output (no 'a <= pi <= b'). A claim is a "
    "bound TRUE on the whole box: evaluate the formulas at the box corners and state the tightest true bound, in one unit. Write a fractional exponent as a literal decimal (x^1.35), never "
    "a named parameter. A dimensional base to a rational power keeps an exact rational unit ((T_b - T_a)^1.25 is "
    "K^(5/4), coefficient 'W/(m^2*K^(5/4))'); keep such a base positive (dT_lo > 0). exp()/ln() take a dimensionless "
    "argument (alpha*dT, alpha in 'K^-1'). Intervals bound each occurrence of a variable INDEPENDENTLY: never divide by a "
    "difference of products that share variables, (b*h^3 - b_in*h_in^3); factor it into positive factors, b*h^3*(1 - X), "
    "and give every searched ratio a strictly positive floor. One quantity per `formulas` entry.")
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

    def __new__(cls, text: str, *, code: str = "", field: str = "", expression: str = "", hint: str = "",
                symbols: tuple[str, ...] = ()) -> "FormDiagnostic":
        obj = super().__new__(cls, text)
        obj.code, obj.field, obj.expression, obj.hint = code, field, expression, hint
        obj.symbols = symbols
        return obj

    def fingerprint(self, limit: int = 170) -> str:
        """Compact cross-cycle memory of this failure: code, entry, expression (never model prose)."""
        parts = [p for p in (self.code, f"{self.field}={self.expression}" if self.expression else self.field) if p]
        return " ".join(" ".join(parts).split())[:limit]


def diagnostic_fields(problem: Any) -> dict[str, str]:
    """`{code, field, expression, hint}` of a preflight problem (empty strings for a plain-text diagnostic)."""
    return {k: str(getattr(problem, k, "") or "") for k in ("code", "field", "expression", "hint")}


def render_repair_feedback(problem: Any, *, limit: int = 1400) -> str:
    """The exact structured diagnostic for the retry prompt: error code, offending field, offending expression, then the
    verifier's own text. Nothing is shortened below `limit` characters (the v1.6 loop cut it at 900 and dropped the path)."""
    f = diagnostic_fields(problem)
    head = [f"ERROR CODE: {f['code']}" if f["code"] else "", f"OFFENDING FIELD: {f['field']}" if f["field"] else "",
            f"OFFENDING EXPRESSION: {f['expression']}" if f["expression"] else ""]
    body = "\n".join(x for x in head if x)
    text = str(problem)
    return (body + ("\n" if body else "") + "VERIFIER DIAGNOSTIC: " + text)[:limit]


_RESERVED_FORM_SYMBOLS = frozenset({"t", "pi"})  # mirrors service.lock_domain.RESERVED_SYMBOLS (layer 4 cannot import layer 5)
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
    """`['I = (b*h^3 - b_in*h_in^3)/12', ...]`: the definitions of the formulas a quotient divides by, resolved up to `depth`
    levels, so the repair prompt shows WHERE the zero-crossing denominator comes from (pure, never raises)."""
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


def _unbounded_diagnostic(form: Any, combined: str, detail: str) -> FormDiagnostic:
    """DERIVED_DOMAIN_UNBOUNDED with the offending formula, its field path and the denominator chain behind it."""
    m = _UNBOUNDED_NAME_RE.search(combined)
    name = m.group(1) if m else ""
    field, expr = _formula_entry(form, name) if name else ("", "")
    chain = _denominator_chain(form, name) if name else []
    where = (f" The verifier names formula '{name}' ({field}: {expr})" + (f"; it divides by: {'; '.join(chain)}" if chain else "")
             + ".") if name and expr else (f" Verifier detail: {detail}." if detail else "")
    hint = ("keep every denominator strictly positive on the searched box and spell it as a PRODUCT of positive factors: "
            "interval arithmetic treats repeated variables independently, so a difference such as b*h^3 - b_in*h_in^3 encloses 0 "
            "even when it is positive. Factor shared variables out (b*h^3*(1 - X) with X a dimensionless formula whose box stays "
            "strictly below 1) and give each searched ratio a box that excludes the value where the denominator collapses "
            "(e.g. a strictly positive lower bound); verify every searched bound is finite" + _fractional_base_hint(form))
    text = ("the verifier could not bound an intermediate formula (DERIVED_DOMAIN_UNBOUNDED: division crosses zero over the "
            "searched box)." + where + " " + hint)
    return FormDiagnostic(text, code="DERIVED_DOMAIN_UNBOUNDED", field=field, expression=expr, hint=hint)


def _coded(text: str, form: Any, code: str = "") -> FormDiagnostic:
    """Attach the verifier error code (and, for a form-level code, nothing more) to a plain repair text."""
    if not code:
        m = _CODE_IN_TEXT_RE.search(text)
        code = m.group(1) if m else ""
    return FormDiagnostic(text, code=code)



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
            return ("the verifier FALSIFIED this claim: it fails at some point of the stated box. A law is certified by a "
                    "bound that holds on the WHOLE box, not by a design limit; restate the condition with the tightest "
                    "bound that is true everywhere (evaluate the formula at the box corners), keeping the formulas")
        why = raw.get("reason_code") or raw.get("failure_reason") or verdict
        if str(why) == "IDENTIFIABILITY_FAILED":
            return ("the verifier could not certify this form (IDENTIFIABILITY_FAILED): a `searched` input or a formula "
                    "is not exercised by the claim. Keep in `searched` ONLY the inputs the claimed quantity depends on, "
                    "move every other quantity to `parameters` with its fixed value, and make the claim a comparison on "
                    "one formula that uses every searched input")
        detail = _planning_detail(raw)
        combined = f"{why} {detail}"
        if "DERIVED_DOMAIN_UNBOUNDED" in combined:
            return _unbounded_diagnostic(form, combined, detail)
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
            "scope": str(inventory.get("epistemic_scope") or "STANDARD_PHYSICS")}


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
            "an input wired from a design variable or an upstream certified output), never as a fixed parameter.")
    return FormDiagnostic(f"L1_UNBOUND_PINNED_PARAMETER: {pins} is not a locked TaskSpec constant, a universal constant or a "
                          f"design variable. {hint}", code="L1_UNBOUND_PINNED_PARAMETER", field=f"parameters[{bad[0].name}]",
                          expression=f"{bad[0].name}={bad[0].value:g} {bad[0].unit}", hint=hint,
                          symbols=tuple(i.name for i in bad))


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
        return _fastpath_dry_run(form, refutation_ok=refutation_ok, pins=pins) if deep else None
    if cand.compile is not None and not cand.compile.ok:
        diags = "; ".join(f"{d.error_code} ({d.offending_collection}:{d.offending_id}): {d.math_explanation}"[:260]
                          for d in cand.compile.diagnostics[:4])
        if diags:
            first = cand.compile.diagnostics[0]
            return FormDiagnostic(
                f"compile pass '{cand.compile.failed_pass}' rejected the form: {diags}" + dimensional_repair_hint(diags, form),
                code=str(first.error_code), field=f"{first.offending_collection}[{first.offending_id}]",
                hint=dimensional_repair_hint(diags, form).strip())
    if cand.compile is not None and cand.compile.early_verdict:
        return f"the form was classified {cand.compile.early_verdict}; it must be a formalised claim (verdict FORMALISED)"
    digest = structured_error_digest([cand])
    items = cand.error_items or ()
    first_item = items[0] if items else None
    return FormDiagnostic(digest, code=str(first_item.code) if first_item is not None else "",
                          field=str(first_item.path) if first_item is not None else "")
