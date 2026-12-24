"""Spec Evidence Packet builder for TECH_SPEC.md (Layer 5, zero LLM tokens).

Builds a compact, bounded-token, self-contained engineering summary from the sealed workspace alone: locked TaskSpec,
active SystemModelIR graph, certified Pareto trade-space, and a zero-token quantitative analysis of the recommended
baseline point (active-bound classification, constraint margins, local finite-difference elasticities) computed on the
already-certified compiled simulator (or its Python oracle). Every number the Flash synthesizer may quote originates here;
nothing in this module talks to a language model, and every simulator probe is wrapped so that infeasible or partial runs
still produce a packet.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from ..control.diagnostics import complete_sentences
from ..schemas.system_ir import SlotRole
from ..schemas.task_spec import TaskSpec
from ..service import ART

__all__ = [
    "SpecEvidencePacket",
    "build_spec_evidence_packet",
    "verdict_class",
    "BOUND_TOL_FRAC",
    "FD_REL_STEP",
    "RATIONALE_TAG",
    "numeric_universe",
]

SCHEMA = "artifax.spec_evidence.v1"
BOUND_TOL_FRAC = 0.01  # design variable within 1 % of its box range from a bound is "at" that bound
FD_REL_STEP = 0.01  # +/- 1 % relative perturbation, clipped to the certified box
RATIONALE_TAG = "NON_AUTHORITATIVE_DESIGN_RATIONALE"
MAX_FRONT_POINTS = 7
MAX_OUTPUT_VALUES = 24
MAX_RATIONALE_CYCLES = 4
MAX_RATIONALE_CHARS = 400
TOKEN_BUDGET = 4500

_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\[^\s'\"]*|/(?:home|Users|root|tmp|var/folders)/[^\s'\"`)]*)")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_WS_RE = re.compile(r"\s+")

CERTIFIED_VERDICTS = ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED", "FRONTIER_EXHAUSTED_CERTIFIED")
INFEASIBLE_VERDICTS = ("DEFINITIVE_INFEASIBILITY_CERTIFIED", "CONDITIONAL_INFEASIBILITY_CERTIFIED")


def verdict_class(verdict: str | None) -> str:
    """`CERTIFIED` | `INFEASIBLE` | `PARTIAL` (budget-halted, stalled, user-stopped, in progress or halted)."""
    if verdict in CERTIFIED_VERDICTS:
        return "CERTIFIED"
    if verdict in INFEASIBLE_VERDICTS:
        return "INFEASIBLE"
    return "PARTIAL"


def _r(v: Any) -> Any:
    """Round floats to 6 significant digits for the prompt (stable, token-lean); leave everything else untouched."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        return float(f"{v:.6g}")
    return v


def _rd(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _rd(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_rd(v) for v in obj]
    return _r(obj)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SpecVariable(_M):
    name: str
    unit: str
    lo: float
    hi: float


class SpecObjective(_M):
    id: str
    metric: str
    direction: str
    unit: str
    definition_expr: str | None = None
    target: float | None = None


class SpecConstraint(_M):
    id: str
    metric: str
    comparator: str
    threshold: float | None = None
    rhs_expr: str | None = None
    unit: str
    definition_expr: str | None = None


class SpecComponent(_M):
    id: str
    subsystem: str
    tier: int
    kind: str
    equations: list[str] = Field(default_factory=list)
    inputs: list[dict[str, Any]] = Field(default_factory=list)
    outputs: list[dict[str, Any]] = Field(default_factory=list)
    vault_run_id: str
    manifest_blake3_16: str


class SpecEvidencePacket(_M):
    schema_version: str = SCHEMA
    # ---- run & verdict metadata
    task_id: str
    goal_text: str = ""
    physical_regime: str = ""
    verdict: str | None = None
    verdict_class: str = "PARTIAL"
    termination_reason: str = ""
    physics_profile: str = "STANDARD"
    epistemic_scope: str = "STANDARD_PHYSICS"
    is_conditional_shbt: bool = False
    cycles: int = 0
    total_spend_usd: float = 0.0
    seals: dict[str, str | None] = Field(default_factory=dict)
    # ---- locked TaskSpec
    design_variables: list[SpecVariable] = Field(default_factory=list)
    objectives: list[SpecObjective] = Field(default_factory=list)
    constraints: list[SpecConstraint] = Field(default_factory=list)
    governing_equations: list[dict[str, str]] = Field(default_factory=list)
    constants: list[dict[str, Any]] = Field(default_factory=list)
    ai_assumed: list[str] = Field(default_factory=list)    # sealed items the user did not state
    validity_notes: list[str] = Field(default_factory=list)  # empirical ranges left or undeclared
    # ---- active SystemModelIR
    components: list[SpecComponent] = Field(default_factory=list)
    wires: list[str] = Field(default_factory=list)
    execution_plan: list[str] = Field(default_factory=list)
    # ---- quantitative analysis (zero tokens)
    pareto_points: list[dict[str, Any]] = Field(default_factory=list)
    pareto_size: int = 0
    baseline: dict[str, Any] | None = None
    sensitivities: dict[str, Any] | None = None
    analysis_notes: list[str] = Field(default_factory=list)
    certified_bounds: dict[str, float] = Field(default_factory=dict)
    optimality: str | None = None
    infeasibility: dict[str, Any] | None = None
    # ---- history
    supersessions: list[str] = Field(default_factory=list)
    superseded_lineage: list[str] = Field(default_factory=list)
    refutations: list[str] = Field(default_factory=list)
    bottlenecks: list[str] = Field(default_factory=list)
    rationale_excerpts: list[dict[str, Any]] = Field(default_factory=list)

    # ------------------------------------------------------------------------------------------------ prompt view
    def prompt_dict(self) -> dict[str, Any]:
        d = self.model_dump(mode="json", exclude_none=True)
        out = _rd(d)
        # locked inputs are quoted back by the writer, so they are never rounded (c = 299792458, not 299792000)
        for key in ("constants", "design_variables", "constraints"):
            if key in d:
                out[key] = d[key]
        return out

    def prompt_json(self) -> str:
        return json.dumps(self.prompt_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def approx_tokens(self) -> int:
        return max(1, len(self.prompt_json()) // 3)

    # ------------------------------------------------------------------------------------------------ anchors
    def anchors(self) -> list[dict[str, Any]]:
        """Sealed numbers the generated specification must reproduce: `label`, `value`, `mandatory`."""
        out: list[dict[str, Any]] = []
        b = {} if self.verdict_class == "INFEASIBLE" else (self.baseline or {})  # an infeasible spec claims no design
        for oid, v in (b.get("objectives") or {}).items():
            if isinstance(v, (int, float)) and math.isfinite(v):
                out.append({"label": f"objective {oid}", "value": float(v), "mandatory": True})
        for name, v in (b.get("design") or {}).items():
            if isinstance(v, (int, float)) and math.isfinite(v):
                out.append({"label": f"design variable {name}", "value": float(v), "mandatory": False})
        for oid, v in self.certified_bounds.items():
            if isinstance(v, (int, float)) and math.isfinite(v):
                out.append({"label": f"certified bound {oid}", "value": float(v), "mandatory": True})
        return out


def numeric_universe(packet: SpecEvidencePacket) -> list[float]:
    """Every finite number present in the packet (used to flag invented numbers on objective/constraint rows)."""
    vals: list[float] = []

    def walk(o: Any) -> None:
        if isinstance(o, bool):
            return
        if isinstance(o, (int, float)):
            if math.isfinite(o):
                vals.append(float(o))
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            for m in re.finditer(r"(?<![A-Za-z0-9_.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z0-9_])", o):
                try:
                    fv = float(m.group(0))
                except ValueError:
                    continue
                if math.isfinite(fv):  # hex digests such as "12e999..." must not inject inf/garbage
                    vals.append(fv)

    walk(packet.model_dump(mode="json"))
    walk(packet.prompt_dict())  # the figures as the writer reads them: copying a printed value is not inventing one
    # derived percentages that a writer will naturally quote
    for c in (packet.baseline or {}).get("constraints", []):
        lim, mar = c.get("limit"), c.get("margin")
        if isinstance(lim, (int, float)) and isinstance(mar, (int, float)) and lim not in (0, 0.0):
            vals.append(abs(float(mar) / float(lim)) * 100.0)
    return vals


# ================================================================================================== helpers
_BLOCKQUOTE_RE = re.compile(r"(?m)^[ \t]*(?:>(?!=)[ \t]*)+")
_TAG_OPEN_RE = re.compile(r"<(?=[A-Za-z!/?])")


def is_binding(margin: float, limit: float | None) -> bool:
    """A constraint is binding when its margin is within 0.1 % of the limit (absolute floor 1e-6)."""
    lim = abs(float(limit)) if limit is not None else 0.0
    return bool(abs(float(margin)) <= max(1e-6, 1e-3 * lim))


def _sanitize_text(text: str, limit: int) -> str:
    t = _FENCE_RE.sub(" ", text or "")
    t = _HOST_PATH_RE.sub("[path]", t)
    t = _BLOCKQUOTE_RE.sub("", t)          # a line-leading ">" is Markdown; ">=" and "a > b" are physics
    t = _TAG_OPEN_RE.sub("< ", t)          # "<script" / "</a" / "<!--" can no longer open an HTML element
    t = re.sub(r"[#*`|]+", " ", t)
    t = _WS_RE.sub(" ", t).strip()
    try:
        from hypo_verify.llm.errors import redact_secrets

        t = redact_secrets(t)
    except Exception:  # pragma: no cover - defensive; redaction is best effort here, the output gate re-scans
        pass
    return complete_sentences(t, limit)      # never a clipped half-word


def _relaxation_partition(ir: Any, task: TaskSpec, mus: Sequence[str]) -> dict[str, list[str]]:
    """What in the proven contradiction is worth relaxing. A bound that stays a non-cause even when widened 1e9-fold is
    reported as such, although the minimal core may name it (to exclude a division by zero, say)."""
    from ..consistency.infeasibility import bounds_that_cannot_help

    try:
        idle = bounds_that_cannot_help(ir, task)
    except Exception:  # noqa: BLE001 - no claim either way when the solver cannot be asked
        return {}
    return {"relaxation_candidates": [x for x in mus if x.startswith("constraint:")
                                      or (x.startswith("box:") and x[4:] not in idle)],
            "bounds_not_a_cause": list(idle)}


def _certified_equations(ws: Path, ir: Any) -> dict[str, str]:
    """`equation_id -> component_id` for each locked balance a component's own vault blueprint says it certifies (the
    model-free binder titles it so). Such an equation has a receipt although no output carries its left-hand symbol."""
    found: dict[str, str] = {}
    for c in (ir.components if ir is not None else ()):
        for root in (".hypo/research_vault", "research_vault"):
            path = ws / ".artifax" / "falsum" / root / c.provenance.vault_run_id / "blueprint.json"
            try:
                title = str(json.loads(path.read_text(encoding="utf-8")).get("title") or "")
            except (OSError, ValueError, AttributeError):
                continue
            match = re.fullmatch(r"Locked balance (\S+) determines (\S+)", title)
            if match and match.group(2) in {p.name for p in c.ports_with_role(SlotRole.OUTPUT_PORT)}:
                found[match.group(1)] = c.component_id
    return found


def _directive_text(task: TaskSpec) -> str:
    """The user's directive without the machine lineage header of a linked revision: the header names the PARENT's verdict,
    which a writer must never mistake for this run's."""
    from ..service.lineage import _HEADER_RE

    return _HEADER_RE.sub("", getattr(task, "raw_goal_text", "") or "").strip()


def _infix(node: Mapping[str, Any]) -> str:
    from .dossier import _ast_to_infix

    return _ast_to_infix(node)


def _equation_lines(c: Any) -> list[str]:
    out: list[str] = []
    for eq in c.equations:
        kind = eq.get("kind")
        try:
            if kind == "assign" and eq.get("expr"):
                rhs = _infix(eq["expr"])
                if rhs:
                    out.append(f"{eq.get('target', '')} = {rhs}")
            elif kind == "residual" and eq.get("expr"):
                body = _infix(eq["expr"])
                if body:
                    out.append(f"0 = {body}  [implicit unknown {eq.get('unknown', '')}]")
            elif kind == "ode" and eq.get("rate"):
                rate = _infix(eq["rate"])
                if rate:
                    out.append(f"d{eq.get('state', '')}/d{eq.get('time_symbol', 't')} = {rate}")
        except Exception:
            continue
    return [s[:220] for s in out[:6]]


def _total_spend(db: Any, run_id: str) -> float:
    row = db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd"
        " END),0) AS u FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'", (run_id,))
    return float(row["u"]) if row is not None else 0.0


def _select_front(front: Sequence[Mapping[str, Any]], objs: Sequence[tuple[str, str]]) -> tuple[list[dict[str, Any]], int]:
    """Up to 7 representative points: best per objective, the knee (multi-objective), extremes, evenly spaced fill.
    Returns (points with roles, baseline index into `front`)."""
    n = len(front)
    if n == 0 or not objs:
        return [], -1

    def val(i: int, oid: str) -> float:
        v = (front[i].get("objectives") or {}).get(oid)
        return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else math.nan

    roles: dict[int, list[str]] = {}
    best_idx: dict[str, int] = {}
    worst_idx: dict[str, int] = {}
    for oid, direction in objs:
        idxs = [i for i in range(n) if not math.isnan(val(i, oid))]
        if not idxs:
            continue
        sgn = 1.0 if direction == "MINIMIZE" else -1.0
        bi = min(idxs, key=lambda i: (sgn * val(i, oid), i))
        wi = max(idxs, key=lambda i: (sgn * val(i, oid), -i))
        best_idx[oid], worst_idx[oid] = bi, wi
        roles.setdefault(bi, []).append(f"best_{oid}")
    knee = -1
    if len(objs) >= 2 and n >= 1:
        spans: dict[str, tuple[float, float]] = {}
        for oid, _ in objs:
            vs = [val(i, oid) for i in range(n) if not math.isnan(val(i, oid))]
            if vs:
                spans[oid] = (min(vs), max(vs))

        def dist(i: int) -> float:
            s = 0.0
            for oid, direction in objs:
                if oid not in spans:
                    continue
                lo, hi = spans[oid]
                v = val(i, oid)
                if math.isnan(v):
                    return math.inf
                norm = 0.0 if hi == lo else (v - lo) / (hi - lo)
                s += (norm if direction == "MINIMIZE" else 1.0 - norm) ** 2
            return s

        knee = min(range(n), key=lambda i: (dist(i), i))
        roles.setdefault(knee, []).append("knee")
        baseline = knee
    else:
        first = objs[0][0]
        baseline = best_idx.get(first, 0)
        roles.setdefault(baseline, []).append("optimum")
    for oid, wi in worst_idx.items():
        if len(objs) >= 2 and wi not in roles:
            roles.setdefault(wi, []).append(f"extreme_{oid}")
    chosen = sorted(roles)
    if len(chosen) < MAX_FRONT_POINTS and n > len(chosen):  # even-spaced fill for trade-space context
        step = max(1, n // (MAX_FRONT_POINTS - len(chosen) + 1))
        for i in range(step // 2, n, step):
            if len(chosen) >= MAX_FRONT_POINTS:
                break
            if i not in roles:
                roles[i] = ["trade_space"]
                chosen = sorted(roles)
    chosen = chosen[:MAX_FRONT_POINTS] if baseline in chosen[:MAX_FRONT_POINTS] else chosen[: MAX_FRONT_POINTS - 1] + [baseline]
    chosen = sorted(set(chosen))
    pts = []
    for i in chosen:
        p = front[i]
        pts.append({"index": i + 1, "roles": roles.get(i, []), "design": dict(p.get("design") or {}),
                    "objectives": dict(p.get("objectives") or {}), "slacks": dict(p.get("slacks") or {})})
    return pts, baseline


def _bound_status(name: str, x: float, lo: float, hi: float) -> str:
    tol = BOUND_TOL_FRAC * (hi - lo)
    d_lo, d_hi = x - lo, hi - x
    if d_lo <= tol and d_lo <= d_hi:
        return "AT_LOWER_BOUND"
    if d_hi <= tol:
        return "AT_UPPER_BOUND"
    return "INTERIOR"


# --------------------------------------------------------------------------------------------- simulator access
ProbeFn = Callable[[Sequence[Mapping[str, float]]], list[dict[str, Any]]]


def _make_probe(ws: Path, ir: Any, cargo_target_dir: Path | None, notes: list[str]) -> ProbeFn | None:
    """Batch probe on the compiled certified simulator; falls back to the sandboxed Python oracle. Never raises."""
    from ..service.readonly import find_built_simulator

    def run_binary(binary: Path, points: Sequence[Mapping[str, float]]) -> list[dict[str, Any]]:
        from ..sim.cargo_driver import run_simulator

        raw = run_simulator(binary, {"cmd": "probe", "points": [dict(p) for p in points]}, timeout_s=60.0)
        res = raw.get("results") if isinstance(raw, dict) else None
        if not isinstance(res, list):
            raise ValueError("simulator returned no results")
        return [dict(r) for r in res]

    binary: Path | None = None
    try:
        binary = find_built_simulator(ws)
        if binary is None:
            stamp = ws / ART / "sim_workspace" / "active" / ".artifax_build_stamp.json"
            if stamp.is_file():
                try:
                    cand = stamp.parent / json.loads(stamp.read_text(encoding="utf-8"))["binary"]
                    binary = cand if cand.is_file() else None
                except (OSError, ValueError, KeyError):
                    binary = None
        if binary is None:
            from ..sim.cargo_driver import build_simulator

            binary = build_simulator(ir, ws / ART / "sim_workspace" / "cli", target_dir=cargo_target_dir).binary
        return lambda pts, _b=binary: run_binary(_b, pts)  # type: ignore[misc]
    except Exception as exc:  # noqa: BLE001 - toolchain missing/offline: try the oracle
        notes.append(f"compiled simulator unavailable ({type(exc).__name__}); using the Python oracle")
    try:
        from ..sim.py_oracle import run_oracle, write_oracle

        runner = write_oracle(ir, ws / ART / "sim_workspace" / "oracle")

        def run_oracle_batch(pts: Sequence[Mapping[str, float]]) -> list[dict[str, Any]]:
            raw = run_oracle(runner, {"cmd": "probe", "points": [dict(p) for p in pts]}, timeout_s=60.0)
            res = raw.get("results") if isinstance(raw, dict) else None
            if not isinstance(res, list):
                raise ValueError("oracle returned no results")
            return [dict(r) for r in res]

        return run_oracle_batch
    except Exception as exc:  # noqa: BLE001
        notes.append(f"no simulator available for sensitivity analysis ({type(exc).__name__})")
        return None


def _analyse_baseline(
    task: TaskSpec,
    ir: Any,
    probe: ProbeFn | None,
    design: Mapping[str, float],
    stored_objectives: Mapping[str, float],
    stored_slacks: Mapping[str, float],
    notes: list[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Active bounds + constraint margins at the baseline, and finite-difference elasticities (zero tokens)."""
    dvs = {d.name: d for d in ir.design_variables}
    x0 = {n: float(design[n]) for n in dvs if n in design}
    status = {n: _bound_status(n, x0[n], dvs[n].lo, dvs[n].hi) for n in x0}
    base: dict[str, Any] = {"design": x0, "bound_status": status,
                            "objectives": {k: float(v) for k, v in stored_objectives.items()}, "constraints": []}
    cons_specs = {c.constraint_id: c for c in task.constraints}

    def con_rows(values: Mapping[str, float], thresholds: Mapping[str, float], slacks: Mapping[str, float]) -> list[dict[str, Any]]:
        rows = []
        for cid, spec in cons_specs.items():
            if cid not in slacks and cid not in values:
                continue
            margin = slacks.get(cid)
            limit = thresholds.get(cid, spec.threshold)
            row: dict[str, Any] = {"id": cid, "metric": spec.metric_port, "comparator": spec.comparator, "unit": spec.unit_expr}
            if cid in values:
                row["value"] = float(values[cid])
            if limit is not None:
                row["limit"] = float(limit)
            if margin is not None:
                row["margin"] = float(margin)
                row["binding"] = is_binding(margin, limit)
            if cid in values and limit:                      # left side over right side, so no writer has to divide
                row["value_over_limit"] = float(values[cid]) / float(limit)
            rows.append(row)
        return rows

    base["constraints"] = con_rows({}, {}, stored_slacks)  # sealed margins even when no simulator is available
    if probe is None or len(x0) != len(dvs):
        return base, None

    names = sorted(x0)
    pts: list[dict[str, float]] = [dict(x0)]
    plan: dict[str, tuple[float, float, float, float, float]] = {}  # name -> (xa, xc, w_a, w_0, w_c)
    for n in names:
        dv = dvs[n]
        h = FD_REL_STEP * abs(x0[n]) if x0[n] != 0.0 else FD_REL_STEP * (dv.hi - dv.lo)
        room_lo, room_hi = x0[n] - dv.lo, dv.hi - x0[n]
        if room_lo >= h and room_hi >= h:  # centered
            xa, xc = x0[n] - h, x0[n] + h
        elif room_hi >= 2.0 * h:  # at/near the lower bound: second-order forward
            xa, xc = x0[n] + h, x0[n] + 2.0 * h
        elif room_lo >= 2.0 * h:  # at/near the upper bound: second-order backward
            xa, xc = x0[n] - h, x0[n] - 2.0 * h
        else:  # tiny box: non-uniform centered nodes clipped to the box
            xa, xc = max(x0[n] - h, dv.lo), min(x0[n] + h, dv.hi)
        if xa == x0[n] or xc == x0[n] or xa == xc:
            plan[n] = (xa, xc, 0.0, 0.0, 0.0)
        else:  # 3-node Lagrange first-derivative weights at x0 (second order for any node placement)
            w_a = (x0[n] - xc) / ((xa - x0[n]) * (xa - xc))
            w_c = (x0[n] - xa) / ((xc - x0[n]) * (xc - xa))
            w_0 = 1.0 / (x0[n] - xa) + 1.0 / (x0[n] - xc)
            plan[n] = (xa, xc, w_a, w_0, w_c)
        for xv in (xa, xc):
            q = dict(x0)
            q[n] = xv
            pts.append(q)
    try:
        res = probe(pts)
    except Exception as exc:  # noqa: BLE001 - infeasible/partial/toolchain failures must not break the packet
        notes.append(f"simulator probe failed ({type(exc).__name__}); sensitivities omitted")
        return base, None
    if len(res) != len(pts):
        notes.append("simulator returned an unexpected result count; sensitivities omitted")
        return base, None
    r0 = res[0]
    base["eval_status"] = str(r0.get("status", "UNKNOWN"))
    base["constraints"] = con_rows(r0.get("constraints") or {}, r0.get("thresholds") or {},
                                   r0.get("slacks") or stored_slacks)
    ports = {k: float(v) for k, v in sorted((r0.get("ports") or {}).items())
             if isinstance(v, (int, float)) and math.isfinite(v)}
    if ports:
        base["certified_outputs"] = dict(list(ports.items())[:MAX_OUTPUT_VALUES])
    if base["eval_status"] != "CertifiedInDomain":
        notes.append(f"baseline probe status {base['eval_status']}; sensitivities omitted")
        return base, None
    obj_ids = [o.objective_id for o in task.objectives]
    con_ids = [c.constraint_id for c in task.constraints]
    f0 = {k: float(v) for k, v in (r0.get("objectives") or {}).items()}
    g0 = {k: float(v) for k, v in (r0.get("constraints") or {}).items()}
    obj_el: dict[str, dict[str, float | None]] = {o: {} for o in obj_ids}
    con_grad: dict[str, dict[str, float | None]] = {c: {} for c in con_ids}
    con_el: dict[str, dict[str, float | None]] = {c: {} for c in con_ids}

    def deriv(vals: tuple[Any, Any, Any], w: tuple[float, float, float]) -> float | None:
        if any(v is None for v in vals):
            return None
        return sum(wi * float(v) for wi, v in zip(w, vals))

    for k, n in enumerate(names):
        xa, xc, w_a, w_0, w_c = plan[n]
        ra, rc = res[1 + 2 * k], res[2 + 2 * k]
        ok = all(str(r.get("status")) == "CertifiedInDomain" for r in (ra, rc)) and (w_a, w_0, w_c) != (0.0, 0.0, 0.0)
        for oid in obj_ids:
            d = deriv(((ra.get("objectives") or {}).get(oid), f0.get(oid), (rc.get("objectives") or {}).get(oid)),
                      (w_a, w_0, w_c)) if ok else None
            obj_el[oid][n] = _r(x0[n] / f0[oid] * d) if d is not None and f0.get(oid, 0.0) != 0.0 else None
        for cid in con_ids:
            d = deriv(((ra.get("constraints") or {}).get(cid), g0.get(cid), (rc.get("constraints") or {}).get(cid)),
                      (w_a, w_0, w_c)) if ok else None
            con_grad[cid][n] = _r(d) if d is not None else None
            con_el[cid][n] = _r(x0[n] / g0[cid] * d) if d is not None and g0.get(cid, 0.0) != 0.0 else None
    drivers: dict[str, list[str]] = {}
    for oid, row in obj_el.items():
        ranked = sorted(((abs(v), n, v) for n, v in row.items() if v is not None), reverse=True)
        drivers[oid] = [f"{n} ({v:+.4g})" for _, n, v in ranked[:3]]
    marg = _kkt_marginals(task, base, x0, f0, obj_el, con_grad, dvs)
    sens = {"method": "second-order finite difference, +/-1% relative step inside the certified box (3-point one-sided at a bound)",
            "objective_elasticity_dlnf_dlnx": obj_el, "constraint_gradient_dg_dx": con_grad,
            "constraint_value_elasticity_dlng_dlnx": con_el, "dominant_objective_drivers": drivers}
    if marg:
        sens["active_set_marginals"] = marg
    return base, sens


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting for the tiny normal-equation systems (a handful of binding rows)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[piv][c]) < 1e-300:
            return None
        m[c], m[piv] = m[piv], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            for k in range(c, n + 1):
                m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


def _kkt_marginals(task: TaskSpec, base: Mapping[str, Any], x0: Mapping[str, float], f0: Mapping[str, float],
                   obj_el: Mapping[str, Mapping[str, float | None]],
                   con_grad: Mapping[str, Mapping[str, float | None]], dvs: Mapping[str, Any]) -> dict[str, Any] | None:
    """First-order shadow prices at a single-objective optimum from the finite-difference gradients (zero tokens):
    the KKT multiplier of every binding constraint and the marginal objective value of every variable pinned at a bound.
    Returns None unless the stationarity residual over the free variables is small (the point really is an active-set
    optimum), so a misleading marginal is never emitted."""
    if len(task.objectives) != 1:
        return None
    obj = task.objectives[0]
    s_f = 1.0 if obj.direction == "MINIMIZE" else -1.0
    f_id = obj.objective_id
    fv = f0.get(f_id)
    if not fv:
        return None
    status = base.get("bound_status") or {}
    free = [n for n in sorted(x0) if status.get(n) == "INTERIOR"]
    pinned = [n for n in sorted(x0) if status.get(n) in ("AT_LOWER_BOUND", "AT_UPPER_BOUND")]
    act = [c for c in (base.get("constraints") or []) if c.get("binding")]
    if not free or not act or len(act) > len(free):
        return None
    sign = {c.constraint_id: (1.0 if c.comparator in ("<=", "<") else -1.0) for c in task.constraints}

    def d_obj(n: str) -> float | None:
        e = (obj_el.get(f_id) or {}).get(n)
        return None if e is None or x0[n] == 0.0 else float(e) * fv / x0[n]

    def d_con(cid: str, n: str) -> float | None:
        g = (con_grad.get(cid) or {}).get(n)
        return None if g is None else sign[cid] * float(g)

    a_raw = [d_obj(n) for n in free]
    cols = [[d_con(c["id"], n) for n in free] for c in act]
    if any(v is None for v in a_raw) or any(v is None for col in cols for v in col):
        return None
    a = [s_f * float(v) for v in a_raw]  # type: ignore[arg-type]
    cols_f = [[float(v) for v in col] for col in cols]  # type: ignore[arg-type]
    k, nf = len(act), len(free)
    mu = _solve_linear([[sum(cols_f[i][r] * cols_f[j][r] for r in range(nf)) for j in range(k)] for i in range(k)],
                       [-sum(cols_f[i][r] * a[r] for r in range(nf)) for i in range(k)])
    if mu is None or min(mu) < -1e-6 * max(abs(m) for m in mu):
        return None
    resid = [a[r] + sum(mu[i] * cols_f[i][r] for i in range(k)) for r in range(nf)]
    if max(abs(v) for v in resid) > 0.05 * max(sum(abs(v) for v in a), 1e-300):
        return None  # not an active-set optimum under these gradients
    out: dict[str, Any] = {
        "note": "first-order shadow prices with the active set held fixed; objective units per unit of the limit or bound",
        "objective": f_id, "constraint_limit_shadow_prices": [], "bound_marginals": []}
    for i, c in enumerate(act):
        out["constraint_limit_shadow_prices"].append({
            "constraint": c["id"], "comparator": c.get("comparator"),
            "d_objective_d_limit": _r(-s_f * sign[c["id"]] * mu[i]),       # derivative w.r.t. the limit VALUE
            "objective_change_per_unit_loosening": _r(-s_f * mu[i]),       # raising a <= limit, lowering a >= one
            "objective_change_if_limit_loosened_1pct": _r(
                -s_f * sign[c["id"]] * mu[i] * sign[c["id"]] * 0.01 * abs(float(c.get("limit") or 0.0))),
            "meaning": "objective_change_per_unit_loosening is the change of the optimal objective when the limit is "
                       "loosened by one unit (a <= limit raised, a >= limit lowered); d_objective_d_limit is the "
                       "derivative with respect to the limit value"})
    for n in pinned:
        d = d_obj(n)
        gs = [d_con(c["id"], n) for c in act]
        if d is None or any(v is None for v in gs):
            continue
        r_j = s_f * d + sum(mu[i] * float(g) for i, g in enumerate(gs))  # type: ignore[arg-type]
        lower = status[n] == "AT_LOWER_BOUND"
        d_bound = s_f * r_j  # change of the optimal objective per unit increase of the bound value
        step = 0.01 * abs(x0[n]) if x0[n] != 0.0 else 0.01 * (dvs[n].hi - dvs[n].lo)
        change = d_bound * (-step if lower else step)  # widen the box by 1 percent of the variable
        out["bound_marginals"].append({
            "variable": n, "at": "lower" if lower else "upper", "bound_value": float(dvs[n].lo if lower else dvs[n].hi),
            "relaxation": (f"decrease the lower bound of {n} (allow {n} below {float(dvs[n].lo):.6g})" if lower
                           else f"increase the upper bound of {n} (allow {n} above {float(dvs[n].hi):.6g})"),
            "d_objective_d_bound": _r(d_bound), "objective_change_if_bound_relaxed_1pct": _r(change),
            "relaxing_improves_objective": bool(s_f * change < 0.0)})
    return out


def _rationale_excerpts(db: Any, run_id: str, art: Path) -> list[dict[str, Any]]:
    """Length-capped, sanitized excerpts of committed-cycle reasoning artifacts (never authoritative)."""
    out: list[dict[str, Any]] = []
    try:
        rows = db.query("SELECT cycle_id FROM cycles WHERE run_id=? AND outcome='COMMITTED' ORDER BY cycle_id DESC", (run_id,))
        cycles = [int(r["cycle_id"]) for r in rows]
    except Exception:
        cycles = []
    cyc_root = art / "cycles"
    if not cycles and cyc_root.is_dir():
        cycles = sorted((int(p.name) for p in cyc_root.iterdir() if p.name.isdigit() and p.is_dir()), reverse=True)
    for cid in cycles:
        d = cyc_root / f"{cid:04d}"
        if not d.is_dir() or d.is_symlink():
            continue
        files = sorted(p for p in d.glob("reasoning_*.md") if p.is_file() and not p.is_symlink())
        if not files:
            continue
        try:
            text = files[0].read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ex = _sanitize_text(text, MAX_RATIONALE_CHARS)
        if ex:
            out.append({"cycle": cid, "tag": RATIONALE_TAG, "excerpt": ex})
        if len(out) >= MAX_RATIONALE_CYCLES:
            break
    return sorted(out, key=lambda e: e["cycle"])


def build_spec_evidence_packet(
    workspace_dir: Path,
    *,
    cargo_target_dir: Path | None = None,
    probe: ProbeFn | None = None,
    run_sensitivities: bool = True,
) -> SpecEvidencePacket:
    """Deterministic, zero-token Spec Evidence Packet from the sealed workspace (read-only on the run state).

    `probe` (batch point evaluator returning simulator-protocol dicts) may be injected; by default the already-built
    compiled simulator, a fresh cargo build, or the sandboxed Python oracle is used, in that order."""
    from ..composition.tx_store import TxStore
    from ..governance.refutation_ledger import RefutationLedger
    from .dossier import component_validity_notes, read_assumed_laws, read_assumed_values, read_validity_notes
    from ..service.readonly import latest_run, open_db
    from ..storage.run_manifest import read_manifest

    ws = Path(workspace_dir).resolve()
    art = ws / ART
    notes: list[str] = []
    db = open_db(ws, read_only=True)
    try:
        run = latest_run(db)
        run_id = run["run_id"]
        task = TaskSpec.model_validate_json(run["task_spec_json"])
        ctx = json.loads(run["fsm_context_json"] or "{}")
        verdict = run["terminal_verdict"]
        reason = str(ctx.get("terminal_reason", ""))
        ir = TxStore(db, run_id).active()
        man = read_manifest(art / "run_manifest.json") or {}
        eff_scope = ctx.get("epistemic_scope") or task.epistemic_scope
        if ir is not None and ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL":
            eff_scope = "CONDITIONAL_SHBT_MODEL"
        front: list[dict[str, Any]] = []
        if ir is not None:
            for r in db.query("SELECT * FROM pareto_frontier WHERE run_id=? AND model_blake3=? ORDER BY point_idx",
                              (run_id, ir.model_blake3)):
                front.append({"design": json.loads(r["design_vars_json"]), "objectives": json.loads(r["objectives_json"]),
                              "slacks": json.loads(r["slacks_json"])})
        supers = []
        for r in db.query("SELECT payload_json FROM diagnostics WHERE run_id=? AND kind='CONSISTENCY_AUDIT' "
                          "ORDER BY cycle_id, seq", (run_id,)):
            a = json.loads(r["payload_json"])
            if a.get("supersedes_component_id") and a.get("l4_passed"):
                supers.append(f"{a.get('supersedes_component_id')} -> {a.get('candidate_component_id')}: bias shifts "
                              f"{json.dumps(a.get('l4_bias_shifts') or {}, sort_keys=True)[:160]}, delta hypervolume "
                              f"{_r(a.get('l4_delta_hypervolume'))}")
        refs = [f"cycle {e.cycle_id}, {e.subsystem_tag}: '{e.claim_expression[:160]}' refuted at "
                f"{json.dumps(e.witness, sort_keys=True)[:140] if e.witness else 'n/a'}"
                + (f"; MUS {list(e.mus_core)[:4]}" if e.mus_core else "")
                for e in RefutationLedger(db, run_id).entries()][:8]
        inf: dict[str, Any] | None = None
        if ctx.get("infeasibility_cert"):
            c = db.query_one("SELECT payload_json FROM terminal_certificates WHERE certificate_blake3=?",
                             (ctx["infeasibility_cert"],))
            if c is not None:
                p = json.loads(c["payload_json"])
                inf = {"digest_0x17_16": str(ctx["infeasibility_cert"])[:16], "method": p.get("method"),
                       "mus": list(p.get("mus") or ())[:8],
                       "mus_expressions": [str(x)[:240] for x in list(p.get("mus_expressions") or ())[:8]],
                       "law_vault_runs": dict(sorted((p.get("law_vault_runs") or {}).items())),
                       "scope": p.get("scope", "CERTIFIED_LAWS"), "partial_closure": bool(p.get("partial_closure", False))}
                if inf["method"] == "Z3_QF_NRA_MUS":
                    inf.update(_relaxation_partition(ir, task, inf["mus"]))
                if p.get("assumed_premises"):
                    inf["assumed_premises"] = [str(x)[:240] for x in p["assumed_premises"][:12]]
        rationale = _rationale_excerpts(db, run_id, art)
        spend = _total_spend(db, run_id)
        cycles = int(run["current_cycle"] or 0)
        task_digest = run["task_lock_digest"]
        bottlenecks = [] if verdict_class(verdict) == "CERTIFIED" else [
            f"{b.get('bottleneck_id')} (tier {b.get('tier')}): {str(b.get('summary'))[:200]}"
            for b in (ctx.get("bottlenecks") or [])[:6] if isinstance(b, dict)]
        bounds = {str(k): float(v) for k, v in (ctx.get("certified_bounds") or {}).items()
                  if isinstance(v, (int, float)) and math.isfinite(v)}
    finally:
        db.close()

    # ---- locked TaskSpec ---------------------------------------------------------------------------------------
    dv_src = ir.design_variables if ir is not None else task.design_variables
    consts = ir.global_constants if ir is not None else {k: (v[0], v[1]) for k, v in task.global_constants.items()}
    packet = SpecEvidencePacket(
        task_id=task.task_id, goal_text=_sanitize_text(_directive_text(task), 700),
        physical_regime=_sanitize_text(task.physical_regime, 300), verdict=verdict, verdict_class=verdict_class(verdict),
        termination_reason=_sanitize_text(reason, 240), physics_profile=task.physics_profile, epistemic_scope=eff_scope,
        is_conditional_shbt=(eff_scope == "CONDITIONAL_SHBT_MODEL"), cycles=cycles, total_spend_usd=round(spend, 6),
        seals={"task_lock_0x10": task_digest, "system_model_ir_0x11": ir.model_blake3 if ir else None,
               "run_manifest_0x16": man.get("manifest_blake3")},
        design_variables=[SpecVariable(name=d.name, unit=d.unit_expr, lo=d.lo, hi=d.hi) for d in dv_src],
        objectives=[SpecObjective(id=o.objective_id, metric=o.metric_port, direction=o.direction, unit=o.unit_expr,
                                  definition_expr=o.definition_expr, target=o.target_value) for o in task.objectives],
        constraints=[SpecConstraint(id=k.constraint_id, metric=k.metric_port, comparator=k.comparator,
                                    threshold=k.threshold, rhs_expr=k.rhs_expr, unit=k.unit_expr,
                                    definition_expr=k.definition_expr) for k in task.constraints],
        governing_equations=[{"id": e.equation_id, "equation": f"{e.lhs_expr} = {e.rhs_expr}", "unit": e.unit_expr}
                             for e in (getattr(task, "governing_equations", ()) or ())],
        constants=[{"name": n, "value": v[0], "unit": v[1]} for n, v in sorted(consts.items())],
        certified_bounds=bounds, supersessions=supers[:6], refutations=refs, bottlenecks=bottlenecks,
        ai_assumed=(read_assumed_values(ws) + [f"law {s}" for s in read_assumed_laws(ws)[0]])[:40],
        rationale_excerpts=rationale, infeasibility=inf, validity_notes=read_validity_notes(ws) + component_validity_notes(ir),
    )
    if bounds and verdict_class(verdict) == "CERTIFIED":
        packet.optimality = "best certified design is within the locked optimality gap of the Falsum-certified bound"

    # ---- active SystemModelIR graph ------------------------------------------------------------------------------
    certified = _certified_equations(ws, ir)
    for equation in packet.governing_equations:
        if equation["id"] in certified:
            equation["certified_by"] = certified[equation["id"]]
    if ir is not None:
        for c in ir.components:
            packet.components.append(SpecComponent(
                id=c.component_id, subsystem=c.subsystem_tag, tier=int(c.fidelity_tier), kind=c.program_kind.value,
                equations=_equation_lines(c),
                inputs=[{"name": p.name, "lo": p.domain_lo, "hi": p.domain_hi, "unit": p.unit_expr}
                        for p in c.ports_with_role(SlotRole.INPUT_PORT)],
                outputs=[{"name": p.name, "unit": p.unit_expr} for p in c.ports_with_role(SlotRole.OUTPUT_PORT)],
                vault_run_id=c.provenance.vault_run_id, manifest_blake3_16=c.provenance.vault_manifest_blake3[:16]))
        packet.wires = [f"{w.src_component}.{w.src_port} -> {w.dst_component}.{w.dst_port}"
                        + (f" (x{w.unit_scale:g} +{w.unit_offset:g})" if (w.unit_scale, w.unit_offset) != (1.0, 0.0) else "")
                        for w in ir.wires][:40]
        packet.execution_plan = [f"layer {b.kahn_layer}: {list(b.component_ids)} {b.solver_strategy}"
                                 + (" (cyclic SCC)" if b.is_cyclic_scc else "") for b in ir.execution_plan]
        packet.superseded_lineage = [f"cycle {cyc}: {old} superseded by {new}" for old, new, cyc in ir.superseded_lineage]

    # ---- zero-token quantitative analysis ------------------------------------------------------------------------
    objs = [(o.objective_id, o.direction) for o in task.objectives]
    pts, bidx = _select_front(front, objs)
    packet.pareto_points = pts
    packet.pareto_size = len(front)
    if bidx >= 0 and ir is not None:
        chosen = front[bidx]
        run_probe = probe
        if run_probe is None and run_sensitivities:
            try:
                run_probe = _make_probe(ws, ir, Path(cargo_target_dir) if cargo_target_dir else None, notes)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"simulator access failed ({type(exc).__name__})")
                run_probe = None
        elif not run_sensitivities:
            run_probe = None
        try:
            base, sens = _analyse_baseline(task, ir, run_probe, chosen.get("design") or {},
                                           chosen.get("objectives") or {}, chosen.get("slacks") or {}, notes)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"baseline analysis failed ({type(exc).__name__})")
            base, sens = None, None
        if base is not None:
            base["point_role"] = "knee" if len(objs) >= 2 else "single_objective_optimum"
            base["pareto_index"] = bidx + 1
        packet.baseline, packet.sensitivities = base, sens
    elif ir is None:
        notes.append("no certified SystemModelIR is active: no quantitative baseline")
    else:
        notes.append("no certified feasible Pareto point is stored: no quantitative baseline")
    packet.analysis_notes = notes

    # ---- bounded-token fit ---------------------------------------------------------------------------------------
    for trim in ("rationale", "front", "equations", "wires"):
        if packet.approx_tokens() <= TOKEN_BUDGET:
            break
        if trim == "rationale":
            packet.rationale_excerpts = packet.rationale_excerpts[-2:]
        elif trim == "front":
            keep = [p for p in packet.pareto_points if p["index"] == (packet.baseline or {}).get("pareto_index")]
            packet.pareto_points = (packet.pareto_points[:4] + keep)[:5]
        elif trim == "equations":
            for c in packet.components:
                c.equations = [e[:140] for e in c.equations[:3]]
        else:
            packet.wires = packet.wires[:16]
    return packet
