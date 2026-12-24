"""Strict Pydantic v2 request/response contracts for the Artifax Web Workspace API (§6.2)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PROJECT_ID_RE = r"^[a-z0-9][a-z0-9_-]{1,63}$"

Status = Literal[
    "DRAFT",
    "RUNNING",
    "INIT_INTERRUPTED",
    "PAUSED",
    "FAILED",
    "BUDGET_CAPPED",
    "STALLED",
    "CERTIFIED_GOAL",
    "CERTIFIED_PARETO",
    "CERTIFIED_INFEASIBLE",
    "HALTED_INTEGRITY",
    "HALTED_TOOLCHAIN",
    "UNREADABLE",
]
Intent = Literal["start", "resume", "iterate", "ask"]
ScopeBadge = Literal["STD", "SHBT", "AUTO"]
PhaseKey = Literal["understand", "diagnose", "propose", "verify", "integrate", "simulate", "evaluate", "finalize"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BudgetRequest(StrictModel):
    preset: Literal["quick", "standard", "deep", "custom"] = "standard"
    max_cost_usd: float | None = Field(None, gt=0)
    max_cycles: int | None = Field(None, gt=0, le=200)
    max_wall_clock_s: float | None = Field(None, gt=0, le=86_400)
    max_input_tokens: int | None = Field(None, gt=0)
    max_output_tokens: int | None = Field(None, gt=0)
    max_tokens_per_cycle: int | None = Field(None, gt=0)


class ProjectCreate(StrictModel):
    display_name: str | None = Field(None, max_length=80)
    physics_profile: Literal["standard", "shbt", "auto-frontier"] = "standard"


class ProjectPatch(StrictModel):
    display_name: str | None = Field(None, min_length=1, max_length=80)
    pinned: bool | None = None
    archived: bool | None = None
    notes: str | None = Field(None, max_length=1000)


class InheritFlags(StrictModel):
    dossier: bool = True
    model: bool = True
    refutations: bool = True
    vault_receipts: bool = True


class RunRequest(StrictModel):
    directive: str = Field("", max_length=8000)
    directive_mode: Literal["goal", "task_spec_draft"] = "goal"
    task_spec_draft: dict[str, Any] | None = None
    physics_profile: Literal["standard", "shbt", "auto-frontier"] = "standard"
    budget: BudgetRequest = Field(default_factory=BudgetRequest)
    intent: Intent | None = None

    @model_validator(mode="after")
    def _validate_mode(self) -> "RunRequest":
        if self.directive_mode == "goal" and not self.directive.strip():
            raise ValueError("directive must be non-empty when directive_mode is 'goal'")
        if self.directive_mode == "task_spec_draft" and not self.task_spec_draft:
            raise ValueError("task_spec_draft is required when directive_mode is 'task_spec_draft'")
        return self


class ResumeRequest(StrictModel):
    budget: BudgetRequest | None = None
    intent: Literal["resume"] = "resume"


class RevisionRequest(RunRequest):
    inherit: InheritFlags = Field(default_factory=InheritFlags)
    display_name: str | None = Field(None, max_length=80)
    intent: Literal["iterate"] | None = None


class CancelRequest(StrictModel):
    mode: Literal["pause", "stop", "kill"] = "pause"


class CancelOut(StrictModel):
    project_id: str
    mode: Literal["pause", "stop", "kill"]
    accepted: bool = True


class PlannerMessage(StrictModel):
    role: Literal["user", "assistant"]
    text: str = Field(..., max_length=6000)


class ClarifyingQuestion(StrictModel):
    id: str = Field(..., pattern=r"^q[1-4]$")
    topic: Literal[
        "objective",
        "design_variable",
        "bounds_units",
        "constraint",
        "constants",
        "subsystems",
        "physics_profile",
        "budget",
        "scope",
    ]
    question: str = Field(..., max_length=300)
    suggested_answers: list[str] = Field(default_factory=list, max_length=4)


class ClarificationAnswer(StrictModel):
    question_id: str = Field(..., pattern=r"^q[1-4]$")
    answer: str = Field(..., max_length=600)


class ClarificationState(StrictModel):
    questions: list[ClarifyingQuestion] = Field(default_factory=list, max_length=4)
    answers: list[ClarificationAnswer] = Field(default_factory=list, max_length=4)


class PlannerRequest(StrictModel):
    mode: Literal["draft", "iterate", "ask"] = "draft"
    draft: str = Field("", max_length=8000)
    messages: list[PlannerMessage] = Field(default_factory=list, max_length=12)
    tagged_project_id: str | None = Field(None, pattern=PROJECT_ID_RE)
    physics_profile: Literal["standard", "shbt", "auto-frontier"] = "standard"
    budget_preset: Literal["quick", "standard", "deep", "custom"] = "standard"
    budget_custom: BudgetRequest | None = None
    want_task_spec_draft: bool = True
    auto_complete: bool = False
    clarification_state: ClarificationState | None = None
    # False: the latest turn is typed text, not a newly picked answer, so the planner must read it
    added_structured_answer: bool | None = None


class DesignVarView(StrictModel):
    name: str
    unit: str
    lo: float
    hi: float


class ObjectiveView(StrictModel):
    id: str
    metric: str
    direction: Literal["MAXIMIZE", "MINIMIZE"]
    unit: str
    target: float | None = None


class ConstraintView(StrictModel):
    id: str
    metric: str
    cmp: Literal["<=", ">=", "<", ">"]
    rhs_kind: Literal["scalar", "symbolic"]
    rhs: str
    unit: str


class ConstantView(StrictModel):
    name: str
    value: float
    unit: str


class DirectiveSummary(StrictModel):
    task_id_hint: str
    regime: str = Field(..., max_length=400)
    subsystems: list[str]
    objectives: list[ObjectiveView]
    design_variables: list[DesignVarView]
    constraints: list[ConstraintView]
    locked_constants: list[ConstantView]


class BudgetFit(StrictModel):
    preset: str
    max_cost_usd: float
    max_cycles: int
    max_wall_clock_s: float
    est_cost_usd_low: float
    est_cost_usd_high: float
    est_cycles_low: int
    est_cycles_high: int
    verdict: Literal["fits", "tight", "exceeds"]
    basis: Literal["heuristic", "parent_history"]
    priced: bool


class PreflightFindingView(StrictModel):
    code: str
    severity: Literal["BLOCK", "WARN"]
    stage: str
    message: str = Field(..., max_length=240)
    offenders: list[str] = Field(default_factory=list, max_length=6)
    auto_fix: str = "NONE"


class StructuredHandoff(StrictModel):
    """Validated structured seed that travels with the human-readable directive (`artifax.planner_handoff.v1`).

    The engine never trusts `preflight_digest`: `start_run` re-runs the same preflight on `task_spec_draft`, so a stale or forged
    hand-off fails closed with the same findings. If the user edits `directive_text` the seed is dropped and the prose path runs."""
    schema_version: Literal["artifax.planner_handoff.v1"] = "artifax.planner_handoff.v1"
    directive_text: str = Field(..., max_length=3300)
    task_spec_draft: dict[str, Any]
    physics_profile: Literal["STANDARD", "SHBT_EXTENDED", "AUTO_FRONTIER"] = "STANDARD"
    contract_digest: str
    preflight_digest: str
    repairs_applied: list[str] = Field(default_factory=list, max_length=12)


class DirectiveProposal(StrictModel):
    directive_text: str = Field(..., max_length=3300)
    summary: DirectiveSummary
    task_spec_draft: dict[str, Any] | None = None
    recommended_physics_profile: Literal["standard", "shbt", "auto-frontier"]
    profile_rationale: str = Field(..., max_length=300)
    assumptions: list[str] = Field(default_factory=list, max_length=12)       # 8, plus up to 4 unstated limits
    warnings: list[str] = Field(default_factory=list, max_length=8)
    draft_errors: list[str] = Field(default_factory=list, max_length=4)  # hard lock errors: no executable draft
    failure_guidance: str = Field(default="", max_length=600)   # what the user reads when Auto-fill fails closed
    refines_project_id: str | None = None
    changes_vs_parent: list[str] = Field(default_factory=list, max_length=12)
    assumed_laws: list[str] = Field(default_factory=list, max_length=8)    # governing laws the AI chose
    review_laws: list[str] = Field(default_factory=list, max_length=24)    # newly AI-assumed laws the user must approve
    physics_audit: Literal["not_required", "passed"] = "not_required"       # independent review of those laws
    model_notes: list[str] = Field(default_factory=list, max_length=4)     # deterministic degeneracy notes
    unapplied_changes: list[str] = Field(default_factory=list, max_length=8)   # not asked for: parent value kept
    needs_confirmation: bool = False       # the diff holds a change the follow-up did not ask for
    budget_fit: BudgetFit
    # additive, optional (existing clients and stored proposals stay valid): the engine preflight verdict of this directive
    ready: bool = False
    preflight_digest: str | None = None
    contract_digest: str | None = None
    repairs_applied: list[str] = Field(default_factory=list, max_length=12)
    preflight_findings: list[PreflightFindingView] = Field(default_factory=list, max_length=8)
    handoff: StructuredHandoff | None = None


class PlannerUsage(StrictModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    day_spent_usd: float = 0.0
    day_cap_usd: float = 0.50
    calls_today: int = 0


class PlannerResponse(StrictModel):
    kind: Literal["clarify", "directive", "answer", "refusal"]
    message_md: str = Field(..., max_length=2400)
    questions: list[ClarifyingQuestion] = Field(default_factory=list, max_length=4)
    proposal: DirectiveProposal | None = None
    usage: PlannerUsage
    request_id: str
    assumed_defaults: list[str] = Field(default_factory=list, max_length=12)
    auto_completed: bool = False
    target_action: Literal["new_run", "revision", "ask"] = "new_run"
    tagged_project_id: str | None = None


class RunAccepted(StrictModel):
    project_id: str
    run_id: str | None = None
    intent: Intent
    status: Literal["RUNNING"] = "RUNNING"
    stream_url: str
    estimate: BudgetFit | None = None


class RevisionAccepted(RunAccepted):
    parent_project_id: str
    child_project_id: str
    inherited_context_blake3: str
    parent_task_lock_blake3: str


class ProjectOut(StrictModel):
    project_id: str
    display_name: str
    status: Status
    status_label: str = ""
    verdict: str | None = None
    scope: ScopeBadge = "STD"
    conditional_shbt: bool = False
    cycle: int = 0
    spent_usd: float = 0.0
    cap_usd: float = 0.0
    created_utc: str
    updated_utc: str
    parent_id: str | None = None
    child_count: int = 0
    pinned: bool = False
    archived: bool = False
    origin: str = "web"
    audit_failed: bool = False     # the sealed manifest no longer matches the stored state: nothing shown is certified


class SkippedDirOut(StrictModel):
    name_hint: str
    reason: str


class ProjectListOut(StrictModel):
    projects: list[ProjectOut]
    next_cursor: str | None = None
    skipped: list[SkippedDirOut] = Field(default_factory=list)


class RunView(StrictModel):
    run_id: str
    state: str
    cycle: int
    phase_step: PhaseKey
    worker: Literal["alive", "none"]
    started_utc: str | None = None
    reason: str | None = None


class BudgetView(StrictModel):
    spent_usd: float = 0.0
    cap_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cycles_used: int = 0
    cycles_cap: int = 0
    substantive_cycles_used: int = 0
    retry_cycles_used: int = 0
    wall_clock_s: float = 0.0
    wall_clock_cap_s: float = 0.0
    pct: float = 0.0
    pending_reservations: int = 0


class SimExportStatus(StrictModel):
    allowed: bool
    reason: str | None = None


class ExportAvailability(StrictModel):
    bundle: bool
    sim: SimExportStatus


class LineageView(StrictModel):
    parent_project_id: str
    parent_task_lock_blake3: str | None = None
    detached: bool = False
    ok: bool | None = None
    detail: str | None = None


class ProjectDetailOut(ProjectOut):
    task_id: str | None = None
    regime: str | None = None
    run: RunView | None = None
    budget: BudgetView = Field(default_factory=BudgetView)
    allowed_intents: list[Intent] = Field(default_factory=list)
    export: ExportAvailability = Field(
        default_factory=lambda: ExportAvailability(bundle=False, sim=SimExportStatus(allowed=False, reason="No run"))
    )
    lineage: LineageView | None = None
    assumed_in_core: list[str] = Field(default_factory=list)    # AI assumptions a certified infeasibility rests on
    assumed_values: list[str] = Field(default_factory=list)     # constants, ranges and limits the user did not state
    assumed_laws: list[str] = Field(default_factory=list)       # AI-assumed laws a certified design is conditional on


class LineageAuditView(StrictModel):
    ok: bool | None = None
    detail: str | None = None


class AuditOut(StrictModel):
    ok: bool
    live: bool = False
    checks: dict[str, bool]
    failed: list[str]
    task_lock_blake3: str | None = None
    manifest_blake3: str | None = None
    epistemic_scope: str | None = None
    lineage: LineageAuditView | None = None
    elapsed_ms: int = 0


class TextDocOut(StrictModel):
    project_id: str
    kind: Literal["dossier", "progress_log"]
    content: str
    etag: str
    bytes: int


class SpecRequest(StrictModel):
    """POST /spec body: regenerate on demand (the daily Flash governor still caps spend)."""
    force: bool = True


class TechSpecOut(StrictModel):
    project_id: str
    exists: bool
    stale: bool = False
    modified: bool = False
    markdown: str = ""
    meta: dict[str, Any] | None = None
    day_spent_usd: float | None = None
    day_cap_usd: float | None = None


class ParetoOut(StrictModel):
    model_blake3: str | None = None
    has_model: bool = False
    design_variables: list[DesignVarView] = Field(default_factory=list)
    display_symbols: dict[str, str] = Field(default_factory=dict)  # locked name -> the symbol the user wrote
    objectives: list[ObjectiveView] = Field(default_factory=list)
    points: list[dict[str, Any]] = Field(default_factory=list)
    epistemic_scope: str = "STANDARD_PHYSICS"
    audit_failed: bool = False


class ChatEntryOut(StrictModel):
    seq: int
    ts: str
    role: Literal["user", "assistant", "system", "run", "planner"]
    intent: Literal["start", "resume", "iterate", "ask", "slash"]
    text: str
    run_id: str | None = None
    refs: dict[str, str | None] = Field(default_factory=dict)
    cost_usd: float = 0.0


class ChatPageOut(StrictModel):
    project_id: str
    entries: list[ChatEntryOut]
    has_more: bool = False


class ChatAppend(StrictModel):
    role: Literal["user", "assistant", "system"] = "user"
    intent: Literal["ask", "slash"] = "slash"
    text: str = Field(..., min_length=1, max_length=16000)
    source: Literal["client"] = "client"


class SimulateRequest(StrictModel):
    point: dict[str, float] = Field(..., min_length=1, max_length=64)
    allow_out_of_bounds: bool = False


class ConstraintMargin(StrictModel):
    id: str
    metric: str
    comparator: str
    value: float
    rhs: float
    margin: float
    passed: bool
    unit: str = "1"


class SimulateOut(StrictModel):
    ok: bool
    eval_status: str = "CertifiedInDomain"
    incomplete_model: bool = False
    incomplete_reason: str = ""
    objectives: dict[str, float]
    constraints: list[ConstraintMargin]
    fidelity: str
    badge: ScopeBadge
    conditional_shbt: bool
    out_of_bounds: list[str] = Field(default_factory=list)
    elapsed_ms: int = 0
    tokens: Literal[0] = 0
    display_symbols: dict[str, str] = Field(default_factory=dict)  # locked name -> the symbol the user wrote
    point: dict[str, float] = Field(default_factory=dict)     # the full point that was evaluated
    defaulted: list[str] = Field(default_factory=list)        # variables not supplied: set to the box midpoint


class Blocker(StrictModel):
    code: str
    message: str
    fix: str


class TierView(StrictModel):
    model: str | None = None
    priced: bool = False
    source: str = "unset"


class CargoStatus(StrictModel):
    present: bool
    version: str | None = None


class PresetView(StrictModel):
    id: str
    label: str
    max_cost_usd: float
    max_cycles: int
    max_wall_clock_s: float


class HealthOut(StrictModel):
    status: Literal["ok"] = "ok"
    version: str
    native_core: bool
    z3_available: bool
    cargo_present: bool
    shbt_seal_ok: bool
    runner: Literal["process", "thread"]
    active_runs: int = 0


class ConfigOut(StrictModel):
    version: str
    runner: Literal["process", "thread"]
    projects_dir_label: str
    provider: str | None = None
    tiers: dict[str, TierView]
    api_key_present: bool
    api_key_env: str | None = None
    cargo: CargoStatus
    presets: list[PresetView]
    planner: PlannerUsage
    token_required: bool
    max_run_cost_usd: float
    blockers: list[Blocker]


class ProbeOut(StrictModel):
    ok: bool
    provider: str
    model: str
    latency_ms: int
    usage: PlannerUsage


class ProfileCapability(StrictModel):
    id: Literal["standard", "shbt", "auto-frontier"]
    label: str
    epistemic_scope: str
    available: bool
    reason: str | None = None


class ShbtCapability(StrictModel):
    available: bool
    pack_blake3: str | None = None
    seal_ok: bool


class CapabilitiesOut(StrictModel):
    physics_profiles: list[ProfileCapability]
    shbt: ShbtCapability
    functions: list[str]
    comparators: list[str]
    unit_grammar_examples: list[str]
    limits: dict[str, int]
    export_langs: list[Literal["rust", "python", "cpp20"]]


class TrashItemOut(StrictModel):
    name: str
    project_id: str
    trashed_utc: str
    age_hours: float


class TrashListOut(StrictModel):
    items: list[TrashItemOut]


class TrashPurgeRequest(StrictModel):
    confirm: str


class TrashPurgeOut(StrictModel):
    purged: list[str]
    kept: list[str]


class TrashRestoreOut(StrictModel):
    restored_project_id: str
