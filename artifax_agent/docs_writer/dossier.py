"""DESIGN_DOSSIER.md writer (Layer 5, zero LLM): seven fixed sections, atomically replaced every cycle.

The verdict banner reads CERTIFIED strictly iff the absorbing verdict ends in _CERTIFIED.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, Sequence, Iterable

from ..schemas.system_ir import DESIGN_VAR, SlotRole, SystemModelIR
from ..schemas.task_spec import TaskSpec

__all__ = ["DossierData", "read_assumed_laws", "read_assumed_values", "read_validity_notes", "component_validity_notes", "render_dossier",
           "write_dossier"]


@dataclass
class DossierData:
    task: TaskSpec
    ir: SystemModelIR | None
    verdict: str | None
    verdict_reason: str
    cycle_id: int
    front: Sequence[Mapping[str, Any]] = ()
    vault_receipts: Mapping[str, tuple[str, str]] = field(default_factory=dict)  # component -> (run id, manifest)
    supersessions: Sequence[Mapping[str, Any]] = ()
    refutations: Sequence[Any] = ()
    bottlenecks: Sequence[Mapping[str, Any]] = ()
    certified_bounds: Mapping[str, float] = field(default_factory=dict)
    infeasibility: Mapping[str, Any] | None = None
    spend_usd: float = 0.0
    epistemic_scope: str = "STANDARD_PHYSICS"
    shbt_pack_blake3: str | None = None
    standard_infeasibility_cert: str | None = None
    problem_space: Mapping[str, Any] | None = None  # persisted ProblemSpaceMap (control.problem_space), else None
    coverage: Mapping[str, Any] | None = None  # sim.coverage.CoverageReport.to_dict() of the ACTIVE snapshot, else None
    optimizer: Mapping[str, Any] | None = None  # compiled-simulator optimize response for the ACTIVE snapshot, else None
    assumed_laws: Sequence[str] = ()  # left-hand symbols of governing laws the AI assumed (web provenance)
    assumed_approved: bool = False    # the user launched the run from a card that listed them
    assumed_values: Sequence[str] = ()  # constants, ranges and limits the user did not state
    validity_notes: Sequence[str] = ()  # empirical ranges the design box leaves, or that are undeclared


def _provenance_of(workspace: Path) -> dict[str, Any] | None:
    """The lock-time record of a workspace; a revision without one of its own inherits its nearest ancestor's."""
    ws = Path(workspace)
    for _ in range(16):
        web = ws / ".artifax" / "web"
        try:
            record = json.loads((web / "provenance.json").read_text(encoding="utf-8"))
            return record if isinstance(record, dict) else None
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return None
        try:
            name = str(json.loads((web / "parent_link.json").read_text(encoding="utf-8")).get("project_id") or "")
        except (OSError, ValueError, AttributeError):
            break
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            break
        ws = ws.parent / name
    return None


def _constant_value(node: Any) -> Fraction | None:
    """The number a constant sub-expression states (the compiler writes 0.8 as 4 / 5), else None."""
    if not isinstance(node, dict):
        return None
    if node.get("kind") == "const":
        return Fraction(int(str(node.get("num", 0))), int(str(node.get("den", 1))))
    if node.get("kind") == "unary":
        value = _constant_value(node.get("arg"))
        return None if value is None else -value
    if node.get("kind") == "binary" and node.get("op") == "div":
        top, bottom = _constant_value(node.get("lhs")), _constant_value(node.get("rhs"))
        return top / bottom if top is not None and bottom else None
    return None


def _fitted_exponents(node: Any) -> list[str]:
    """Exponents of an AST that no closed-form derivation produces (not halves or thirds): the mark of a fitted law."""
    if isinstance(node, list):
        return [x for v in node for x in _fitted_exponents(v)]
    if not isinstance(node, dict):
        return []
    found = [x for v in node.values() for x in _fitted_exponents(v)]
    if node.get("kind") == "binary" and node.get("op") == "pow":
        value = _constant_value(node.get("rhs"))
        if value is not None and value.denominator not in (1, 2, 3):
            found.append(f"{float(value):g}")
    return found


def component_validity_notes(ir: Any) -> list[str]:
    """Disclose certified components that are fitted correlations: the certificate proves their arithmetic over the input
    box, not that the fit holds there."""
    out: list[str] = []
    for c in getattr(ir, "components", None) or ():
        exponents = dict.fromkeys(x for eq in c.equations for x in _fitted_exponents(eq.get("expr")))
        if not exponents:
            continue
        box = "; ".join(f"{p.name} in [{p.domain_lo:.3g}, {p.domain_hi:.3g}]" for p in c.ports_with_role(SlotRole.INPUT_PORT)
                        if p.domain_lo is not None and p.domain_hi is not None)
        out.append(f"{c.component_id}: fitted correlation (exponent {', '.join(exponents)}), used over {box or 'its input box'}"
                   "; its empirical validity range was not checked (unverified)")
    return out[:8]


def read_validity_notes(workspace: Path) -> list[str]:
    try:
        notes = json.loads((Path(workspace) / ".artifax" / "validity.json").read_text(encoding="utf-8"))
        return [str(x)[:300] for x in notes][:12] if isinstance(notes, list) else []
    except (OSError, ValueError):
        return []


PROPOSED_LAWS_FILE = "proposed_laws.json"


def _users_own_expression(symbol: str, rhs: str, task: Any) -> bool:
    """The user wrote this expression as the left side of that very limit ("stiffness ratio t / R >= 0.025"), so the
    law that names it is theirs even when the lock recorded no definition for the metric."""
    while rhs.startswith("(") and rhs.endswith(")") and rhs[1:-1].find(")") >= rhs[1:-1].find("("):
        rhs = rhs[1:-1].strip()
    tokens = [re.sub(r"^(t|pi)_var\d*$", r"\1", x) for x in re.findall(r"[A-Za-z_]\w*|\d+(?:\.\d+)?|\S", rhs)]
    if not set(tokens) & set("*/^+-"):
        return False
    written = r"\s*".join(map(re.escape, tokens))
    goal = str(getattr(task, "raw_goal_text", "") or "").replace("≤", "<=").replace("≥", ">=")
    for con in task.constraints:
        if str(con.metric_port).rsplit(".", 1)[-1] != symbol or con.threshold is None:
            continue
        for m in re.finditer(rf"(?<![A-Za-z0-9_.]){written}\s*([<>])=?\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", goal):
            before = goal[:m.start()].rstrip()[-1:]
            if ((not before or before not in "*/^+-") and m.group(1) == con.comparator[0]
                    and float(m.group(2)) == float(con.threshold)):
                return True
    return False


def proposed_laws(task: Any, ir: Any, bound: Iterable[str]) -> list[dict[str, str]]:
    """The laws the model wrote while the run was working: a certified component that was not read off the lock or the
    sealed pack and that computes a quantity no locked law gives. Its certificate proves the arithmetic, not the physics."""
    stated = {e.lhs_expr.strip() for e in getattr(task, "governing_equations", ()) or ()}
    stated |= {str(x.metric_port).rsplit(".", 1)[-1] for x in (*task.objectives, *task.constraints)
               if getattr(x, "definition_expr", None)}
    known = set(bound)
    out: list[dict[str, str]] = []
    for c in getattr(ir, "components", None) or ():
        if c.component_id in known:
            continue
        for eq in c.equations:
            symbol = str(eq.get("target") or eq.get("unknown") or eq.get("state") or "")
            if not symbol or symbol in stated or any(x["symbol"] == symbol for x in out):
                continue
            body = eq.get("expr") or eq.get("rate")
            infix = _ast_to_infix(body) if body else ""
            if infix and _users_own_expression(symbol, infix.strip(), task):
                continue
            out.append({"symbol": symbol, "text": f"{symbol} = {infix}" if infix else symbol})
    return out


def read_proposed_laws(workspace: Path) -> list[dict[str, str]]:
    try:
        rows = json.loads((Path(workspace) / ".artifax" / PROPOSED_LAWS_FILE).read_text(encoding="utf-8"))
        return [{"symbol": str(x["symbol"]), "text": str(x["text"])[:300]} for x in rows][:24]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def read_assumed_laws(workspace: Path) -> tuple[list[str], bool]:
    """(symbols of the AI-assumed governing laws, whether the user approved them at launch) recorded for a workspace.
    Presentation metadata only."""
    record = _provenance_of(workspace) or {}
    try:
        locked = [str(x["symbol"]) for x in record.get("laws", ()) if x.get("source") == "assumed"]
        judged = {str(x["symbol"]) for x in record.get("laws", ())}     # the lock-time record decides what it covers
        run = [x["symbol"] for x in read_proposed_laws(workspace) if x["symbol"] not in judged]
        return list(dict.fromkeys(locked + run)), bool(record.get("approved")) and not run
    except (KeyError, TypeError, AttributeError):
        return [], False


def read_assumed_values(workspace: Path) -> list[str]:
    """The constants, variable ranges and limits of the sealed task that the user did not state, in readable form."""
    record = _provenance_of(workspace) or {}
    out: list[str] = []
    try:
        unit = lambda u: "" if u in (None, "", "1") else f" {u}"  # noqa: E731
        for c in record.get("constants", ()):
            if c.get("source") == "assumed":
                out.append(f"constant {c['name']} = {float(c['value']):g}{unit(c.get('unit'))}")
        for b in record.get("bounds", ()):
            ends = [e for e in ("lo", "hi") if b.get(f"{e}_source") == "assumed"]
            if ends:
                which = "range" if len(ends) == 2 else {"lo": "lower bound of", "hi": "upper bound of"}[ends[0]]
                out.append(f"{which} {b['name']} in [{float(b['lo']):g}, {float(b['hi']):g}]{unit(b.get('unit'))}")
        for k in record.get("constraints", ()):
            if k.get("source") == "assumed":
                out.append(f"limit {k['metric']} {k['cmp']} {k['rhs']}{unit(k.get('unit'))}")
    except (KeyError, TypeError, ValueError, AttributeError):
        return []
    return out


def _f(v: Any) -> str:
    try:
        return f"{float(v):.6g}"
    except (TypeError, ValueError):
        return "n/a" if v is None else str(v)


#: ASCII spellings of Greek letters as identifier heads (`sigma_max`, `rho`, `Delta_T`)
_GREEK = {name: "\\" + name for name in (
    "alpha beta gamma delta epsilon zeta eta theta kappa lambda mu nu xi pi rho sigma tau phi chi psi omega "
    "Gamma Delta Theta Lambda Xi Sigma Phi Psi Omega").split()} | {"eps": "\\varepsilon", "varepsilon": "\\varepsilon"}


def _ident_to_latex(name: str) -> str:
    """Format an ASCII identifier for KaTeX: `T_base` -> `T_{\\mathrm{base}}`, `q_aero` -> `q_{\\mathrm{aero}}`."""
    if "_" not in name:
        return _GREEK.get(name, name)
    head, tail = name.split("_", 1)
    head = _GREEK.get(head, head)
    safe_tail = tail.replace("_", r"\_")
    return f"{head}_{{\\mathrm{{{safe_tail}}}}}"


def _expr_to_latex(expr: str) -> str:
    """Deterministic ASCII-infix -> valid KaTeX LaTeX (zero eval, safe against pipe/dollar injection)."""
    s = str(expr or "").strip().replace("$", "").replace("|", r"\vert ").replace("**", "^")
    # Convert identifiers containing underscores into clean KaTeX subscripts
    s = re.sub(r"(?<![\\A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]*)\b", lambda m: _ident_to_latex(m.group(1)), s)
    s = re.sub(r"\bsqrt\s*\(", r"\\sqrt(", s)
    s = s.replace("<=", r"\le ").replace(">=", r"\ge ").replace("*", r" \cdot ")
    # Convert \sqrt(...) with balanced parens to \sqrt{...} when simple
    out = []
    i = 0
    while i < len(s):
        if s.startswith(r"\sqrt(", i):
            depth, j = 1, i + 6
            while j < len(s) and depth > 0:
                if s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                out.append(r"\sqrt{" + s[i + 6:j - 1] + "}")
                i = j
                continue
        out.append(s[i])
        i += 1
    s = "".join(out)
    return _brace_exponents(s)


def _brace_exponents(s: str) -> str:
    """KaTeX raises only the next token: `^1.35`, `^-1` and a balanced `^(5/4)` all become `^{...}`."""
    out: list[str] = []
    i = 0
    while i < len(s):
        if s.startswith("^(", i):
            depth, j = 1, i + 2
            while j < len(s) and depth > 0:
                depth += {"(": 1, ")": -1}.get(s[j], 0)
                j += 1
            if depth == 0:
                out.append("^{" + _brace_exponents(s[i + 2:j - 1]) + "}")
                i = j
                continue
        m = re.compile(r"\^(-?[0-9]+(?:\.[0-9]+)?)").match(s, i)
        if m:
            out.append("^{" + m.group(1) + "}")
            i = m.end()
            continue
        out.append(s[i])
        i += 1
    return "".join(out)


def _ast_to_infix(node: Mapping[str, Any]) -> str:
    """Render an invar.expr.v1 dict AST to readable ASCII infix for the dossier."""
    from hypo_verify.ir.expr_ast import render_expr
    from ..composition.system_ir import expr_of
    try:
        return render_expr(expr_of(node))
    except Exception:
        return ""


def _certified_edge_notes(ir: SystemModelIR, front: Sequence[Mapping[str, Any]]) -> list[str]:
    """Designs on the edge of a certified input range that is narrower than the declared one. Nothing is widened: what
    lies past the edge was not certified, and the reader is told that a better design may be there."""
    declared = {d.name: (d.lo, d.hi) for d in ir.design_variables}
    ports = {(c.component_id, p.name): p for c in ir.components for p in c.ports}
    notes: dict[tuple[str, str], str] = {}
    for w in ir.wires:
        port = ports.get((w.dst_component, w.dst_port))
        if w.src_component != DESIGN_VAR or port is None or (w.unit_scale, w.unit_offset) != (1.0, 0.0):
            continue
        lo, hi = declared[w.src_port]
        tol = 1e-3 * (hi - lo)
        for edge, bound, end in ((port.domain_lo, lo, "lower"), (port.domain_hi, hi, "upper")):
            narrower = edge is not None and abs(edge - bound) > tol
            if narrower and any(abs(float((p.get("design") or {}).get(w.src_port, math.inf)) - edge) <= tol
                                for p in front):
                notes[(w.src_port, end)] = (
                    f"- Certified edge reached: a listed design sits at {w.src_port} = {_f(edge)}, the {end} edge of what was "
                    f"certified, short of the declared {end} bound {_f(bound)}. Designs beyond that edge were not certified, "
                    "so a better one may lie there.")
    return [notes[k] for k in sorted(notes)]


def _coverage_section(cov: Mapping[str, Any] | None, has_front: bool) -> list[str]:
    """v1.5 P1-A: what part of the declared design box the certified front speaks for (never silently omitted)."""
    out = ["", "### Certified Design-Space Coverage", ""]
    if not cov:
        out.append("Not measured for the active model snapshot (no closed certified model, or coverage unavailable)."
                   if not has_front else "Not measured for the active model snapshot.")
        return out
    if cov.get("error"):
        out.append(f"NOT MEASURED: the coverage probe failed ({cov['error']}). The front above must not be read as covering "
                   "the declared design box.")
        return out
    out += ["| Design variable | Declared box | Certified hull | Axis coverage | Uncovered intervals |",
            "| --- | --- | --- | --- | --- |"]
    for a in cov.get("axes") or ():
        hull = f"[{_f(a['cert_lo'])}, {_f(a['cert_hi'])}]" if a.get("cert_lo") is not None else "none"
        unc = "; ".join(f"[{_f(lo)}, {_f(hi)}]" for lo, hi in a.get("uncovered") or ()) or "none"
        out.append(f"| {a['name']} | [{_f(a['task_lo'])}, {_f(a['task_hi'])}] | {hull} | {a['ratio']:.1%} | {unc} |")
    out += ["",
            f"- Certified box fraction: {cov['box_fraction']:.1%} of {cov['samples']} stratified probes "
            f"(every component inside its certified box)",
            f"- Constraint-feasible designs inside the certified region (sampled): {cov['feasible_fraction']:.1%} "
            f"({cov['feasible_certified']} of {cov['feasible']} feasible probes)",
            f"- Coverage gate: {'PASSED' if cov.get('ok') else 'FAILED'} (at most {cov.get('tolerance', 0.02):.0%} of the "
            "constraint-feasible probes may lie outside the certified region)",
            "- Measured by deterministic probing of the compiled simulator, not proved: resolution is 1/"
            f"{cov['samples']} of each axis."]
    for b in cov.get("breaches") or ():
        out.append(f"- Gap: `{b['component_id']}.{b['port_name']}` is certified on "
                   f"[{_f(b['certified_lo'])}, {_f(b['certified_hi'])}]; uncovered feasible designs need "
                   f"[{_f(b['needed_lo'])}, {_f(b['needed_hi'])}]")
    return out


def render_dossier(d: DossierData) -> str:
    t = d.task
    conditional = d.verdict == "CONDITIONAL_INFEASIBILITY_CERTIFIED"
    certified = bool(d.verdict and d.verdict.endswith("_CERTIFIED")) and not conditional
    banner = (f"CONDITIONAL (NOT DEFINITIVE): {d.verdict}" if conditional else
              f"CERTIFIED: {d.verdict}" if certified else f"NOT CERTIFIED: {d.verdict or 'IN_PROGRESS'}")
    scope = d.epistemic_scope or t.epistemic_scope
    pack_digest = d.shbt_pack_blake3 or t.shbt_pack_blake3 or (d.ir.shbt_pack_blake3 if d.ir else None)
    out = [f"# DESIGN_DOSSIER: {t.task_id}", "",
           "Machine-written by deterministic templates from sealed run state; no language model edits this file.", "",
           "## 1. Verdict", "", f"**{banner}**", "",
           f"- Cycle: {d.cycle_id}", f"- Reason: {d.verdict_reason or 'n/a'}",
           f"- Physics profile: `{t.physics_profile}`",
           f"- Epistemic scope: `{scope}`",
           f"- TaskSpec lock (0x10): `{t.task_lock_blake3}`",
           f"- Active SystemModelIR (0x11): `{d.ir.model_blake3 if d.ir else 'none'}`",
           f"- Engine spend, excluding technology specification: ${d.spend_usd:.6f}"]
    if conditional:
        premises = [str(x) for x in (d.infeasibility or {}).get("assumed_premises") or ()]
        out += ["", "> **CONDITIONAL INFEASIBILITY NOTICE:** the proof holds only if these AI-assumed premises do. The user did "
                "not state them.", ">", *[f"> - `{x}`" for x in premises]]
    if d.assumed_laws:
        n = len(d.assumed_laws)
        who = "user-approved AI-assumed" if d.assumed_approved else "AI-assumed"
        out += ["", f"> **AI-ASSUMED LAWS NOTICE:** any formal certification of this result holds only conditional on {n} {who} governing "
                f"law{'' if n == 1 else 's'} ({', '.join(f'`{s}`' for s in d.assumed_laws)}). The user did not state "
                "them; they are modelling assumptions, not physical axioms supplied with the request."]
    if d.assumed_values:
        out += ["", "> **AI-ASSUMED VALUES NOTICE:** the user did not state these; the AI chose them when locking the task.",
                ">", *[f"> - `{x}`" for x in d.assumed_values[:40]]]
    if d.validity_notes:
        out += ["", "> **EMPIRICAL VALIDITY NOTICE:**", ">", *[f"> - {x}" for x in d.validity_notes]]
    if scope == "CONDITIONAL_SHBT_MODEL":
        out += [
            f"- SHBT Knowledge Pack (0x18): `{pack_digest or 'none'}`",
            *(
                [f"- Archived STANDARD infeasibility certificate (0x17): `{d.standard_infeasibility_cert}`"]
                if d.standard_infeasibility_cert else []
            ),
            "",
            "> **CONDITIONAL_SHBT_MODEL EPISTEMIC NOTICE:** Certification proves formal, mathematical, and "
            f"dimensional consistency conditional on the declared sealed SHBT pack (`0x18` `{pack_digest or 'none'}`) "
            "and does not constitute experimental validation of Static Holographic Boundary Theory (SHBT).",
        ]
    out += ["", "## 2. Locked TaskSpec", "", f"Regime: {t.physical_regime}", "",
            "| Kind | Id | Definition |", "| --- | --- | --- |"]
    for dv in t.design_variables:
        out.append(f"| design variable | {dv.name} | [{_f(dv.lo)}, {_f(dv.hi)}] {dv.unit_expr} |")
    for o in t.objectives:
        def_part = f" (${_expr_to_latex(o.metric_port)} = {_expr_to_latex(o.definition_expr)}$)" if o.definition_expr else ""
        out.append(f"| objective | {o.objective_id} | {o.direction} {o.metric_port} [{o.unit_expr}]{def_part} |")
    for k in t.constraints:
        def_part = f" (${_expr_to_latex(k.metric_port)} = {_expr_to_latex(k.definition_expr)}$)" if k.definition_expr else ""
        rhs_part = f"${_expr_to_latex(k.rhs_expr)}$" if k.rhs_expr is not None else k.rhs_label()
        out.append(f"| hard constraint | {k.constraint_id} | {k.metric_port}{def_part} {k.comparator} {rhs_part} "
                   f"{k.unit_expr} |")
    for eq in getattr(t, "governing_equations", ()) or ():
        out.append(f"| governing equation | {eq.equation_id} | "
                   f"${_expr_to_latex(eq.lhs_expr)} = {_expr_to_latex(eq.rhs_expr)}$ [{eq.unit_expr}] |")
    for n, v in sorted(t.global_constants.items()):
        out.append(f"| locked constant | {n} | {_f(v[0])} {v[1]} |")
    out += ["", "## 3. Active Verified Subsystem Graph and Vault Receipts", ""]
    if d.ir is None or not d.ir.components:
        out.append("No certified component is active.")
    else:
        out += ["| Component | Subsystem | Tier | Kind | Inputs (certified box) | Outputs | Vault run | Manifest |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for c in d.ir.components:
            ins = "; ".join(f"{p.name} [{_f(p.domain_lo)}, {_f(p.domain_hi)}] {p.unit_expr}"
                            for p in c.ports_with_role(SlotRole.INPUT_PORT))
            outs = "; ".join(f"{p.name} {p.unit_expr}" for p in c.ports_with_role(SlotRole.OUTPUT_PORT))
            run, man = d.vault_receipts.get(c.component_id, (c.provenance.vault_run_id, c.provenance.vault_manifest_blake3))
            out.append(f"| {c.component_id} | {c.subsystem_tag} | {int(c.fidelity_tier)} | {c.program_kind.value} | "
                       f"{ins or '-'} | {outs or '-'} | `{run}` | `{man[:16]}` |")
        eq_lines: list[str] = []
        for c in d.ir.components:
            for eq in c.equations:
                kind = eq.get("kind")
                if kind == "assign" and eq.get("expr"):
                    rhs = _ast_to_infix(eq["expr"])
                    if rhs:
                        eq_lines.append(f"- `{c.component_id}`: ${_expr_to_latex(str(eq.get('target', '')))} = {_expr_to_latex(rhs)}$")
                elif kind == "residual" and eq.get("expr"):
                    body = _ast_to_infix(eq["expr"])
                    if body:
                        eq_lines.append(f"- `{c.component_id}` (implicit `{eq.get('unknown', '')}`): $0 = {_expr_to_latex(body)}$")
                elif kind == "ode" and eq.get("rate"):
                    rate = _ast_to_infix(eq["rate"])
                    if rate:
                        st = _expr_to_latex(str(eq.get("state", "")))
                        ts = _expr_to_latex(str(eq.get("time_symbol", "t")))
                        eq_lines.append(f"- `{c.component_id}` (ODE): $\\frac{{d{st}}}{{d{ts}}} = {_expr_to_latex(rate)}$")
        if eq_lines:
            out.append("")
            out.append("Certified laws:")
            out.extend(eq_lines)
        out.append("")
        out.append("Wiring: " + "; ".join(f"{w.src_component}.{w.src_port} -> {w.dst_component}.{w.dst_port}"
                                          + (f" (x{_f(w.unit_scale)} +{_f(w.unit_offset)})"
                                             if (w.unit_scale, w.unit_offset) != (1.0, 0.0) else "")
                                          for w in d.ir.wires))
        out.append("")
        out.append("Execution plan: " + "; ".join(f"layer {b.kahn_layer} {list(b.component_ids)} {b.solver_strategy}"
                                                  for b in d.ir.execution_plan))
    out += ["", "## 4. Current Best and Certified Pareto Frontier", ""]
    if d.front:
        objs = [o.objective_id for o in t.objectives]
        cons = [k.constraint_id for k in t.constraints]
        dvs = [dv.name for dv in t.design_variables]
        out.append("| # | " + " | ".join(dvs + objs + [f"margin {c}" for c in cons]) + " |")
        out.append("| --- " * (1 + len(dvs) + len(objs) + len(cons)) + "|")
        for i, p in enumerate(d.front[:20]):
            row = [_f((p.get("design") or {}).get(n)) for n in dvs] + [_f((p.get("objectives") or {}).get(o)) for o in objs] \
                  + [_f((p.get("slacks") or {}).get(c)) for c in cons]
            out.append(f"| {i + 1} | " + " | ".join(row) + " |")
        for oid, b in d.certified_bounds.items():
            out.append(f"\nFalsum-certified bound on {oid}: {_f(b)}")
    else:
        out.append("No certified feasible design yet.")
    opt = d.optimizer or {}
    if d.front and opt:
        hv = opt.get("hypervolume")
        refs = opt.get("hypervolume_ref") or []
        ref_txt = ", ".join(f"{o.objective_id}: {_f(v)}" for o, v in zip(t.objectives, refs))
        out += ["",
                "### Numerical Pareto Frontier Diagnostics",
                "",
                f"- Effective hypervolume reference point: {ref_txt or 'n/a'}",
                f"- Hypervolume against that reference: {_f(hv)} "
                f"({'valid, strictly positive' if opt.get('pareto_hv_valid') else 'NOT valid for certification'})",
                f"- Anchor polishing completed: {'yes' if opt.get('anchors_polished') else 'no'}; "
                f"endpoint verification completed: {'yes' if opt.get('endpoint_verified') else 'no'}",
                "- Scope note: Falsum certificates cover component laws, hard-constraint satisfaction, and certified box coverage; "
                "the shape/completeness tolerance of the numerical Pareto front is optimizer evidence, not a formal global proof."]
        anchors = opt.get("anchor_points") or []
        if anchors:
            out += ["", "| Anchor objective | Objective value | Design |", "| --- | ---: | --- |"]
            for a in anchors:
                design = "; ".join(f"{k}={_f(v)}" for k, v in sorted((a.get("design") or {}).items()))
                out.append(f"| {a.get('objective_id')} | {_f(a.get('objective_value'))} | {design} |")
    if d.ir is not None and d.ir.components:
        out += _coverage_section(d.coverage, bool(d.front))
        out += _certified_edge_notes(d.ir, d.front)
    out += ["", "## 5. Superseded Model Lineage and Bias Corrections", ""]
    if d.ir is not None and d.ir.superseded_lineage:
        for old, new, cyc in d.ir.superseded_lineage:
            out.append(f"- Cycle {cyc}: `{old}` superseded by `{new}`")
    for s in d.supersessions:
        out.append(f"- Audit `{str(s.get('audit_blake3', ''))[:16]}` ({s.get('supersedes_component_id')} -> "
                   f"{s.get('candidate_component_id')}): bias shifts {json.dumps(s.get('l4_bias_shifts') or {}, sort_keys=True)}, "
                   f"delta hypervolume {_f(s.get('l4_delta_hypervolume'))}")
    if (d.ir is None or not d.ir.superseded_lineage) and not d.supersessions:
        out.append("No supersession.")
    out += ["", "## 6. Refutation Ledger Dead-Ends", ""]
    if d.refutations:
        for e in d.refutations:
            out.append(f"- Cycle {e.cycle_id}, {e.subsystem_tag}: '{e.claim_expression}' refuted by vault run "
                       f"`{e.vault_run_id}` at {e.witness}" + (f"; MUS {list(e.mus_core)}" if e.mus_core else "")
                       + f" (entry `{e.entry_blake3[:16]}`)")
    else:
        out.append("No refuted claim.")
    out += ["", "## 7. Open Bottlenecks and Final Proof", ""]
    if d.infeasibility:
        inf = d.infeasibility
        out.append(f"Definitive infeasibility certificate (0x17) `{inf.get('digest', '')}` via {inf.get('method')}:")
        for lbl, expr in zip(inf.get("mus") or (), inf.get("mus_expressions") or ()):
            out.append(f"- {lbl}: {expr}")
    if d.certified_bounds and certified:
        out.append("Optimality: the best certified design is within the locked gap of a Falsum-certified bound.")
    if d.bottlenecks and not certified:
        for b in d.bottlenecks:
            out.append(f"- {b.get('bottleneck_id')} (tier {b.get('tier')}): {b.get('summary')}")
    elif not d.infeasibility and not (d.certified_bounds and certified):
        out.append("None." if not d.coverage or d.coverage.get("ok", True) else
                   "Certified coverage of the declared design box is incomplete (see section 4).")
    if certified and d.coverage and not d.coverage.get("error") and not d.coverage.get("ok", True):
        out.append("WARNING: this verdict was recorded with certified coverage below the gate (see section 4).")
    out += _problem_space_section(d.problem_space)
    return "\n".join(out) + "\n"


def _problem_space_section(ps: Mapping[str, Any] | None) -> list[str]:
    out = ["", "## 8. Problem-Space Map and Certified Physical Limits", ""]
    bns = (ps or {}).get("bottlenecks") or {}
    if not bns:
        return out + ["No problem-space map was recorded for this run."]
    counts: dict[str, int] = {}
    for st in bns.values():
        counts[st.get("status", "OPEN")] = counts.get(st.get("status", "OPEN"), 0) + 1
    out.append("Bottleneck status: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + ".")
    limits = [(k, st) for k, st in sorted(bns.items()) if st.get("status") == "PHYSICAL_LIMIT_CERTIFIED" and st.get("limit")]
    if limits:
        out += ["", "Certified physical limits (a locked target proven unattainable under the certified laws; the engine does not "
                "re-attack them):", ""]
        for k, st in limits:
            lim = st["limit"]
            out.append(f"- `{k}`: {lim.get('kind')} ({lim.get('scope')}), proof mode {lim.get('proof_mode') or 'n/a'}, "
                       f"vault run `{lim.get('vault_run_id') or lim.get('certificate_blake3') or 'n/a'}`, cycle {lim.get('cycle_id')}"
                       + (f", certified bound {_f(lim['bound'])}" if lim.get("bound") is not None else "")
                       + (f", locked target {_f(lim['target'])}" if lim.get("target") is not None else ""))
    reopened = [(k, st) for k, st in sorted(bns.items()) if st.get("superseded_limits")]
    for k, st in reopened:
        out.append(f"- `{k}`: a previously certified limit was superseded by a fidelity upgrade (historical: "
                   f"{', '.join(str(x.get('vault_run_id')) for x in st['superseded_limits'])}).")
    partial = [(k, st) for k, st in sorted(bns.items()) if st.get("status") in ("PARTIALLY_BOUNDED", "BLOCKED_FORMULATION")]
    if partial:
        out += ["", "Still open (bounded or blocked):", ""]
        for k, st in partial:
            hints = st.get("hints") or ()
            if hints and isinstance(hints[-1], Mapping):
                h = hints[-1]
                h_kind = str(h.get("kind") or "UNKNOWN")
                h_code = str(h.get("code") or "")
                h_dir = " ".join(str(h.get("directive") or "").split())[:180]
                code_part = f" / `{h_code}`" if h_code else ""
                dir_part = f" — {h_dir}" if h_dir else ""
                out.append(f"- `{k}` ({st.get('status')}): `{h_kind}`{code_part}{dir_part}")
            else:
                out.append(f"- `{k}` ({st.get('status')})")
    return out


def write_dossier(path: Path, text: str) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
