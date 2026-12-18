"""Deterministic graph resolution (Layer 2): Tarjan SCC + Kahn BLT layering + greedy feedback tearing.

All iteration orders are lexicographic, so the same component set and wires always yield the same execution plan,
tear set and block numbering.
"""
from __future__ import annotations

from typing import Sequence

from ..schemas.errors import GraphSolveError
from ..schemas.system_ir import CertifiedComponent, PortWire, ProgramKind, SccExecutionBlock

__all__ = ["dataflow_edges", "tarjan_scc", "kahn_layers", "greedy_tear_order", "resolve_execution_plan"]


def dataflow_edges(components: Sequence[CertifiedComponent], wires: Sequence[PortWire]) -> dict[str, set[str]]:
    """Adjacency u -> {v}: a wire from a port of component u into a port of component v. Read-only sources
    ($DESIGN_VAR, $GLOBAL_CONST) and sinks ($OBJECTIVE, $CONSTRAINT) never participate in cycle detection."""
    by_id = {c.component_id: c for c in components}
    adj: dict[str, set[str]] = {cid: set() for cid in by_id}
    for w in wires:
        if w.src_component in by_id and by_id[w.src_component].port(w.src_port) is None:
            raise GraphSolveError("UNKNOWN_PORT", f"wire {w.wire_id}: no port {w.src_component}.{w.src_port}")
        if w.dst_component in by_id and by_id[w.dst_component].port(w.dst_port) is None:
            raise GraphSolveError("UNKNOWN_PORT", f"wire {w.wire_id}: no port {w.dst_component}.{w.dst_port}")
        if not w.src_component.startswith("$") and w.src_component not in by_id:
            raise GraphSolveError("UNKNOWN_COMPONENT", f"wire {w.wire_id}: unknown source {w.src_component}")
        if not w.dst_component.startswith("$") and w.dst_component not in by_id:
            raise GraphSolveError("UNKNOWN_COMPONENT", f"wire {w.wire_id}: unknown destination {w.dst_component}")
        if w.src_component in by_id and w.dst_component in by_id:
            adj[w.src_component].add(w.dst_component)
    return adj


def tarjan_scc(adj: dict[str, set[str]]) -> list[tuple[str, ...]]:
    """Iterative Tarjan, O(|V|+|E|), lexicographic visiting order; each SCC is returned sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[tuple[str, ...]] = []
    counter = 0
    for root in sorted(adj):
        if root in index:
            continue
        work: list[tuple[str, list[str]]] = [(root, sorted(adj[root]))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, succ = work[-1]
            if succ:
                nxt = succ.pop(0)
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, sorted(adj[nxt])))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                comp = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    comp.append(top)
                    if top == node:
                        break
                out.append(tuple(sorted(comp)))
    return out


def kahn_layers(sccs: list[tuple[str, ...]], adj: dict[str, set[str]]) -> list[tuple[int, tuple[str, ...]]]:
    """Kahn topological sort over the condensation; layer = longest path from a source block (sources are layer 0).
    Ties are broken by the block's smallest component id."""
    owner = {cid: i for i, scc in enumerate(sccs) for cid in scc}
    succ: dict[int, set[int]] = {i: set() for i in range(len(sccs))}
    indeg = {i: 0 for i in range(len(sccs))}
    for u, vs in adj.items():
        for v in vs:
            a, b = owner[u], owner[v]
            if a != b and b not in succ[a]:
                succ[a].add(b)
                indeg[b] += 1
    layer = {i: 0 for i in indeg}
    ready = sorted((i for i, d in indeg.items() if d == 0), key=lambda i: sccs[i][0])
    order: list[int] = []
    while ready:
        i = ready.pop(0)
        order.append(i)
        for j in sorted(succ[i], key=lambda j: sccs[j][0]):
            layer[j] = max(layer[j], layer[i] + 1)
            indeg[j] -= 1
            if indeg[j] == 0:
                ready.append(j)
                ready.sort(key=lambda k: (layer[k], sccs[k][0]))
    if len(order) != len(sccs):  # impossible for a true condensation; guards against a corrupted graph
        raise GraphSolveError("CONDENSATION_CYCLE", "condensed graph is not a DAG")
    order.sort(key=lambda i: (layer[i], sccs[i][0]))
    return [(layer[i], sccs[i]) for i in order]


def greedy_tear_order(members: tuple[str, ...], wires: Sequence[PortWire]) -> tuple[tuple[str, ...], set[str]]:
    """Greedy minimum-in-degree ordering of one cyclic SCC (lexicographic tie-break). Wires running backward in the
    order (or self-loops) are the feedback tear edges; returns (evaluation order, torn wire ids)."""
    inner = [w for w in wires if w.src_component in members and w.dst_component in members]
    remaining = set(members)
    order: list[str] = []
    while remaining:
        indeg = {m: len({w.src_component for w in inner if w.dst_component == m and w.src_component in remaining
                         and w.src_component != m}) for m in remaining}
        pick = min(remaining, key=lambda m: (indeg[m], m))
        order.append(pick)
        remaining.discard(pick)
    pos = {m: i for i, m in enumerate(order)}
    torn = {w.wire_id for w in inner if pos[w.src_component] >= pos[w.dst_component]}
    return tuple(order), torn


def resolve_execution_plan(components: Sequence[CertifiedComponent],
                           wires: Sequence[PortWire]) -> tuple[tuple[SccExecutionBlock, ...], set[str]]:
    by_id = {c.component_id: c for c in components}
    adj = dataflow_edges(components, wires)
    blocks: list[SccExecutionBlock] = []
    torn_all: set[str] = set()
    for block_id, (layer, scc) in enumerate(kahn_layers(tarjan_scc(adj), adj)):
        self_loop = len(scc) == 1 and scc[0] in adj[scc[0]]
        cyclic = len(scc) > 1 or self_loop
        kinds = {by_id[c].program_kind for c in scc}
        tears: tuple[str, ...] = ()
        members = scc
        if cyclic:
            members, torn = greedy_tear_order(scc, wires)
            torn_all |= torn
            tears = tuple(sorted(f"{w.dst_component}.{w.dst_port}" for w in wires if w.wire_id in torn))
        if cyclic and ProgramKind.ODE_SYSTEM in kinds:
            strategy = "COUPLED_ODE_DAE"
        elif cyclic or ProgramKind.IMPLICIT_RESIDUAL in kinds:
            strategy = "DEUFLHARD_NEWTON_ANDERSON"
        else:
            strategy = "SEQUENTIAL_EVAL"
        blocks.append(SccExecutionBlock(block_id=block_id, kahn_layer=layer, component_ids=members, is_cyclic_scc=cyclic,
                                        tear_variables=tears, solver_strategy=strategy))
    return tuple(blocks), torn_all
