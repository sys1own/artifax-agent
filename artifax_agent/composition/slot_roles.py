"""Slot-role taxonomy (Layer 2): maps Falsum SciIR v2 symbol roles onto artifax port roles.

Ported from invar-agent's slot_schema role vocabulary (read_only_parameter / evolving_state / diagnostic), extended with
the two directional port roles a composed system needs. Classification is total and fail-closed: an unknown SciIR role is
refused rather than guessed.
"""
from __future__ import annotations

from typing import Any, Mapping

from ..schemas.errors import VaultAdmissionError
from ..schemas.system_ir import SlotRole

__all__ = ["classify_symbol", "is_wireable_input", "is_producing_port", "SCIIR_ROLES"]

SCIIR_ROLES = frozenset({"STATE", "CONTROL_PARAM", "CONSTANT", "DERIVED_OBSERVABLE", "INDEPENDENT_VAR"})


def classify_symbol(symbol: Mapping[str, Any], *, observable_targets: frozenset[str], residual_unknowns: frozenset[str],
                    ode_states: frozenset[str]) -> SlotRole:
    """Port role of one sealed SciIR symbol.

    CONTROL_PARAM with a non-degenerate certified range -> INPUT_PORT (wireable, carries the certified box).
    CONSTANT, or a CONTROL_PARAM pinned to one value      -> READ_ONLY_PARAMETER.
    DERIVED_OBSERVABLE / observable target / residual unknown -> OUTPUT_PORT (a residual unknown is solved, then exported).
    STATE integrated by the component's ODE system         -> EVOLVING_STATE (its value at t_end is exported).
    INDEPENDENT_VAR (time)                                  -> DIAGNOSTIC (internal integration variable, never wired).
    """
    name, role = str(symbol.get("name")), str(symbol.get("role"))
    if role not in SCIIR_ROLES:
        raise VaultAdmissionError("VAULT_SCIIR_ROLE_UNKNOWN", f"symbol {name!r} has unsupported SciIR role {role!r}")
    if name in ode_states:
        return SlotRole.EVOLVING_STATE
    if name in residual_unknowns or name in observable_targets or role == "DERIVED_OBSERVABLE":
        return SlotRole.OUTPUT_PORT
    if role == "INDEPENDENT_VAR":
        return SlotRole.DIAGNOSTIC
    if role == "CONSTANT":
        return SlotRole.READ_ONLY_PARAMETER
    if role == "CONTROL_PARAM":
        dom = symbol.get("domain") or {}
        lo, hi = dom.get("lo"), dom.get("hi")
        if lo is not None and hi is not None and float(lo) < float(hi):
            return SlotRole.INPUT_PORT
        return SlotRole.READ_ONLY_PARAMETER
    return SlotRole.DIAGNOSTIC  # a STATE that no equation integrates or solves carries no interface meaning


def is_wireable_input(role: SlotRole) -> bool:
    """Ports that may be the destination of a PortWire (a read-only parameter may be fed by $GLOBAL_CONST only)."""
    return role in (SlotRole.INPUT_PORT, SlotRole.READ_ONLY_PARAMETER)


def is_producing_port(role: SlotRole) -> bool:
    """Ports that may be the source of a component-to-component PortWire."""
    return role in (SlotRole.OUTPUT_PORT, SlotRole.EVOLVING_STATE)
