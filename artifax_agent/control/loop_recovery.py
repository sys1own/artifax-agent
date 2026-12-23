"""Loop detection and multi-rung progress recovery (Layer 4, zero LLM, pure and deterministic).

The v1 stall breaker only fires after five consecutive zero-progress cycles and says nothing about WHY. A run can burn those
cycles repeating one failure class (an unbound pinned parameter), asking for an infeasibility proof nobody can supply, or
hammering one bottleneck whose missing inputs another open bottleneck would supply. This controller watches a bounded rolling
history of cycle outcomes and, the moment a non-progress pattern shows, steers the next cycle through an escalating ladder:

  rung 1  targeted diagnostic remediation  exact root failure + an explicit DO NOT REPEAT + the valid bound symbols
  rung 2  action / mode pivot              cooldown on a spurious TEST_GLOBAL_INFEASIBILITY; decompose a law whose projection
                                           keeps failing into a simpler intermediate component
  rung 3  bottleneck rotation              move to the next open bottleneck (its certified outputs often unblock the stuck one)
                                           and deprioritise the stalled one for ROTATION_CYCLES cycles
  rung 4  clean fail-closed escalation     STALLED_CIRCUIT_BREAKER with an accurate reason (physics stagnation vs
                                           schema/projection exhaustion), only when every rung and bottleneck is spent

It never edits the locked TaskSpec, never relaxes a gate, never fabricates progress and never calls a model: it only reorders
and annotates what the (unchanged) FSM, brief and gates already do. All state is plain JSON in the FSM context, so a resumed run
continues the same ladder. Progress is monotonic evidence only: a certified component committed, certified coverage / the
hypervolume improved, a bound or refutation certified, or a genuine 0x17 infeasibility certificate. A commit that advances
the locked dependency graph of an open metric (a new quantity on the way to it, or a partial-overlap law re-certified with
full coverage) is progress too: it restarts the ladder, and failures before it no longer count.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = ["LoopController", "LoopSignal", "RecoveryPlan", "HISTORY_CAP", "WINDOW", "ROTATION_CYCLES", "MAX_RUNG",
           "INFEASIBILITY_INTENT", "failure_class", "is_projection_failure", "halt_reason"]

HISTORY_CAP = 12
WINDOW = 6                 # the failure-class repeat window (cycles)
CLASS_REPEATS = 2          # the same failure class this many times inside the window is a loop
FIXATION_CYCLES = 2        # consecutive non-progress cycles on one bottleneck
ROTATION_CYCLES = 2        # cycles a rotated-away bottleneck stays deprioritised
MAX_RUNG = 4
INTERMEDIATE_COMMIT_CAP = 2
INFEASIBILITY_INTENT = "TEST_GLOBAL_INFEASIBILITY"

# outcomes that mean "the verifier-facing form never compiled / was never verified": a formulation loop, not physics
_PROJECTION_CLASSES = ("PROPOSAL_UNTRANSLATABLE", "RECONCILIATION_UNTRANSLATABLE", "FALSUM_INPUT_REJECTED",
                       "UPPER_BOUND_NOT_COMPOSABLE", "WIRING_UNRESOLVED", "BOUND_FORM_PREFLIGHT_REJECTED")


def failure_class(outcome: str) -> str:
    """The class of a non-progress outcome (the outcome code itself: REJECTED_L1_UNBOUND_PINNED_PARAMETER,
    PROPOSAL_UNTRANSLATABLE, FALSUM_INCONCLUSIVE_UNVERIFIED, INFEASIBILITY_NOT_PROVEN, FALSUM_CYCLE_TOKEN_CAP, ...)."""
    return "FALSUM_INCONCLUSIVE" if outcome == "FALSUM_INCONCLUSIVE_UNVERIFIED" else str(outcome or "NO_OUTCOME")


def is_projection_failure(cls: str) -> bool:
    return cls in _PROJECTION_CLASSES or cls.startswith(("REJECTED_L1_", "UNIQUENESS_FAILED:"))


def uniqueness_guidance(code: str) -> str:
    if code == "UNIQUENESS_FAILED:UNRESOLVED_PRIOR_RELATION":
        return ("The canonical law matches an archived model but its claim/domain relation is unproven. Do not rename or "
                "re-bound the same law. Reuse the certified output or prove a distinct downstream relation over an actual "
                "upstream input and its certified box.")
    return ("The claim did not pass Vault uniqueness. Reuse the certified law if applicable; otherwise certify a "
            "physically distinct relation or a justified refinement. Renaming symbols is not a repair.")


@dataclass(frozen=True)
class LoopSignal:
    kind: str                      # GATE_REJECTION | FAILURE_CLASS | BOTTLENECK_FIXATION | PING_PONG | SPURIOUS_INFEASIBILITY
    bottleneck_id: str
    failure_class: str
    cycles: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "bottleneck_id": self.bottleneck_id, "failure_class": self.failure_class,
                "cycles": list(self.cycles)}


@dataclass(frozen=True)
class RecoveryPlan:
    rung: int
    pivot: str                     # REMEDIATE | COOLDOWN_INFEASIBILITY | DECOMPOSE | ROTATE | HALT
    bottleneck_id: str             # the bottleneck the plan is about (the stalled one)
    focus_bottleneck_id: str | None   # rung 3: the bottleneck to work on instead
    failure_class: str
    detail: str                    # exact root failure (symbols, codes) of the last failing cycle
    banned_intents: tuple[str, ...] = ()
    signal: str = ""
    created_cycle: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"rung": self.rung, "pivot": self.pivot, "bottleneck_id": self.bottleneck_id,
                "focus_bottleneck_id": self.focus_bottleneck_id, "failure_class": self.failure_class,
                "detail": self.detail, "banned_intents": list(self.banned_intents), "signal": self.signal,
                "created_cycle": self.created_cycle}

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "RecoveryPlan":
        return RecoveryPlan(rung=int(d["rung"]), pivot=str(d["pivot"]), bottleneck_id=str(d["bottleneck_id"]),
                            focus_bottleneck_id=d.get("focus_bottleneck_id"), failure_class=str(d.get("failure_class") or ""),
                            detail=str(d.get("detail") or ""), banned_intents=tuple(d.get("banned_intents") or ()),
                            signal=str(d.get("signal") or ""), created_cycle=int(d.get("created_cycle") or 0))


def _since_advance(history: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The entries after the last commit that advanced the dependency graph (all of them when there is none)."""
    start = max((i + 1 for i, h in enumerate(history) if h.get("advancing")), default=0)
    return list(history[start:])


def halt_reason(history: Sequence[Mapping[str, Any]], rung_log: Sequence[Mapping[str, Any]]) -> str:
    """Accurate fail-closed reason: schema/projection exhaustion is not a physics dead end, and the text says which. A
    committed component is never listed as a failure."""
    stalled = [h for h in _since_advance(history) if not h.get("progress")]
    recent = [h for h in stalled if h.get("outcome") != "COMMITTED"][-WINDOW:]
    classes = [str(h.get("outcome") or "") for h in recent]
    n_proj = sum(1 for c in classes if is_projection_failure(c))
    ladder = f"{len(rung_log)} recovery step(s) applied"
    committed = sum(1 for h in stalled if h.get("outcome") == "COMMITTED")
    if stalled and committed > len(classes):
        other = f" ({', '.join(sorted(set(classes)))} also seen)" if classes else ""
        return (f"no open metric closed: {min(committed, WINDOW)} certified component(s) did not advance an open "
                f"bottleneck{other}; {ladder}")
    if classes and n_proj * 2 > len(classes):
        return (f"schema/projection exhaustion: {n_proj} of the last {len(classes)} non-progress cycles never produced a "
                f"verifier-compilable form ({', '.join(sorted(set(classes)))}); not a physics dead end; {ladder}")
    non_physics = set(_PROJECTION_CLASSES) | {"FALSUM_CYCLE_TOKEN_CAP", "CYCLE_TOKEN_CAP"}
    # a form the verifier refused as written never reached a physics verdict, however the cycle was labelled
    refused = [str(h.get("outcome") or "").startswith("FALSUM_INCONCLUSIVE")
               and "SIGNIFICANCE_UNCERTIFIED" in str(h.get("fp") or "") for h in recent]
    if classes and all(is_projection_failure(cls) or cls in non_physics or form for cls, form in zip(classes, refused)):
        return (f"verification/projection stall: none of the last {len(classes)} non-progress cycles reached a physics "
                f"verdict ({', '.join(sorted(set(classes)))}); not a physics dead end; {ladder}")
    return (f"physics stagnation: no certified progress across the open bottlenecks after {ladder} "
            f"({', '.join(sorted(set(classes))) or 'no outcome'})")


@dataclass
class LoopController:
    """Plain-JSON state machine over `ctx["loop"]`: construct it from the dict, call `record`, persist `state` back."""
    state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for k, v in (("history", []), ("cooldown", {}), ("deprioritized", {}), ("escalation", {}), ("applied", []),
                     ("plan", None), ("halt", None), ("consecutive_intermediate_commits", 0)):
            self.state.setdefault(k, v)

    # ------------------------------------------------------------------------------------------------ queries
    @property
    def history(self) -> list[dict[str, Any]]:
        return self.state["history"]

    @property
    def plan(self) -> RecoveryPlan | None:
        p = self.state.get("plan")
        return RecoveryPlan.from_dict(p) if p else None

    @property
    def halt(self) -> str | None:
        return self.state.get("halt")

    def infeasibility_allowed(self, *, has_constraints: bool, evidence: bool, graph_key: Sequence[Any]) -> tuple[bool, str]:
        """A TEST_GLOBAL_INFEASIBILITY detour needs hard constraints that could conflict, some evidence of conflict (an empty
        certified feasible set or a recorded refutation) and no active cooldown (the constraint graph must have materially
        changed since the last unproven attempt)."""
        if not has_constraints:
            return False, "the locked task has no hard constraint that could be infeasible"
        cd = self.state["cooldown"].get(INFEASIBILITY_INTENT)
        if cd is not None and list(cd.get("graph_key") or ()) == list(graph_key):
            return False, ("a deterministic proof just found no contradiction and no component or refutation has changed the "
                           "constraint graph since")
        if not evidence:
            return False, "no empty feasible set and no recorded refutation suggest a conflict yet"
        return True, ""

    def adjust(self, bns: Sequence[Any], *, cycle: int, infeasibility_ok: bool) -> list[Any]:
        """Re-order / re-label the ranked bottlenecks for this cycle. `bns` are Bottleneck dataclasses (frozen)."""
        from dataclasses import replace

        dep = {k: int(v) for k, v in self.state["deprioritized"].items() if int(v) >= cycle}
        self.state["deprioritized"] = {k: v for k, v in self.state["deprioritized"].items() if int(v) >= cycle}
        out = []
        for b in bns:
            if b.intent == INFEASIBILITY_INTENT and not infeasibility_ok:
                b = replace(b, intent="NEW_SUBSYSTEM_MODEL",
                            summary=b.summary + " (model the missing physics; an infeasibility test is on cooldown)")
            out.append(b)
        focus = self.rotation_focus(cycle)
        head = [b for b in out if focus and b.bottleneck_id == focus]
        rest = [b for b in out if b not in head]
        fresh = [b for b in rest if b.bottleneck_id not in dep]
        stalled = [b for b in rest if b.bottleneck_id in dep]
        return head + fresh + stalled

    def rotation_focus(self, cycle: int) -> str | None:
        rotation = self.state.get("rotation") or {}
        if cycle <= rotation.get("through", 0):
            return rotation.get("focus")
        if cycle == rotation.get("through", 0) + 1:
            return rotation.get("return_to")
        return None

    # ----------------------------------------------------------------------------------------------- recording
    def record(self, *, cycle: int, bottleneck_id: str | None, action: str, mode: str, outcome: str, detail: str,
               progress: bool, graph_key: Sequence[Any], open_bottlenecks: Sequence[str],
               has_constraints: bool = True, progress_delta: Mapping[str, Any] | None = None,
               target: str = "", intermediate: bool = False, failure_code: str = "",
               advancing: bool = False) -> tuple[LoopSignal | None, RecoveryPlan | None]:
        """Append one finished cycle and, when it shows a non-progress pattern, return the signal and the next recovery plan
        (also stored, so the next cycle's brief and ranking apply it). A progress cycle clears the escalation of its own
        bottleneck and any consumed plan."""
        bn = bottleneck_id or "-"
        delta = dict(progress_delta or {})
        top_level = any(k in delta for k in ("closed", "box_fraction", "feasible_fraction", "hypervolume"))
        advancing = advancing and outcome == "COMMITTED"
        count = int(self.state["consecutive_intermediate_commits"])
        if top_level or advancing:
            count = 0
        elif outcome == "COMMITTED" and intermediate:
            count = min(count + 1, INTERMEDIATE_COMMIT_CAP + 1)
        self.state["consecutive_intermediate_commits"] = count
        credited = outcome == "COMMITTED" and intermediate and (advancing or 0 < count <= INTERMEDIATE_COMMIT_CAP)
        cls = failure_code if failure_code.startswith("UNIQUENESS_FAILED:") else failure_class(outcome)
        rec = {"cycle": cycle, "bn": bn, "action": action or "NONE", "mode": mode or "NONE", "outcome": cls,
               "target": target, "fp": " ".join(str(detail or "").split())[:200],
               "progress": bool(progress or credited or advancing),
               "intermediate_progress": credited, "model_progress_delta": delta}
        if advancing:
            rec["advancing"] = True
        hist = self.state["history"]
        hist.append(rec)
        del hist[:-HISTORY_CAP]
        self.state["plan"] = None            # a plan steers exactly the cycle after the one that created it
        if advancing:
            for key in ("escalation", "deprioritized"):
                self.state[key] = {}
            self.state["applied"] = []
            self.state.pop("rotation", None)
            return None, None
        if progress:
            self.state["escalation"].pop(bn, None)
            self.state["deprioritized"].pop(bn, None)
            return None, None
        if credited:
            return None, None
        signal = self._detect(rec, bn)
        if signal is None:
            return None, None
        if signal.kind == "SPURIOUS_INFEASIBILITY":
            self.state["cooldown"][INFEASIBILITY_INTENT] = {"graph_key": list(graph_key), "cycle": cycle}
        esc = self.state["escalation"]
        esc[bn] = int(esc.get(bn, 0)) + 1
        tail = hist[-2:]
        if len(tail) == 2 and all(h["bn"] == bn and h["mode"] == "MODE_B_STRUCTURED" and not h["progress"]
                                  and is_projection_failure(h["outcome"]) for h in tail):
            esc[bn] = max(int(esc[bn]), 2)
        if signal.kind == "FAILURE_CLASS" and any(a.get("failure_class") == signal.failure_class
                                                  and int(a["cycle"]) > cycle - 2 * WINDOW for a in self.state["applied"]):
            esc[bn] = max(int(esc[bn]), 2)   # this class was already remediated (rung 1) and came back: never repeat rung 1
        plan = self._plan_for(signal, rec, int(esc[bn]), cycle=cycle, open_bottlenecks=open_bottlenecks,
                              has_constraints=has_constraints)
        if plan.rung >= MAX_RUNG:
            self.state["halt"] = halt_reason(hist, self.state["applied"] + [plan.to_dict()])
        self.state["applied"] = (self.state["applied"] + [{"cycle": cycle, "rung": plan.rung, "pivot": plan.pivot,
                                                           "bottleneck_id": bn, "failure_class": signal.failure_class}])[-HISTORY_CAP:]
        if plan.pivot == "ROTATE":
            self.state["deprioritized"][bn] = cycle + ROTATION_CYCLES
            self.state["rotation"] = {"focus": plan.focus_bottleneck_id, "return_to": bn, "through": cycle + ROTATION_CYCLES}
        self.state["plan"] = plan.to_dict()
        return signal, plan

    # ------------------------------------------------------------------------------------------------ internals
    def _detect(self, rec: Mapping[str, Any], bn: str) -> LoopSignal | None:
        hist = _since_advance(self.state["history"])
        cls = rec["outcome"]
        if cls == "INFEASIBILITY_NOT_PROVEN" or (rec["action"] == INFEASIBILITY_INTENT and cls.startswith("INFEASIBILITY")):
            return LoopSignal("SPURIOUS_INFEASIBILITY", bn, cls, (rec["cycle"],))
        last4 = hist[-4:]
        if (len(last4) == 4 and all(not h["progress"] for h in last4)
                and last4[0]["outcome"] == last4[2]["outcome"] and last4[1]["outcome"] == last4[3]["outcome"]
                and last4[0]["outcome"] != last4[1]["outcome"]):
            return LoopSignal("PING_PONG", bn, cls, tuple(h["cycle"] for h in last4))
        window = hist[-WINDOW:]
        same = [h for h in window if not h["progress"] and h["outcome"] == cls]
        if len(same) >= CLASS_REPEATS:
            return LoopSignal("FAILURE_CLASS", bn, cls, tuple(h["cycle"] for h in same))
        if cls.startswith(("REJECTED_L1_", "UNIQUENESS_FAILED:")):
            # a deterministic gate rejection names its exact offender: the very next cycle gets that diagnostic (rung 1)
            # instead of waiting for the failure to repeat
            return LoopSignal("GATE_REJECTION", bn, cls, (rec["cycle"],))
        tail = hist[-FIXATION_CYCLES:]
        if len(tail) == FIXATION_CYCLES and all(not h["progress"] and h["bn"] == bn for h in tail):
            return LoopSignal("BOTTLENECK_FIXATION", bn, cls, tuple(h["cycle"] for h in tail))
        return None

    def _plan_for(self, sig: LoopSignal, rec: Mapping[str, Any], esc: int, *, cycle: int,
                  open_bottlenecks: Sequence[str], has_constraints: bool) -> RecoveryPlan:
        common = dict(bottleneck_id=sig.bottleneck_id, failure_class=sig.failure_class, detail=str(rec["fp"]),
                      signal=sig.kind, created_cycle=cycle)
        if sig.kind == "SPURIOUS_INFEASIBILITY":
            return RecoveryPlan(rung=2, pivot="COOLDOWN_INFEASIBILITY", focus_bottleneck_id=None,
                                banned_intents=(INFEASIBILITY_INTENT,), **common)
        others = [b for b in open_bottlenecks if b != sig.bottleneck_id
                  and int(self.state["escalation"].get(b, 0)) < 3]
        others.sort(key=lambda b: int(self.state["deprioritized"].get(b, 0)) >= cycle + 1)
        rung = min(MAX_RUNG, esc)
        if rung >= 3:
            rung = 3 if others else MAX_RUNG
        if rung == 1:
            return RecoveryPlan(rung=1, pivot="REMEDIATE", focus_bottleneck_id=None, **common)
        if rung == 2:
            pivot = "DECOMPOSE" if is_projection_failure(sig.failure_class) or sig.failure_class.startswith("FALSUM_") \
                else "REMEDIATE"
            return RecoveryPlan(rung=2, pivot=pivot, focus_bottleneck_id=None,
                                banned_intents=(INFEASIBILITY_INTENT,), **common)
        if rung == 3:
            return RecoveryPlan(rung=3, pivot="ROTATE", focus_bottleneck_id=others[0],
                                banned_intents=(INFEASIBILITY_INTENT,), **common)
        return RecoveryPlan(rung=MAX_RUNG, pivot="HALT", focus_bottleneck_id=None, **common)

    # ------------------------------------------------------------------------------------------------ rendering
    @staticmethod
    def render(plan: RecoveryPlan, *, bound_symbols: Mapping[str, Sequence[str]]) -> str:
        """The concise RECOVERY DIRECTIVE block for Block C of the next brief (the cap is applied by `build_brief`)."""
        sy = bound_symbols
        valid = ("Valid bound symbols - locked constants: " + (", ".join(sy.get("constants") or ()) or "(none)")
                 + "; design variables: " + (", ".join(sy.get("design_variables") or ()) or "(none)")
                 + "; certified upstream outputs: " + (", ".join(list(sy.get("outputs") or ())[:10]) or "(none)") + ".")
        head = f"RECOVERY DIRECTIVE (rung {plan.rung}/{MAX_RUNG}, {plan.signal.lower()}) on {plan.bottleneck_id}:"
        why = (f"cycle {plan.created_cycle} ended {plan.failure_class}" + (f" [{plan.detail}]" if plan.detail else "") + ".")
        if plan.pivot == "COOLDOWN_INFEASIBILITY":
            body = ("TEST_GLOBAL_INFEASIBILITY is on cooldown: the deterministic prover found no contradiction. DO NOT choose "
                    "it again until a new component or refutation changes the constraint graph. Make constructive progress "
                    "now: certify one new law that produces a missing quantity of the top bottleneck "
                    "(NEW_SUBSYSTEM_MODEL).")
        elif plan.pivot == "REMEDIATE":
            if plan.failure_class in ("FALSUM_CYCLE_TOKEN_CAP", "CYCLE_TOKEN_CAP"):
                body = ("The prose (Mode A) route hit its token cap and is on cooldown for this bottleneck — DO NOT choose "
                        "MODE_A_NL; use MODE_B_STRUCTURED (zero verifier tokens) with every denominator written as a "
                        "sum/product of strictly positive terms (factor A(x) - B(x)). " + valid)
            else:
                body = ("DO NOT REPEAT the failing pattern named above. Fix exactly that root cause: every dimensional fixed "
                        "parameter must be a locked constant (exact name and value) or a design variable, otherwise declare it a "
                        "searched input wired from a certified upstream output, or write a dimensionless number as a literal. "
                        + valid)
        elif plan.pivot == "DECOMPOSE":
            if plan.failure_class in ("FALSUM_CYCLE_TOKEN_CAP", "CYCLE_TOKEN_CAP"):
                body = ("The prose (Mode A) route hit its token cap and is on cooldown for this bottleneck — DO NOT choose "
                        "MODE_A_NL. DECOMPOSE the target law into atomic closed-form pieces: certify ONE simpler intermediate quantity "
                        "(one geometric/physical relation) as its own small Layer-0 component in MODE_B_STRUCTURED first, then "
                        "compose the objective/constraint from that certified output in the next Layer-1 component. Every "
                        "newly decomposed component must attempt zero-token Mode B first; never reuse the prose route by "
                        "stickiness. Write every denominator as a sum/product of strictly positive terms. " + valid)
            else:
                body = ("The same formulation keeps failing: DO NOT re-submit it. Decompose the law into atomic closed-form "
                        "pieces: certify ONE simpler intermediate geometric/physical quantity (fewer than 8 symbols, one "
                        "physical relation, a different closed-form) as its own Layer-0 component first, then compose the "
                        "target from its certified output in the next Layer-1 component. The new component MUST attempt "
                        "zero-token MODE_B_STRUCTURED first; Mode A is never sticky across cycles. " + valid)
        elif plan.pivot == "ROTATE":
            body = (f"{plan.bottleneck_id} is stalled; work on {plan.focus_bottleneck_id} this cycle (its certified output "
                    f"may supply the ports {plan.bottleneck_id} needs). {plan.bottleneck_id} returns afterwards. " + valid)
        else:
            body = "All recovery rungs are spent."
        if plan.failure_class.startswith("UNIQUENESS_FAILED:"):
            body = uniqueness_guidance(plan.failure_class) + " " + (valid if plan.pivot == "REMEDIATE" else body)
        return "\n".join([head, why, body])
