"""Fixed-token Stateless Cycle Brief (Layer 4, zero LLM).

Every outer reasoning call receives a freshly compiled single-turn brief; together with the system prompt it stays within
6,000 input tokens, so the context on cycle 80 matches cycle 5. Block A (the locked TaskSpec spine) is pinned: every bound,
value, unit, objective, constraint and equation is rendered exactly and never truncated or summarized. Blocks B-E are
rebuilt from state and truncated line-wise to their caps (nominal / floor):

  A  Immutable pinned spine         1,200 / -     objectives, hard constraints, regime, constants, design box, vocabulary
  B  Active SystemModelIR state     1,000 / 500   certified outputs, components (tier, ports, units, boxes), top-5 Pareto
  C  Quantitative bottleneck card     750 / 400   ranked bottlenecks, L3 diagnostics, recovery, recent rejections (<=400)
  P  Problem-space map              1,000 / 300   certified limits, refuted regions, next move
  D  Relevant refutation ledger       650 / 250   refuted claims, counterexample coordinates, MUS predicates
  E  Cycle directive                1,150 / 900   phase cue and what to decide (prose only; no JSON schema is shown here)

A large locked spine borrows headroom from B-E (P first, E last) up to BLOCK_A_HARD_CAP; beyond that the brief fails closed.

v1.2 (audit v1 P1-1): the v1 directive (~770 tokens) exceeded its 400-token block cap and the line-wise truncation dropped
it ENTIRELY, so the reasoning tier never saw the directive, the exclusion cards or the prior-failure notes. Block E now has a
cap that fits the directive, an over-long single line is cut at a character boundary instead of dropped, and Block C
carries a bounded structured memory of the last rejections (error code + offending symbol) so a proposal that was refused
for a deterministic reason is not repeated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..consistency.gate_l2_domain import certified_output_ranges
from ..governance.refutation_ledger import RefutationEntry
from ..schemas.errors import ConfigError
from ..schemas.system_ir import SlotRole, SystemModelIR
from ..schemas.task_spec import TaskSpec
from ..sim.lowering import INTRINSICS
from .bottleneck import Bottleneck
from .sound_bounds import outward

__all__ = ["CycleBrief", "build_brief", "block_a", "estimate_tokens", "BLOCK_CAPS", "BLOCK_FLOORS", "BLOCK_A_HARD_CAP",
           "MAX_BRIEF_TOKENS", "PROMPT_OVERHEAD_TOKENS", "RECOVERY_CAP"]

#: nominal block sizes; Block P is the deterministic problem-space map
BLOCK_CAPS = {"A": 1200, "B": 1000, "C": 750, "P": 1000, "D": 650, "E": 1150}
#: what each flexible block keeps however large the pinned spine is; listed in the order they give up headroom
BLOCK_FLOORS = {"P": 300, "D": 250, "B": 500, "C": 400, "E": 900}
#: the most a locked spine may take, however much the flexible blocks could still give
BLOCK_A_HARD_CAP = 2800
#: the reasoning system prompt, message framing and the compact-retry suffix, all sent on top of the brief
PROMPT_OVERHEAD_TOKENS = 360
REJECTION_CAP = 400
MAX_BRIEF_TOKENS = 6000
RECOVERY_CAP = 350


def estimate_tokens(text: str) -> int:
    """Conservative (chars / 3) like Falsum's reservation estimate: over-estimating is safe."""
    return len(text) // 3 + 1


def _fit(text: str, cap: int) -> str:
    if estimate_tokens(text) <= cap:
        return text
    marker = "[... truncated to the block cap]"
    lines, out = text.splitlines(), []
    for line in lines:
        if estimate_tokens("\n".join(out + [line, marker])) > cap:
            room = (cap - 2) * 3 - len("\n".join(out + [marker])) - 2  # chars still free for a partial line
            if room > 60:  # never drop a whole over-long line (the directive): cut it instead
                out.append(line[:room].rstrip())
            break
        out.append(line)
    return "\n".join(out + [marker])


@dataclass(frozen=True)
class CycleBrief:
    blocks: dict[str, str]

    @property
    def text(self) -> str:
        return "\n\n".join(self.blocks[k] for k in "ABCPDE" if self.blocks.get(k))

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text)


def _num(value: float) -> str:
    """A locked number exactly: the short form when it reads back to the same float, else every digit."""
    short = f"{value:.10g}"
    return short if float(short) == float(value) else repr(float(value))


def _same(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _regime(text: str, compact: bool) -> str:
    """The regime prose; when the spine is over its nominal size, only its first sentence and the sentences that carry a
    number or a relation (nothing quantitative is ever dropped)."""
    if not compact:
        return text
    sentences = re.split(r"(?<=[.;!?])\s+", text.strip())
    return " ".join(x for i, x in enumerate(sentences) if i == 0 or re.search(r"[0-9<>=\u2264\u2265\u2248]", x))


def block_a(task: TaskSpec, *, compact_regime: bool = False) -> str:
    equations = getattr(task, "governing_equations", ()) or ()
    printed = {(_same(eq.lhs_expr), _same(eq.rhs_expr)) for eq in equations}

    def definition(port: str, expr: str | None) -> str:
        """The metric's formula, unless the very same one is already printed (as a locked equation or on an earlier item)."""
        if not expr or (_same(port), _same(expr)) in printed:
            return ""
        printed.add((_same(port), _same(expr)))
        return f" := {expr}"

    lines = ["# A. Pinned locked specification (verbatim, never summarized)",
             f"Task: {task.task_id}. Regime: {_regime(task.physical_regime, compact_regime)}.",
             "Required subsystems: " + ", ".join(task.required_subsystems)]
    lines.append("Design variables: " + "; ".join(f"{d.name} in [{_num(d.lo)}, {_num(d.hi)}] {d.unit_expr}"
                                                   for d in task.design_variables))
    if equations:
        lines.append("Locked governing equalities (MUST be satisfied identically, e.g. via FIXED_POINT_STABILITY): "
                     + "; ".join(f"{eq.equation_id}: {eq.lhs_expr} = {eq.rhs_expr} [{eq.unit_expr}]" for eq in equations))
    lines.append("Objectives: " + "; ".join(
        f"{o.objective_id}: {o.direction} {o.metric_port} [{o.unit_expr}]" + definition(o.metric_port, o.definition_expr)
        + (f", target {_num(o.target_value)}" if o.target_value is not None else "") for o in task.objectives))
    if task.constraints:
        items = []
        for k in task.constraints:
            d = definition(k.metric_port, k.definition_expr)
            rhs = k.rhs_expr if k.rhs_expr is not None else _num(k.threshold)
            items.append(f"{k.constraint_id}: {k.metric_port}" + (f" ({d.strip()})" if d else "")
                         + f" {k.comparator} {rhs} {k.unit_expr}")
        lines.append("Hard constraints: " + "; ".join(items))
    if task.global_constants:
        lines.append("Locked constants: " + "; ".join(f"{n} = {_num(v[0])} {v[1]}"
                                                      for n, v in sorted(task.global_constants.items())))
    for law in task.conservation_laws:
        lines.append(f"Conservation law {law.law_id} ({law.kind}): in {list(law.inlet_ports)} out "
                     f"{list(law.outlet_ports)}")
    lines.append("Verifier function vocabulary: " + ", ".join(sorted(INTRINSICS)) + "; operators + - * / ^.")
    return "\n".join(lines)


def _flexible_caps(a_tokens: int, sizes: Mapping[str, int]) -> dict[str, int]:
    """Caps for B-E given the pinned spine: nominal while the brief fits, else taken back in BLOCK_FLOORS order."""
    caps = {k: BLOCK_CAPS[k] for k in BLOCK_FLOORS}
    used = {k: min(sizes.get(k, 0), caps[k]) for k in caps}
    excess = a_tokens + sum(used.values()) + len(caps) - (MAX_BRIEF_TOKENS - PROMPT_OVERHEAD_TOKENS)
    for k in BLOCK_FLOORS:
        if excess <= 0:
            break
        cut = min(excess, max(0, used[k] - BLOCK_FLOORS[k]))
        if cut:
            caps[k] = used[k] - cut
            excess -= cut
    return caps


REUSE_HEAD = "Reusable certified outputs"


def block_b(ir: SystemModelIR | None, front: Sequence[Mapping[str, Any]]) -> str:
    lines = ["# B. Active certified system model"]
    if ir is None or not ir.components:
        return "\n".join(lines + ["(no certified components yet)"])
    lines.append(f"Snapshot {ir.snapshot_seq}, digest {ir.model_blake3[:16]}.")
    for c in ir.components:
        ports = []
        for p in c.ports:
            if p.role in (SlotRole.INPUT_PORT, SlotRole.OUTPUT_PORT):
                box = f" [{p.domain_lo:.6g}, {p.domain_hi:.6g}]" if p.domain_lo is not None and p.domain_hi is not None else ""
                ports.append(f"{'in' if p.role == SlotRole.INPUT_PORT else 'out'} {p.name} {p.unit_expr}{box}")
        lines.append(f"- {c.component_id} ({c.subsystem_tag}, tier {int(c.fidelity_tier)}, {c.program_kind.value}): "
                     + "; ".join(ports))
    reuse: list[str] = []
    ranges = certified_output_ranges(ir)
    for c in ir.components:
        for p in c.ports:
            if p.role == SlotRole.OUTPUT_PORT:
                if p.domain_lo is not None and p.domain_hi is not None:
                    box = f" [{p.domain_lo:.6g}, {p.domain_hi:.6g}]"
                elif p.name in ranges and ranges[p.name][3] == c.component_id:
                    box = (f" reachable range [{outward(ranges[p.name][0], upper=False, digits=6)}, "
                           f"{outward(ranges[p.name][1], upper=True, digits=6)}]")
                else:
                    box = ""
                reuse.append(f"{p.name} {p.unit_expr}{box} (from {c.component_id})")
    if reuse:
        lines.append(REUSE_HEAD + ": take these as INPUT ports of the next law, by exact name, unit and box, and "
                     "compose downstream; never re-derive an already certified quantity from the design variables: "
                     + "; ".join(reuse[:20]) + (f"; +{len(reuse) - 20} more" if len(reuse) > 20 else ""))
    cyc = [b for b in ir.execution_plan if b.is_cyclic_scc]
    lines.append(f"Execution plan: {len(ir.execution_plan)} blocks, {len(cyc)} coupled SCC(s)"
                 + ("".join(f"; {list(b.component_ids)} via {b.solver_strategy}" for b in cyc)))
    for i, p in enumerate(front[:5]):
        lines.append(f"Pareto {i + 1}: design {p.get('design')} objectives {p.get('objectives')} slacks {p.get('slacks')}")
    return "\n".join(lines)


def _fit_model(text: str, cap: int) -> str:
    """Block B under its cap: when it has to be cut, the reusable certified outputs go first so they are never the loss."""
    if estimate_tokens(text) > cap:
        lines = text.splitlines()
        at = next((i for i, line in enumerate(lines) if line.startswith(REUSE_HEAD)), None)
        if at is not None:
            lines.insert(1, lines.pop(at))
            text = "\n".join(lines)
    return _fit(text, cap)


def block_rejections(rejections: Sequence[str]) -> str:
    if not rejections:
        return ""
    return _fit("\n".join(["Recent deterministic rejections (do NOT repeat these; change the formulation):"]
                          + [f"- {r}" for r in rejections[-8:]]), REJECTION_CAP)


def block_c(bottlenecks: Sequence[Bottleneck], l3_notes: Iterable[str] = (), rejections: Sequence[str] = ()) -> str:
    lines = ["# C. Ranked bottlenecks (deterministic)"]
    for b in bottlenecks:
        lines.append(f"- {b.bottleneck_id} tier {b.tier} score {b.score:.1f} -> {b.intent}: {b.summary}")
    lines += [f"- L3 diagnostic: {n}" for n in l3_notes]
    if len(lines) == 1:
        lines.append("(none)")
    return "\n".join(lines)


def block_d(entries: Sequence[RefutationEntry]) -> str:
    lines = ["# D. Refuted claims (certified counterexamples; never propose a claim whose domain contains them)"]
    for e in entries:
        lines.append(f"- {e.subsystem_tag}: '{e.claim_expression}' refuted ({e.vault_run_id[:12]}) at {e.witness}"
                     + (f"; MUS {list(e.mus_core)}" if e.mus_core else ""))
    if len(lines) == 1:
        lines.append("(none)")
    return "\n".join(lines)


PROBING_PROTOCOL = (
    "PROBING PROTOCOL: every cycle must teach something even if refuted. (1) Read block P first: a certified LIMIT is closed, "
    "never re-attack it; a BLOCKED_FORMULATION is a notation problem, not a physics verdict: reformulate the SAME law (factor "
    "differences of powers into sums of positive terms, bound the domain away from poles) before changing the physics. "
    "(2) After a refutation, claim a strictly smaller region or a different mechanism than the refuted regions listed. "
    "(3) Never repeat a listed FORBIDDEN claim family. (4) Prefer the bottleneck named NEXT MOVE.")


def block_e(phase: str, directive: str) -> str:
    return "\n".join([f"# E. Directive (phase {phase})", PROBING_PROTOCOL, directive])


def build_brief(task: TaskSpec, ir: SystemModelIR | None, *, front: Sequence[Mapping[str, Any]],
                bottlenecks: Sequence[Bottleneck], refutations: Sequence[RefutationEntry], phase: str, directive: str,
                l3_notes: Iterable[str] = (), shbt_context: str | None = None,
                inherited: Any = None, rejections: Sequence[str] = (), recovery: str = "",
                composition_handoff: Mapping[str, Any] | None = None,
                problem_space_block: str = "") -> CycleBrief:
    a = block_a(task)
    if estimate_tokens(a) > BLOCK_CAPS["A"]:
        a = block_a(task, compact_regime=True)
    if estimate_tokens(a) > BLOCK_A_HARD_CAP:
        raise ConfigError("PINNED_SPINE_OVER_CAP", f"the locked TaskSpec spine needs {estimate_tokens(a)} tokens after "
                          f"lossless compaction; at most {BLOCK_A_HARD_CAP} fit the {MAX_BRIEF_TOKENS}-token brief. Split "
                          "the design into smaller locked tasks")
    b_text = block_b(ir, front)
    if composition_handoff:
        handoff = composition_handoff
        ports = []
        for p in handoff["outputs"]:
            domain = (f"[{p['lo']:.6g}, {p['hi']:.6g}]" if p["lo"] is not None and p["hi"] is not None
                      else "within the component's certified input domain")
            ports.append(f"{p['name']} ({p['unit']}, certified domain {domain})")
        b_text = ("NEWLY CERTIFIED INTERMEDIATE: " + handoff["component"] + ": " + "; ".join(ports)
                  + "\nWire this newly certified intermediate output directly as an input to close the open bottleneck "
                  + handoff["bottleneck"] + " in Layer +1; do NOT re-derive it.\n" + b_text)
    d_text = block_d(refutations)
    if inherited is not None:
        extra_b: list[str] = []
        active_ids = {c.component_id for c in (ir.components if ir is not None else ())}
        receipts = getattr(inherited, "vault_receipts", None) or []
        if receipts:
            done_rec = [r for r in receipts[:8] if r.get("component_id") in active_ids]
            todo_rec = [r for r in receipts[:8] if r.get("component_id") not in active_ids]
            if done_rec:
                extra_b.append(
                    "Inherited parent components ALREADY certified & active in this child (do NOT re-derive; focus on open bottlenecks in Block C): "
                    + ", ".join(str(r.get("component_id", "?")) for r in done_rec)
                )
            if todo_rec:
                extra_b.append("Previously certified parent components (re-verify required):")
                for r in todo_rec:
                    extra_b.append(f"- {r.get('component_id', '?')} (vault {str(r.get('vault_run_id', ''))[:12]})")
        refs = getattr(inherited, "refutations", None) or []
        if refs:
            extra_b.append("Carried-over parent refutations (advisory):")
            for r in refs[:12]:
                extra_b.append(f"- {r.get('subsystem', '?')}: {str(r.get('claim', ''))[:100]} at {r.get('witness', {})}")
        if extra_b:
            b_text = b_text + "\n" + "\n".join(extra_b[:20])
        hints = getattr(inherited, "design_hints", None) or {}
        if hints:
            hint_str = ", ".join(f"{k}={v:.6g}" for k, v in sorted(hints.items()))
            d_text = d_text + f"\nParent starting-point hints (advisory only): {hint_str}"
    c_text = block_c(bottlenecks, l3_notes)
    rej = block_rejections(rejections)
    rec = _fit(recovery, RECOVERY_CAP) if recovery else ""
    shbt_slice = _fit(shbt_context, 900 if not rec else 400) if shbt_context and task.physics_profile != "STANDARD" else ""
    other = [x for x in (rec, rej, shbt_slice) if x]

    def card(cap: int) -> str:
        if not other:
            return c_text
        room = max(cap // 3, cap - sum(estimate_tokens(x) + 1 for x in other))
        return "\n".join([_fit(c_text, room), *other])

    texts = {"B": b_text, "C": card(BLOCK_CAPS["C"]), "P": problem_space_block, "D": d_text, "E": block_e(phase, directive)}
    caps = _flexible_caps(estimate_tokens(a), {k: estimate_tokens(v) if v else 0 for k, v in texts.items()})
    texts["C"] = card(caps["C"])
    blocks = {"A": a, **{k: (_fit_model if k == "B" else _fit)(texts[k], caps[k]) if texts[k] else "" for k in "BCPDE"}}
    brief = CycleBrief(blocks)
    if brief.tokens > MAX_BRIEF_TOKENS - PROMPT_OVERHEAD_TOKENS:  # unreachable with the caps above: a fail-closed guard
        raise ConfigError("CYCLE_BRIEF_OVER_CAP", f"{brief.tokens} > {MAX_BRIEF_TOKENS - PROMPT_OVERHEAD_TOKENS}")
    return brief
