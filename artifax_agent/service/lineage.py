"""Linked Revision lineage: InheritedContext builder, sealed header format & tamper parity check (Layer 5)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import blake3
from pydantic import BaseModel, ConfigDict, Field, model_serializer

from ..schemas.errors import INFEASIBILITY_VERDICTS
from ..storage.sealing import canonical_json
from . import ART
from .readonly import active_ir, latest_run, open_db

__all__ = [
    "InheritedContext",
    "ParentHeader",
    "LineageVerification",
    "inherited_context_digest",
    "build_inherited_context",
    "lineage_header",
    "parse_lineage_header",
    "verify_lineage",
]

_LINEAGE_DOMAIN = b"artifax.web.inherited_context.v1\x00"
_HEADER_RE = re.compile(r"\[ARTIFAX-LINEAGE v1\]\n(.*?)\n\[/ARTIFAX-LINEAGE\]", re.DOTALL)


class ParentHeader(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    project_id: str
    task_id: str
    task_lock_blake3: str
    run_id: str
    terminal_verdict: str | None = None
    epistemic_scope: str = "STANDARD_PHYSICS"
    run_manifest_blake3: str = ""


class InheritedContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: str = "artifax.web.inherited_context.v1"
    parent_header: ParentHeader
    dossier_digest: str = ""
    dossier_excerpt: str = ""
    model_summary: dict[str, Any] = Field(default_factory=dict)
    refutations: list[dict[str, Any]] = Field(default_factory=list)
    vault_receipts: list[dict[str, Any]] = Field(default_factory=list)
    design_hints: dict[str, float] = Field(default_factory=dict)
    parent_task_spec: dict[str, Any] | None = None  # the parent's sealed TaskSpec: the base of a structured revision delta
    reusable_forms: list[dict[str, Any]] = Field(default_factory=list)  # parent Mode B forms for zero-LLM child re-certification

    @model_serializer(mode="wrap")
    def _canonical(self, handler: Any) -> dict[str, Any]:
        out = handler(self)
        if not out.get("reusable_forms"):
            out.pop("reusable_forms", None)
        return out


class LineageVerification(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ok: bool | None
    detail: str | None = None
    parent_project_id: str | None = None


def _front_ends(objectives: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The front point that is best in each objective: the first stored points say nothing about where the front ends."""
    ends: list[dict[str, Any]] = []
    for objective in objectives:
        sign = 1.0 if str(objective.direction).upper().startswith("MIN") else -1.0
        keys = (objective.objective_id, objective.metric_port)
        scored = [(sign * float(value), index) for index, row in enumerate(rows) for key, value in row["objectives"].items()
                  if key in keys]
        if scored:
            best = rows[min(scored)[1]]
            ends.append({**best, "best_in": objective.metric_port, "of_points": len(rows)})
    return ends or rows[:1]


def inherited_context_digest(ctx: InheritedContext) -> str:
    """BLAKE3 domain-separated digest over canonical JSON of InheritedContext."""
    raw = canonical_json(ctx.model_dump(mode="json"))
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return blake3.blake3(_LINEAGE_DOMAIN + data).hexdigest()


def _extract_dossier_excerpt(dossier_text: str, *, max_chars: int = 8000) -> str:
    """Extract fixed summary sections from DESIGN_DOSSIER.md up to max_chars (~2,000 tokens)."""
    if not dossier_text:
        return ""
    keep_headings = ("task", "certified", "pareto", "bottleneck", "constraint", "open", "verdict", "summary")
    lines = dossier_text.splitlines()
    out: list[str] = []
    taking = True
    for line in lines:
        if line.startswith("#"):
            low = line.lower()
            taking = any(h in low for h in keep_headings)
        if taking:
            out.append(line)
        if sum(len(x) + 1 for x in out) >= max_chars:
            break
    return "\n".join(out)[:max_chars]


def build_inherited_context(
    parent_ws: Path,
    *,
    parent_project_id: str,
    include_dossier: bool = True,
    include_model: bool = True,
    include_refutations: bool = True,
    include_vault_receipts: bool = True,
) -> tuple[InheritedContext, str]:
    """Pure read-only extraction of sealed parent state for a Linked Revision or planner digest."""
    from ..docs_writer.reporter import DOSSIER, MANIFEST
    from ..governance.refutation_ledger import RefutationLedger
    from ..schemas.task_spec import TaskSpec
    from ..storage.run_manifest import file_digest, read_manifest

    parent_ws = Path(parent_ws)
    db = open_db(parent_ws, read_only=True)
    try:
        row = latest_run(db)
        rid = row["run_id"]
        task = TaskSpec.model_validate_json(row["task_spec_json"])
        man = read_manifest(parent_ws / ART / MANIFEST) or {}
        eff_scope = man.get("epistemic_scope") or task.epistemic_scope
        header = ParentHeader(
            project_id=parent_project_id,
            task_id=task.task_id,
            task_lock_blake3=row["task_lock_digest"],
            run_id=rid,
            terminal_verdict=row["terminal_verdict"],
            epistemic_scope=eff_scope,
            run_manifest_blake3=str(man.get("manifest_blake3") or ""),
        )
        dossier_path = parent_ws / DOSSIER
        dossier_digest = file_digest(dossier_path) if dossier_path.is_file() else ""
        dossier_excerpt = ""
        if include_dossier and dossier_path.is_file():
            dossier_excerpt = _extract_dossier_excerpt(dossier_path.read_text(encoding="utf-8", errors="replace"))

        ir = None
        try:
            ir = active_ir(db, row)
        except Exception:
            ir = None

        front_rows = []
        if ir is not None:
            for r in db.query(
                "SELECT design_vars_json, objectives_json, slacks_json FROM pareto_frontier "
                "WHERE run_id=? AND model_blake3=? ORDER BY point_idx",
                (rid, ir.model_blake3),
            ):
                front_rows.append(
                    {
                        "design": json.loads(r["design_vars_json"]),
                        "objectives": json.loads(r["objectives_json"]),
                        "slacks": json.loads(r["slacks_json"]),
                    }
                )
        best_point = front_rows[0] if front_rows else {}
        design_hints: dict[str, float] = {}
        if include_model and best_point.get("design"):
            design_hints = {str(k): float(v) for k, v in sorted(best_point["design"].items())}

        infeasibility_mus: list[str] = []
        if str(row["terminal_verdict"] or "") in INFEASIBILITY_VERDICTS:
            try:
                drows = db.query(
                    "SELECT payload_json FROM diagnostics WHERE run_id=? AND kind LIKE '%INFEAS%' ORDER BY id DESC LIMIT 3",
                    (rid,),
                )
                for dr in drows:
                    dp = json.loads(dr["payload_json"] or "{}")
                    mus = dp.get("mus") or dp.get("mus_core") or []
                    if isinstance(mus, list) and mus:
                        infeasibility_mus = [str(x) for x in mus[:12]]
                        break
            except Exception:
                pass

        pareto_anchors: list[dict[str, Any]] = []
        if front_rows:
            pareto_anchors = _front_ends(task.objectives, front_rows)

        model_summary: dict[str, Any] = {}
        if include_model:
            from ..schemas.system_ir import SlotRole

            model_summary = {
                "regime": task.physical_regime[:400],
                "margin_point": design_hints,     # the stored front point the constraint margins were read at
                "physics_profile": task.physics_profile,
                "subsystems": list(task.required_subsystems),
                "design_variables": [
                    {
                        "name": d.name,
                        "unit": d.unit_expr,
                        "lo": d.lo,
                        "hi": d.hi,
                        "last_value": design_hints.get(d.name),
                    }
                    for d in task.design_variables
                ],
                "objectives": [
                    {
                        "id": o.objective_id,
                        "metric": o.metric_port,
                        "direction": o.direction,
                        "unit": o.unit_expr,
                        "target": o.target_value,
                        "definition_expr": o.definition_expr,
                        "last_value": (best_point.get("objectives") or {}).get(o.objective_id),
                    }
                    for o in task.objectives
                ],
                "constraints": [
                    {
                        "id": c.constraint_id,
                        "metric": c.metric_port,
                        "cmp": c.comparator,
                        "rhs": c.rhs_label(),
                        "limit": None if c.is_symbolic else float(c.threshold),
                        "rhs_expr": c.rhs_expr,
                        "definition_expr": c.definition_expr,
                        "unit": c.unit_expr,
                        "last_margin": (best_point.get("slacks") or {}).get(c.constraint_id),
                    }
                    for c in task.constraints
                ],
                "governing_equations": [
                    {
                        "id": eq.equation_id,
                        "lhs": eq.lhs_expr,
                        "rhs": eq.rhs_expr,
                        "unit": eq.unit_expr,
                    }
                    for eq in getattr(task, "governing_equations", ())
                ],
                "constants": [
                    {"name": n, "value": float(v[0]), "unit": str(v[1])}
                    for n, v in sorted(task.global_constants.items())
                ],
                "components": (
                    [
                        {
                            "id": c.component_id,
                            "subsystem": c.subsystem_tag,
                            "fidelity_tier": int(c.fidelity_tier),
                            "certified": True,
                            "inputs": [
                                {"name": p.name, "unit": p.unit_expr, "lo": p.domain_lo, "hi": p.domain_hi}
                                for p in c.ports
                                if p.role == SlotRole.INPUT_PORT
                            ],
                            "outputs": [
                                {"name": p.name, "unit": p.unit_expr, "lo": p.domain_lo, "hi": p.domain_hi}
                                for p in c.ports
                                if p.role == SlotRole.OUTPUT_PORT
                            ],
                        }
                        for c in ir.components[:12]
                    ]
                    if ir is not None
                    else []
                ),
                "pareto_anchors": pareto_anchors,
                "infeasibility_mus": infeasibility_mus,
            }

        refutations: list[dict[str, Any]] = []
        if include_refutations:
            for e in RefutationLedger(db, rid).entries()[:20]:
                refutations.append(
                    {
                        "subsystem": e.subsystem_tag,
                        "signature": e.claim_family[:16],
                        "claim_family": e.claim_family,
                        "claim": e.claim_expression[:160],
                        "witness": {str(k): float(v) for k, v in sorted(e.witness.items())}
                        if isinstance(e.witness, dict)
                        else {},
                    }
                )

        vault_receipts: list[dict[str, Any]] = []
        if include_vault_receipts and ir is not None:
            for c in ir.components[:12]:
                vault_receipts.append(
                    {
                        "component_id": c.component_id,
                        "vault_run_id": c.provenance.vault_run_id,
                        "manifest_blake3": c.provenance.vault_manifest_blake3,
                    }
                )

        reusable_forms: list[dict[str, Any]] = []
        if include_model and ir is not None and ir.components:
            active_comp_map = {c.component_id: c for c in ir.components}
            try:
                prows = db.query(
                    "SELECT proposal_json FROM cycles WHERE run_id=? AND committed_digest IS NOT NULL "
                    "AND proposal_json IS NOT NULL ORDER BY cycle_id ASC",
                    (rid,),
                )
            except Exception:
                prows = []
            seen_ids: set[str] = set()
            for pr in prows:
                try:
                    p = json.loads(pr["proposal_json"])
                except (ValueError, TypeError):
                    continue
                cid = str(p.get("candidate_component_id") or "")
                form = p.get("structured_target_form")
                if (
                    cid in active_comp_map
                    and cid not in seen_ids
                    and p.get("falsum_mode") == "MODE_B_STRUCTURED"
                    and isinstance(form, dict)
                    and isinstance(form.get("schema_version"), str)
                    and ".form." in form["schema_version"]
                ):
                    seen_ids.add(cid)
                    comp = active_comp_map[cid]
                    reusable_forms.append({
                        "component_id": cid,
                        "subsystem_tag": comp.subsystem_tag,
                        "fidelity_tier": int(comp.fidelity_tier),
                        "falsum_target_id": str(p.get("falsum_target_id") or "PARAM_SWEEP_UNIVERSAL"),
                        "structured_target_form": form,
                    })

        ctx = InheritedContext(
            parent_header=header,
            dossier_digest=dossier_digest,
            dossier_excerpt=dossier_excerpt,
            model_summary=model_summary,
            refutations=refutations,
            vault_receipts=vault_receipts,
            design_hints=design_hints,
            parent_task_spec=task.model_dump(mode="json"),
            reusable_forms=reusable_forms,
        )
        return ctx, inherited_context_digest(ctx)
    finally:
        db.close()


def lineage_header(header: ParentHeader, inherited_blake3: str) -> str:
    """Format the deterministic lineage header placed at the top of a child's raw_goal_text."""
    return "\n".join(
        [
            "[ARTIFAX-LINEAGE v1]",
            f"parent_project: {header.project_id}",
            f"parent_task_id: {header.task_id}",
            f"parent_task_lock_blake3: {header.task_lock_blake3}",
            f"parent_run_id: {header.run_id}",
            f"parent_verdict: {header.terminal_verdict or 'NONE'}",
            f"parent_run_manifest_blake3: {header.run_manifest_blake3}",
            f"inherited_context_blake3: {inherited_blake3}",
            "[/ARTIFAX-LINEAGE]",
        ]
    )


def parse_lineage_header(raw_goal_text: str) -> dict[str, str] | None:
    """Round-trip parser for the sealed `[ARTIFAX-LINEAGE v1]` header."""
    m = _HEADER_RE.search(raw_goal_text or "")
    if not m:
        return None
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip()
    return out


def verify_lineage(child_ws: Path, projects_root: Path) -> LineageVerification:
    """Zero-token provenance check of a child revision against its parent workspace."""
    from ..docs_writer.reporter import MANIFEST
    from ..schemas.task_spec import TaskSpec
    from ..storage.run_manifest import read_manifest

    child_ws = Path(child_ws)
    try:
        db = open_db(child_ws, read_only=True)
        try:
            row = latest_run(db)
            task = TaskSpec.model_validate_json(row["task_spec_json"])
        finally:
            db.close()
    except Exception:
        return LineageVerification(ok=None, detail=None, parent_project_id=None)

    hdr = parse_lineage_header(task.raw_goal_text)
    if not hdr:
        return LineageVerification(ok=None, detail=None, parent_project_id=None)

    parent_id = hdr.get("parent_project", "")
    inherited_path = child_ws / ART / "web" / "inherited_context.json"
    if inherited_path.is_file():
        try:
            ctx = InheritedContext.model_validate_json(inherited_path.read_text(encoding="utf-8"))
            if inherited_context_digest(ctx) != hdr.get("inherited_context_blake3"):
                return LineageVerification(
                    ok=False,
                    detail="inherited_context.json digest mismatch",
                    parent_project_id=parent_id,
                )
        except Exception:
            return LineageVerification(
                ok=False,
                detail="inherited_context.json unreadable",
                parent_project_id=parent_id,
            )

    parent_ws = (Path(projects_root) / parent_id).resolve()
    if not parent_ws.is_dir():
        return LineageVerification(ok=False, detail="parent deleted", parent_project_id=parent_id)
    try:
        pdb = open_db(parent_ws, read_only=True)
        try:
            prow = latest_run(pdb)
        finally:
            pdb.close()
    except Exception:
        return LineageVerification(ok=False, detail="parent unreadable", parent_project_id=parent_id)

    if prow["task_lock_digest"] != hdr.get("parent_task_lock_blake3"):
        return LineageVerification(
            ok=False,
            detail="parent task lock changed after fork",
            parent_project_id=parent_id,
        )
    pman = read_manifest(parent_ws / ART / MANIFEST) or {}
    expected_man = hdr.get("parent_run_manifest_blake3") or ""
    if expected_man and str(pman.get("manifest_blake3") or "") != expected_man:
        return LineageVerification(
            ok=False,
            detail="parent manifest changed after fork",
            parent_project_id=parent_id,
        )
    return LineageVerification(ok=True, detail="parent unchanged", parent_project_id=parent_id)
