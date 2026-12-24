"""Closed-loop, crash-resumable design FSM (Layer 4).

Only PROPOSE_HYPOTHESIS, PROPOSE_WIRING (when deterministic wiring is ambiguous), RECONCILE_CONTRADICTION and the
TEST_GLOBAL_INFEASIBILITY feasibility assessment ever reach the outer LLM; every other state is deterministic. The FSM
state, the cycle counter and a JSON context are persisted to SQLite WAL at every state boundary, so `artifax resume`
continues from the exact committed state (states after RUN_FALSUM re-enter from the durable Vault receipt).
"""
from __future__ import annotations

import hashlib
import json
import sys
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from hypo_verify.ir.expr_ast import expr_free_symbols

from ..composition.slot_roles import is_producing_port
from ..composition.rhs_expr import RhsError, rhs_symbols
from ..composition.system_ir import build_system_ir, expr_of, extend_wiring, open_metrics
from ..composition.tx_store import TxStore
from ..composition.vault_admission import AdmittedComponent, AdmittedRefutation, admit_bundle
from ..consistency.gate_l1_static import normalize_wire_units
from ..consistency.gate_l2_domain import certified_output_ranges, output_expression, refined_reachable_interval
from ..consistency.infeasibility import prove_infeasibility
from ..consistency.pipeline import GateOutcome, as_gate, integrate, supersede
from ..consistency.premises import analyse_premises
from ..falsum_seam.client import FalsumSeamProtocol
from ..falsum_seam.grounding import build_grounding
from ..governance.budget_governor import BudgetGovernor, budget_stop_reason
from ..governance.refutation_ledger import RefutationLedger, claim_family, proposal_fingerprint
from ..schemas.errors import (INFEASIBILITY_VERDICTS, ConsistencyGateError, IntegrityError, ToolchainError,
                              VaultAdmissionError, clip_text)
from ..schemas.falsum_envelope import BudgetExceededAbort, FalsumOutcomeEnvelope, FalsumVerdict
from ..schemas.llm_io import (
    AssumptionReconciliation, FeasibilityAssessment, HypothesisProposal, WiringIntent, normalize_slug,
)
from ..schemas.system_ir import (
    CONSTRAINT, DESIGN_VAR, GLOBAL_CONST, OBJECTIVE, CertifiedComponent, FidelityTier, PortWire, SystemModelIR,
)
from ..schemas.task_spec import TaskSpec
from ..schemas.engine_contract import CLAIM_SYMBOL_MAX
from ..sim.cargo_driver import build_simulator, run_simulator
from ..sim.coverage import compute_coverage
from ..storage.sealing import canonical_json
from ..storage.state_db import StateDB, utc_now
from .loop_recovery import INFEASIBILITY_INTENT, LoopController, RecoveryPlan, uniqueness_guidance
from .bottleneck import Bottleneck, certified_front, phase_for, rank_bottlenecks
from .bound_claim import build_bound_form, operand_orders
from .cycle_brief import build_brief
from .diagnostics import prefix_code, truncate_words
from .form_projection import binding_from_inventory, pinned_parameter_diagnostic, preflight_form
from .dag_synthesis import ready_locked_laws, unbounded_locked_laws
from .direct_definition import (build_definition_sweep_form, definition_component_id, matching_pack_law, may_read_as_metric,
                                may_wire)
from .sound_bounds import locked_thresholds, preflight_with_rewrite
from .widened_recert import widen_form_to_child_box
from .implicit_binding import build_implicit_balance_form, implicit_component_id
from .llm_agent import TranslationFailed
from . import failure_hints as fh
from .limit_probe import build_objective_only_form, explain_attainability
from .problem_space import ProblemSpace
from ..schemas.problem_space import LimitProvenance, MechanismLimit, RefutedRegion, Stage
from .termination import TerminationState, evaluate_termination

__all__ = ["ArtifaxFSM", "Reporter", "CycleRecord", "TERMINAL_STATES", "POST_FALSUM_STATES"]

TERMINAL_STATES = ("GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED", "FRONTIER_EXHAUSTED_CERTIFIED", "DEFINITIVE_INFEASIBILITY_CERTIFIED",
                   "CONDITIONAL_INFEASIBILITY_CERTIFIED",
                   "BUDGET_EXHAUSTED_CHECKPOINTED", "STALLED_CIRCUIT_BREAKER", "FATAL_INTEGRITY_HALT",
                   "FATAL_TOOLCHAIN_HALT")
POST_FALSUM_STATES = ("UPDATE_REFUTATION_LEDGER", "PROPOSE_WIRING", "INTEGRATION_CONSISTENCY_GATE",
                      "RECONCILE_CONTRADICTION", "COMPILE_AND_OPTIMIZE_SIM")
BLOCK_P_CHARS = 2800
OPT_REQUEST = {"cmd": "optimize", "seed": 20260101, "population": 32, "generations": 25}


class Reporter(Protocol):
    def on_event(self, kind: str, payload: Mapping[str, Any]) -> None: ...
    def on_cycle(self, record: "CycleRecord", fsm: "ArtifaxFSM") -> None: ...
    def on_terminal(self, verdict: str, reason: str, fsm: "ArtifaxFSM") -> None: ...


@dataclass
class CycleRecord:
    cycle_id: int
    started_utc: str
    top_bottleneck: str | None = None
    phase: str = ""
    proposal: dict[str, Any] | None = None
    falsum_verdict: str | None = None
    vault_run_id: str | None = None
    vault_manifest: str | None = None
    consistency: dict[str, Any] | None = None
    committed_digest: str | None = None
    outcome: str = ""
    hypervolume: float | None = None
    hv_delta: float | None = None
    best_objectives: dict[str, float] | None = None
    notes: list[str] = field(default_factory=list)
    epistemic_scope: str = "STANDARD_PHYSICS"
    shbt_pack_blake3: str | None = None



CYCLE_SCOPED_AXES = ("tokens_per_cycle", "tokens_per_falsum_run")


def wiring_dimension_error(src_ref: str, dst_ref: str, src_dim: Mapping[str, tuple[int, ...]],
                           dst_dim: Mapping[str, tuple[int, ...]]) -> str | None:
    """A wire may only join identical SI dimensions. Name the sources that fit instead of letting the integration gate
    reject the whole candidate (L1_UNIT_DIMENSION_MISMATCH) after the Falsum spend."""
    want, got = dst_dim.get(dst_ref), src_dim.get(src_ref)
    if want is None or got is None or want == got:
        return None
    fit = sorted(k for k, d in src_dim.items() if d == want)
    return (f"dimension mismatch {src_ref} {got} -> {dst_ref} {want}; sources with dimension {want}: "
            f"{fit or 'none (this port has no matching variable, constant or output)'}")


#: verifier-answered cycles an optional fidelity upgrade may spend without superseding its component
UPGRADE_ATTEMPTS = 2
#: cycles the loop may spend looking for another model of a quantity whose AI-written law alone makes the task infeasible
DISPUTE_SEARCH_CYCLES = 2


class ArtifaxFSM:
    def __init__(self, workspace: Path, *, db: StateDB, governor: BudgetGovernor, task: TaskSpec, run_id: str,
                 agent: Any, falsum: FalsumSeamProtocol, reporter: Reporter | None = None,
                 cargo_target_dir: Path | None = None, falsum_root: Path | None = None,
                 cancel_check: Any = None, inherited: Any = None) -> None:
        self.ws = Path(workspace)
        self.art = self.ws / ".artifax"
        self.db, self.gov, self.task, self.run_id = db, governor, task, run_id
        self.agent, self.falsum, self.reporter = agent, falsum, reporter
        self.target_dir = cargo_target_dir
        self.falsum_root = falsum_root or (self.art / "falsum")
        self.cancel_check = cancel_check
        self.inherited = inherited
        self.store = TxStore(db, run_id)
        self.ledger = RefutationLedger(db, run_id)
        row = db.query_one("SELECT fsm_state, fsm_context_json, current_cycle FROM runs WHERE run_id=?", (run_id,))
        if row is None:
            raise IntegrityError("RUN_NOT_FOUND", run_id)
        self.state = row["fsm_state"]
        self.ctx: dict[str, Any] = json.loads(row["fsm_context_json"] or "{}")
        self.ctx.setdefault("cycle_id", int(row["current_cycle"] or 0))
        for k, v in (("hv_history", []), ("fingerprints", []), ("duplicate_cycles", []), ("certified_bounds", {}),
                     ("examined_upgrades", []), ("empty_streak", 0), ("no_progress", 0), ("idle_cycles", 0), ("contradictions", 0),
                     ("last_opt", None), ("last_sens", []), ("last_cov", None), ("vault_runs", []), ("l3_notes", []),
                     ("recent_inconclusive", []),
                     ("terminal_reason", ""), ("shbt_frontier_active", False),
                     ("epistemic_scope", task.epistemic_scope), ("shbt_pack_blake3", task.shbt_pack_blake3),
                     ("standard_infeasibility_cert", None), ("infeas_checked", []), ("bound_attempts", {})):
            self.ctx.setdefault(k, v)
        self.loop = LoopController(self.ctx.setdefault("loop", {}))   # plain JSON in the context: resume-safe
        self.record: CycleRecord | None = None
        if self.ctx.get("record"):
            self.record = CycleRecord(**self.ctx["record"])
        self._outcome: GateOutcome | None = None
        self._candidate_ir: SystemModelIR | None = None
        self._shbt_pack: Any = None

    def _shbt_active(self) -> bool:
        return self.task.physics_profile == "SHBT_EXTENDED" or (
            self.task.physics_profile == "AUTO_FRONTIER" and bool(self.ctx.get("shbt_frontier_active"))
        )

    def _get_shbt_pack(self) -> Any:
        if self._shbt_pack is None:
            from ..extensions.shbt.loader import load_shbt_pack
            self._shbt_pack = load_shbt_pack()
            self.ctx["epistemic_scope"] = "CONDITIONAL_SHBT_MODEL"
            self.ctx["shbt_pack_blake3"] = self._shbt_pack.pack_blake3
        return self._shbt_pack

    def _shbt_slice(self, bns: list[Bottleneck]) -> Any:
        if not self._shbt_active():
            return None
        from ..extensions.shbt.router import route_shbt_context
        pack = self._get_shbt_pack()
        bn_text = " ".join(b.summary for b in bns[:3])
        escalation_text = " ".join(
            [str(self.ctx.get("standard_infeasibility_reason") or "")]
            + [str(x) for x in (self.ctx.get("standard_infeasibility_mus") or [])]
            + [str(x) for x in (self.ctx.get("standard_infeasibility_conflicting_component_ids") or [])]
        )
        return route_shbt_context(
            pack,
            goal_text=self.task.raw_goal_text,
            physical_regime=self.task.physical_regime,
            subsystems=self.task.required_subsystems,
            bottleneck_text=bn_text,
            infeasibility_reason=escalation_text,
        )

    # -------------------------------------------------------------------------------------------- persistence
    @property
    def cycle_id(self) -> int:
        return int(self.ctx["cycle_id"])

    def _persist(self, state: str, *, announce: bool = True) -> None:
        """Checkpoint the FSM. `announce=False` re-saves the context without a STATE event (a reporter refreshing SQLite
        mid-state must not make the state look entered twice)."""
        self.state = state
        if self.record is not None:
            self.ctx["record"] = self.record.__dict__
        with self.db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET fsm_state=?, fsm_context_json=?, current_cycle=?, updated_at_utc=?, "
                        "wall_clock_used_s=? WHERE run_id=?",
                        (state, json.dumps(self.ctx, sort_keys=True, default=str), self.cycle_id, utc_now(),
                         self.gov.wall_clock_elapsed_s(), self.run_id))
        if announce:
            self._event("STATE", {"state": state, "cycle": self.cycle_id})

    def _event(self, kind: str, payload: Mapping[str, Any]) -> None:
        if self.reporter is not None:
            self.reporter.on_event(kind, payload)

    def diagnostic(self, kind: str, payload: Mapping[str, Any]) -> None:
        with self.db.begin_immediate() as cur:
            seq = cur.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM diagnostics WHERE run_id=? AND cycle_id=?",
                              (self.run_id, self.cycle_id)).fetchone()[0]
            cur.execute("INSERT INTO diagnostics (run_id, cycle_id, seq, kind, payload_json) VALUES (?,?,?,?,?)",
                        (self.run_id, self.cycle_id, seq, kind, json.dumps(payload, sort_keys=True, default=str)))
        if kind == "REASONING_ARTIFACT":
            d = self.art / "cycles" / f"{self.cycle_id:04d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"reasoning_{seq:02d}_{payload.get('step', 'step').lower()}.md").write_text(
                str(payload.get("text", "")), encoding="utf-8")
        self._event(kind, {"cycle": self.cycle_id, **({k: v for k, v in payload.items() if k != "text"})})

    def active_ir(self) -> SystemModelIR | None:
        return self.store.active()

    def sim_dir(self) -> Path:
        return self.art / "sim_workspace"

    # ---------------------------------------------------------------------------------------------- main loop
    def run(self) -> str:
        if self.state in TERMINAL_STATES:
            return self.state
        handlers = {"INIT": self._diagnose, "DIAGNOSE_SIM_BOTTLENECK": self._diagnose,
                    "PROPOSE_HYPOTHESIS": self._propose, "DEDUP_AND_REFUTATION_FILTER": self._propose,
                    "RUN_FALSUM": self._run_falsum, "EVALUATE_TERMINATION": self._evaluate,
                    **{s: self._post_falsum for s in POST_FALSUM_STATES}}
        try:
            while self.state not in TERMINAL_STATES:
                if self.state == "FINALIZE_DOSSIER":
                    self._finalize()
                    break
                try:
                    nxt = handlers[self.state]()
                except BudgetExceededAbort as exc:
                    # a per-cycle / per-verification TOKEN cap ends this cycle as a failed attempt; every run-wide axis
                    # (dollars, total tokens, cycles, wall clock) still terminates the run fail-closed
                    if exc.axis not in CYCLE_SCOPED_AXES or self.cycle_id < 1 or self.state == "EVALUATE_TERMINATION":
                        raise
                    self.gov.denied_axis = None
                    self.record.outcome = "CYCLE_TOKEN_CAP"
                    self.record.notes.append(f"cycle stopped at the {exc.axis} cap in state {self.state}")
                    self._remember("CYCLE_TOKEN_CAP", f"{exc.axis} cap hit in {self.state}: propose a smaller, simpler claim")
                    nxt = "EVALUATE_TERMINATION"
                if nxt in TERMINAL_STATES:
                    self.ctx["pending_verdict"] = nxt
                    nxt = "FINALIZE_DOSSIER"
                self._persist(nxt)
                if self.cancel_check is not None and self.state != "FINALIZE_DOSSIER" and self.cancel_check() == "pause":
                    reseal = getattr(self.reporter, "on_error", None)
                    if callable(reseal):     # a paused workspace is audited at rest: seal the state it stopped in
                        reseal(self)
                    return self.state
        except BudgetExceededAbort as exc:
            self.ctx["pending_verdict"] = "BUDGET_EXHAUSTED_CHECKPOINTED"
            if exc.axis == "user_stop" or (self.cancel_check is not None and self.cancel_check() == "stop"):
                self.ctx["terminal_reason"] = "stopped by user (USER_STOP)"
            else:
                self.ctx["terminal_reason"] = budget_stop_reason(exc.axis)
            self._persist("FINALIZE_DOSSIER")
            self._finalize()
        except (VaultAdmissionError, IntegrityError) as exc:
            self.ctx["pending_verdict"] = "FATAL_INTEGRITY_HALT"
            self.ctx["terminal_reason"] = str(exc)
            self._persist("FINALIZE_DOSSIER")
            self._finalize()
        except ToolchainError as exc:
            self.ctx["pending_verdict"] = "FATAL_TOOLCHAIN_HALT"
            self.ctx["terminal_reason"] = str(exc)
            self._persist("FINALIZE_DOSSIER")
            self._finalize()
        except Exception as exc:
            self._record_control_plane_error(exc)
            raise
        return self.state

    def _record_control_plane_error(self, exc: Exception) -> None:
        """An unexpected error mid-run: close every open budget reservation and record what failed, where. No terminal
        verdict is set, so the workspace stays resumable; the caller re-raises the original error."""
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        try:
            settle = getattr(self.gov, "recover_orphaned_reservations", None)
            payload = {"code": code, "message": str(exc)[:300], "state": self.state, "cycle": self.cycle_id,
                       "reservations_settled": settle() if callable(settle) else 0}
            self.diagnostic("CONTROL_PLANE_ERROR", payload)
            self._event("CONTROL_PLANE_ERROR", payload)
            reseal = getattr(self.reporter, "on_error", None)
            if callable(reseal):   # the manifest is otherwise sealed only at cycle and run ends
                reseal(self)
            self.db.checkpoint()
        except Exception as secondary:   # never mask the original error
            print(f"[artifax] could not record the control-plane error {code}: {type(secondary).__name__}", file=sys.stderr)

    # ------------------------------------------------------------------------------------------- DIAGNOSE
    def _coverage(self, ir: SystemModelIR | None, binary: Path | None = None) -> dict[str, Any] | None:
        """v1.5 P1-A: certified design-space coverage of the active closed model, measured once per snapshot digest."""
        if ir is None or self.ctx["last_opt"] is None or open_metrics(ir, self.task):
            return None
        cov = self.ctx.get("last_cov")
        if not cov or cov.get("model_blake3") != ir.model_blake3:
            cov = compute_coverage(ir, binary or self._active_binary(ir), task=self.task,
                                   front=certified_front(self.ctx["last_opt"])).to_dict()
            self.ctx["last_cov"] = cov
            self.diagnostic("CERTIFIED_COVERAGE", {k: cov[k] for k in (
                "model_blake3", "samples", "box_fraction", "min_axis_ratio", "feasible", "feasible_certified",
                "feasible_fraction", "ok", "error")})
        return cov

    def _graph_key(self, ir: SystemModelIR | None) -> tuple[str, ...]:
        laws = sorted({f"{c.iface_blake3}:{c.body_blake3}" for c in ir.components}) if ir is not None else []
        refs = sorted({canonical_json((e.claim_family, e.witness, e.mus_core, e.domain_box))
                       for e in self.ledger.entries()})
        return (*laws, *refs)

    def _infeasibility_gate(self, ir: SystemModelIR | None, bns: Sequence[Bottleneck]) -> tuple[bool, str]:
        """May a TEST_GLOBAL_INFEASIBILITY detour be taken now? Needs a hard constraint that could conflict, evidence of a
        conflict (an empty certified feasible set, i.e. the ranked B3 test bottleneck, or a recorded refutation) and no
        cooldown after an unproven attempt. Never gates the zero-token deterministic prover itself."""
        evidence = any(b.intent == INFEASIBILITY_INTENT for b in bns) or bool(self.ledger.entries())
        return self.loop.infeasibility_allowed(has_constraints=bool(self.task.constraints), evidence=evidence,
                                               graph_key=self._graph_key(ir))

    def _bottlenecks(self, ir: SystemModelIR | None) -> list[Bottleneck]:
        ranked = self._ranked_bottlenecks(ir)
        ok, _why = self._infeasibility_gate(ir, ranked)
        return self.loop.adjust(ranked, cycle=self.cycle_id, infeasibility_ok=ok)

    def _ps(self) -> ProblemSpace:
        """The persisted problem-space map (`ctx["problem_space"]`); created lazily, so a pre-map workspace resumes unchanged."""
        lock = hashlib.sha256(canonical_json(self.task.model_dump(mode="json")).encode()).hexdigest()
        return ProblemSpace(self.ctx, lock)

    def _ranked_bottlenecks(self, ir: SystemModelIR | None) -> list[Bottleneck]:
        ps = self._ps()
        digest = ir.model_blake3 if ir is not None else ""
        attempted = {o.objective_id for o in self.task.objectives if ps.b6_attempted(o.objective_id, digest)}
        kw: dict[str, Any] = dict(
            opt=self.ctx["last_opt"], sensitivities=self.ctx["last_sens"], empty_feasible_streak=self.ctx["empty_streak"],
            examined_upgrades=self.ctx["examined_upgrades"],
            resolved_bounds=set(self.ctx["certified_bounds"]) | set(self.ctx["bound_attempts"]),
            coverage=self._coverage(ir), attainability_attempted=attempted)
        raw = rank_bottlenecks(self.task, ir, **kw)
        ps.sync(raw, self.cycle_id)
        out = rank_bottlenecks(self.task, ir, problem_space=ps, **kw)
        ps.save()
        return out

    def _diagnose(self) -> str:
        nxt = self.cycle_id + 1
        # P1-6: cycles that ended PROPOSAL_UNTRANSLATABLE (no verifier work was reached) are budgeted separately; the total
        # number of cycles stays hard-bounded and the stall circuit breaker still counts them as zero progress
        self.gov.check_cycle_cap(nxt, free_cycles=int(self.ctx.get("untranslatable_cycles") or 0))
        self.ctx["cycle_id"] = nxt
        self.gov.current_cycle = nxt
        ir = self.active_ir()
        bns = self._bottlenecks(ir)
        self.record = CycleRecord(cycle_id=nxt, started_utc=utc_now(), top_bottleneck=bns[0].bottleneck_id if bns else None,
                                  phase=phase_for(bns[0] if bns else None))
        self.ctx.update(bottlenecks=[b.to_dict() for b in bns], dedup_hits=0, exclusion_cards=[], proposal=None,
                        envelope=None, parent_digest=ir.model_blake3 if ir else None, reconcile_attempts=0,
                        cycle_progress=False, l3_notes=[], progress_before=self._progress_snapshot(ir),
                        committed_component_id=None)
        with self.db.begin_immediate() as cur:
            cur.execute("INSERT OR REPLACE INTO cycles (run_id, cycle_id, phase, bottleneck_json) VALUES (?,?,?,?)",
                        (self.run_id, nxt, self.record.phase, json.dumps([b.to_dict() for b in bns], default=str)))
        if self._check_infeasibility(ir):  # zero-token: Cycle 0 (TaskSpec alone), partial closure, after every commit
            self.record.outcome = "INFEASIBILITY_CERTIFIED"
            return "EVALUATE_TERMINATION"
        if not bns:
            self.record.outcome = "NO_BOTTLENECK"
            return "EVALUATE_TERMINATION"
        if bns[0].intent == "TEST_GLOBAL_INFEASIBILITY":
            return self._feasibility_assessment(ir, bns)
        det = self._try_deterministic_proposal(ir, bns)
        if det is not None:
            if det.candidate_component_id.startswith(("def_", "implicit_", "pack_")):   # read off the lock or the pack
                self.ctx.setdefault("bound_components", []).append(det.candidate_component_id)
            return self._stage_proposal(det)
        return "PROPOSE_HYPOTHESIS"

    def _attainability_proposal(self, ir: SystemModelIR, b6: Bottleneck) -> HypothesisProposal | None:
        """PL-2 (zero LLM): the claim `W(x) > 0` over the feasible design box, where `W = max((T-J)/sJ, hard-constraint
        violations/s_i)`. A verified claim proves the locked target is unattainable under the certified laws."""
        ps = self._ps()
        oid = str(b6.detail["objective_id"])
        obj = next(o for o in self.task.objectives if o.objective_id == oid)
        cov = self._coverage(ir)
        cov_ok = True if cov is None or cov.get("error") else bool(cov.get("ok"))
        form, why = explain_attainability(self.task, ir, obj, coverage_ok=cov_ok)
        problem = preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) if form is not None else why
        if form is not None and any(c in str(problem) for c in ("IDENTIFIABILITY_FAILED", "ALGEBRAIC_EXECUTABLE_MISMATCH")):
            # `max(gap, violations)` dominated by the objective gap cannot be identified by the verifier: the stronger
            # objective-only claim (ignores the hard constraints) is then the sound fallback
            alt = build_objective_only_form(self.task, ir, obj, coverage_ok=cov_ok)
            if alt is not None and preflight_form(alt, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None:
                form, problem = alt, None
        ps.record_probe(b6.bottleneck_id, ir.model_blake3, "FORM_BUILT" if form is not None and not problem else (why if form is None else "PREFLIGHT")[:40])
        ps.save()
        if form is None or problem:
            self.diagnostic("ATTAINABILITY_PROBE_SKIPPED", {"objective": oid, "reason": str(problem)[:300]})
            return None
        self.ctx.pop("bound_claim", None)
        self.ctx["attainability_claim"] = {"objective_id": oid, "target": float(obj.target_value),
                                           "direction": obj.direction, "model_blake3": ir.model_blake3,
                                           "component_ids": sorted(c.component_id for c in ir.components)}
        return HypothesisProposal(
            target_subsystem=normalize_slug(f"attainability_{oid}"), candidate_component_id=normalize_slug(f"attain_{oid}")[:40],
            hypothesis_intent="CERTIFY_PHYSICAL_UPPER_BOUND", falsum_mode="MODE_B_STRUCTURED",
            falsum_target_id="PARAM_SWEEP_UNIVERSAL", fidelity_tier=2, structured_target_form=form,
            addresses_bottleneck_id=b6.bottleneck_id,
            engineering_rationale=f"Zero-LLM attainability certificate: is the locked target {obj.target_value:g} of {oid} reachable "
                                  "by any feasible design under the certified laws?")

    def _stage_proposal(self, proposal: HypothesisProposal) -> str:
        """Persist a proposal and advance to RUN_FALSUM."""
        fp = proposal_fingerprint(proposal)
        self.ctx["fingerprints"].append(fp)
        with self.db.begin_immediate() as cur:
            cur.execute("INSERT OR IGNORE INTO proposal_fingerprints (run_id, cycle_id, fingerprint, outcome) "
                        "VALUES (?,?,?,?)", (self.run_id, self.cycle_id, fp, "SUBMITTED"))
            cur.execute("UPDATE cycles SET proposal_hash=?, proposal_json=? WHERE run_id=? AND cycle_id=?",
                        (fp, proposal.model_dump_json(), self.run_id, self.cycle_id))
        self.ctx["proposal"] = proposal.model_dump(mode="json")
        self.record.proposal = {"mode": proposal.falsum_mode, "intent": proposal.hypothesis_intent,
                                "target_id": proposal.falsum_target_id, "component": proposal.candidate_component_id,
                                "subsystem": proposal.target_subsystem, "bottleneck": proposal.addresses_bottleneck_id}
        return "RUN_FALSUM"

    def _pack_law_proposal(self, metric: str, bottleneck: Bottleneck,
                           active_ids: set[str]) -> HypothesisProposal | None:
        """A locked definition that restates a sealed pack law is admitted as that pack law (zero LLM), so it carries the
        law's id and the SHBT regime and No-Go gates run on it."""
        from ..extensions.shbt.router import instantiate_mode_b_form

        pack = self._get_shbt_pack()
        found = matching_pack_law(self.task, metric, pack.laws.values())
        if found is None:
            return None
        law, box = found
        cid = f"pack_{law.law_id}"[:48]
        if cid in active_ids:
            return None
        form = instantiate_mode_b_form(law, domain_overrides=box)
        problem = preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)
        if problem is not None:
            self.diagnostic("SHBT_LAW_PREFLIGHT_REJECTED", {"law_id": law.law_id, "error": str(problem)[:600]})
            return None
        self.diagnostic("SHBT_LAW_INSTANTIATED", {"law_id": law.law_id, "box": box, "regime_tier": str(law.regime_tier),
                                                  "matched": "locked definition"})
        return HypothesisProposal(
            target_subsystem=normalize_slug(self.task.required_subsystems[0] if self.task.required_subsystems else "core"),
            candidate_component_id=cid,
            hypothesis_intent="NEW_SUBSYSTEM_MODEL",
            falsum_mode="MODE_B_STRUCTURED",
            falsum_target_id="PARAM_SWEEP_UNIVERSAL",
            fidelity_tier=int(law.fidelity_tier),
            structured_target_form=form,
            shbt_law_id=law.law_id,
            shbt_domain_box=box,
            addresses_bottleneck_id=bottleneck.bottleneck_id,
            engineering_rationale=f"The locked definition of {metric} is the sealed pack law {law.law_id}; admitted as such.",
        )

    def _try_deterministic_proposal(self, ir: SystemModelIR | None,
                                    bns: list[Bottleneck]) -> HypothesisProposal | None:
        """Zero-LLM deterministic Mode B proposals: (A) parent-component re-certification on Linked Revisions (I6),
        and (B) direct-formula binding for locked objective/constraint `definition_expr` over design vars/constants."""
        active_ids = {c.component_id for c in (ir.components if ir else ())}
        b6 = bns[0] if bns and getattr(bns[0], "intent", None) == "CERTIFY_TARGET_ATTAINABILITY" else None
        if b6 is not None and ir is not None:
            return self._attainability_proposal(ir, b6)
        if active_ids.intersection(self.ctx.get("standard_infeasibility_conflicting_component_ids") or ()):
            return None
        handoff = self.ctx.get("composition_handoff") or {}
        failure = self.ctx.get("last_failure") or {}
        if ir is not None and (handoff.get("cycle") == self.cycle_id - 1
                               or str(failure.get("code", "")).startswith("UNIQUENESS_FAILED:")):
            composed = self._try_composed_definition(ir, bns)
            if composed is not None:
                return composed
        # (A) Zero-LLM parent-component re-certification on Linked Revisions (child re-proves via own Vault Manifest v2)
        reusable = getattr(self.inherited, "reusable_forms", None) or []
        if reusable:
            tried = list(self.ctx.get("recertified_parents") or [])
            dvs = {d.name: d for d in self.task.design_variables}
            consts = self.task.global_constants
            active_outputs = {p.name for c in (ir.components if ir else ()) for p in c.ports if is_producing_port(p.role)}
            widened_pending = list(self.ctx.get("recert_widened_pending") or [])
            for item in reusable:
                cid = str(item.get("component_id") or "")
                if not cid or cid in active_ids:
                    continue
                fall_back = False
                if cid in tried:
                    # v1.6 N3: the widened-box attempt of this component did not commit (Falsum falsified or a gate refused the
                    # claim on the wider box): certify the parent's own form on the parent box (PARTIAL_OVERLAP; B2 extends it)
                    if cid not in widened_pending:
                        continue
                    widened_pending.remove(cid)
                    self.ctx["recert_widened_pending"] = widened_pending
                    fall_back = True
                else:
                    tried.append(cid)
                    self.ctx["recertified_parents"] = tried
                raw_form = item.get("structured_target_form")
                target_id = str(item.get("falsum_target_id") or "PARAM_SWEEP_UNIVERSAL")
                if not isinstance(raw_form, dict):
                    continue
                # Check compatibility: every parameter matching a locked child constant must match value;
                # every searched input must exist as a child design variable or active component output.
                compatible = True
                for param in raw_form.get("parameters") or ():
                    pname = str(param.get("name") or "")
                    if pname in consts:
                        try:
                            pv = float(param.get("value"))
                            cv = float(consts[pname][0])
                            if abs(pv - cv) > 1e-6 * max(abs(cv), 1e-12):
                                compatible = False
                                break
                        except (ValueError, TypeError):
                            compatible = False
                            break
                if not compatible:
                    continue
                for s_item in raw_form.get("searched") or ():
                    sname = str(s_item.get("name") or "")
                    if sname not in dvs and sname not in active_outputs:
                        compatible = False
                        break
                if not compatible:
                    continue
                # Also skip recertifying a parent component if the child revision modified the locked formula
                # (definition_expr or governing_equation) for any output port produced by this parent component.
                child_defs: dict[str, str] = {}
                for _o in self.task.objectives:
                    if _o.definition_expr:
                        child_defs[str(_o.metric_port)] = str(_o.definition_expr)
                for _k in self.task.constraints:
                    if _k.definition_expr:
                        child_defs[str(_k.metric_port)] = str(_k.definition_expr)
                for _eq in getattr(self.task, "governing_equations", ()):
                    _lhs = str(_eq.lhs_expr).strip()
                    if _lhs.isidentifier():
                        child_defs.setdefault(_lhs, str(_eq.rhs_expr))
                parent_defs: dict[str, str] = {}
                parent_spec_raw = getattr(self.inherited, "parent_task_spec", None) or {}
                if isinstance(parent_spec_raw, dict):
                    for _o in parent_spec_raw.get("objectives") or ():
                        if isinstance(_o, dict) and _o.get("definition_expr"):
                            parent_defs[str(_o.get("metric_port") or "")] = str(_o["definition_expr"])
                    for _k in parent_spec_raw.get("constraints") or ():
                        if isinstance(_k, dict) and _k.get("definition_expr"):
                            parent_defs[str(_k.get("metric_port") or "")] = str(_k["definition_expr"])
                    for _eq in parent_spec_raw.get("governing_equations") or ():
                        if isinstance(_eq, dict):
                            _lhs = str(_eq.get("lhs_expr") or "").strip()
                            if _lhs.isidentifier():
                                parent_defs.setdefault(_lhs, str(_eq.get("rhs_expr") or ""))
                form_formula_names = {str(f.get("name") or "") for f in (raw_form.get("formulas") or ()) if isinstance(f, dict)}
                form_known_syms = (
                    {str(s.get("name") or "") for s in (raw_form.get("searched") or ()) if isinstance(s, dict)}
                    | {str(p.get("name") or "") for p in (raw_form.get("parameters") or ()) if isinstance(p, dict)}
                    | form_formula_names
                    | {"pi", "e", "e_euler"}
                )
                for _out_name in form_formula_names:
                    if _out_name in child_defs:
                        _cdef = child_defs[_out_name]
                        _pdef = parent_defs.get(_out_name)
                        if _pdef is not None and _cdef.replace(" ", "") != _pdef.replace(" ", ""):
                            compatible = False
                            break
                        from ..composition.rhs_expr import rhs_symbols as _rhs_syms
                        try:
                            if not (_rhs_syms(_cdef) <= form_known_syms):
                                compatible = False
                                break
                        except Exception:
                            pass
                if not compatible:
                    continue
                form = json.loads(json.dumps(raw_form))
                widened = False
                if not fall_back:
                    wide = widen_form_to_child_box(form, dvs)
                    if wide is not None:
                        wide_problem = preflight_form(wide, target_id=target_id, deep=True)
                        if wide_problem is None:
                            form, widened = wide, True
                            widened_pending.append(cid)
                            self.ctx["recert_widened_pending"] = widened_pending
                        else:
                            self.diagnostic("PARENT_WIDENED_RECERTIFICATION_REFUSED", {
                                "component_id": cid, "reason": str(wide_problem)[:300]})
                if preflight_form(form, target_id=target_id, deep=True) is None:
                    self.diagnostic("PARENT_COMPONENT_RECERTIFICATION", {
                        "component_id": cid, "target_id": target_id,
                        "subsystem": item.get("subsystem_tag", "inherited"),
                        "box": "CHILD_WIDENED" if widened else "PARENT",
                    })
                    return HypothesisProposal(
                        target_subsystem=normalize_slug(str(item.get("subsystem_tag") or (self.task.required_subsystems[0] if self.task.required_subsystems else "core"))),
                        candidate_component_id=cid,
                        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                        falsum_mode="MODE_B_STRUCTURED",
                        falsum_target_id=target_id,
                        fidelity_tier=int(item.get("fidelity_tier") or 2),
                        structured_target_form=form,
                        addresses_bottleneck_id=bns[0].bottleneck_id,
                        engineering_rationale=(f"Deterministic zero-LLM re-certification of compatible parent component {cid} in child workspace "
                                               f"(Invariant I6) over the {'child widened' if widened else 'parent'} design box."),
                    )
        # (B) Zero-LLM direct-formula binding for locked definition_expr over locked design vars & global constants
        direct_tried = list(self.ctx.get("direct_def_attempted") or [])
        dvs = {d.name: d for d in self.task.design_variables}
        consts = self.task.global_constants
        for b in bns:
            if not b.bottleneck_id.startswith("B1:"):
                continue
            mid = b.bottleneck_id.split(":", 1)[1]
            if mid in direct_tried:
                continue
            spec = next((o for o in self.task.objectives if o.objective_id == mid), None)
            if spec is None:
                spec = next((k for k in self.task.constraints if k.constraint_id == mid), None)
            if spec is None:
                continue
            if self._shbt_active() and (packed := self._pack_law_proposal(str(spec.metric_port), b, active_ids)):
                direct_tried.append(mid)
                self.ctx["direct_def_attempted"] = direct_tried
                return packed
            from ..composition.rhs_expr import eval_rhs_ast, rhs_ast, rhs_symbols
            syms = rhs_symbols(spec.definition_expr) if spec.definition_expr else set()
            if not spec.definition_expr or not syms or not all(s in dvs or s in consts for s in syms) or not any(s in dvs for s in syms):
                # v1.6+: a metric defined by a locked governing equation or chained definitions (`R = E_batt / P_tot * v`)
                # or using builtin `pi` is inlined down to design variables and constants by `build_definition_sweep_form`
                built = build_definition_sweep_form(self.task, str(spec.metric_port))
                cid_chain = f"def_{mid}"[:48]
                if built is None or cid_chain in active_ids:
                    continue
                direct_tried.append(mid)
                self.ctx["direct_def_attempted"] = direct_tried
                if preflight_form(built[0], target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None:
                    self.diagnostic("DIRECT_DEFINITION_BINDING", {
                        "metric_id": mid, "component_id": cid_chain,
                        "definition_expr": spec.definition_expr or built[1], "chained": True,
                    })
                    return HypothesisProposal(
                        target_subsystem=normalize_slug(self.task.required_subsystems[0] if self.task.required_subsystems else "core"),
                        candidate_component_id=cid_chain,
                        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                        falsum_mode="MODE_B_STRUCTURED",
                        falsum_target_id="PARAM_SWEEP_UNIVERSAL",
                        fidelity_tier=2,
                        structured_target_form=built[0],
                        addresses_bottleneck_id=b.bottleneck_id,
                        engineering_rationale=f"Zero-LLM deterministic certification of locked metric definition {spec.metric_port} (chained definitions inlined).",
                    )
                continue
            searched_names = sorted(s for s in syms if s in dvs)
            direct_tried.append(mid)
            self.ctx["direct_def_attempted"] = direct_tried
            ast = rhs_ast(spec.definition_expr)
            base_env = {n: float(consts[n][0]) for n in syms if n in consts}
            # Sample corners + midpoints to get a safe upper bound on the locked box
            import itertools
            grid_axes = [[dvs[n].lo, 0.5 * (dvs[n].lo + dvs[n].hi), dvs[n].hi] for n in searched_names]
            vals: list[float] = []
            for combo in itertools.islice(itertools.product(*grid_axes), 729):
                env = {**base_env, **dict(zip(searched_names, combo))}
                v = eval_rhs_ast(ast, env)
                if v == v and abs(v) < 1e300:
                    vals.append(v)
            if not vals:
                continue
            hi_val = max(vals)
            bound = hi_val * 1.25 + 1e-3 * abs(hi_val) if hi_val >= 0.0 else hi_val + 0.25 * abs(hi_val)
            bound_str = f"{bound:.6g}"
            if float(bound_str) < hi_val:
                bound_str = f"{bound * 1.05:.6g}"
            range_desc = ", ".join(f"{n} in [{dvs[n].lo:.6g}, {dvs[n].hi:.6g}] {dvs[n].unit_expr}" for n in searched_names)
            form = {
                "schema_version": "invar.form.sweep.v1",
                "scientific_domain": "PHYSICS_THERMO",
                "problem_summary": f"Locked metric definition for {spec.metric_port}",
                "quantifier": "forall_domain",
                "parameters": [{"name": n, "unit": consts[n][1], "value": f"{consts[n][0]:.12g}"}
                               for n in sorted(syms) if n in consts],
                "searched": [{"name": n, "unit": dvs[n].unit_expr, "low": f"{dvs[n].lo:.12g}", "high": f"{dvs[n].hi:.12g}"}
                             for n in searched_names],
                "formulas": [{"name": spec.metric_port, "unit": spec.unit_expr, "expr": spec.definition_expr}],
                "extrema": [],
                "conditions": [{"lhs": spec.metric_port, "op": "<=", "rhs": bound_str}],
                "claim_unit": spec.unit_expr,
                "source_quote": f"For every {range_desc}, {spec.metric_port} <= {bound_str} {spec.unit_expr}",
            }
            cid = f"def_{mid}"[:48]
            if cid in active_ids:
                continue
            if preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None:
                self.diagnostic("DIRECT_DEFINITION_BINDING", {
                    "metric_id": mid, "component_id": cid, "definition_expr": spec.definition_expr,
                })
                return HypothesisProposal(
                    target_subsystem=normalize_slug(self.task.required_subsystems[0] if self.task.required_subsystems else "core"),
                    candidate_component_id=cid,
                    hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                    falsum_mode="MODE_B_STRUCTURED",
                    falsum_target_id="PARAM_SWEEP_UNIVERSAL",
                    fidelity_tier=2,
                    structured_target_form=form,
                    addresses_bottleneck_id=b.bottleneck_id,
                    engineering_rationale=f"Zero-LLM deterministic certification of locked metric definition {spec.metric_port} := {spec.definition_expr}.",
                )
        # (D) v1.6 L1: zero-LLM binding of a DEFINED dependency (`P_vis = f_bit * k_B * T_b * ln2`) that the locked definition of a
        # metric is built on. The bottleneck ranker puts that law first; the swept law certifies deterministically, and the
        # infeasibility prover composes it with the locked definition (a pinned point law can never be a sweep claim itself).
        dep_tried = list(self.ctx.get("definition_dependency_attempted") or [])
        for b in bns:
            dep = (getattr(b, "detail", None) or {}).get("definition_dependency") if b.bottleneck_id.startswith("B1:") else None
            if not dep or dep in dep_tried:
                continue
            dep_tried.append(dep)
            self.ctx["definition_dependency_attempted"] = dep_tried
            built_def = build_definition_sweep_form(self.task, str(dep))
            cid = definition_component_id(str(dep))
            if built_def is None or cid in active_ids:
                continue
            dform, src_id = built_def
            problem = preflight_form(dform, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)
            if problem is not None:
                self.diagnostic("DEFINITION_DEPENDENCY_BINDING_REFUSED", {"symbol": dep, "source": src_id, "reason": str(problem)[:300]})
                continue
            self.diagnostic("DEFINITION_DEPENDENCY_BINDING", {"symbol": dep, "component_id": cid, "source": src_id})
            return HypothesisProposal(
                target_subsystem=normalize_slug(src_id),
                candidate_component_id=cid,
                hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                falsum_mode="MODE_B_STRUCTURED",
                falsum_target_id="PARAM_SWEEP_UNIVERSAL",
                fidelity_tier=2,
                structured_target_form=dform,
                addresses_bottleneck_id=b.bottleneck_id,
                engineering_rationale=f"Zero-LLM deterministic certification of the locked definition of {dep} ({src_id}), the "
                                      f"quantity the definition of {b.detail.get('dependent_metric')} is built on.",
            )
        # (E) Zero-LLM topological synthesis over a DAG of locked explicit laws: certify the next ready step atomically
        law = ArtifaxFSM._try_locked_law_dag(self, ir, bns, active_ids)
        if law is not None:
            return law
        # (C) Zero-LLM implicit-balance binding: a locked governing equation that determines a constrained/optimised state
        # (e.g. a steady-state temperature) is encoded as the one FIXED_POINT_STABILITY form the verifier accepts, built from
        # the locked equation itself. The dry compile + real Falsum run still decide; a refusal falls through to the LLM route.
        implicit_tried = list(self.ctx.get("implicit_balance_attempted") or [])
        for b in bns:
            if not b.bottleneck_id.startswith("B1:"):
                continue
            mid = b.bottleneck_id.split(":", 1)[1]
            if mid in implicit_tried:
                continue
            spec = next((k for k in self.task.constraints if k.constraint_id == mid), None) or \
                next((o for o in self.task.objectives if o.objective_id == mid), None)
            if spec is None or spec.definition_expr or not getattr(self.task, "governing_equations", None):
                continue
            implicit_tried.append(mid)
            self.ctx["implicit_balance_attempted"] = implicit_tried
            built = build_implicit_balance_form(self.task, spec.metric_port, spec.unit_expr)
            if built is None:
                continue
            form, eq_id = built
            cid = implicit_component_id(spec.metric_port)
            if cid in active_ids:
                continue
            problem = preflight_form(form, target_id="FIXED_POINT_STABILITY", deep=True)
            if problem is not None:
                self.diagnostic("IMPLICIT_BALANCE_BINDING_REFUSED", {"metric_id": mid, "equation_id": eq_id, "reason": str(problem)[:300]})
                continue
            self.diagnostic("IMPLICIT_BALANCE_BINDING", {"metric_id": mid, "component_id": cid, "equation_id": eq_id})
            return HypothesisProposal(
                target_subsystem=normalize_slug(eq_id),
                candidate_component_id=cid,
                hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                falsum_mode="MODE_B_STRUCTURED",
                falsum_target_id="FIXED_POINT_STABILITY",
                fidelity_tier=2,
                structured_target_form=form,
                addresses_bottleneck_id=b.bottleneck_id,
                engineering_rationale=f"Zero-LLM deterministic encoding of locked implicit balance {eq_id} for {spec.metric_port}.",
            )
        return None

    def _try_locked_law_dag(self, ir: SystemModelIR | None, bns: list[Bottleneck],
                            active_ids: set[str]) -> HypothesisProposal | None:
        """The next locked equation on the way to an open metric, as its own sweep law. Fail closed and bounded: a form is
        tried once (a changed upstream range makes a new form), and a refusal falls through to the reasoning route."""
        specs = {o.objective_id: o for o in self.task.objectives} | {c.constraint_id: c for c in self.task.constraints}
        targets: dict[str, str] = {}
        for b in bns:
            if b.bottleneck_id.startswith("B1:"):
                spec = specs.get(b.bottleneck_id.split(":", 1)[1])
                if spec is not None:
                    targets.setdefault(str(spec.metric_port), b.bottleneck_id)
        if not targets:
            return None
        attempted = list(self.ctx.get("locked_law_attempted") or [])
        produced = certified_output_ranges(ir)
        # one target at a time, so each proposal names the bottleneck whose chain it advances
        for metric, bottleneck_id in targets.items():
            for symbol, form, source in ready_locked_laws(self.task, [metric], produced):
                cid = definition_component_id(symbol)
                digest = hashlib.sha256(canonical_json(form).encode("utf-8")).hexdigest()
                key = f"{symbol}:{digest[:16]}"
                if cid in active_ids or key in attempted:
                    continue
                attempted.append(key)
                self.ctx["locked_law_attempted"] = attempted
                form, problem, notes = preflight_with_rewrite(
                    form, target_id="PARAM_SWEEP_UNIVERSAL", constructive=True, thresholds=locked_thresholds(self.task),
                    preflight=preflight_form)
                if problem is not None:
                    reason = str(problem)[:300]
                    long = [str(x.get("name")) for x in (*form.get("searched", ()), *form.get("parameters", ()))
                            if len(str(x.get("name"))) > CLAIM_SYMBOL_MAX]
                    if long:     # a workspace sealed before the name limit: say why, and do not re-propose the form
                        reason = (f"the verifier cannot read identifiers longer than {CLAIM_SYMBOL_MAX} characters "
                                  f"({', '.join(long)}); start a new project or revision with shorter names. {reason}")[:400]
                        self._remember("LOCKED_LAW_SYNTHESIS_REFUSED", reason, symbols=long)
                    self.diagnostic("LOCKED_LAW_SYNTHESIS_REFUSED", {"symbol": symbol, "source": source,
                                                                     "reason": reason})
                    continue
                self.diagnostic("LOCKED_LAW_SYNTHESIS", {"symbol": symbol, "component_id": cid, "source": source,
                                                         "toward": metric, "repairs": notes[:4]})
                return HypothesisProposal(
                    target_subsystem=normalize_slug(source), candidate_component_id=cid,
                    hypothesis_intent="NEW_SUBSYSTEM_MODEL", falsum_mode="MODE_B_STRUCTURED",
                    falsum_target_id="PARAM_SWEEP_UNIVERSAL", fidelity_tier=2, structured_target_form=form,
                    addresses_bottleneck_id=bottleneck_id,
                    engineering_rationale=f"Zero-LLM certification of the locked equation {source} for {symbol}, the next "
                                          f"step toward {metric}.")
        blocked = unbounded_locked_laws(self.task, list(targets), produced)
        if blocked:
            self.diagnostic("LOCKED_LAW_UNBOUNDED", {"symbols": blocked[:8], "reason": "no finite enclosure over the "
                                                     "certified input ranges (a pole, or an operator without one)"})
        return None

    def _feasibility_assessment(self, ir: SystemModelIR | None, bns: list[Bottleneck]) -> str:
        brief = self._brief(ir, bns, "TEST_INFEASIBILITY",
                            "The certified feasible set has been empty for two cycles. Assess in prose whether the "
                            "locked hard constraints are jointly unsatisfiable under the certified laws, and name the "
                            "constraint ids you believe conflict.")
        inv = {"constraint_ids": [k.constraint_id for k in self.task.constraints]}
        try:
            fa: FeasibilityAssessment = self.agent.assess_feasibility(brief.text, inv, cycle_id=self.cycle_id)
            self.diagnostic("FEASIBILITY_ASSESSMENT", fa.model_dump(mode="json"))
        except TranslationFailed as exc:
            self.record.notes.append(f"feasibility assessment untranslatable: {exc.error}")
        if not self._check_infeasibility(ir, force=True) and not self.ctx.get("disputed_infeasibility"):
            self.record.outcome = "INFEASIBILITY_NOT_PROVEN"
            self._remember("INFEASIBILITY_NOT_PROVEN", "the deterministic prover found no contradiction; model the open "
                           "bottleneck instead of asserting infeasibility")
        return "EVALUATE_TERMINATION"

    def _check_infeasibility(self, ir: SystemModelIR | None, *, force: bool = False) -> bool:
        """Deterministic Z3 (+ interval) infeasibility proof over the locked TaskSpec and every law admitted so far.

        Needs no closure: it runs on the TaskSpec alone (ir=None), under partial closure and on a closed model, once per
        distinct model snapshot unless `force`. Consistency-before-UNSAT and the MUS are enforced inside the prover."""
        if self.ctx.get("infeasibility_cert"):
            return True
        if not self.task.constraints:
            return False
        key = ir.model_blake3 if ir is not None else "TASKSPEC"
        if not force and key in self.ctx["infeas_checked"]:
            return False
        if key not in self.ctx["infeas_checked"]:
            self.ctx["infeas_checked"].append(key)
        notes: list[str] = []
        cert = prove_infeasibility(ir, self.task, notes=notes)
        for n in notes:
            self.diagnostic("INFEASIBILITY_PROOF_WITHHELD", {"reason": n[:400]})
        if cert is None:
            return False
        cert = self._disclose_premises(cert, ir)
        if cert is None:
            return False
        if (self.ctx.get("shbt_frontier_active")
                and cert.certificate_blake3 == self.ctx.get("standard_infeasibility_cert")):
            self.diagnostic("ARCHIVED_STANDARD_INFEASIBILITY_RECURRENCE", {
                "digest": cert.certificate_blake3,
                "detail": "the archived classical 0x17 recurred before conditional supersession; it is not a new conditional-terminal certificate"})
            return False
        self._store_certificate(cert)
        return True

    def _lock_record(self) -> dict[str, Any] | None:
        """The lock-time record of which sealed items the user stated (None: a structured specification was supplied)."""
        try:
            data = json.loads((self.art / "web" / "provenance.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _disclose_premises(self, cert, ir: SystemModelIR | None, *, final: bool = False):
        """Seal the unstated premises into the certificate. A proof that rests on a law the model itself wrote during the
        search is not yet a result: it is recorded, another model of that quantity is asked for, and only when a second
        independent model agrees, the search budget is spent or the run would end anyway is it returned (conditional)."""
        found = analyse_premises(cert, ir, self.task, self._lock_record(),
                                 pack_components=frozenset(self.ctx.get("pack_components") or ()))
        if found.assumed:
            cert.disclose(found.assumed)
        # AUTO_FRONTIER's own next step is already "another model of this physics": the escalation decides
        escalating = self.task.physics_profile == "AUTO_FRONTIER" and not self.ctx.get("shbt_frontier_active")
        if not found.invented or final or escalating:
            return cert
        constraints = sorted(label.split(":", 1)[1] for label in cert.mus if label.startswith("constraint:"))
        prior = self.ctx.get("disputed_infeasibility")
        if prior and prior["constraints"] == constraints:
            if not set(found.invented) & set(prior["components"]):
                return cert   # a second, independent model of the quantity reaches the same conflict
            if self.cycle_id - int(prior["first_cycle"]) >= DISPUTE_SEARCH_CYCLES:
                return cert
            return None
        self.ctx["disputed_infeasibility"] = {"constraints": constraints, "components": list(found.invented),
                                              "first_cycle": self.cycle_id, "premises": list(found.assumed)[:8]}
        self.diagnostic("CONDITIONAL_INFEASIBILITY_DISPUTED", {
            "constraints": constraints, "components": list(found.invented), "assumed_premises": list(found.assumed)[:8],
            "action": "model the quantity independently before any verdict"})
        self._remember("INFEASIBILITY_RESTS_ON_UNSTATED_LAW",
                       f"constraints {constraints} conflict only under the unverified modelling assumption "
                       f"{'; '.join(found.assumed)[:200]}: derive that quantity independently",
                       symbols=found.invented)
        return None

    def _settle_disputed(self, ir: SystemModelIR | None, *, final: bool) -> bool:
        """Re-prove a disputed conflict once the search for another model is over. True when it became the verdict."""
        disputed = self.ctx.get("disputed_infeasibility")
        if not disputed or self.ctx.get("infeasibility_cert") or ir is None:
            return False
        if not final and self.cycle_id - int(disputed["first_cycle"]) < DISPUTE_SEARCH_CYCLES:
            return False
        if not set(disputed["components"]) & {c.component_id for c in ir.components}:
            self.ctx.pop("disputed_infeasibility")   # the law it rested on is gone
            return False
        cert = prove_infeasibility(ir, self.task)
        if cert is None:
            return False
        self._store_certificate(self._disclose_premises(cert, ir, final=True))
        return True

    _CODE_RE = re.compile(r"\b((?:E|L\d|CLAIM|ORACLE|DERIVED|PLANNING|VAULT|FALSUM|TASK)_[A-Z0-9_]{3,}|"
                          r"INTERVAL_DEPENDENCY_OVERAPPROXIMATION|DENOMINATOR_POLE|IDENTIFIABILITY_FAILED"
                          r"|MODE_B_PROJECTION_FAILED|TOO_MANY_SLOTS|TAUTOLOGICAL_TARGET|NEEDS_CLARIFICATION)\b")

    def _store_mode_state(self) -> None:
        export = getattr(self.agent, "export_mode_state", None)
        state = export() if callable(export) else None
        if isinstance(state, dict):
            self.ctx["mode_state"] = state

    def _stall_cause(self) -> str:
        """Why a zero-progress cycle made no progress: a formulation/projection loop (no physics evidence was produced), a
        per-cycle token cap, an inconclusive or refuted verification, or a repeated idea (telemetry only)."""
        out = str(self.record.outcome or "")
        if out in ("PROPOSAL_UNTRANSLATABLE", "RECONCILIATION_UNTRANSLATABLE", "FALSUM_INPUT_REJECTED"):
            return "PROJECTION_FAILURE"
        if out in ("CYCLE_TOKEN_CAP", "FALSUM_CYCLE_TOKEN_CAP"):
            return "TOKEN_CAP"
        if out.startswith("FALSUM_") or out in ("INFEASIBILITY_NOT_PROVEN",):
            return "INCONCLUSIVE_VERIFICATION"
        if "DUPLICATE" in out or "REFUT" in out:
            return "REPEATED_IDEA"
        return "NO_PROGRESS"

    def _remember(self, code: str, detail: str, symbols: Sequence[str] = ()) -> None:
        """Bounded structured rejection memory (cross-cycle, deterministic reason + offender) fed to Block C of the next
        brief so the reasoning tier does not re-propose what was just refused (audit v1 P1-1: A4a repeated one doomed
        proposal in 3 of 3 cycles)."""
        codes = list(dict.fromkeys(self._CODE_RE.findall(detail)))[:3]
        entry = f"c{self.cycle_id} {code}" + (f" [{', '.join(codes)}]" if codes else "") + f": {' '.join(detail.split())[:260]}"
        syms = [str(x) for x in symbols][:6]
        if syms:   # the exact offending symbol(s) are part of the entry the next brief shows
            entry = f"c{self.cycle_id} {code} [symbols: {', '.join(syms)}]: {' '.join(detail.split())[:240]}"
        mem = [m for m in (self.ctx.get("rejection_memory") or []) if m != entry]
        self.ctx["rejection_memory"] = (mem + [entry])[-8:]
        # structured failure memory read by the loop controller (exact gate code + offending symbols of THIS cycle)
        self.ctx["last_failure"] = {"cycle": self.cycle_id, "code": code, "symbols": syms,
                                    "detail": " ".join(detail.split())[:160]}
        note = getattr(self, "_note_hint", None)
        # projection failures carry their own, more specific hint (from_projection_failure): no duplicate generic one
        if callable(note) and code not in ("PROPOSAL_UNTRANSLATABLE", "MODE_B_PROJECTION_FAILED"):   # advisory: never part of the rejection memory contract
            note(fh.from_outcome_code(code, detail, cycle_id=self.cycle_id, bottleneck_id=self._current_bottleneck(),
                                      offenders=syms))

    def _current_bottleneck(self) -> str:
        rec = getattr(self, "record", None)
        prop = (getattr(rec, "proposal", None) or {}) if rec is not None else {}
        return str(prop.get("bottleneck") or (getattr(rec, "top_bottleneck", None) if rec is not None else None) or "-")

    def _note_hint(self, hint: Any) -> None:
        """Fold one structured failure hint into the problem-space map and mirror it into the diagnostics table."""
        if hint is None or hint.bottleneck_id in ("", "-"):
            return
        ps = self._ps()
        applied = ps.apply_hint(hint, cycle_id=self.cycle_id)
        ps.save()
        self.ctx["last_hint"] = hint.model_dump(mode="json")
        self.diagnostic("FAILURE_HINT", {"hint_id": hint.hint_id, "kind": hint.kind.value, "family": hint.family,
                                         "code": hint.code, "bottleneck_id": hint.bottleneck_id,
                                         "transition": applied, "directive": hint.directive})

    @staticmethod
    def _projection_failure_memo(exc: TranslationFailed) -> str:
        """Build the same bounded projection-repair memory for raised and Mode A-fallback failures."""
        memo = f"{exc.step} [{exc.fingerprint}]" if exc.fingerprint else f"{exc.step}: {exc.error}"
        payload = getattr(exc, "diagnostic_payload", {})
        diagnosis = (str(payload.get("diagnosis") or payload.get("prior_diagnosis") or "")
                     if isinstance(payload, Mapping) else "")
        if not diagnosis:
            source = f"{exc.error} {exc.fingerprint}"
            diagnosis = next((code for code in ("INTERVAL_DEPENDENCY_OVERAPPROXIMATION", "DENOMINATOR_POLE")
                              if code in source), "")
            if not diagnosis and "domain-proven nonzero denominator" in source:
                diagnosis = "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"
        if diagnosis == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION":
            if diagnosis not in memo:
                memo = f"{exc.step} [{diagnosis}] {exc.fingerprint or exc.error}"
            memo = (f"{memo[:100]}; denominator positive on every sampled point; rewrite A(x)-B(x) as a sum of "
                    "strictly positive terms (a^n-b^n=(a-b)(…), x_outer=x_inner+delta)")
        return memo

    # ------------------------------------------------------------------------------------------ PROPOSE + DEDUP
    def _brief(self, ir: SystemModelIR | None, bns: list[Bottleneck], phase: str, directive: str):
        front = certified_front(self.ctx["last_opt"])
        symbols = {d.name for d in self.task.design_variables}
        if ir is not None:
            symbols |= {p.name for c in ir.components for p in c.ports}
        sl = self._shbt_slice(bns)
        return build_brief(self.task, ir, front=front, bottlenecks=bns, refutations=self.ledger.relevant(symbols),
                           phase=phase, directive=directive, l3_notes=self.ctx["l3_notes"],
                           shbt_context=sl.summary_text if sl is not None else None, inherited=self.inherited,
                           rejections=self.ctx.get("rejection_memory") or (), recovery=self._recovery_block(ir),
                           composition_handoff=self.ctx.get("composition_handoff")
                           if (self.ctx.get("composition_handoff") or {}).get("cycle") == self.cycle_id - 1 else None,
                           problem_space_block=self._ps().render_block_p(bns, max_chars=BLOCK_P_CHARS))

    def _recovery_block(self, ir: SystemModelIR | None) -> str:
        plan = self.loop.plan
        if plan is None or plan.pivot == "HALT":
            return ""
        outputs = self._inventory(ir, [])["certified_outputs"]
        return self.loop.render(plan, bound_symbols={
            "constants": [f"{n}={v[0]:g} {v[1]}" for n, v in sorted(self.task.global_constants.items())],
            "design_variables": [d.name for d in self.task.design_variables], "outputs": outputs})

    def _inventory(self, ir: SystemModelIR | None, bns: list[Bottleneck]) -> dict[str, Any]:
        superseded_required: dict[str, list[str]] = {}
        if ir is not None:
            for cid in self.ctx.get("standard_infeasibility_conflicting_component_ids") or ():
                comp = ir.get_component(str(cid))
                if comp is not None:
                    superseded_required[str(cid)] = sorted(self._consumed_output_ports(ir, comp))
        return {"bottleneck_ids": [b.bottleneck_id for b in bns],
                "subsystems": list(self.task.required_subsystems),
                "active_component_ids": [c.component_id for c in (ir.components if ir else ())],
                "design_variables": {d.name: [d.lo, d.hi, d.unit_expr] for d in self.task.design_variables},
                "metric_ports": sorted({o.metric_port for o in self.task.objectives}
                                       | {k.metric_port for k in self.task.constraints}),
                "metric_definitions": {str(o.metric_port): str(o.definition_expr)
                                       for o in (*self.task.objectives, *self.task.constraints)
                                       if getattr(o, "definition_expr", None)},
                "active_ports": sorted(f"{c.component_id}.{p.name}" for c in (ir.components if ir else ())
                                       for p in c.ports),
                "certified_outputs": sorted(f"{c.component_id}.{p.name}" for c in (ir.components if ir else ())
                                            for p in c.ports if is_producing_port(p.role)),
                "certified_output_ranges": {n: [r[0], r[1], r[2]] for n, r in certified_output_ranges(ir).items()},
                "locked_thresholds": locked_thresholds(self.task),
                "epistemic_scope": str(self.ctx.get("epistemic_scope") or "STANDARD_PHYSICS"),
                "locked_constants": sorted(self.task.global_constants),
                "locked_constant_values": {n: [v[0], v[1]] for n, v in sorted(self.task.global_constants.items())},
                "standard_infeasibility_mus": list(self.ctx.get("standard_infeasibility_mus") or []),
                "conflicting_classical_component_ids": list(
                    self.ctx.get("standard_infeasibility_conflicting_component_ids") or []),
                "conflicting_constraint_ids": list(
                    self.ctx.get("standard_infeasibility_conflicting_constraint_ids") or []),
                "superseded_required_output_ports": superseded_required,
                "superseded_required_output_port_units": {
                    cid: {p.name: p.unit_expr for c in (ir.components if ir else ()) if c.component_id == cid
                          for p in c.ports if p.name in superseded_required.get(cid, ())}
                    for cid in superseded_required}}

    def _consumed_output_ports(self, ir: SystemModelIR, component: Any) -> set[str]:
        """Output ports of `component` that remain semantically consumed by locked metrics, definitions,
        governing equations or wires. Superseding the component removes the whole law, so a replacement must
        preserve this exact interface."""
        from ..composition.rhs_expr import rhs_symbols
        outputs = {port.name for port in component.ports if is_producing_port(port.role)}
        task = self.task
        consumed: set[str] = set()
        specs = list(getattr(task, "objectives", ()) or ()) + list(getattr(task, "constraints", ()) or ())
        consumed.update(str(o.metric_port) for o in getattr(task, "objectives", ()) or ())
        consumed.update(str(k.metric_port) for k in getattr(task, "constraints", ()) or ())
        for eq in getattr(task, "governing_equations", ()) or ():
            consumed.update(rhs_symbols(eq.lhs_expr) | rhs_symbols(eq.rhs_expr))
        for spec in specs:
            if getattr(spec, "definition_expr", None):
                consumed.update(rhs_symbols(spec.definition_expr))
        consumed.update(w.src_port for w in ir.wires if w.src_component == component.component_id)
        return outputs & consumed

    def _try_composed_definition(self, ir: SystemModelIR | None, bns: list[Bottleneck]) -> HypothesisProposal | None:
        if ir is None:
            return None
        needed = self._open_dependencies(open_metrics(ir, self.task))
        sources: dict[str, list[tuple[CertifiedComponent, Any]]] = {}
        for comp in ir.components:
            for port in comp.ports:
                if is_producing_port(port.role) and port.name in needed:
                    sources.setdefault(port.name, []).append((comp, port))
        upstream = {}
        for name, items in sources.items():
            if len(items) == 1:
                comp, port = items[0]
                lo, hi = self._output_enclosure(ir, comp, port)
                if lo is not None and hi is not None and lo < hi:
                    upstream[name] = (lo, hi, port.unit_expr)
        if not upstream:
            return None
        attempted = self.ctx.setdefault("composed_definition_attempted", [])
        specs = {o.objective_id: o for o in self.task.objectives} | {c.constraint_id: c for c in self.task.constraints}
        for b in bns:
            if not b.bottleneck_id.startswith("B1:"):
                continue
            spec = specs.get(b.bottleneck_id.split(":", 1)[1])
            if spec is None:
                continue
            built = build_definition_sweep_form(self.task, spec.metric_port, upstream=upstream)
            cid = definition_component_id(spec.metric_port)
            if built is None or ir.get_component(cid) is not None:
                continue
            form, source = built
            attempt = canonical_json((spec.metric_port, [(inp["name"], sources[inp["name"]][0][0].component_id, inp)
                                     for inp in form["searched"] if inp["name"] in upstream]))
            if attempt in attempted:
                continue
            attempted.append(attempt)
            target = "PARAM_SWEEP_UNIVERSAL"
            if preflight_form(form, target_id=target, deep=True) is not None:
                continue
            self.diagnostic("COMPOSED_DEFINITION_BINDING", {"component_id": cid, "source": source})
            return HypothesisProposal(
                target_subsystem=normalize_slug(self.task.required_subsystems[0] if self.task.required_subsystems else "core"),
                candidate_component_id=cid, hypothesis_intent="NEW_SUBSYSTEM_MODEL",
                falsum_mode="MODE_B_STRUCTURED", falsum_target_id=target, fidelity_tier=2,
                structured_target_form=form, addresses_bottleneck_id=b.bottleneck_id,
                engineering_rationale=f"Certify the locked definition of {spec.metric_port} using its certified upstream wire.",
            )
        return None

    def _output_enclosure(self, ir: SystemModelIR, comp: CertifiedComponent, port: Any) -> tuple[float | None, float | None]:
        if port.domain_lo is not None and port.domain_hi is not None:
            return port.domain_lo, port.domain_hi
        try:
            expr = output_expression(ir, comp.component_id, port.name)
            if expr is not None:
                lo, hi = refined_reachable_interval(expr, {d.name: (d.lo, d.hi) for d in self.task.design_variables})
                if math.isfinite(lo) and math.isfinite(hi):
                    return lo, hi
        except (ValueError, KeyError):
            pass
        return None, None

    def _validate_proposal(self, ir: SystemModelIR | None, bns: list[Bottleneck], *, rotated: str | None = None):
        ids = {b.bottleneck_id for b in bns}
        active = {c.component_id for c in (ir.components if ir else ())}

        def check(p: HypothesisProposal) -> str | None:
            if p.addresses_bottleneck_id not in ids:
                return f"addresses_bottleneck_id must be one of {sorted(ids)}"
            if str(p.addresses_bottleneck_id).startswith("B6:"):
                return ("B6 (target attainability) is certified deterministically by the application; address another "
                        "bottleneck")
            if rotated in ids and p.addresses_bottleneck_id != rotated:
                return f"Recovery is focused on {rotated}; address it before returning to the stalled bottleneck"
            if p.hypothesis_intent == "CERTIFY_PHYSICAL_UPPER_BOUND" and not any(
                b.intent == "CERTIFY_PHYSICAL_UPPER_BOUND" for b in bns
            ):
                return ("CERTIFY_PHYSICAL_UPPER_BOUND is only valid when a B5 upper-bound bottleneck is present; "
                        "use NEW_SUBSYSTEM_MODEL")
            ctx = getattr(self, "ctx", {}) or {}
            active_conflicts = sorted(set(ctx.get("standard_infeasibility_conflicting_component_ids") or []) & active)
            component_producing = p.hypothesis_intent in ("NEW_SUBSYSTEM_MODEL", "EXTEND_VALIDITY_DOMAIN", "UPGRADE_MODEL_FIDELITY")
            if active_conflicts and component_producing:
                if not p.supersedes_component_id:
                    return ("a constructive hypothesis in the escalated conditional branch must supersede exactly one "
                            f"conflicting classical component from the standard MUS {active_conflicts}; set "
                            "supersedes_component_id rather than re-proving the archived classical law")
                if p.supersedes_component_id not in active_conflicts:
                    return ("supersedes_component_id for a conditional SHBT escalation must be one of the active "
                            f"conflicting classical components {active_conflicts}")
                if ir is not None and isinstance(p.structured_target_form, dict):
                    old = ir.get_component(str(p.supersedes_component_id))
                    form = p.structured_target_form
                    formulas = form.get("formulas") if isinstance(form.get("formulas"), list) else []
                    produced = {str(f.get("name")) for f in formulas if isinstance(f, dict) and f.get("name")}
                    if old is not None and produced:
                        required = self._consumed_output_ports(ir, old)
                        missing = sorted(required - produced)
                        if missing:
                            return (f"conditional replacement form cannot supersede {old.component_id}: it produces "
                                    f"{sorted(produced)} but the replacement must preserve consumed metric port(s) {missing}")
                        from ..composition.rhs_expr import canonical_expr_key, rhs_ast
                        classical = {str(eq.get("target")): canonical_expr_key(eq.get("expr"))
                                     for eq in old.equations
                                     if isinstance(eq, dict) and eq.get("kind") == "assign" and isinstance(eq.get("expr"), dict)}
                        law_conflicted = {item.split(".", 1)[1]
                                          for item in (ctx.get("standard_infeasibility_mus") or [])
                                          if str(item).startswith(f"law:{old.component_id}.") and "." in str(item)}
                        constraint_ids = {str(item).split(":", 1)[1]
                                          for item in (ctx.get("standard_infeasibility_mus") or [])
                                          if str(item).startswith("constraint:") and ":" in str(item)}
                        constraint_metrics = {str(k.metric_port) for k in getattr(self.task, "constraints", ())
                                              if str(getattr(k, "constraint_id", "")) in constraint_ids}
                        conflicted = (law_conflicted & constraint_metrics) or law_conflicted
                        candidate_keys: dict[str, str] = {}
                        candidate_exprs: dict[str, str] = {}
                        for f in formulas:
                            if not isinstance(f, dict):
                                continue
                            try:
                                expr_text = str(f.get("expr") or "")
                                candidate_exprs[str(f.get("name"))] = expr_text
                                candidate_keys[str(f.get("name"))] = canonical_expr_key(rhs_ast(expr_text))
                            except Exception:
                                continue

                        def inherited_constitutive_change(expr_text: str, seen: frozenset[str] = frozenset()) -> bool:
                            """True when an identical assignment now depends on a locally changed constitutive assignment."""
                            from ..composition.rhs_expr import rhs_symbols
                            try:
                                symbols = rhs_symbols(expr_text)
                            except Exception:
                                return False
                            for sym in symbols:
                                if sym in seen or sym not in classical or sym not in candidate_keys:
                                    continue
                                if candidate_keys[sym] != classical[sym]:
                                    return True
                                if inherited_constitutive_change(candidate_exprs.get(sym, ""), seen | {sym}):
                                    return True
                            return False

                        for f in formulas:
                            if not isinstance(f, dict):
                                continue
                            name = str(f.get("name"))
                            if name not in conflicted or name not in classical:
                                continue
                            expr_text = str(f.get("expr") or "")
                            candidate_key = candidate_keys.get(name)
                            if candidate_key is None:
                                continue
                            if candidate_key == classical[name] and not inherited_constitutive_change(expr_text, frozenset({name})):
                                return (f"conditional replacement for {old.component_id} re-proves the archived classical "
                                        f"law for {name} exactly; change the conflict-driving constitutive relation under "
                                        "CONDITIONAL_SHBT_MODEL rather than restating it")
            if p.shbt_law_id is not None:
                routed = sorted(getattr(self.agent, "shbt_laws", {}) or {})
                if p.shbt_law_id not in routed:
                    return ("shbt_law_id must be null or one of the SHBT laws listed in the brief "
                            + (str(routed) if routed else "(none: this task runs under STANDARD physics)"))
                box = p.shbt_domain_box or {}
                law = self.agent.shbt_laws[p.shbt_law_id]
                orig = {s_["name"]: (float(s_["low"]), float(s_["high"]))
                        for s_ in (law.mode_b_target_form_template.get("searched") or ())}
                for n, (lo, hi) in box.items():
                    if n not in orig or not (orig[n][0] <= lo < hi <= orig[n][1]):
                        return f"shbt_domain_box[{n}] must lie inside the law's own box {orig}"
                if p.hypothesis_intent in ("CERTIFY_PHYSICAL_UPPER_BOUND", "TEST_GLOBAL_INFEASIBILITY"):
                    return "shbt_law_id is only valid with NEW_SUBSYSTEM_MODEL / EXTEND_VALIDITY_DOMAIN / UPGRADE_MODEL_FIDELITY"
                if p.supersedes_component_id and ir is not None:
                    old = ir.get_component(p.supersedes_component_id)
                    if old is not None:
                        required = self._consumed_output_ports(ir, old)
                        law_outputs = {port.name for port in law.ports if is_producing_port(port.role)}
                        missing = sorted(required - law_outputs)
                        if missing:
                            return (f"shbt_law_id {p.shbt_law_id} cannot supersede {old.component_id}: it produces "
                                    f"{sorted(law_outputs)} but the replacement must preserve consumed metric port(s) "
                                    f"{missing}. Choose a law that produces them, or set shbt_law_id=null and propose "
                                    "a custom conditional replacement law for exactly those metric(s)")
            if p.hypothesis_intent == "TEST_GLOBAL_INFEASIBILITY":
                ok, why = self._infeasibility_gate(ir, bns)
                if not ok:
                    return (f"TEST_GLOBAL_INFEASIBILITY is not available now: {why}; choose a constructive intent "
                            "(NEW_SUBSYSTEM_MODEL / EXTEND_VALIDITY_DOMAIN / UPGRADE_MODEL_FIDELITY) for the top bottleneck")
                return None  # deterministic prover only: needs no verifier mode, form or component id, any closure level
            if p.falsum_mode == "MODE_B_STRUCTURED" and p.hypothesis_intent != "CERTIFY_PHYSICAL_UPPER_BOUND":
                form = p.structured_target_form  # absent is fine: the dedicated projection step fills it deterministically
                if form is not None and not (isinstance(form, dict)
                                             and str(form.get("schema_version", "")).startswith("invar.form.")):
                    return ("structured_target_form must be null or carry schema_version 'invar.form.*.v1'; "
                            "leave it null for MODE_B_STRUCTURED (the verifier-schema projection fills it)")
            if p.falsum_mode == "MODE_A_NL" and not p.nl_hypothesis_brief:
                return "MODE_A_NL requires nl_hypothesis_brief"
            if p.supersedes_component_id and p.supersedes_component_id not in active:
                return f"supersedes_component_id must be an active component {sorted(active)}"
            if p.candidate_component_id in active and p.candidate_component_id != p.supersedes_component_id:
                return f"candidate_component_id {p.candidate_component_id} is already active"
            return None
        return check

    def _propose(self) -> str:
        ir = self.active_ir()
        bns = [Bottleneck(**b) for b in self.ctx["bottlenecks"]]
        top = bns[0]
        directive = (f"Address bottleneck {top.bottleneck_id} ({top.intent}). Decide ONE hypothesis: the target subsystem, a "
                     "new component id, the physical law written explicitly as output = f(inputs, constants) over the locked "
                     "design variables and the certified outputs of Block B (reuse a certified quantity as an input, never "
                     "re-derive it), with every parameter value and SI unit, the input box it must hold over, "
                     "and a self-contained claim stating ONE inequality (<= or >=) against a plain numeric bound (never a "
                     "chain a <= x <= b). The claim must be TRUE on the whole box: derive a safe envelope bound from the box "
                     "corners with margin, never the hard-constraint limit itself. Factor correlated denominator differences "
                     "A(x) - B(x) into sums of manifestly positive terms. If a downstream quotient algebraically cancels a "
                     "searched input, certify the upstream searched-sensitive quantity and let the locked definition compute "
                     "the quotient downstream; never make the insensitive cancelled ratio the sweep claim. "
                     "RULES: (1) every dimensional parameter must be a locked constant (use its exact locked name and value) "
                     "or a design variable; never pin an unlocked physical quantity such as a wall temperature, a heat load "
                     "or a fluid property as a fixed number, and never fix an unknown state variable that another law should "
                     "determine; (2) symbols must differ by more than letter case (W and w, T_w and t_w collide in the "
                     "verifier: use W_base and w_ch); (3) keep one component to at most 20 symbols/terms: split a large "
                     "multiphysics model into several small subsystem components, one per cycle; (4) write an implicit "
                     "balance as the net rate of its unknown in that unknown's own unit. "
                     "Choose falsum_mode MODE_B_STRUCTURED (leave structured_target_form and nl_hypothesis_brief null) for "
                     "closed-form maps, fractional-power correlations and implicit balances (FIXED_POINT_STABILITY); "
                     "MODE_A_NL with a self-contained nl_hypothesis_brief only for prose-shaped claims. "
                     "Use CERTIFY_PHYSICAL_UPPER_BOUND only when a B5 bottleneck is listed.")
        if self._infeasibility_gate(ir, bns)[0]:
            directive += (" If the locked hard constraints look jointly contradictory under established physics choose "
                          "TEST_GLOBAL_INFEASIBILITY (no verifier run is spent; a deterministic prover checks them against "
                          "every law admitted so far).")
        plan = self.loop.plan
        if plan is not None and plan.pivot != "HALT":
            directive += " Follow the RECOVERY DIRECTIVE in block C exactly: it names the failure not to repeat."
        if getattr(self.task, "governing_equations", ()):
            directive += (" LOCKED GOVERNING EQUALITIES: when computing a quantity governed by a locked equality in "
                          "Block A, you MUST satisfy it identically (use falsum_target_id FIXED_POINT_STABILITY for "
                          "implicit unknowns such as wall temperature T_w); loose conservative envelopes will be "
                          "rejected by Level 3 (L3_GOVERNING_EQUATION_MISMATCH).")
        if self.ctx.get("recent_inconclusive"):
            directive += " PRIOR INCONCLUSIVE ATTEMPTS (change formulation/component): " + " | ".join(
                self.ctx["recent_inconclusive"][-4:]
            )
        if self.ctx["exclusion_cards"]:
            directive += " EXCLUDED (already tried or refuted): " + " | ".join(self.ctx["exclusion_cards"])
        sl = self._shbt_slice(bns)
        self.agent.shbt_laws = {l.law_id: l for l in sl.laws} if sl is not None else {}
        priority: list[str] = []
        disputed = self.ctx.get("disputed_infeasibility")
        if disputed:
            priority.append(f"UNVERIFIED CONFLICT: constraint(s) {disputed['constraints']} conflict only under your own "
                            f"modelling assumption(s) {'; '.join(disputed['premises'][:3])} in component(s) "
                            f"{disputed['components']}, which the user never stated. Derive that quantity from an independent "
                            "physical principle: set supersedes_component_id to that component and replace it, and never "
                            "restate the same formula.")
        if self.agent.shbt_laws:
            priority.append("SHBT PACK: the brief lists pre-verified shbt_pack.v1 laws with their exact searched symbols, "
                            "units, boxes, parameters, formulas and condition templates. When one of them models the open "
                            "bottleneck, name it by its exact law id as shbt_law_id (optionally narrow its box with "
                            "shbt_domain_box) and leave falsum_mode MODE_B_STRUCTURED: the application instantiates its "
                            "sealed form and the verifier re-proves it; do not re-derive it. Results stay CONDITIONAL on the "
                            "pack.")
        conflicting = list(self.ctx.get("standard_infeasibility_conflicting_component_ids") or [])
        if conflicting:
            interfaces = []
            if ir is not None:
                for cid in conflicting:
                    comp = ir.get_component(str(cid))
                    if comp is not None:
                        ports = sorted(self._consumed_output_ports(ir, comp))
                        interfaces.append(f"{cid} must be replaced by output port(s) {ports}")
            priority.append("CONFLICTING CLASSICAL COMPONENTS from the archived standard infeasibility MUS: "
                            + ", ".join(conflicting)
                            + ". To address that conflict, set supersedes_component_id to exactly one of them and replace it: "
                            "the structured form must produce every consumed objective/constraint metric port under the EXACT "
                            "same names/units"
                            + (" (" + "; ".join(interfaces) + ")" if interfaces else "")
                            + "; if a locked constraint metric is computed from those outputs by a governing equality and no active "
                            "component produces it, declare that downstream metric too, then compare one declared formula in the "
                            "conditions. Use only locked constants, searched design "
                            "variables and numeric literals; endpoint/helper symbols and invented dimensional normalization "
                            "constants are invalid. If no sealed law has the required interface, set shbt_law_id=null and write a "
                            "custom replacement; a listed law may still supply an exact dimensionless constitutive coefficient. "
                            "If that law has the shape scaled_output=coefficient*input and its input is the unmodified classical "
                            "form of the required metric, write required_output=coefficient*classical_rhs with the exact required "
                            "name. Prefer a simple constant-factor or power-law expression. The constraint-driving output must differ "
                            "mathematically from its archived classical assignment; exact re-proof is rejected.")
        if priority:
            # Escalation mechanics must survive the fixed Block E cap: put them before the generic formulation rules.
            directive = " ".join(priority) + " " + directive
        brief = self._brief(ir, bns, self.record.phase, directive)
        self.diagnostic("CYCLE_BRIEF", {"tokens": brief.tokens, "blocks": {k: len(v) for k, v in brief.blocks.items()}})
        load_state = getattr(self.agent, "load_mode_state", None)
        if callable(load_state) and isinstance(self.ctx.get("mode_state"), dict):  # the Mode B -> Mode A escalation state lives in the persisted run context (resume-safe)
            load_state(self.ctx.get("mode_state"))
        try:
            validate = self._validate_proposal(ir, bns, rotated=self.loop.rotation_focus(self.cycle_id))
            proposal: HypothesisProposal = self.agent.propose_hypothesis(
                brief.text, self._inventory(ir, bns), cycle_id=self.cycle_id, validate=validate)
        except TranslationFailed as exc:
            self._store_mode_state()
            self.record.outcome = "PROPOSAL_UNTRANSLATABLE"
            self.record.proposal = exc.proposal
            self.record.notes.append(clip_text(exc.error))
            # a projection failure is remembered by its bounded structured fingerprint (verifier code + offending entry and
            # expression), so the next cycle's brief names exactly what not to repeat; any other step keeps its error text
            memo = self._projection_failure_memo(exc)
            self._remember("PROPOSAL_UNTRANSLATABLE", memo)
            try:
                self._note_hint(fh.from_projection_failure(exc, cycle_id=self.cycle_id, bottleneck_id=self._current_bottleneck(),
                                                           expression=str(getattr(exc, "fingerprint", "") or "")))
            except Exception:   # a hint is advisory; it never blocks the cycle
                pass
            self.ctx["recent_inconclusive"] = (self.ctx.get("recent_inconclusive", []) + [
                f"c{self.cycle_id}:{exc.step} rejected: {clip_text(exc.fingerprint or exc.error, 240)}"])[-4:]
            return "EVALUATE_TERMINATION"
        self._store_mode_state()
        projection_failure = getattr(self.agent, "last_projection_failure", None)
        if projection_failure is not None:
            self._remember("MODE_B_PROJECTION_FAILED", self._projection_failure_memo(projection_failure))
            try:
                self._note_hint(fh.from_projection_failure(projection_failure, cycle_id=self.cycle_id,
                                                           bottleneck_id=self._current_bottleneck(),
                                                           expression=str(getattr(projection_failure, "fingerprint", "") or "")))
            except Exception:   # advisory only
                pass
        if (proposal.falsum_mode == "MODE_B_STRUCTURED" and proposal.structured_target_form is None
                and proposal.hypothesis_intent not in ("CERTIFY_PHYSICAL_UPPER_BOUND", "TEST_GLOBAL_INFEASIBILITY")):
            self.record.outcome = "PROPOSAL_UNTRANSLATABLE"
            self.record.notes.append("MODE_B_STRUCTURED proposal carried no verifier target form")
            return "EVALUATE_TERMINATION"
        if proposal.hypothesis_intent == "TEST_GLOBAL_INFEASIBILITY":
            # allowed under partial closure: deterministic, no Falsum run, never an LLM-asserted verdict
            if self._check_infeasibility(ir, force=True):
                self.record.outcome = "INFEASIBILITY_CERTIFIED"
            else:
                self.record.outcome = "INFEASIBILITY_NOT_PROVEN"
                self._remember("INFEASIBILITY_NOT_PROVEN", "the deterministic prover found no contradiction; model the "
                               "open bottleneck instead of asserting infeasibility")
                self.ctx["recent_inconclusive"] = (self.ctx.get("recent_inconclusive", []) + [
                    f"c{self.cycle_id}:TEST_GLOBAL_INFEASIBILITY not proven by the Z3/interval prover; "
                    "address the open bottleneck instead"])[-4:]
            return "EVALUATE_TERMINATION"
        if proposal.hypothesis_intent == "CERTIFY_PHYSICAL_UPPER_BOUND":
            addressed = proposal.addresses_bottleneck_id
            proposal = self._bound_proposal(proposal, ir, bns)
            if proposal is None:
                b5 = next((b for b in bns if b.bottleneck_id == addressed and b.intent == "CERTIFY_PHYSICAL_UPPER_BOUND"),
                          None) or next((b for b in bns if b.intent == "CERTIFY_PHYSICAL_UPPER_BOUND"), None)
                if b5 is not None:  # never re-propose a bound that cannot be composed
                    self.ctx["bound_attempts"][b5.detail["objective_id"]] = "NOT_COMPOSABLE"
                if self.record.outcome != "BOUND_FORM_PREFLIGHT_REJECTED":
                    self.record.outcome = "UPPER_BOUND_NOT_COMPOSABLE"
                    self._remember("UPPER_BOUND_NOT_COMPOSABLE", "the ceiling of this objective cannot be composed from the "
                                   "active laws; model the missing subsystem (NEW_SUBSYSTEM_MODEL) instead")
                return "EVALUATE_TERMINATION"
        blocked = self.ledger.screen(proposal, self.ctx["fingerprints"])
        if blocked is None and self.inherited is not None:
            inherited_refs = getattr(self.inherited, "refutations", None) or []
            if inherited_refs:
                fam = claim_family(
                    proposal.target_subsystem,
                    proposal.structured_target_form,
                    proposal.nl_hypothesis_brief or "",
                )
                for ref in inherited_refs:
                    if ref.get("claim_family") and ref.get("claim_family") == fam:
                        from ..governance.refutation_ledger import BlockedProposal
                        blocked = BlockedProposal(code="INHERITED_REFUTATION", detail=str(ref.get("claim", ""))[:160])
                        break
        fp = proposal_fingerprint(proposal)
        if blocked is not None:
            self.ctx["dedup_hits"] += 1
            self.diagnostic("PROPOSAL_BLOCKED", {"code": blocked.code, "detail": blocked.detail})
            if blocked.code == "DUPLICATE_PROPOSAL_FINGERPRINT":
                self.ctx["duplicate_cycles"].append(self.cycle_id)
            self.ctx["exclusion_cards"].append(truncate_words(prefix_code(blocked.code, blocked.detail), 300))
            if self.ctx["dedup_hits"] >= 2:
                self.record.outcome = blocked.code
                return "EVALUATE_TERMINATION"
            return "PROPOSE_HYPOTHESIS"
        self.ctx["fingerprints"].append(fp)
        with self.db.begin_immediate() as cur:
            cur.execute("INSERT OR IGNORE INTO proposal_fingerprints (run_id, cycle_id, fingerprint, outcome) "
                        "VALUES (?,?,?,?)", (self.run_id, self.cycle_id, fp, "SUBMITTED"))
            cur.execute("UPDATE cycles SET proposal_hash=?, proposal_json=? WHERE run_id=? AND cycle_id=?",
                        (fp, proposal.model_dump_json(), self.run_id, self.cycle_id))
        self.ctx["proposal"] = proposal.model_dump(mode="json")
        self.record.proposal = {"mode": proposal.falsum_mode, "intent": proposal.hypothesis_intent,
                                "target_id": proposal.falsum_target_id, "component": proposal.candidate_component_id,
                                "subsystem": proposal.target_subsystem, "bottleneck": proposal.addresses_bottleneck_id}
        return "RUN_FALSUM"

    def _bound_proposal(self, p: HypothesisProposal, ir: SystemModelIR | None,
                        bns: list[Bottleneck]) -> HypothesisProposal | None:
        """The physical-ceiling claim is composed deterministically from the active certified laws (zero LLM)."""
        b5 = next((b for b in bns if b.bottleneck_id == p.addresses_bottleneck_id
                   and b.intent == "CERTIFY_PHYSICAL_UPPER_BOUND"), None) or \
            next((b for b in bns if b.intent == "CERTIFY_PHYSICAL_UPPER_BOUND"), None)
        if ir is None or b5 is None or b5.detail.get("best") is None:
            return None
        obj = next(o for o in self.task.objectives if o.objective_id == b5.detail["objective_id"])
        best, tol = float(b5.detail["best"]), self.task.stopping_policy.optimality_gap_tol
        # one polarity-symmetric construction: a ceiling U_cert for MAXIMIZE, a floor L_cert for MINIMIZE
        if obj.direction == "MAXIMIZE":
            bound, op = best + 0.5 * tol * abs(best), "<="
            bound = float(f"{bound:.6g}") if float(f"{bound:.6g}") >= bound else bound * (1 + 1e-6)
        else:
            bound, op = best - 0.5 * tol * abs(best), ">="
            bound = float(f"{bound:.6g}") if float(f"{bound:.6g}") <= bound else bound * (1 - 1e-6)
        form = build_bound_form(self.task, ir, obj, bound, op)  # restricted to the feasible set by the hard constraints
        if form is None:
            return None
        problem = preflight_form(form, target_id="PARAM_SWEEP_UNIVERSAL", deep=True)  # zero-token dry run of the real path
        if problem and "ALGEBRAIC_EXECUTABLE_MISMATCH" in str(problem):
            for variant in operand_orders(form):     # the same claim spelled another way, decided locally
                if preflight_form(variant, target_id="PARAM_SWEEP_UNIVERSAL", deep=True) is None:
                    form, problem = variant, None
                    break
        if problem:
            self.record.outcome = "BOUND_FORM_PREFLIGHT_REJECTED"
            self._remember(self.record.outcome, str(problem))
            self.diagnostic("BOUND_FORM_PREFLIGHT_REJECTED", {"objective": obj.objective_id, "error": problem[:500]})
            return None
        self.ctx["bound_claim"] = {"objective_id": obj.objective_id, "bound": bound, "direction": obj.direction}
        return p.model_copy(update={"falsum_mode": "MODE_B_STRUCTURED", "falsum_target_id": "PARAM_SWEEP_UNIVERSAL",
                                    "structured_target_form": form, "addresses_bottleneck_id": b5.bottleneck_id,
                                    "nl_hypothesis_brief": None})

    # ----------------------------------------------------------------------------------------------- FALSUM
    def _run_falsum(self) -> str:
        p = HypothesisProposal.model_validate(self.ctx["proposal"])
        bns = [Bottleneck(**b) for b in self.ctx.get("bottlenecks") or ()]
        sl = self._shbt_slice(bns)
        if p.falsum_mode == "MODE_B_STRUCTURED":
            binding = binding_from_inventory(self._inventory(self.active_ir(), bns))
            pin_problem = pinned_parameter_diagnostic(p.structured_target_form, binding)
            if pin_problem and preflight_form(p.structured_target_form, target_id=p.falsum_target_id, deep=True,
                                              refutation_ok=True, binding=binding):
                self.record.outcome = "REJECTED_L1_UNBOUND_PINNED_PARAMETER"
                self._remember(self.record.outcome, str(pin_problem), symbols=pin_problem.symbols)
                self.diagnostic("TARGET_FORM_PREFLIGHT_REJECTED", {"code": pin_problem.code, "final": True,
                                                                   "field": pin_problem.field})
                return "EVALUATE_TERMINATION"
        try:
            env = self.falsum.invoke(mode=p.falsum_mode, target_form=p.structured_target_form,
                                     nl_brief=p.nl_hypothesis_brief, target_id=p.falsum_target_id,
                                     grounding=build_grounding(self.task, self.active_ir(), shbt_slice=sl),
                                     cycle_id=self.cycle_id)
        except ValueError as exc:  # a payload the verifier cannot even canonicalise is a rejected proposal, not a crash
            self.record.outcome = "FALSUM_INPUT_REJECTED"
            self.record.notes.append(str(exc)[:200])
            self._remember("FALSUM_INPUT_REJECTED", str(exc))
            self.ctx.setdefault("recent_inconclusive", []).append(
                f"c{self.cycle_id}:{p.candidate_component_id}:input rejected: {str(exc)[:120]}")
            self.ctx["recent_inconclusive"] = self.ctx["recent_inconclusive"][-4:]
            if p.hypothesis_intent == "CERTIFY_PHYSICAL_UPPER_BOUND" and self.ctx.get("bound_claim"):
                self.ctx["bound_attempts"][self.ctx["bound_claim"]["objective_id"]] = "INPUT_REJECTED"
            return "EVALUATE_TERMINATION"
        self.ctx["envelope"] = self._portable_envelope(env)
        self.record.falsum_verdict = env.verdict.value
        self.record.vault_run_id = env.vault_run_id
        self.record.vault_manifest = env.vault_manifest_blake3
        self.ctx["vault_runs"].append(env.vault_run_id)
        with self.db.begin_immediate() as cur:
            cur.execute("UPDATE cycles SET falsum_run_id=?, falsum_verdict=? WHERE run_id=? AND cycle_id=?",
                        (env.vault_run_id, env.verdict.value, self.run_id, self.cycle_id))
        if env.reason_code == "BUDGET_CAP_REACHED":
            if getattr(self.gov, "denied_axis", None) in ("tokens_per_cycle", "tokens_per_falsum_run"):
                # a per-cycle / per-verification token cap ends THIS cycle (a failed attempt), not the whole run: the dollar,
                # total-token, cycle and wall-clock axes stay fail-closed and terminate it
                axis, self.gov.denied_axis = self.gov.denied_axis, None
                self.record.outcome = "FALSUM_CYCLE_TOKEN_CAP"
                self.record.notes.append(f"verification stopped at the {axis} cap")
                if p.falsum_mode == "MODE_A_NL":
                    cool_down = getattr(getattr(self, "agent", None), "cool_down_mode_a", None)
                    if callable(cool_down):
                        cool_down(p, self.cycle_id)
                    store_mode_state = getattr(self, "_store_mode_state", None)
                    if callable(store_mode_state):
                        store_mode_state()
                    self._remember("CYCLE_TOKEN_CAP", f"{p.candidate_component_id}: {axis} cap in prose (Mode A) "
                                   "verification; Mode A is on cooldown for this bottleneck: submit a "
                                   "MODE_B_STRUCTURED form with manifestly positive denominators or certify a simpler "
                                   "intermediate quantity")
                else:
                    self._remember("CYCLE_TOKEN_CAP",
                                   f"{p.candidate_component_id}: {axis} cap; propose a smaller, simpler claim")
                return "EVALUATE_TERMINATION"
            raise BudgetExceededAbort("falsum", 0.0, 0.0, "embedded Falsum stopped at the budget cap")
        if p.hypothesis_intent == "CERTIFY_PHYSICAL_UPPER_BOUND" and self.ctx.get("bound_claim"):
            # whatever the verdict, this objective's bound was attempted: never re-propose the same claim (v1 L2 stall)
            self.ctx["bound_attempts"][self.ctx["bound_claim"]["objective_id"]] = env.verdict.value
        uniqueness = re.search(r"\bUNIQUENESS_FAILED:[A-Z0-9_]+\b", env.reason_code or "")
        if uniqueness:
            code = uniqueness.group()
            self._remember(code, f"{p.candidate_component_id}: {uniqueness_guidance(code)}")
        att = self.ctx.get("attainability_claim") if str(p.addresses_bottleneck_id or "").startswith("B6:") else None
        if att:
            self.ctx["attainability_claim"] = None
            self._attainability_outcome(env, att)
            return "EVALUATE_TERMINATION" if env.verdict != FalsumVerdict.VERIFIED_FALSIFICATION else "UPDATE_REFUTATION_LEDGER"
        if env.verdict == FalsumVerdict.VERIFIED_FALSIFICATION:
            return "UPDATE_REFUTATION_LEDGER"
        if env.verdict in (FalsumVerdict.VERIFIED_DISCOVERY, FalsumVerdict.VERIFIED_BOUNDARY_DISCOVERY):
            if p.hypothesis_intent == "CERTIFY_PHYSICAL_UPPER_BOUND":
                claim = self.ctx.get("bound_claim") or {}
                if claim:
                    self.ctx["certified_bounds"][claim["objective_id"]] = claim["bound"]
                    self.ctx["cycle_progress"] = True
                    self.record.outcome = "UPPER_BOUND_CERTIFIED"
                    self.record.notes.append(f"certified {claim['objective_id']} bound {claim['bound']!r}")
                    self._promote_bound_below_target(env, claim)
                return "EVALUATE_TERMINATION"
            return "PROPOSE_WIRING"
        self.record.outcome = f"FALSUM_{env.verdict.value}"
        if env.reason_code:
            self.record.notes.append(f"reason {env.reason_code}")
        if env.verdict == FalsumVerdict.INCONCLUSIVE_UNVERIFIED:
            why = (env.reason_code or "inconclusive")[:160]
            if not uniqueness:
                self._remember("FALSUM_INCONCLUSIVE", f"{p.candidate_component_id}: {why}")
            self.ctx.setdefault("recent_inconclusive", []).append(
                f"c{self.cycle_id}:{p.candidate_component_id}:{why}"[:220]
            )
            self.ctx["recent_inconclusive"] = self.ctx["recent_inconclusive"][-4:]
        return "EVALUATE_TERMINATION"

    _LIMIT_PROOF_MODES = ("DUAL_MODE1_Z3_UNSAT", "DUAL_MODE2B_INTERVAL_BB")

    def _formal_limit_proof(self, env: FalsumOutcomeEnvelope) -> bool:
        return (env.verdict == FalsumVerdict.VERIFIED_DISCOVERY and env.certification_basis == "FORMAL_DETERMINISTIC"
                and env.proof_mode.value in self._LIMIT_PROOF_MODES)

    def _objective_bottlenecks(self, oid: str) -> list[str]:
        ps = self._ps()
        return [bid for bid, st in ps.map.bottlenecks.items()
                if st.objective_id == oid or bid.endswith(":" + oid)]

    def _promote_limit(self, oid: str, kind: str, env: FalsumOutcomeEnvelope, *, bound: float | None, target: float | None,
                       primary: str, component_ids: Sequence[str], model_blake3: str | None) -> bool:
        ps = self._ps()
        ids = self._objective_bottlenecks(oid)
        if primary not in ids:
            ids.append(primary)
        limit = LimitProvenance(kind=kind, scope="CERTIFIED_LAWS", cycle_id=self.cycle_id, vault_run_id=env.vault_run_id,
                                vault_manifest_blake3=env.vault_manifest_blake3, proof_mode=env.proof_mode.value,
                                bound=bound, target=target, model_blake3=model_blake3, component_ids=tuple(component_ids)[:32])
        done = ps.promote(primary, limit, cycle_id=self.cycle_id, dependants=[i for i in ids if i != primary])
        ps.save()
        if done:
            self.ctx["cycle_progress"] = True
            self.ctx["limit_certified_cycle"] = self.cycle_id
            self.diagnostic("LIMIT_CERTIFIED", {"bottleneck_id": primary, "kind": kind, "proof_mode": env.proof_mode.value,
                                                "vault_run_id": env.vault_run_id, "bound": bound, "target": target,
                                                "resolved": [i for i in ids if i != primary]})
            self.record.notes.append(f"physical limit certified for {oid} ({env.proof_mode.value}, run {env.vault_run_id[:12]})")
        return done

    def _promote_bound_below_target(self, env: FalsumOutcomeEnvelope, claim: Mapping[str, Any]) -> None:
        """PL-1: a formally certified ceiling (floor) strictly short of the locked target proves the target unattainable."""
        oid = str(claim["objective_id"])
        obj = next((o for o in self.task.objectives if o.objective_id == oid), None)
        ir = self.active_ir()
        if obj is None or obj.target_value is None or ir is None or not self._formal_limit_proof(env):
            return
        bound, tgt = float(claim["bound"]), float(obj.target_value)
        short = bound < tgt if obj.direction == "MAXIMIZE" else bound > tgt
        if short:
            self._promote_limit(oid, "CERTIFIED_BOUND_BELOW_TARGET", env, bound=bound, target=tgt, primary=f"B5:{oid}",
                                component_ids=[c.component_id for c in ir.components], model_blake3=ir.model_blake3)

    def _attainability_outcome(self, env: FalsumOutcomeEnvelope, att: Mapping[str, Any]) -> None:
        """PL-2: VERIFIED_DISCOVERY of `W > 0` everywhere proves the target unattainable (promotion); a falsification means a
        feasible design reaches the target, so the objective is simply not a limit."""
        oid = str(att["objective_id"])
        ps = self._ps()
        ps.record_probe(f"B6:{oid}", str(att["model_blake3"]), env.verdict.value)
        ps.save()
        self.record.outcome = "TARGET_UNATTAINABLE_CERTIFIED" if self._formal_limit_proof(env) else f"ATTAINABILITY_{env.verdict.value}"
        if self._formal_limit_proof(env):
            self._promote_limit(oid, "TARGET_ATTAINABILITY_CERTIFIED", env, bound=None, target=float(att["target"]),
                                primary=f"B6:{oid}", component_ids=att["component_ids"], model_blake3=str(att["model_blake3"]))

    def _portable_envelope(self, env: FalsumOutcomeEnvelope) -> dict[str, Any]:
        """Persistable envelope: `vault_dir` becomes a workspace-relative POSIX path (never an absolute host path), so the
        SQLite state, the exported bundle and a moved workspace stay host-independent (audit v1 P0-2)."""
        out = env.model_dump(mode="json")
        raw = Path(out["vault_dir"])
        try:
            rel = raw.resolve().relative_to(self.ws.resolve()).as_posix()
        except (ValueError, OSError):
            rel = f".artifax/falsum/.hypo/research_vault/{env.vault_run_id}"
        out["vault_dir"] = rel
        return out

    def _envelope(self) -> FalsumOutcomeEnvelope:
        return FalsumOutcomeEnvelope.model_validate(self.ctx["envelope"])

    def _post_falsum(self) -> str:
        """Resume entry for every state after RUN_FALSUM: re-derive from the durable Vault receipt."""
        env = self._envelope()
        if env.verdict == FalsumVerdict.VERIFIED_FALSIFICATION:
            return self._update_refutations()
        ir = self.active_ir()
        if (ir.model_blake3 if ir else None) != self.ctx.get("parent_digest"):
            return "EVALUATE_TERMINATION"  # the commit already happened before the crash
        return self._wire_and_gate()

    def _admit(self, supersedes: str | None = None) -> AdmittedComponent | AdmittedRefutation:
        p = HypothesisProposal.model_validate(self.ctx["proposal"])
        env = self._envelope()
        return admit_bundle(self.falsum_root, env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3,
                            component_id=p.candidate_component_id, subsystem_tag=p.target_subsystem,
                            fidelity_tier=FidelityTier(p.fidelity_tier), cycle_id=self.cycle_id,
                            supersedes_component_id=supersedes)

    def _update_refutations(self) -> str:
        adm = self._admit()
        if not isinstance(adm, AdmittedRefutation):
            raise IntegrityError("REFUTATION_ROUTE_MISMATCH", "a falsification receipt admitted as a positive candidate")
        p = HypothesisProposal.model_validate(self.ctx["proposal"])
        env = self._envelope()
        witness = dict(adm.witness or (env.counterexample_witness.point if env.counterexample_witness else {}) or {})
        entry = self.ledger.record(cycle_id=self.cycle_id, vault_run_id=adm.run_id, vault_manifest_hash=adm.manifest_digest,
                                   subsystem_tag=p.target_subsystem, claim_expression=adm.claim_expression,
                                   family=claim_family(p.target_subsystem, p.structured_target_form,
                                                       p.nl_hypothesis_brief or ""),
                                   witness=witness, mus_core=adm.mus_core, domain_box=adm.domain_box,
                                   proposal_fp=proposal_fingerprint(p))
        self.ctx["cycle_progress"] = True
        self._record_region(entry, env, witness, adm)
        self.record.outcome = "REFUTATION_RECORDED"
        self.record.notes.append(f"refutation {entry.entry_blake3[:16]} witness {entry.witness}")
        # a verified falsification (with its MUS / counterexample) may expose a global contradiction: try the prover now
        if p.hypothesis_intent != "CERTIFY_PHYSICAL_UPPER_BOUND" and self._check_infeasibility(self.active_ir(), force=True):
            self.record.notes.append("global infeasibility certified after a verified falsification")
        return "EVALUATE_TERMINATION"

    def _record_region(self, entry: Any, env: FalsumOutcomeEnvelope, witness: Mapping[str, Any], adm: Any) -> None:
        bid = self._current_bottleneck()
        if bid in ("", "-"):
            return
        ps = self._ps()
        wit = {k: float(v) for k, v in witness.items() if isinstance(v, (int, float))}
        box = {}
        for k, v in dict(getattr(adm, "domain_box", None) or {}).items():
            try:
                box[str(k)] = (float(v[0]), float(v[1]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        region = RefutedRegion(entry_blake3=entry.entry_blake3, cycle_id=self.cycle_id, claim_family=str(entry.claim_family),
                               witness=wit or None, proof_mode=env.proof_mode.value, box=box)
        mech = None
        if env.proof_mode.value in self._LIMIT_PROOF_MODES or env.proof_mode.value.startswith(("MODE1_REFUTATION", "MODE2B_REFUTATION")):
            mech = MechanismLimit(component_hint=str(entry.subsystem_tag)[:40], claim_family=str(entry.claim_family),
                                  entry_blake3=entry.entry_blake3, cycle_id=self.cycle_id, proof_mode=env.proof_mode.value)
        fresh = ps.record_region(bid, region, mechanism=mech)
        ps.save()
        self.ctx["new_region"] = bool(fresh)
        self._note_hint(fh.from_envelope(env, cycle_id=self.cycle_id, bottleneck_id=bid,
                                         claim=str(getattr(entry, "claim_expression", "") or "")))

    # ------------------------------------------------------------------------------------ WIRING + GATES
    def _wires_from_intent(self, intent: WiringIntent, ir: SystemModelIR | None,
                           cand: CertifiedComponent) -> list[PortWire]:
        out = []
        for m in intent.wires:
            s, d = m.src_ref.split(".", 1), m.dst_ref.split(".", 1)
            out.append(PortWire(wire_id=f"w_{s[0].strip('$').lower()}_{s[1]}__{d[0].strip('$').lower()}_{d[1]}",
                                src_component=s[0], src_port=s[1], dst_component=d[0], dst_port=d[1]))
        return out

    def _bind_addressed_metric(self, wires: Sequence[PortWire], cand: CertifiedComponent,
                               target_mid: str) -> tuple[PortWire, ...]:
        """Bind the open metric the candidate addresses (and every sibling metric reading the same metric symbol) to the
        candidate's ONLY output when that has the exact SI dimension and its name differs from the metric symbol, and the
        lock does not say the two are different quantities (`may_read_as_metric`). Port roles are lowercase enum values:
        the v1 comparison against uppercase names never matched, so this never ran."""
        from hypo_verify.ir.units import UnitError, parse_unit
        metrics = ([(OBJECTIVE, o.objective_id, o.metric_port, o.unit_expr, None) for o in self.task.objectives]
                   + [(CONSTRAINT, k.constraint_id, k.metric_port, None, tuple(k.si_dim_q7)) for k in self.task.constraints])
        target_port = next((port for _, mid, port, _, _ in metrics if mid == target_mid), None)
        out = list(wires)
        producing = [q for q in cand.ports if is_producing_port(q.role)]
        if len(producing) != 1:      # several outputs: matching by dimension alone is a guess (live ramjet regression)
            return tuple(out)
        for dst_kind, mid, port, unit, q7 in metrics:
            if mid != target_mid and port != target_port:
                continue
            if any(w.dst_component == dst_kind and w.dst_port == mid for w in out):
                continue
            if q7 is None:
                try:
                    from ..schemas.task_spec import normalize_q7
                    q7 = normalize_q7(parse_unit(unit).dim)
                except (UnitError, ValueError):
                    continue
            # a dimensionless output matches every ratio-valued metric by dimension alone: never guess for those
            matching = [q.name for q in producing
                        if tuple(q.si_dim_q7) == q7 and any(q7) and may_read_as_metric(self.task, q.name, port)]
            if len(matching) == 1:
                out.append(PortWire(wire_id=f"w_{cand.component_id}_{matching[0]}__{dst_kind.strip('$').lower()}_{mid}",
                                    src_component=cand.component_id, src_port=matching[0],
                                    dst_component=dst_kind, dst_port=mid))
        return tuple(sorted(out, key=lambda w: w.wire_id))

    def _wire_and_gate(self) -> str:
        p = HypothesisProposal.model_validate(self.ctx["proposal"])
        adm = self._admit(p.supersedes_component_id)
        if not isinstance(adm, AdmittedComponent):
            raise IntegrityError("ADMISSION_ROUTE_MISMATCH", "a positive receipt admitted as negative evidence")
        cand = adm.component
        if self._shbt_active():
            pack = self._get_shbt_pack()
            cand = cand.model_copy(update={
                "epistemic_scope": "CONDITIONAL_SHBT_MODEL",
                "shbt_pack_blake3": pack.pack_blake3,
            })
        ir = self.active_ir()
        workdir = self.sim_dir() / "gate"
        parent_complete = ir is not None and not open_metrics(ir, self.task)
        if p.supersedes_component_id:
            extra_wires: tuple[PortWire, ...] = ()
            if p.addresses_bottleneck_id.startswith("B1:"):
                # Supersession must close the same open metric path as additive integration, including when the certified
                # output is physically the metric but carries a different symbol name (exact Q7 dimension, never a guess).
                extra_wires = self._bind_addressed_metric((), cand, p.addresses_bottleneck_id.split(":", 1)[1])
            out = supersede(ir, self.task, cand, p.supersedes_component_id, cycle_id=self.cycle_id, workdir=workdir,
                            target_dir=self.target_dir, parent_binary=self._active_binary(ir) if parent_complete else None,
                            extra_wires=extra_wires)
            return self._after_gate(out, cand)
        wires, unresolved = extend_wiring(self.task, ir.components if ir else (), ir.wires if ir else (), cand)
        # If this candidate specifically addresses an open B1 metric whose symbol name differs (e.g. d_sum vs d_tot)
        # and the candidate has a unique producing port with the exact Q7 dimension, bind it deterministically.
        if p.addresses_bottleneck_id.startswith("B1:"):
            wires = self._bind_addressed_metric(wires, cand, p.addresses_bottleneck_id.split(":", 1)[1])
        if unresolved:
            self.diagnostic("WIRING_AMBIGUOUS", {"unresolved": unresolved})
            inv = {"unresolved_ports": unresolved, "candidate_component_id": cand.component_id,
                   "valid_sources": sorted({f"{DESIGN_VAR}.{d.name}" for d in self.task.design_variables}
                                           | {f"{GLOBAL_CONST}.{n}" for n in self.task.global_constants}
                                           | {f"{c.component_id}.{q.name}" for c in (ir.components if ir else ())
                                              for q in c.ports})}
            desc = "Bind each unresolved candidate input port to exactly one of the valid sources: " + json.dumps(unresolved)
            valid = set(inv["valid_sources"])
            src_dim: dict[str, tuple[int, ...]] = {f"{DESIGN_VAR}.{d.name}": tuple(d.si_dim_q7)
                                                   for d in self.task.design_variables}
            src_dim.update({f"{GLOBAL_CONST}.{n}": tuple(v[2]) for n, v in self.task.global_constants.items()})
            src_dim.update({f"{c.component_id}.{q.name}": tuple(q.si_dim_q7)
                            for c in (ir.components if ir else ()) for q in c.ports})
            dst_dim = {f"{cand.component_id}.{q.name}": tuple(q.si_dim_q7) for q in cand.ports}

            refused: list[str] = []

            def check(w: WiringIntent) -> str | None:
                for m in w.wires:
                    if m.src_ref not in valid or not m.dst_ref.startswith(cand.component_id + "."):
                        return f"invalid mapping {m.src_ref} -> {m.dst_ref}"
                    err = wiring_dimension_error(m.src_ref, m.dst_ref, src_dim, dst_dim)
                    if err:
                        return err
                    source, port = m.src_ref.rsplit(".", 1)[-1], m.dst_ref.rsplit(".", 1)[-1]
                    if not may_wire(self.task, source, port):
                        refused.append(f"{m.src_ref} -> {m.dst_ref}")
                        self.diagnostic("WIRING_REFUSED", {"source": m.src_ref, "port": m.dst_ref,
                                                           "reason": "distinct quantities with the same unit"})
                        return (f"{m.src_ref} -> {m.dst_ref} joins two different quantities: {source!r} is not {port!r} "
                                "although the units agree; omit this wire when no listed source is that quantity")
                return None
            try:
                intent = self.agent.propose_wiring(desc, inv, cycle_id=self.cycle_id, validate=check)
            except TranslationFailed as exc:
                self.record.outcome = "WIRING_UNRESOLVED"
                self.record.notes.append(clip_text(exc.error))
                if refused:
                    self._remember("WIRING_REFUSED",
                                   f"no source is the quantity of the port: refused {sorted(set(refused))}; compute that "
                                   "quantity in the component itself from design variables and constants",
                                   symbols=unresolved)
                return "EVALUATE_TERMINATION"
            wires = tuple(wires) + tuple(self._wires_from_intent(intent, ir, cand))
        comps = list(ir.components if ir else ()) + [cand]
        shbt_kw: dict[str, Any] = {}
        if self._shbt_active():
            shbt_kw = {"epistemic_scope": "CONDITIONAL_SHBT_MODEL", "shbt_pack_blake3": self.ctx.get("shbt_pack_blake3")}
        provisional = build_system_ir(self.task, comps, wires, snapshot_seq=(ir.snapshot_seq + 1) if ir else 0,
                                      parent_digest=ir.model_blake3 if ir else None,
                                      superseded_lineage=ir.superseded_lineage if ir else (), **shbt_kw)
        candidate = build_system_ir(self.task, comps, normalize_wire_units(provisional, provisional.wires),
                                    snapshot_seq=provisional.snapshot_seq, parent_digest=provisional.parent_digest,
                                    superseded_lineage=provisional.superseded_lineage, **shbt_kw)
        out = integrate(candidate, self.task, cand.component_id, workdir=workdir, target_dir=self.target_dir,
                        parent_ir=ir if parent_complete and not open_metrics(candidate, self.task) else None,
                        parent_binary=self._active_binary(ir) if parent_complete else None)
        if not out.passed and out.code == "L3_CROSS_MODEL_CONTRADICTION":
            return self._reconcile(out, cand, ir)
        return self._after_gate(out, cand)

    def _consistency_summary(self, out: GateOutcome) -> dict[str, Any]:
        r = out.report
        return {"passed": out.passed, "code": out.code, "l1": r.l1_passed, "l2": r.l2_overlap_class, "l3": r.l3_passed,
                "l4": r.l4_passed, "parity": r.diff_parity_max_rel_err, "discrepancy": r.l3_max_observable_discrepancy,
                "bias_shifts": r.l4_bias_shifts, "delta_hv": r.l4_delta_hypervolume, "audit": r.audit_blake3,
                "summary": r.diagnostic_summary}

    def _reconcile(self, out: GateOutcome, cand: CertifiedComponent, ir: SystemModelIR) -> str:
        self.diagnostic("CONSISTENCY_AUDIT", out.report.model_dump(mode="json"))
        profile = out.details.get("profile") or []
        conflicting = sorted({pp["active"].split(".")[0] for pp in profile if pp.get("max_rel_discrepancy", 0) > 0.02})
        note = f"{out.report.diagnostic_summary}"
        self.ctx["l3_notes"] = [note]
        bns = [Bottleneck(**b) for b in self.ctx["bottlenecks"]]
        brief = self._brief(ir, bns, self.record.phase,
                            f"Level 3 found a cross-model contradiction between the new certified component "
                            f"{cand.component_id} (fidelity tier {int(cand.fidelity_tier)}) and active component(s) "
                            f"{conflicting}: {note}. Decide in prose whether the new model should supersede the old "
                            "one, whether the two laws apply to different regimes, or whether the new model should be "
                            "rejected, and justify it physically.")
        inv = {"conflicting_old_component_ids": conflicting, "candidate_component_id": cand.component_id}
        try:
            rec: AssumptionReconciliation = self.agent.reconcile_contradiction(
                brief.text, inv, cycle_id=self.cycle_id,
                validate=lambda r: None if r.conflicting_old_component_id in conflicting
                else f"conflicting_old_component_id must be one of {conflicting}")
        except TranslationFailed as exc:
            self.record.outcome = "RECONCILIATION_UNTRANSLATABLE"
            self.record.notes.append(clip_text(exc.error))
            self.record.consistency = self._consistency_summary(out)
            return "EVALUATE_TERMINATION"
        self.diagnostic("RECONCILIATION", rec.model_dump(mode="json"))
        self.record.notes.append(f"reconciliation {rec.action} of {rec.conflicting_old_component_id}")
        if rec.action != "SUPERSEDE_OLD":
            self.record.outcome = f"CANDIDATE_{rec.action}"
            self.record.consistency = self._consistency_summary(out)
            return "EVALUATE_TERMINATION"
        parent_complete = not open_metrics(ir, self.task)
        out2 = supersede(ir, self.task, cand, rec.conflicting_old_component_id, cycle_id=self.cycle_id,
                         workdir=self.sim_dir() / "gate", target_dir=self.target_dir,
                         parent_binary=self._active_binary(ir) if parent_complete else None)
        return self._after_gate(out2, cand)

    def _after_gate(self, out: GateOutcome, cand: CertifiedComponent) -> str:
        self.diagnostic("CONSISTENCY_AUDIT", out.report.model_dump(mode="json"))
        self.record.consistency = self._consistency_summary(out)
        with self.db.begin_immediate() as cur:
            cur.execute("UPDATE cycles SET consistency_json=? WHERE run_id=? AND cycle_id=?",
                        (canonical_json(self.record.consistency), self.run_id, self.cycle_id))
        if not out.passed:
            self.record.outcome = f"REJECTED_{out.code}"
            offenders = [str(x) for x in (out.details.get("parameters") or ())]
            offenders += [str(out.details[k]) for k in ("port", "constant", "wire", "constraint", "objective") if out.details.get(k)]
            self._remember(f"REJECTED_{out.code}", out.report.diagnostic_summary or "", symbols=offenders)
            if out.code.startswith("L1_"):
                self.diagnostic("L1_REJECTION_MEMORY", {"code": out.code, "symbols": offenders})
            return "EVALUATE_TERMINATION"
        return self._commit_and_optimize(out, cand)

    # -------------------------------------------------------------------------------- COMPILE AND OPTIMIZE
    def _active_binary(self, ir: SystemModelIR) -> Path:
        return build_simulator(ir, self.sim_dir() / "active", target_dir=self.target_dir).binary

    def _commit_and_optimize(self, out: GateOutcome, cand: CertifiedComponent) -> str:
        cir = out.candidate_ir
        parent_ir = self.active_ir()
        try:
            digest = self.store.commit_candidate(cir, cycle_id=self.cycle_id, gates=[as_gate(out)],
                                                 diff_parity_passed=bool(out.l3 and out.l3.diff and out.l3.diff.passed))
        except ConsistencyGateError as exc:
            self.record.outcome = f"ROLLBACK_{exc.code}"
            return "EVALUATE_TERMINATION"
        self.record.committed_digest = digest
        self.record.outcome = "COMMITTED"
        self.ctx["committed_component_id"] = cand.component_id
        if (self.ctx.get("proposal") or {}).get("shbt_law_id"):
            self.ctx.setdefault("pack_components", []).append(cand.component_id)
        coverage = self.ctx.setdefault("l2_classes", {})
        superseded = out.report.supersedes_component_id
        self.ctx["coverage_upgraded"] = bool(superseded and coverage.get(superseded) == "PARTIAL_OVERLAP"
                                             and out.report.l2_overlap_class == "FULL_COVERAGE")
        coverage[cand.component_id] = str(out.report.l2_overlap_class)
        parent_open = len(open_metrics(parent_ir, self.task))
        child_open = set(open_metrics(cir, self.task))
        self.ctx["cycle_progress"] = len(child_open) < parent_open or bool(out.report.supersedes_component_id) or not child_open
        if out.report.supersedes_component_id:
            self.ctx["examined_upgrades"].append(out.report.supersedes_component_id)
            ps = self._ps()
            reopened = ps.on_supersession([out.report.supersedes_component_id], cycle_id=self.cycle_id)
            ps.save()
            for bid in reopened:
                self.diagnostic("LIMIT_REOPENED", {"bottleneck_id": bid, "superseded": out.report.supersedes_component_id})
                self.record.notes.append(f"certified limit {bid} re-opened: component {out.report.supersedes_component_id} superseded")
        with self.db.begin_immediate() as cur:
            cur.execute("UPDATE cycles SET committed_digest=? WHERE run_id=? AND cycle_id=?",
                        (digest, self.run_id, self.cycle_id))
        binary = self._active_binary(cir)
        if open_metrics(cir, self.task):
            self.ctx["last_opt"], self.ctx["last_sens"] = None, []
            return "EVALUATE_TERMINATION"
        opt_req = dict(OPT_REQUEST)
        hv_frame = self.ctx.get("hv_reference_frame")
        if (isinstance(hv_frame, list) and len(hv_frame) == len(self.task.objectives)
                and all(isinstance(v, (int, float)) for v in hv_frame)):
            opt_req["hypervolume_ref"] = hv_frame
        opt = run_simulator(binary, opt_req)
        eff_frame = opt.get("hypervolume_ref") if isinstance(opt, dict) else None
        if (isinstance(eff_frame, list) and len(eff_frame) == len(self.task.objectives)
                and all(isinstance(v, (int, float)) for v in eff_frame)):
            self.ctx["hv_reference_frame"] = [float(v) for v in eff_frame]
        self.ctx["last_opt"] = opt
        front = certified_front(opt)
        sens: list[dict] = []
        if front:
            knee = front[len(front) // 2]
            sens = run_simulator(binary, {"cmd": "sensitivities", "point": knee["design"]}).get("sensitivities") or []
        self.ctx["last_sens"] = sens
        self.ctx["last_cov"] = None  # re-measured for this snapshot by _coverage() (needs last_opt, set above)
        self._coverage(cir, binary)
        with self.db.begin_immediate() as cur:
            cur.execute("DELETE FROM pareto_frontier WHERE run_id=? AND model_blake3=?", (self.run_id, digest))
            for i, pt in enumerate(front):
                cur.execute("INSERT INTO pareto_frontier (run_id, model_blake3, point_idx, design_vars_json, "
                            "objectives_json, slacks_json, min_domain_margin) VALUES (?,?,?,?,?,?,?)",
                            (self.run_id, digest, i, json.dumps(pt.get("design")), json.dumps(pt.get("objectives")),
                             json.dumps(pt.get("slacks")),
                             float(pt["min_margin"]) if pt.get("min_margin") is not None else 1e308))
        return "EVALUATE_TERMINATION"

    # -------------------------------------------------------------------------------------- TERMINATION
    def _store_certificate(self, cert) -> None:
        with self.db.begin_immediate() as cur:
            cur.execute("INSERT OR IGNORE INTO terminal_certificates (certificate_blake3, run_id, kind, payload_json) "
                        "VALUES (?,?,?,?)", (cert.certificate_blake3, self.run_id, "INFEASIBILITY_0x17",
                                             canonical_json(cert.payload())))
        self.ctx["infeasibility_cert"] = cert.certificate_blake3
        self.ctx["infeasibility_scope"] = cert.scope
        self.ctx["infeasibility_assumed"] = list(cert.assumed_premises)
        mus = list(cert.mus or ())
        law_ids: list[str] = []
        for label in mus:
            if label.startswith("law:"):
                cid = label[4:].split(".", 1)[0]
                if cid and cid not in law_ids:
                    law_ids.append(cid)
        self.ctx["infeasibility_mus"] = mus
        self.ctx["infeasibility_law_components"] = sorted(
            {label[4:].split(".", 1)[0] for label in cert.law_vault_runs or () if label.startswith("law:")})
        self.ctx["infeasibility_conflicting_component_ids"] = law_ids
        self.ctx["infeasibility_conflicting_constraint_ids"] = [
            label.split(":", 1)[1] for label in mus if label.startswith("constraint:")]
        self.diagnostic("INFEASIBILITY_CERTIFICATE", {"digest": cert.certificate_blake3, **cert.payload()})

    def _proof_uses_pack(self) -> bool:
        """Does any component law behind the certificate name an SHBT pack constant or a pack law's output?"""
        pack = self._get_shbt_pack()
        names = set(pack.constants) | {p.name for law in pack.laws.values() for p in law.ports if p.role == "output_port"}
        cids = set(self.ctx.get("infeasibility_law_components") or ())
        if not cids:
            return False
        ir = self.store.active()
        found = [c for c in (ir.components if ir else ()) if c.component_id in cids]
        if len(found) != len(cids):
            return True     # a law we cannot read is not called classical
        for c in found:
            for e in c.equations:
                if e.get("kind") != "assign":
                    return True
                if names & ({e["target"]} | set(expr_free_symbols(expr_of(e["expr"])))):
                    return True
        return False

    def _evaluate(self) -> str:
        ir = self.active_ir()
        opt = self.ctx["last_opt"]
        front = certified_front(opt)
        closure = ir is not None and not open_metrics(ir, self.task)
        hv = None
        # a cycle whose proposal never became a verifiable hypothesis reached neither Falsum nor the simulator: it is no
        # evidence about the front, so it is not an observation of the hypervolume plateau (it still counts as a
        # zero-progress cycle for the stall breaker and against the cycle caps)
        evaluated = self.record.outcome != "PROPOSAL_UNTRANSLATABLE"
        if closure and opt is not None:
            hv = opt.get("hypervolume") if isinstance(opt.get("hypervolume"), (int, float)) else None
            if evaluated:
                # every evaluated complete-closure cycle is one observation of the hypervolume plateau window (v1 recorded
                # only committing cycles, so a closed model whose later cycles refuted/attempted bounds could never plateau)
                prev = self.ctx["hv_history"][-1] if self.ctx["hv_history"] else None
                self.ctx["hv_history"].append(hv)
                self.record.hv_delta = None if prev is None or hv is None else hv - prev
                self.ctx["empty_streak"] = 0 if front else self.ctx["empty_streak"] + 1
        self.record.hypervolume = hv
        if self.record.outcome == "PROPOSAL_UNTRANSLATABLE":
            self.ctx["untranslatable_cycles"] = int(self.ctx.get("untranslatable_cycles") or 0) + 1
        if front:
            best = {}
            for o in self.task.objectives:
                vals = [float(p["objectives"][o.objective_id]) for p in front if p["objectives"].get(o.objective_id) is not None]
                if vals:
                    best[o.objective_id] = max(vals) if o.direction == "MAXIMIZE" else min(vals)
            self.record.best_objectives = best
        if not self.ctx.get("infeasibility_cert"):
            # after every committed snapshot (any closure level); forced whenever a closed model has no feasible design
            self._check_infeasibility(ir, force=closure and opt is not None and not front)
        converging = closure and bool(front) and self.record.outcome == "NO_BOTTLENECK"
        ArtifaxFSM._retire_spent_upgrade(self, closure)
        bns = self._bottlenecks(ir)
        self._track_loop(ir, bns, self._progress_snapshot(ir))
        # one gain measure feeds the stall breaker AND the loop controller (a refuted region, a removed formulation fault or a
        # certified limit is information, so it is progress)
        ps = self._ps()
        bid = self._current_bottleneck()
        fault_removed = bool(self.record.falsum_verdict) and ps.note_progress_past_friction(bid, Stage.FALSUM_VERDICT,
                                                                                            cycle_id=self.cycle_id)
        self.ctx["idle_cycles"] = self.ctx["idle_cycles"] + 1 if converging else 0
        gain = ps.score_cycle(delta={"progress": 1} if self.ctx["cycle_progress"] else {},
                              new_region=bool(self.ctx.pop("new_region", False)), fault_removed=fault_removed,
                              limit_certified=self.ctx.get("limit_certified_cycle") == self.cycle_id, contracted=False,
                              cycle_id=self.cycle_id)
        ps.save()
        self.ctx["gain"] = gain.to_dict()
        if gain.kind.value != "NONE":
            self.ctx["cycle_progress"] = True
        if self.ctx["cycle_progress"]:
            self.ctx["no_progress"] = 0
            self.ctx["stall_causes"] = {}
        elif not converging:  # a closed, feasible model with nothing left to improve is converging, not stalled
            self.ctx["no_progress"] += 1
            causes = self.ctx.setdefault("stall_causes", {})
            cause = self._stall_cause()
            causes[cause] = int(causes.get(cause, 0)) + 1
            self.record.notes.append(f"zero-progress cycle: {cause}")
        cov = self._coverage(ir)
        dominating = sum(1 for b in bns if b.tier == 2)
        st = TerminationState(task=self.task, closure_complete=closure, front=front, dominating_alerts=dominating,
                              unresolved_contradictions=self.ctx["contradictions"],
                              tier4_pending=any(b.tier == 4 for b in bns),
                              certified_bounds=self.ctx["certified_bounds"],
                              hv_history=[h for h in self.ctx["hv_history"] if h is not None],
                              infeasibility_certificate=self.ctx.get("infeasibility_cert"),
                              infeasibility_assumed=tuple(self.ctx.get("infeasibility_assumed") or ()),
                              no_progress_streak=self.ctx["no_progress"], duplicate_cycles=self.ctx["duplicate_cycles"],
                              stall_causes=dict(self.ctx.get("stall_causes") or {}),
                              current_cycle=self.cycle_id, coverage_ok=True if cov is None or cov.get("error") else bool(cov["ok"]),
                              open_bottlenecks=len(bns),
                              hv_ref_valid=(opt or {}).get("hv_ref_valid") if isinstance(opt, dict) else None,
                              anchors_polished=(opt or {}).get("anchors_polished") if isinstance(opt, dict) else None,
                              endpoint_verified=(opt or {}).get("endpoint_verified") if isinstance(opt, dict) else None,
                              recovery_pending=bool(bns) and not self.loop.halt, idle_cycles=self.ctx["idle_cycles"])
        ps = self._ps()
        ok_front, note = ps.frontier_exhausted(bns)
        st.limits_certified = ps.limits_certified()
        st.frontier_open = len(bns)
        st.frontier_all_terminal = ok_front
        st.frontier_note = note
        if self._shbt_active():
            self.record.epistemic_scope = "CONDITIONAL_SHBT_MODEL"
            self.record.shbt_pack_blake3 = self.ctx.get("shbt_pack_blake3")
        verdict, reason = evaluate_termination(st)
        if self.loop.halt and verdict in (None, "STALLED_CIRCUIT_BREAKER"):
            # rung 4: every recovery rung and every open bottleneck is spent; the reason says whether this was physics
            # stagnation or schema/projection exhaustion (the circuit breaker's own 5-cycle cap is unchanged)
            verdict, reason = "STALLED_CIRCUIT_BREAKER", str(self.loop.halt)
        if verdict in (None, "STALLED_CIRCUIT_BREAKER") and self._settle_disputed(ir, final=verdict is not None):
            st.infeasibility_certificate = self.ctx["infeasibility_cert"]
            st.infeasibility_assumed = tuple(self.ctx.get("infeasibility_assumed") or ())
            verdict, reason = evaluate_termination(st)
        if verdict == "PARETO_CONVERGED_CERTIFIED" and cov is not None and not cov.get("error"):
            reason += (f"; by sampling, the certified region covers {cov['box_fraction']:.1%} of the declared design box "
                       f"and {cov['feasible_fraction']:.1%} of its constraint-feasible designs "
                       f"({cov['feasible_certified']}/{cov['feasible']} probes)")
        if verdict in INFEASIBILITY_VERDICTS and self._shbt_active() and not self._proof_uses_pack():
            reason += ("; no SHBT pack law or pack constant appears in the minimal core (classical and locked relations "
                       "only), so the CONDITIONAL_SHBT_MODEL tag reflects the run's physics profile")
        if (
            verdict in INFEASIBILITY_VERDICTS
            and self.task.physics_profile == "AUTO_FRONTIER"
            and not self.ctx.get("shbt_frontier_active")
            and self.ctx.get("infeasibility_scope", "CERTIFIED_LAWS") != "CERTIFIED_LAWS"
        ):
            # P1-4: a TASKSPEC_ONLY certificate is a contradiction inside the locked specification itself; no SHBT law
            # can resolve it, so a "continuation" would only re-prove the identical MUS under a different label.
            assumed = list(self.ctx.get("infeasibility_assumed") or ())
            code = "LOCKED_ASSUMED_PREMISE" if assumed else "TASKSPEC_LOCK_CONTRADICTION"
            self.diagnostic("AUTO_FRONTIER_ESCALATION_SKIPPED", {
                "reason_code": code, "scope": self.ctx.get("infeasibility_scope"), "assumed_premises": assumed[:8],
                "standard_infeasibility_cert": self.ctx.get("infeasibility_cert")})
            why = ("the conflict is sealed into the specification and rests on premises the AI chose at lock time "
                   f"({'; '.join(assumed[:4])}), not on your statements alone; no SHBT law can replace a locked premise, "
                   "so state the governing relation you want and rerun" if assumed else
                   "the locked constraints contradict each other without any certified law (no SHBT law can resolve it)")
            reason = f"{code}: AUTO_FRONTIER escalation skipped: {why}. {reason}"
        elif (
            verdict in INFEASIBILITY_VERDICTS
            and self.task.physics_profile == "AUTO_FRONTIER"
            and not self.ctx.get("shbt_frontier_active")
        ):
            std_cert = self.ctx.get("infeasibility_cert")
            conflicting = list(self.ctx.get("infeasibility_conflicting_component_ids") or [])
            self.ctx["standard_infeasibility_cert"] = std_cert
            self.ctx["standard_infeasibility_reason"] = reason
            self.ctx["standard_infeasibility_mus"] = list(self.ctx.get("infeasibility_mus") or [])
            self.ctx["standard_infeasibility_conflicting_component_ids"] = conflicting
            self.ctx["standard_infeasibility_conflicting_constraint_ids"] = list(
                self.ctx.get("infeasibility_conflicting_constraint_ids") or [])
            self.ctx["infeasibility_cert"] = None
            self.ctx["infeasibility_assumed"] = []
            self.ctx.pop("disputed_infeasibility", None)
            self.ctx["shbt_frontier_active"] = True
            self.ctx["empty_streak"] = 0
            self.ctx["no_progress"] = 0
            self.ctx["stall_causes"] = {}
            pack = self._get_shbt_pack()
            self.diagnostic("AUTO_FRONTIER_ESCALATION", {
                "standard_infeasibility_cert": std_cert,
                "standard_reason": reason,
                "epistemic_scope": "CONDITIONAL_SHBT_MODEL",
                "shbt_pack_blake3": pack.pack_blake3,
                "conflicting_classical_component_ids": conflicting,
                "standard_infeasibility_mus": self.ctx.get("standard_infeasibility_mus") or [],
            })
            self.record.epistemic_scope = "CONDITIONAL_SHBT_MODEL"
            self.record.shbt_pack_blake3 = pack.pack_blake3
            self.record.notes.append(
                f"AUTO_FRONTIER: archived STANDARD infeasibility 0x17 ({str(std_cert or '')[:16]}); "
                f"opening CONDITIONAL_SHBT_MODEL branch (0x18 {pack.pack_blake3[:16]})"
            )
            verdict = None
        with self.db.begin_immediate() as cur:
            rows = cur.execute("SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_in "
                               "ELSE actual_in END),0), COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') "
                               "THEN reserved_out ELSE actual_out END),0), COALESCE(SUM(CASE WHEN status IN "
                               "('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd END),0) FROM "
                               "budget_reservations WHERE run_id=? AND cycle_id=? AND status != 'CANCELLED'",
                               (self.run_id, self.cycle_id)).fetchone()
            cur.execute("UPDATE cycles SET hypervolume=?, tokens_in=?, tokens_out=?, cost_usd=?, outcome=?, "
                        "wall_clock_s=?, completed_at_utc=COALESCE(completed_at_utc, ?) WHERE run_id=? AND cycle_id=?",
                        (hv, rows[0], rows[1], rows[2], self.record.outcome or "NO_OUTCOME",
                         self.gov.wall_clock_elapsed_s(), utc_now(), self.run_id, self.cycle_id))
        if self.reporter is not None:
            self.reporter.on_cycle(self.record, self)
        self.ctx["record"] = None
        if verdict is not None:
            self.ctx["terminal_reason"] = reason
            return verdict
        self.record = None
        return "DIAGNOSE_SIM_BOTTLENECK"

    def _progress_snapshot(self, ir: SystemModelIR | None) -> dict[str, Any]:
        cov = self._coverage(ir) or {}
        opt = self.ctx["last_opt"] or {}
        best = {}
        front = certified_front(opt)
        for objective in self.task.objectives:
            values = [float(p["objectives"][objective.objective_id]) for p in front
                      if p["objectives"].get(objective.objective_id) is not None]
            if values:
                best[objective.objective_id] = max(values) if objective.direction == "MAXIMIZE" else -min(values)
        return {"open": sorted(open_metrics(ir, self.task)), "box_fraction": cov.get("box_fraction"),
                "feasible_fraction": cov.get("feasible_fraction"), "hypervolume": opt.get("hypervolume") if front else None,
                "best": best, "outputs": sorted({p.name for c in (ir.components if ir else ()) for p in c.ports
                                                 if is_producing_port(p.role)})}

    def _open_dependencies(self, open_ids: Sequence[str]) -> set[str]:
        def symbols(expr: str | None) -> set[str]:
            try:
                return set(rhs_symbols(expr)) if expr else set()
            except RhsError:
                return set()

        definitions: dict[str, set[str]] = {}
        needed: set[str] = set()
        for spec in (*self.task.objectives, *self.task.constraints):
            deps = symbols(spec.definition_expr)
            definitions.setdefault(spec.metric_port, set()).update(deps)
            if (getattr(spec, "objective_id", None) or getattr(spec, "constraint_id", None)) in open_ids:
                needed.add(spec.metric_port)
                needed.update(symbols(getattr(spec, "rhs_expr", None)))
        for eq in self.task.governing_equations:
            for lhs, rhs in ((eq.lhs_expr, eq.rhs_expr), (eq.rhs_expr, eq.lhs_expr)):
                name = lhs.strip()
                if name.isidentifier():
                    definitions.setdefault(name, set()).update(symbols(rhs))
        pending = list(needed)
        while pending:
            new = definitions.get(pending.pop(), set()) - needed
            needed.update(new)
            pending.extend(new)
        return needed

    def _retire_spent_upgrade(self, closure: bool) -> None:
        """A fidelity upgrade (B4) is optional. Once every metric is closed, one that the verifier has answered twice
        without the component being superseded is marked examined, so it can neither stall nor halt an already certified
        model. A cycle that never reached the verifier (untranslatable, over budget) is no attempt."""
        bid = self._current_bottleneck()
        if not closure or not bid.startswith("B4:"):
            return
        last = self.ctx.get("last_failure") or {}
        duplicate = (int(last.get("cycle") or -1) == self.cycle_id
                     and str(last.get("code") or "").startswith("UNIQUENESS_FAILED:"))
        if self.record.outcome != "COMMITTED" and not duplicate:
            return
        component_id = bid[3:]
        examined = self.ctx["examined_upgrades"]
        if component_id in examined:
            return
        attempts = self.ctx.setdefault("upgrade_attempts", {})
        attempts[component_id] = int(attempts.get(component_id, 0)) + 1
        if attempts[component_id] >= UPGRADE_ATTEMPTS:
            examined.append(component_id)
            self.record.notes.append(f"optional fidelity upgrade of {component_id} retired after "
                                     f"{UPGRADE_ATTEMPTS} verified attempts that did not supersede it")

    def _track_loop(self, ir: SystemModelIR | None, bns: Sequence[Bottleneck],
                    current: Mapping[str, Any] | None = None) -> None:
        """Feed the finished cycle to the loop controller; announce a detected loop and the recovery rung it selects."""
        outcome = str(self.record.outcome or "NO_OUTCOME")
        if outcome in ("NO_BOTTLENECK", "INFEASIBILITY_CERTIFIED"):
            return                           # convergence / a genuine certificate is never a loop
        prop = self.record.proposal or {}
        last = self.ctx.get("last_failure") or {}
        detail = ""
        failure_code = ""
        if int(last.get("cycle") or -1) == self.cycle_id:
            failure_code = str(last.get("code") or "")
            syms = ", ".join(last.get("symbols") or ())
            detail = f"{last.get('code', '')}" + (f" symbols: {syms}" if syms else "") + f" {last.get('detail', '')}".rstrip()
        before = self.ctx.get("progress_before") or {}
        delta: dict[str, Any] = {}
        bid = self._current_bottleneck()
        if current is not None and before:
            closed = sorted(set(before["open"]) - set(current["open"]))
            if closed:
                delta["closed"] = closed
            for k in ("box_fraction", "feasible_fraction", "hypervolume"):
                old, new = before.get(k), current.get(k)
                if isinstance(new, (int, float)) and new > (old if isinstance(old, (int, float)) else 0.0):
                    delta[k] = new - (old or 0.0)
            improved = sorted(k for k, v in current["best"].items() if k not in before["best"] or v > before["best"][k])
            if improved:
                delta["objectives"] = improved
        handoff = None
        advancing = False
        component_id = self.ctx.get("committed_component_id")
        if outcome == "COMMITTED" and ir is not None and component_id:
            comp = ir.get_component(component_id)
            if comp is not None and "outputs" in before and "open" in before:
                # a quantity nobody produced yet, on the locked dependency chain of a metric that was open
                needed = self._open_dependencies(before["open"])
                advancing = any(is_producing_port(p.role) and p.name in needed and p.name not in before["outputs"]
                                for p in comp.ports)
            advancing = advancing or bool(self.ctx.get("coverage_upgraded"))
        if outcome == "COMMITTED" and ir is not None and component_id and "outputs" in before and current and current["open"]:
            comp = ir.get_component(component_id)
            plan = self.loop.plan
            decomposing = plan is not None and plan.pivot == "DECOMPOSE" and plan.bottleneck_id == bid
            relevant = set() if decomposing else self._open_dependencies(current["open"])
            if comp is not None:
                ports = [p for p in comp.ports if is_producing_port(p.role) and p.name not in before["outputs"]
                         and (decomposing or p.name in relevant)]
                if ports:
                    handoff = {"cycle": self.cycle_id, "bottleneck": bid, "component": comp.component_id,
                               "outputs": [{"name": p.name, "unit": p.unit_expr, "lo": lo, "hi": hi}
                                           for p in ports for lo, hi in (self._output_enclosure(ir, comp, p),)]}
        signal, plan = self.loop.record(
            cycle=self.cycle_id, bottleneck_id=bid,
            action=str(prop.get("intent") or ("TEST_GLOBAL_INFEASIBILITY" if outcome.startswith("INFEASIBILITY_") else "NONE")),
            mode=str(prop.get("mode") or "NONE"), outcome=outcome, detail=detail.strip(),
            progress=bool(delta) or outcome == "UPPER_BOUND_CERTIFIED",
            progress_delta=delta, target=str(prop.get("target_id") or ""), graph_key=self._graph_key(ir),
            intermediate=handoff is not None, failure_code=failure_code, advancing=advancing,
            open_bottlenecks=[b.bottleneck_id for b in bns if b.tier <= 4], has_constraints=bool(self.task.constraints))
        if handoff and self.loop.history[-1]["intermediate_progress"]:
            self.ctx["composition_handoff"] = handoff
            self.ctx["cycle_progress"] = True
        if advancing:
            self.ctx["cycle_progress"] = True
        if signal is None or plan is None:
            return
        if signal.kind != "GATE_REJECTION":   # a first gate rejection is remediated at once; it is not yet a loop
            self.diagnostic("LOOP_DETECTED", signal.to_dict())
        self.diagnostic("RECOVERY_DIRECTIVE_APPLIED", {"rung": plan.rung, "pivot": plan.pivot,
                                                      "bottleneck_id": plan.bottleneck_id,
                                                      "focus_bottleneck_id": plan.focus_bottleneck_id,
                                                      "failure_class": plan.failure_class, "detail": plan.detail[:160],
                                                      "halt": plan.pivot == "HALT"})
        self.record.notes.append(f"loop recovery rung {plan.rung}/{4}: {plan.pivot} ({signal.kind})")

    def _finalize(self) -> str:
        verdict = self.ctx.get("pending_verdict") or "STALLED_CIRCUIT_BREAKER"
        reason = self.ctx.get("terminal_reason", "")
        if self.record is not None and verdict in ("BUDGET_EXHAUSTED_CHECKPOINTED", "FATAL_INTEGRITY_HALT",
                                                   "FATAL_TOOLCHAIN_HALT") and self.reporter is not None:
            self.record.outcome = self.record.outcome or verdict
            self.record.notes.append(reason)
            self.reporter.on_cycle(self.record, self)
            self.record = None
            self.ctx["record"] = None
        with self.db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET terminal_verdict=? WHERE run_id=?", (verdict, self.run_id))
        self._persist(verdict)
        if self.reporter is not None:
            self.reporter.on_terminal(verdict, reason, self)
        self.db.checkpoint()
        return verdict
