"""Polarity-symmetric positive verification routing (SAFE_SEAM_EXTENDED).

M0 forensic finding: the upstream falsum-validator main branch already ships sound positive certifiers
(`research/positive.py`: Dual Mode 1 Z3 UNSAT, Dual Mode 2B interval branch-and-bound, Dual Mode 2A existence witness)
and the `FIXED_POINT_STABILITY` target with Krawczyk + interval Hurwitz certification, all wired into
`research/epistemic.py` and declared in `ir/capabilities.py`. This module therefore adds no second certifier: it is
the single read-only routing table embedding hosts consult, derived from the capability manifest so it cannot drift.
"""
from __future__ import annotations

from typing import Dict, Tuple

from hypo_verify.ir.capabilities import SUPPORTED_TARGETS
from .positive import certify_positive_sweep, claim_domain, seek_violation, static_sweep_eligible

#: Envelope proof-mode names used by embedding hosts, keyed by Falsum's positive / refutation certificate modes.
POSITIVE_MODE_ALIASES: Dict[str, str] = {
    "DUAL_MODE1_UNIVERSAL_UNSAT": "DUAL_MODE1_Z3_UNSAT",
    "DUAL_MODE2B_UNIVERSAL_INTERVAL": "DUAL_MODE2B_INTERVAL_BB",
    "DUAL_MODE2A_EXISTENCE_WITNESS": "DUAL_MODE2A_INTERVAL_WITNESS",
    "FIXED_POINT_KRAWCZYK_HURWITZ": "FIXED_POINT_KRAWCZYK_HURWITZ",
}
REFUTATION_MODE_ALIASES: Dict[str, str] = {
    "MODE1_DEDUCTIVE_MUS": "MODE1_REFUTATION_Z3_UNSAT",
    "MODE2A_COUNTEREXAMPLE": "MODE2A_REFUTATION_WITNESS",
    "MODE2B_EXHAUSTIVE_ENCLOSURE": "MODE2B_REFUTATION_INTERVAL_BB",
    "FIXED_POINT_EXHAUSTIVE_ENCLOSURE": "MODE2B_REFUTATION_INTERVAL_BB",
    "FIXED_POINT_MULTIPLE_ROOTS": "MODE2B_REFUTATION_INTERVAL_BB",
}
#: Monte Carlo statistical evidence is never a formal certificate for an embedding host.
ADVISORY_ONLY_MODES = frozenset({"MC_CLOPPER_PEARSON"})


def positive_routing() -> Dict[str, Tuple[str, ...]]:
    """target_id -> positive proof modes that can close a TRUE claim (empty: a true claim stays INCONCLUSIVE)."""
    return {t.target_id: tuple(t.proof_modes) for t in SUPPORTED_TARGETS}


def targets_with_positive_proof() -> Tuple[str, ...]:
    return tuple(sorted(t for t, modes in positive_routing().items() if modes))


__all__ = [
    "ADVISORY_ONLY_MODES", "POSITIVE_MODE_ALIASES", "REFUTATION_MODE_ALIASES", "certify_positive_sweep", "claim_domain",
    "positive_routing", "seek_violation", "static_sweep_eligible", "targets_with_positive_proof",
]
