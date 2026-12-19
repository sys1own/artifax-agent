"""Problem-space map controller (Layer 4, zero LLM, pure): promotion, contraction, filtering, gain and termination predicate.

`ProblemSpace` wraps the persisted dict `ctx["problem_space"]` (a `ProblemSpaceMap`). Every status change is monotone within a run
(`epoch += 1`) except one explicit, evidence-driven re-open: a `CERTIFIED_LAWS` limit whose contributing components are later
superseded returns to `PARTIALLY_BOUNDED` (the superseded proof is kept as historical context), so a fidelity upgrade can never
leave a stale limit standing. `TASKSPEC_ONLY` / 0x17 limits stay absorbing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..schemas.problem_space import (
    BottleneckState, BottleneckStatus, FailureKind, GainKind, LimitProvenance, MechanismLimit, ProblemSpaceMap, RefutedRegion,
    Stage, StructuredFailureHint,
)
from .bottleneck import Bottleneck
from .diagnostics import truncate_words

__all__ = ["ProblemSpace", "GainReport", "BLOCK_PENALTY", "ESCALATE_MECHANISM_LIMITS", "ESCALATE_REGIONS", "TERMINAL_STATUSES"]

BLOCK_PENALTY = 15.0
ESCALATE_MECHANISM_LIMITS = 2
ESCALATE_REGIONS = 3
BLOCK_REPEATS = 2                    # the second identical MECHANICAL fingerprint blocks the formulation
TERMINAL_STATUSES = (BottleneckStatus.RESOLVED, BottleneckStatus.PHYSICAL_LIMIT_CERTIFIED)
_B = BottleneckStatus


@dataclass(frozen=True)
class GainReport:
    kind: GainKind
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "detail": self.detail}


def _same_family_region(regions: Sequence[RefutedRegion], new: RefutedRegion) -> bool:
    """A repeated refutation: the same claim family with a witness inside (or equal to) an earlier region of that family."""
    for r in regions:
        if r.claim_family != new.claim_family:
            continue
        if r.entry_blake3 == new.entry_blake3:
            return True
        if new.witness and r.witness and new.witness == r.witness:
            return True
        if r.whole_box and new.whole_box:
            return True
    return False


class ProblemSpace:
    def __init__(self, ctx: dict[str, Any], task_lock_blake3: str) -> None:
        self.ctx = ctx
        raw = ctx.get("problem_space")
        if raw:
            self.map = ProblemSpaceMap.model_validate(raw)
        else:
            self.map = ProblemSpaceMap(task_lock_blake3=task_lock_blake3)

    # ------------------------------------------------------------------------------------------------ persistence
    def save(self) -> None:
        self.ctx["problem_space"] = self.map.model_dump(mode="json")

    @property
    def epoch(self) -> int:
        return self.map.epoch

    def state(self, bid: str) -> BottleneckState | None:
        return self.map.bottlenecks.get(bid)

    def _put(self, st: BottleneckState, *, bump: bool = False) -> None:
        bn = dict(self.map.bottlenecks)
        bn[st.bottleneck_id] = st
        self.map = self.map.model_copy(update={"bottlenecks": bn, "epoch": self.map.epoch + (1 if bump else 0)})

    def _set_status(self, st: BottleneckState, status: BottleneckStatus, **kw: Any) -> BottleneckState:
        new = st.model_copy(update={"status": status, **kw})
        self._put(new, bump=status != st.status)
        return new

    # ---------------------------------------------------------------------------------------------------- sync
    @staticmethod
    def _objective_of(b: Bottleneck) -> str:
        return str(b.detail.get("objective_id") or "")

    def sync(self, raw_ranked: Sequence[Bottleneck], cycle: int) -> None:
        """Register every live bottleneck; one that left the ranking (closed by a commit, or no longer needed) becomes RESOLVED."""
        live = {b.bottleneck_id: b for b in raw_ranked}
        for bid, b in live.items():
            st = self.state(bid)
            if st is None:
                self._put(BottleneckState(bottleneck_id=bid, intent=b.intent, objective_id=self._objective_of(b),
                                          first_cycle=cycle, last_cycle=cycle), bump=True)
            else:
                updates: dict[str, Any] = {"last_cycle": cycle, "intent": b.intent or st.intent}
                if not st.objective_id:
                    updates["objective_id"] = self._objective_of(b)
                if st.status == _B.RESOLVED and st.resolved_by is None:   # a closed bottleneck that re-appears is open again
                    updates["status"] = _B.OPEN
                self._put(st.model_copy(update=updates), bump="status" in updates)
        for bid, st in list(self.map.bottlenecks.items()):
            if bid not in live and st.status not in TERMINAL_STATUSES:
                self._set_status(st, _B.RESOLVED, last_cycle=cycle)

    # ------------------------------------------------------------------------------------------------- filtering
    def filter_ranked(self, ranked: Sequence[Bottleneck]) -> list[Bottleneck]:
        """Pure: drop limit/resolved ids; BLOCKED_FORMULATION keeps its place at `score - 15` with the blocking hint named;
        PARTIALLY_BOUNDED gains `detail["refuted_regions"]` / `detail["mechanism_limits"]`."""
        out: list[Bottleneck] = []
        for b in ranked:
            st = self.state(b.bottleneck_id)
            if st is None or st.status == _B.OPEN:
                out.append(b)
                continue
            if st.status in TERMINAL_STATUSES:
                continue
            detail = dict(b.detail)
            summary, score = b.summary, b.score
            if st.status == _B.BLOCKED_FORMULATION:
                score -= BLOCK_PENALTY
                hint = next((h for h in reversed(st.hints) if h.family == "MECHANICAL"), None)
                summary += f" [BLOCKED_FORMULATION x{max(st.friction.values(), default=0)}" + (f": {truncate_words(hint.directive, 90)}]" if hint else "]")
            if st.refuted_regions:
                detail["refuted_regions"] = [{"cycle": r.cycle_id, "witness": r.witness, "whole_box": r.whole_box,
                                              "law_range": r.law_range} for r in st.refuted_regions[-3:]]
            if st.mechanism_limits:
                detail["mechanism_limits"] = [m.claim_family[:12] for m in st.mechanism_limits[-3:]]
            out.append(Bottleneck(b.bottleneck_id, b.tier, score, b.intent, summary, detail))
        return sorted(out, key=lambda x: (-x.score, x.bottleneck_id))

    # --------------------------------------------------------------------------------------------------- hints
    def apply_hint(self, hint: StructuredFailureHint, *, cycle_id: int) -> str:
        """Fold one hint into its bottleneck; returns the transition actually applied (`NONE` when it only recorded)."""
        st = self.state(hint.bottleneck_id)
        if st is None:
            st = BottleneckState(bottleneck_id=hint.bottleneck_id, first_cycle=cycle_id, last_cycle=cycle_id)
        applied = "NONE"
        hints = (*st.hints, hint)[-8:]
        fric = dict(st.friction)
        upd: dict[str, Any] = {"attempts": st.attempts + 1, "last_cycle": cycle_id, "hints": hints,
                               "best_stage": max(st.best_stage, int(hint.stage))}
        status = st.status
        if hint.family == "MECHANICAL":
            fp = f"{hint.kind.value}|{hint.code}|{','.join(hint.offenders[:2])}"
            fric[fp] = fric.get(fp, 0) + 1
            upd["friction"] = fric
            if hint.transition == "TO_BLOCKED_FORMULATION" and fric[fp] >= BLOCK_REPEATS and status in (_B.OPEN, _B.PARTIALLY_BOUNDED):
                status, applied = _B.BLOCKED_FORMULATION, "TO_BLOCKED_FORMULATION"
        elif hint.transition == "TO_PARTIALLY_BOUNDED" and status in (_B.OPEN, _B.BLOCKED_FORMULATION):
            status, applied = _B.PARTIALLY_BOUNDED, "TO_PARTIALLY_BOUNDED"
        new = st.model_copy(update=upd)
        self._put(new)
        if status != st.status:
            self._set_status(new, status)
        return applied

    def note_progress_past_friction(self, bid: str, stage: Stage, *, cycle_id: int) -> bool:
        """True (FORMULATION_FAULT_REMOVED) when a bottleneck that carried MECHANICAL friction now reached a strictly deeper stage;
        a blocked formulation is cleared."""
        st = self.state(bid)
        if st is None or not st.friction:
            return False
        deeper = int(stage) > st.best_stage
        if not deeper:
            return False
        new = st.model_copy(update={"best_stage": int(stage), "friction": {}, "last_cycle": cycle_id})
        self._put(new)
        if st.status == _B.BLOCKED_FORMULATION:
            self._set_status(new, _B.OPEN)
        return True

    def record_region(self, bid: str, region: RefutedRegion, *, mechanism: MechanismLimit | None = None) -> bool:
        """Record a refuted region. True when it narrows the problem (not a repeat of a known region of the same family)."""
        st = self.state(bid) or BottleneckState(bottleneck_id=bid)
        if st.status in TERMINAL_STATUSES:
            return False
        fresh = not _same_family_region(st.refuted_regions, region)
        regions = (*st.refuted_regions, region)[-6:] if fresh else st.refuted_regions
        limits = st.mechanism_limits
        if mechanism is not None and fresh:
            limits = (*limits, mechanism)[-6:]
        new = st.model_copy(update={"refuted_regions": regions, "mechanism_limits": limits,
                                    "best_stage": max(st.best_stage, int(Stage.FALSUM_VERDICT))})
        self._put(new)
        if st.status in (_B.OPEN, _B.BLOCKED_FORMULATION):
            self._set_status(new, _B.PARTIALLY_BOUNDED)
        return fresh

    # ------------------------------------------------------------------------------------------------ promotion
    def promote(self, bid: str, limit: LimitProvenance, *, cycle_id: int, dependants: Iterable[str] = ()) -> bool:
        """Promote `bid` to PHYSICAL_LIMIT_CERTIFIED with its provenance and resolve its dependants. Refused for a legacy-rebuilt
        state (no recorded proof mode) and for a state that is already terminal."""
        st = self.state(bid) or BottleneckState(bottleneck_id=bid, first_cycle=cycle_id)
        if st.evidence_quality != "FULL" or st.status == _B.PHYSICAL_LIMIT_CERTIFIED:
            return False
        new = self._set_status(st.model_copy(update={"last_cycle": cycle_id}), _B.PHYSICAL_LIMIT_CERTIFIED, limit=limit)
        for d in dependants:
            dst = self.state(d)
            if dst is not None and dst.status not in TERMINAL_STATUSES and d != bid:
                self._set_status(dst, _B.RESOLVED, resolved_by=bid, last_cycle=cycle_id)
        self.log_gain(GainReport(GainKind.LIMIT_CERTIFIED, f"{new.bottleneck_id}"), cycle_id)
        return True

    def on_supersession(self, superseded_ids: Iterable[str], *, cycle_id: int) -> list[str]:
        """Refinement 3: re-open every CERTIFIED_LAWS limit whose proof used a superseded component. Returns the re-opened ids."""
        gone = {str(x) for x in superseded_ids}
        reopened: list[str] = []
        if not gone:
            return reopened
        for bid, st in list(self.map.bottlenecks.items()):
            lim = st.limit
            if st.status != _B.PHYSICAL_LIMIT_CERTIFIED or lim is None or lim.scope != "CERTIFIED_LAWS":
                continue
            if lim.kind == "INFEASIBILITY_0X17" or not (set(lim.component_ids) & gone):
                continue
            self._set_status(st, _B.PARTIALLY_BOUNDED, limit=None, superseded_limits=(*st.superseded_limits, lim)[-4:],
                             last_cycle=cycle_id, probe_attempts={})
            reopened.append(bid)
            for did, dst in list(self.map.bottlenecks.items()):   # dependants this limit resolved are open again
                if dst.resolved_by == bid and dst.status == _B.RESOLVED:
                    self._set_status(dst, _B.OPEN, resolved_by=None, last_cycle=cycle_id)
        return reopened

    # ---------------------------------------------------------------------------------------------- B6 bookkeeping
    def b6_attempted(self, objective_id: str, model_blake3: str) -> bool:
        st = self.state(f"B6:{objective_id}")
        return bool(st and st.probe_attempts.get(model_blake3))

    def record_probe(self, bid: str, key: str, verdict: str) -> None:
        st = self.state(bid) or BottleneckState(bottleneck_id=bid)
        self._put(st.model_copy(update={"probe_attempts": {**st.probe_attempts, key: verdict}}))

    def is_terminal(self, bid: str) -> bool:
        st = self.state(bid)
        return st is not None and st.status in TERMINAL_STATUSES

    def escalation_evidence(self, objective_id: str) -> bool:
        """>= 2 mechanism limits or >= 3 refuted regions on any bottleneck of the objective (decision D9)."""
        for st in self.map.bottlenecks.values():
            if st.objective_id == objective_id or st.bottleneck_id.endswith(":" + objective_id):
                if len(st.mechanism_limits) >= ESCALATE_MECHANISM_LIMITS or len(st.refuted_regions) >= ESCALATE_REGIONS:
                    return True
        return False

    # ------------------------------------------------------------------------------------------------------ gain
    def log_gain(self, report: GainReport, cycle_id: int) -> None:
        log = (*self.map.gain_log, {"cycle": cycle_id, **report.to_dict()})[-24:]
        self.map = self.map.model_copy(update={"gain_log": log})

    def potential(self) -> tuple[int, int, int]:
        """(epoch, #refuted regions, sum of best stages): strictly increases on every cycle with a non-NONE gain."""
        regions = sum(len(s.refuted_regions) for s in self.map.bottlenecks.values())
        stages = sum(s.best_stage for s in self.map.bottlenecks.values())
        return self.map.epoch, regions, stages

    def score_cycle(self, *, delta: Mapping[str, Any], new_region: bool, fault_removed: bool, limit_certified: bool,
                    contracted: bool, cycle_id: int) -> GainReport:
        """One gain measure for the circuit breaker AND the loop controller (first applicable kind wins; a repeat is NONE)."""
        if delta:
            rep = GainReport(GainKind.CAPABILITY_EXPANDED, ",".join(sorted(delta)))
        elif limit_certified:
            rep = GainReport(GainKind.LIMIT_CERTIFIED)
        elif new_region:
            rep = GainReport(GainKind.REGION_NARROWED)
        elif fault_removed:
            rep = GainReport(GainKind.FORMULATION_FAULT_REMOVED)
        elif contracted:
            rep = GainReport(GainKind.FRONTIER_CONTRACTED)
        else:
            rep = GainReport(GainKind.NONE)
        self.log_gain(rep, cycle_id)
        return rep

    # ------------------------------------------------------------------------------------------------ counts
    def counts(self) -> dict[str, int]:
        c = {s.value: 0 for s in BottleneckStatus}
        for st in self.map.bottlenecks.values():
            c[st.status.value] += 1
        return c

    def limits(self) -> list[BottleneckState]:
        return [s for s in self.map.bottlenecks.values() if s.status == _B.PHYSICAL_LIMIT_CERTIFIED and s.limit is not None]

    def limits_certified(self) -> int:
        return len(self.limits())

    def frontier_open(self, live_ranked: Sequence[Bottleneck]) -> int:
        return len(live_ranked)

    def frontier_exhausted(self, live_ranked: Sequence[Bottleneck]) -> tuple[bool, str]:
        """Refinement 2: every mapped bottleneck is RESOLVED / PHYSICAL_LIMIT_CERTIFIED, the LIVE filtered ranking is empty and at
        least one limit is certified (the closure/front/contradiction/coverage conditions are checked by `evaluate_termination`)."""
        if live_ranked or not self.map.bottlenecks:
            return False, ""
        if any(s.status not in TERMINAL_STATUSES for s in self.map.bottlenecks.values()):
            return False, ""
        lim = self.limits()
        if not lim:
            return False, ""
        resolved = sum(1 for s in self.map.bottlenecks.values() if s.status == _B.RESOLVED)
        parts = [f"{s.bottleneck_id}: {s.limit.kind}, {s.limit.proof_mode or 'n/a'}, run "
                 f"{(s.limit.vault_run_id or s.limit.certificate_blake3 or '')[:12]}" for s in lim if s.limit]
        return True, f"{resolved} bottlenecks resolved, {len(lim)} proven physical limits: " + "; ".join(parts)

    # ---------------------------------------------------------------------------------------------------- legacy
    @classmethod
    def rebuild(cls, ctx: dict[str, Any], task_lock_blake3: str, *, refutations: Sequence[Any] = (),
                bottleneck_ids_by_cycle: Mapping[int, str] = ()) -> "ProblemSpace":
        """Lazy map for a workspace written before the map existed: one PARTIALLY_BOUNDED state per refuted bottleneck, marked
        LEGACY_NO_PROOF_MODE so it can never be promoted to a limit (the proof mode was not recorded)."""
        ps = cls(ctx, task_lock_blake3)
        by_cycle = dict(bottleneck_ids_by_cycle or {})
        for e in refutations:
            bid = by_cycle.get(int(e.cycle_id))
            if not bid:
                continue
            region = RefutedRegion(entry_blake3=e.entry_blake3, cycle_id=int(e.cycle_id), claim_family=str(e.claim_family),
                                   witness=dict(e.witness) if e.witness else None, proof_mode=None,
                                   box={k: (float(v[0]), float(v[1])) for k, v in (e.domain_box or {}).items()})
            st = ps.state(bid) or BottleneckState(bottleneck_id=bid, first_cycle=int(e.cycle_id), last_cycle=int(e.cycle_id),
                                                   status=_B.PARTIALLY_BOUNDED, evidence_quality="LEGACY_NO_PROOF_MODE")
            if not _same_family_region(st.refuted_regions, region):
                st = st.model_copy(update={"refuted_regions": (*st.refuted_regions, region)[-6:]})
            ps._put(st)
        ps.save()
        return ps

    # --------------------------------------------------------------------------------------------------- Block P
    def render_block_p(self, ranked: Sequence[Bottleneck], *, max_chars: int = 3000, memory: Sequence[str] = (),
                       recovery: str = "") -> str:
        """Block P: the deterministic map and the active hints, as a prioritised line list whose whole lines are dropped
        lowest-priority-first (never cut mid-line)."""
        c = self.counts()
        head = ("# P. Problem-space map (deterministic; obey it)\n"
                f"Frontier: {c['OPEN']} OPEN, {c['BLOCKED_FORMULATION']} BLOCKED_FORMULATION, {c['PARTIALLY_BOUNDED']} PARTIALLY_BOUNDED"
                f" | resolved: {c['RESOLVED']} | certified limits: {c['PHYSICAL_LIMIT_CERTIFIED']}")
        lines: list[tuple[int, str]] = []
        top = ranked[0] if ranked else None
        if top is not None:
            st = self.state(top.bottleneck_id)
            lines.append((1, f"NEXT MOVE: {top.bottleneck_id}" + (f"  ({st.status.value}, attempts {st.attempts}, deepest stage "
                                                                f"{Stage(st.best_stage).name})" if st else "")))
            if st is not None:
                for h in reversed(st.hints[-3:]):
                    tag = "REFUTED" if h.family == "PHYSICS" else "FRICTION"
                    lines.append((2, f"  {tag} c{h.cycle_id} ({h.kind.value}, {h.code}): {h.directive}"))
        for s in self.limits():
            lim = s.limit
            if lim is None:
                continue
            tgt = f"target {lim.target:g} " if lim.target is not None else ""
            lines.append((3, f"LIMIT (certified, closed): {s.bottleneck_id}  {tgt}unattainable under the certified laws "
                             f"({lim.proof_mode or lim.kind}, run {(lim.vault_run_id or lim.certificate_blake3 or '')[:12]}); do not re-attack it"))
        for s in self.map.bottlenecks.values():
            if s.status == _B.BLOCKED_FORMULATION and (top is None or s.bottleneck_id != top.bottleneck_id):
                h = next((x for x in reversed(s.hints) if x.family == "MECHANICAL"), None)
                lines.append((4, f"BLOCKED_FORMULATION: {s.bottleneck_id} x{max(s.friction.values(), default=0)}"
                                 + (f"  {h.code}: {truncate_words(h.directive, 120)}" if h else "")))
        fam = []
        for s in self.map.bottlenecks.values():
            fam += [r.claim_family[:10] for r in s.refuted_regions]
        if fam:
            lines.append((5, "FORBIDDEN: claim families refuted on this box: " + ", ".join(dict.fromkeys(fam[-6:]))))
        if recovery:
            lines.append((2, recovery.strip()))
        for m in list(memory)[-4:]:
            lines.append((6, "RECENT: " + truncate_words(m, 200)))
        kept = list(lines)
        def total() -> int:
            return len(head) + sum(len(t) + 1 for _, t in kept)
        while kept and total() > max_chars:
            worst = max(p for p, _ in kept)
            for i in range(len(kept) - 1, -1, -1):
                if kept[i][0] == worst:
                    del kept[i]
                    break
        return "\n".join([head, *[t for _, t in kept]])
