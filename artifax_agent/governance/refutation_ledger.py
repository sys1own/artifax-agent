"""Refutation Ledger (Layer 3, zero LLM): sealed NEGATIVE_CONSTRAINT_ONLY knowledge and anti-loop guards.

* every admitted falsification becomes a RefutationEntry sealed under tag 0x15 and persisted to SQLite;
* structural BLAKE3 deduplication: a HypothesisProposal is canonicalized (target id, mode, sorted symbols, bounds
  rounded to 4 significant figures, normalized formulas/conditions) and compared with every prior fingerprint;
* geometric box subsumption: a proposal of the same claim family whose universal domain contains a previously
  certified counterexample witness is blocked locally (BLOCKED_BY_REFUTATION_WITNESS) before any spend.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..schemas.llm_io import HypothesisProposal
from ..storage.sealing import TAG_REFUTATION_ENTRY, canonical_json, seal
from ..storage.state_db import StateDB

__all__ = ["RefutationEntry", "RefutationLedger", "proposal_fingerprint", "claim_family", "proposal_box",
           "BlockedProposal"]


def _sig4(v: Any) -> Any:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    if not math.isfinite(f) or f == 0.0:
        return 0.0 if f == 0.0 else str(f)
    return float(f"{f:.4g}")


def _norm_text(s: Any) -> str:
    return " ".join(str(s).replace(" ", "").split()).lower()


def _form_core(form: Mapping[str, Any] | None, *, with_bounds: bool) -> dict[str, Any]:
    form = dict(form or {})
    core: dict[str, Any] = {"target": form.get("target_id") or form.get("archetype")}
    for key in ("formulas", "conditions", "parameters", "unknowns", "balances", "extrema"):
        items = []
        for it in form.get(key) or ():
            if isinstance(it, Mapping):
                d = {k: (_sig4(v) if k in ("value", "low", "high") else _norm_text(v)) for k, v in sorted(it.items())
                     if with_bounds or k not in ("low", "high")}
                items.append(d)
            else:
                items.append(_norm_text(it))
        core[key] = sorted(items, key=lambda x: json.dumps(x, sort_keys=True))
    core["searched"] = sorted(
        ({"name": s.get("name"), **({"low": _sig4(s.get("low")), "high": _sig4(s.get("high"))} if with_bounds else {})}
         for s in form.get("searched") or () if isinstance(s, Mapping)), key=lambda x: str(x["name"]))
    return core


def proposal_fingerprint(p: HypothesisProposal) -> str:
    body = {"mode": p.falsum_mode, "target": p.falsum_target_id, "subsystem": p.target_subsystem,
            "intent": p.hypothesis_intent,
            "form": _form_core(p.structured_target_form, with_bounds=True) if p.structured_target_form else None,
            "nl": _norm_text(p.nl_hypothesis_brief) if p.nl_hypothesis_brief and not p.structured_target_form else None}
    return seal(TAG_REFUTATION_ENTRY, {"kind": "proposal_fingerprint", "body": body})


def claim_family(subsystem: str, form: Mapping[str, Any] | None, claim_text: str = "") -> str:
    """Bounds-free identity of a claim: the same law and conditions over any box."""
    body = {"subsystem": subsystem, "form": _form_core(form, with_bounds=False) if form else None,
            "claim": None if form else _norm_text(claim_text)}
    return seal(TAG_REFUTATION_ENTRY, {"kind": "claim_family", "body": body})


def proposal_box(form: Mapping[str, Any] | None) -> dict[str, tuple[float, float]]:
    box = {}
    for s in (form or {}).get("searched") or ():
        try:
            box[str(s["name"])] = (float(s["low"]), float(s["high"]))
        except (KeyError, TypeError, ValueError):
            continue
    return box


@dataclass(frozen=True)
class RefutationEntry:
    entry_blake3: str
    cycle_id: int
    vault_run_id: str
    vault_manifest_hash: str
    subsystem_tag: str
    claim_expression: str
    claim_family: str
    witness: dict[str, float] | None
    mus_core: tuple[str, ...]
    domain_box: dict[str, tuple[float, float]]
    proposal_fingerprint: str | None


@dataclass(frozen=True)
class BlockedProposal:
    code: str
    detail: str
    witness: dict[str, float] | None = None


class RefutationLedger:
    def __init__(self, db: StateDB, run_id: str) -> None:
        self.db, self.run_id = db, run_id

    # ------------------------------------------------------------------------------------------------ persistence
    def record(self, *, cycle_id: int, vault_run_id: str, vault_manifest_hash: str, subsystem_tag: str,
               claim_expression: str, family: str, witness: Mapping[str, float] | None, mus_core: Iterable[str],
               domain_box: Mapping[str, tuple[float, float]], proposal_fp: str | None) -> RefutationEntry:
        w = {k: float(v) for k, v in (witness or {}).items()} or None
        box = {k: (float(a), float(b)) for k, (a, b) in domain_box.items()}
        payload = {"run_id": self.run_id, "vault_run_id": vault_run_id, "vault_manifest_hash": vault_manifest_hash,
                   "subsystem_tag": subsystem_tag, "claim_expression": claim_expression, "claim_family": family,
                   "witness": w, "mus_core": sorted(mus_core), "domain_box": {k: list(v) for k, v in box.items()}}
        digest = seal(TAG_REFUTATION_ENTRY, payload)
        with self.db.begin_immediate() as cur:
            cur.execute("INSERT OR IGNORE INTO refutations (entry_blake3, run_id, cycle_id, vault_run_id, "
                        "vault_manifest_hash, subsystem_tag, claim_expression, witness_json, mus_core_json, "
                        "domain_box_json, proposal_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (digest, self.run_id, cycle_id, vault_run_id, vault_manifest_hash, subsystem_tag,
                         claim_expression, canonical_json(w) if w else None,
                         canonical_json({"core": sorted(mus_core), "family": family}),
                         canonical_json({k: list(v) for k, v in box.items()}), proposal_fp))
        return RefutationEntry(digest, cycle_id, vault_run_id, vault_manifest_hash, subsystem_tag, claim_expression,
                               family, w, tuple(sorted(mus_core)), box, proposal_fp)

    def entries(self) -> list[RefutationEntry]:
        out = []
        for r in self.db.query("SELECT * FROM refutations WHERE run_id=? ORDER BY cycle_id, entry_blake3", (self.run_id,)):
            meta = json.loads(r["mus_core_json"] or "{}")
            out.append(RefutationEntry(
                r["entry_blake3"], r["cycle_id"], r["vault_run_id"], r["vault_manifest_hash"], r["subsystem_tag"],
                r["claim_expression"], meta.get("family", ""), json.loads(r["witness_json"]) if r["witness_json"] else None,
                tuple(meta.get("core", ())), {k: tuple(v) for k, v in json.loads(r["domain_box_json"]).items()},
                r["proposal_fingerprint"]))
        return out

    def verify(self) -> bool:
        """Recompute every entry's tag-0x15 seal from its stored fields."""
        for e in self.entries():
            payload = {"run_id": self.run_id, "vault_run_id": e.vault_run_id, "vault_manifest_hash": e.vault_manifest_hash,
                       "subsystem_tag": e.subsystem_tag, "claim_expression": e.claim_expression,
                       "claim_family": e.claim_family, "witness": e.witness, "mus_core": list(e.mus_core),
                       "domain_box": {k: list(v) for k, v in e.domain_box.items()}}
            if seal(TAG_REFUTATION_ENTRY, payload) != e.entry_blake3:
                return False
        return True

    # --------------------------------------------------------------------------------------------- anti-loop guards
    def screen(self, proposal: HypothesisProposal, prior_fingerprints: Iterable[str]) -> BlockedProposal | None:
        fp = proposal_fingerprint(proposal)
        if fp in set(prior_fingerprints):
            return BlockedProposal("DUPLICATE_PROPOSAL_FINGERPRINT", f"structural fingerprint {fp[:16]} already tried")
        if proposal.structured_target_form is None:
            return None
        family = claim_family(proposal.target_subsystem, proposal.structured_target_form)
        box = proposal_box(proposal.structured_target_form)
        for e in self.entries():
            if e.claim_family != family or not e.witness:
                continue
            if all(k in box and box[k][0] <= v <= box[k][1] for k, v in e.witness.items() if k in box) and \
                    any(k in box for k in e.witness):
                return BlockedProposal("BLOCKED_BY_REFUTATION_WITNESS",
                                       f"certified counterexample {e.witness} of {e.vault_run_id} lies inside the "
                                       f"proposed domain", dict(e.witness))
        return None

    def relevant(self, symbols: Iterable[str], k: int = 8) -> list[RefutationEntry]:
        """Top-k entries by shared-symbol overlap, then recency (Cycle Brief Block D)."""
        sym = set(symbols)
        ranked = sorted(self.entries(), key=lambda e: (-len(sym & set(e.domain_box) | sym & set(e.witness or {})),
                                                       -e.cycle_id))
        return ranked[:k]
