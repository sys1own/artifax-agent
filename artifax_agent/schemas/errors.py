"""Error taxonomy and deterministic CLI exit codes (Layer 0)."""
from __future__ import annotations

from enum import IntEnum


def clip_text(text: str, limit: int = 900) -> str:
    """Clip readable diagnostic text at a word boundary, reserving room for an ellipsis."""
    value = str(text)
    if len(value) <= limit:
        return value
    end = max(0, limit - 3)
    boundary = value.rfind(" ", 0, end + 1)
    return value[:boundary if boundary > 0 else end].rstrip() + "..."


class ExitCode(IntEnum):
    """Code 1 is reserved for unexpected interpreter errors; every planned terminal condition has its own code."""

    EXIT_CERTIFIED_SUCCESS = 0
    EXIT_DEFINITIVE_INFEASIBILITY = 2
    EXIT_BUDGET_EXHAUSTED = 3
    EXIT_STALLED_CIRCUIT_BREAKER = 4
    EXIT_CLI_OR_CONFIG_ERROR = 5
    EXIT_INTEGRITY_OR_TAMPER_ERROR = 6
    EXIT_SANDBOX_OR_TOOLCHAIN_ERROR = 7


TERMINAL_VERDICT_EXIT = {
    "GOAL_ACHIEVED_CERTIFIED": ExitCode.EXIT_CERTIFIED_SUCCESS,
    "PARETO_CONVERGED_CERTIFIED": ExitCode.EXIT_CERTIFIED_SUCCESS,
    "FRONTIER_EXHAUSTED_CERTIFIED": ExitCode.EXIT_CERTIFIED_SUCCESS,
    "DEFINITIVE_INFEASIBILITY_CERTIFIED": ExitCode.EXIT_DEFINITIVE_INFEASIBILITY,
    # the same proof, resting on at least one premise the user did not state: it is disclosed, never called definitive
    "CONDITIONAL_INFEASIBILITY_CERTIFIED": ExitCode.EXIT_DEFINITIVE_INFEASIBILITY,
    "BUDGET_EXHAUSTED_CHECKPOINTED": ExitCode.EXIT_BUDGET_EXHAUSTED,
    "STALLED_CIRCUIT_BREAKER": ExitCode.EXIT_STALLED_CIRCUIT_BREAKER,
    "FATAL_INTEGRITY_HALT": ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR,
    "FATAL_TOOLCHAIN_HALT": ExitCode.EXIT_SANDBOX_OR_TOOLCHAIN_ERROR,
}


INFEASIBILITY_VERDICTS = frozenset({"DEFINITIVE_INFEASIBILITY_CERTIFIED", "CONDITIONAL_INFEASIBILITY_CERTIFIED"})
#: verdicts that certify a DESIGN (exit 0): the only ones an exported simulator may call certified
DESIGN_CERTIFIED_VERDICTS = frozenset(v for v, code in TERMINAL_VERDICT_EXIT.items() if code == ExitCode.EXIT_CERTIFIED_SUCCESS)


class ArtifaxError(Exception):
    """Base error carrying a stable machine-readable code."""

    exit_code: ExitCode = ExitCode.EXIT_CLI_OR_CONFIG_ERROR

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


class ConfigError(ArtifaxError):
    exit_code = ExitCode.EXIT_CLI_OR_CONFIG_ERROR


class UnknownModelPricingError(ConfigError):
    def __init__(self, model_id: str) -> None:
        super().__init__("UNKNOWN_MODEL_PRICING", f"no pricing configured for model {model_id!r} (fail-closed)")
        self.model_id = model_id


class IntegrityError(ArtifaxError):
    """Vault tamper, manifest corruption, run-manifest mismatch or differential parity failure."""

    exit_code = ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR


class VaultAdmissionError(IntegrityError):
    """Raised by composition.vault_admission; `code` is one of the VAULT_* codes."""


class ShbtPackTamperError(IntegrityError):
    """Raised fail-closed when shbt_pack_manifest.json (0x18) or any pack shard fails BLAKE3 verification."""

    def __init__(self, message: str = "SHBT pack BLAKE3 seal verification failed") -> None:
        super().__init__("SHBT_PACK_TAMPER_ERROR", message)


class ToolchainError(ArtifaxError):
    exit_code = ExitCode.EXIT_SANDBOX_OR_TOOLCHAIN_ERROR


class SandboxError(ToolchainError):
    pass


class UnsupportedAstNodeError(ArtifaxError):
    """The deterministic emitter met an expression node it does not lower (fail-closed, never guessed)."""


class GraphSolveError(ArtifaxError):
    pass


class ConsistencyGateError(ArtifaxError):
    """A Level 1-4 consistency gate rejected a candidate; `code` is the L*_ reason code."""
