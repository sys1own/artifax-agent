# Tagged-Project Follow-Ups, Linked Revisions & Universal Auto-fill & Run Verification Report

## 1. Root Causes Identified & Fixed Universally

### 1.1 Turn-2 `Ask` Hijack & Stateless Clarification Sessions
- **Frontend (`artifax_agent/static/app.js`):**
  - `sendDirective` lacked a sticky clarification session (`state.activePlanSession`), so short replies or chip answers after a tagged-project clarification card could fall through to `resolveAutoIntent` (`Ask` / `Iterate`) or drop `clarification_state` and session metadata (`taggedProjectId`, `mode`, `originalPrompt`).
  - **Fix:** Added `state.activePlanSession` (tracking `mode`, `taggedProjectId`, `targetAction`, `history`, `pendingQuestions`, `clarificationState`, `originalPrompt`, `round`, `card`). Replies inside the card or main composer stay strictly bound to the active planning session until completed, cancelled via **Cancel plan**, escaped via an explicit slash command (`/status`, `/audit`, `/spec`, `/dossier`, `/pareto`, `/probe`, `/export`), or cleared on project switch/untag.
- **Backend (`artifax_agent/web/schemas.py`, `artifax_agent/web/planner.py`, `artifax_agent/web/server.py`):**
  - `PlannerRequest.mode` only accepted `"draft"` or `"ask"`, and `PlannerService.plan` never protected active clarification continuations from being evaluated under `MODE: ask` (Rule 7 read-only record lookup). `PlannerResponse` also lacked explicit routing metadata (`target_action`, `tagged_project_id`).
  - **Fix:** Added `"iterate"` to `PlannerRequest.mode`, added `_resolve_planner_mode` to keep any active clarification session (`clarification_state` or prior assistant clarification turn) sticky in planning mode while keeping standalone `mode="ask"` read-only, and added `target_action` (`"new_run" | "revision" | "ask"`) and `tagged_project_id` to `PlannerResponse`.

### 1.2 Parent Context Gaps & Contradictory Clarification Chips
- **Lineage & Planner Digest (`artifax_agent/service/lineage.py`, `artifax_agent/web/planner.py`):**
  - `build_inherited_context` omitted `physics_profile`, objective/constraint `definition_expr`, `rhs_expr`, `governing_equations`, component input/output certified domain boxes, Pareto sample anchors, and `0x17` infeasibility MUS cores; `build_context_digest` omitted `TECH_SPEC.md` modeling gaps/recommendations.
  - `PLANNER_SYSTEM_PROMPT` Rule 2 lacked directional option hygiene, allowing contradictory suggestions such as `"0.01 m (keep current)"` or `"0.02 m"` when relaxing a positive lower bound below `0.01 m`.
  - **Fix:** Enriched `model_summary` and `build_context_digest` (capped strictly within 3,000 tokens), added directional validity rules to `PLANNER_SYSTEM_PROMPT`, and added deterministic `_sanitize_clarify_questions` to strip contradictory options (`keep current`, non-positive, or wrong-direction bounds) and synthesize clean interior SI options when needed.

### 1.3 Tagged `Auto-fill & Run`, Structured `/revisions` Handoff & Revision Execution
- **Tagged Auto-Complete (`artifax_agent/web/planner.py`):**
  - Added `TAGGED_REVISION_AUTO_COMPLETE_ADDENDUM`, relaxed assumption minimum to `1-8` for tagged revisions (versus `3-8` for fresh open-ended tasks), and passed `is_revision=True` to `_open_ended_errors` and `placeholders=False` to `run_engine_preflight` so valid revisions preserving parent constants and cardinality pass cleanly.
- **Universal `Auto-fill & Run` & Revision Launch (`artifax_agent/static/app.js`, `artifax_agent/static/styles.css`):**
  - Ensured every `kind === "clarify"` card renders **Auto-fill & Run** alongside **Cancel plan**, transitions status cleanly (`Resolving specs…` -> `Launching revision…` / `Launching run…`), renders XSS-safe `Assumed defaults (N)` via `textContent`, and routes both `Auto-fill & Run` and **Run Linked Revision** directly to `POST /api/v1/projects/{parent_id}/revisions` with `task_spec_draft`.
- **Structured `/revisions` Preflight & Parent Immutability (`artifax_agent/web/server.py`, `artifax_agent/web/project_store.py`, `artifax_agent/service/lifecycle.py`):**
  - Fixed `post_revision` and `start_run` to strip `[ARTIFAX-LINEAGE v1]` before running `run_engine_preflight` with `placeholders=False` and the requested physics profile, while preserving the sealed lineage header in `raw_goal_text` and recording `changes_vs_parent.json`.
  - Added `write_if_missing=False` to `ProjectStore.read_meta` for `post_revision` so even CLI-created parents remain 100% strictly read-only.
- **FSM Recertification & Cycle Brief (`artifax_agent/control/widened_recert.py`, `artifax_agent/control/fsm.py`, `artifax_agent/control/cycle_brief.py`):**
  - Generalized `widened_recert._rederive_bound` to re-derive multiple envelope conditions over widened boxes.
  - Guarded `PARENT_COMPONENT_RECERTIFICATION` in `fsm.py` so parent components whose output ports have modified child `definition_expr` / `governing_equation` formulas are skipped rather than recertifying stale physics.
  - Updated `cycle_brief.build_brief` to separate already-recertified active parent components from pending ones so the reasoning tier focuses on open bottlenecks.

---

## 2. Live Real-Browser Verification Scorecard (`artifax serve --runner process` + Chromium + DeepSeek)

All three live scenarios ran end-to-end in headless Chromium against `http://127.0.0.1:8765` with `--runner process`, DeepSeek (`deepseek-v4-pro` / `deepseek-flash`), and strict CSP/external-request guards.

| Scenario | Project ID | Verdict | Cycles | Audit Exit | Lineage / Parent SHA-256 | Input / Output Tokens | Reconciled USD (SQLite == JSONL) |
|---|---|---|---:|---:|---|---|---:|
| **S1: Base 2-Layer Cryogenic Stack** | `design-a-steady-state-2-layer-planar-cryogenic-t-de5c` | `PARETO_CONVERGED_CERTIFIED` | 4 | `0` | Parent baseline (`DESIGN_DOSSIER.md` + `TECH_SPEC.md` present) | `9,183` / `7,139` | `$0.018821` (parity `True`, `0` `PENDING`) |
| **S2: Exact Follow-Up Repro (Chip Reply)** | `design-a-steady-state-2-layer-planar-c-r1-47c9` | `PARETO_CONVERGED_CERTIFIED` | 4 | `0` | `ok: true` (`parent unchanged`), parent SHA-256 100% identical | `3,880` / `3,248` | `$0.005062` (parity `True`, `0` `PENDING`) |
| **S3: Design-Gap Follow-Up (`Auto-fill & Run`)** | `design-a-steady-state-2-layer-planar-c-r2-7400` | `PARETO_CONVERGED_CERTIFIED` | 5 | `0` | `ok: true` (`parent unchanged`), parent SHA-256 100% identical | `4,562` / `3,736` | `$0.005852` (parity `True`, `0` `PENDING`) |
| **Flash Planner Totals (S2 + S3 turns)** | `.artifax-web/planner` | — | — | — | — | `34,840` / `3,812` | `$0.015026` (`0` `PENDING`) |
| **Cumulative Total** | — | **ALL CERTIFIED** | — | **All `0`** | **100% Immutable** | `52,465` / `17,935` | **`$0.044761` / `$0.85` cap (5.3%)** |

### Key Behavioral Checks
- **Browser Hygiene:** `0` console errors, `0` CSP/page errors, `0` external network requests, `0` horizontal overflow/clipping on clarification card controls.
- **Scenario 2 (Exact Transcript Repro):**
  - Clarification chips rendered: `['0.005 m', '0.002 m', '0.001 m', '0.0005 m']` (strictly `< 0.01 m` and `> 0`; zero `"keep current"` or `>= 0.01 m` options).
  - Clicking `0.005 m` + **Continue** stayed in revision-planning mode (zero `Ask` hijack) and launched `POST /revisions` via **Run Linked Revision**.
  - **Parent vs. Child Pareto Delta:** Minimum total thickness at `q_flux = 150.0 W/m^2` improved from `0.05085 m` (`d_1 = 0.04085 m`, `d_2 = 0.01 m`) in S1 to `0.047725 m` (`d_1 = 0.042725 m`, `d_2 = 0.005 m`) in S2; knee improved from `q_flux = 66.17 W/m^2` (`d_tot = 0.1074 m`) to `q_flux = 63.88 W/m^2` (`d_tot = 0.1080 m`), while S1's knee remained feasible.
- **Scenario 3 (Design-Gap Extension via Instant `Auto-fill & Run`):**
  - Clicked **Auto-fill & Run** once with zero answers on the follow-up clarification card.
  - Rendered **AI-completed** badge and collapsible `Assumed defaults (3)` (`rho_1 = 80.0 kg/m^3`, `rho_2 = 150.0 kg/m^3`, `m_areal_max = 45.0 kg/m^2`), and automatically launched `POST /revisions` with zero extra clicks.
  - Preserved all unchanged parent constants and bounds verbatim while certifying the new `constraint_areal_mass_leq_45` (`m_areal <= 45 kg/m^2`) across all 116 Pareto points with zero `STALLED_CIRCUIT_BREAKER`.

---

## 3. Permanent Offline Regression Tests & Hard-Gate Results

Added three zero-token offline test suites:
- `tests/artifax/web/test_followup_revisions.py` (3 tests)
- `tests/artifax/test_revision_execution_robustness.py` (4 tests)
- `tests/artifax/web/test_followup_ui_playwright.py` (4 Playwright desktop + mobile browser tests)

Post-cleanup offline hard-gate results:
- `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json`: **empty** (zero frozen-core edits)
- `node --check artifax_agent/static/app.js`: **pass (exit 0)**
- `ruff check hypo_verify artifax_agent tests --select F821,PLW1514`: **pass (0 errors)**
- `cargo test --workspace --release`: **97 passed, 0 failed** (22 `artifax_sim_runtime` + 75 `hypo_verify_native`)
- `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/test_two_stage_llm_separation.py tests/artifax/web/ -q`: **215 passed, 0 failed**
- `PYTHONUTF8=` (unset) `pytest tests/artifax/ --ignore=tests/artifax/web -m "not live" -q`: **611 passed, 0 failed**
