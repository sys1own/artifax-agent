# Comprehensive Live Edge-Case Audit: `Auto-fill & Run`, `@project:<id>` Follow-Ups, Engine and Web UI

- Date: 2026-12-22
- Commit audited: `df9952880e3515c01e2b8206475499018930b2b3` (`main`)
- Mode: strictly read-only. No production code, Rust crate, static asset, test or frozen-core file was modified. Nothing was committed or pushed.
- Live surface: `artifax serve --provider deepseek --runner process` on loopback, driven by Chromium through Playwright; CLI for C1 and C2.

---

## 1. Executive Summary and Operational Readiness Verdict

**Verdict: `CONDITIONALLY_OPERATIONAL`.**

Safe to rely on today:

- Goal-mode runs and CLI runs where the user states the equations, constants and bounds.
- The exercised linked-revision paths (chip reply, follow-up `Auto-fill & Run`), with parent immutability.
- Sealing, audit, tamper detection, delete guard, billing reconciliation and simulator exports.

Not safe without a human reading every assumption:

- **`Auto-fill & Run` when the planner has to invent physics.** It produced one draft that satisfies the user's limit vacuously (not launched), one run that stalled on a dimensionally wrong sealed law, and one law that later yielded a certified infeasibility for a request that is feasible.

| Severity | Count | Meaning used here |
| --- | --- | --- |
| P0 | 2 | A wrong result can be sealed or certified and presented as authoritative |
| P1 | 6 | A headline flow does the wrong thing, ignores the user, or burns spend and fails |
| P2 | 6 | A narrower flow fails, or the UI shows wrong or unrendered information |
| P3 | 6 | Cosmetic, wording, reporting precision, friction |

### Spend

| Measure | Value |
| --- | --- |
| Reconciled live spend (all billing ledgers, planner and runs) | **$0.296267** of the $2.00 cap |
| Tokens (input / output) | 365,729 / 91,353 |
| Planner daily ledger (subset of the above) | $0.085137 of the $0.20 planner cap |
| Provider balance change over the audit (cross-check) | about $0.11 (account level, so not isolated to this audit) |

The pricing file held peak-hour rates (`deepseek-v4-pro` $1.32/$3.96, `deepseek-flash` $0.30/$1.20 per million tokens). The live runs fell in off-peak hours, so the ledger figure is a conservative upper bound.

### Test scorecard

| Test | Result |
| --- | --- |
| A1 thermal ceiling | **FAIL** (`STALLED_CIRCUIT_BREAKER`; first draft neutralised the user limit) |
| A2 partial answer then Auto-fill | **PASS** (with a physics-quality caveat) |
| A3 user impossibility | **PASS** on the verdict; hidden defect in the sealed lock |
| B1 base run and chip-reply revision | **PASS** |
| B2 design-gap follow-up, Auto-fill | **PASS** (the new component came from the planner's equation, not from Pro) |
| B3 recover infeasible parent | **FAIL** (child certified infeasible for an AI-assumed reason) |
| B4 Ask, slash commands, Cancel plan | **PARTIAL** (bare `/probe` returns HTTP 422) |
| C1 implicit balance with rational SI exponent | **PASS** |
| C2 epistemic boundary | **PASS** (SHBT escalation path not exercised) |
| C3 resilience, rendering, exports, guards | **PARTIAL** (rendering defects and a phantom run card) |

---

## 2. Offline Baseline Scorecard (S0)

Gates ran on a clean local clone of the audited commit, outside the working tree.

| Gate | Result |
| --- | --- |
| `cargo test --workspace --release` | exit 0; **97 passed** (22 + 75), 0 failed, 0 ignored |
| `node --check artifax_agent/static/app.js` | exit 0 |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | exit 0; all checks passed |
| `PYTHONUTF8= pytest -m "not live" -q` | exit 0; **2637 passed, 1 skipped, 3 deselected**, 0 failed (1841.6 s) |
| `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/` | exit 0; **234 passed** |

`git status --short` was clean at the start, after server boot and before this report was written.

---

## 3. Live Test Matrix

"Ground-truth error" is the maximum relative difference between certified Pareto objectives and an independent Python evaluation of the sealed laws (closed form, dense grid, or `scipy.optimize.brentq` for implicit equations). "Browser" lists `console` errors, `pageerror`s and external-origin requests. Each web run's SSE stream ended with one `ERR_ABORTED`, which is the normal close of the event source.

| Test | Prompt and surface | Planner turns and preflight | Cycles, verdict | Coverage | Ground-truth error | `audit` exit | Browser | PENDING | USD |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A1 (first prompt) | Web: supersonic nozzle and combustor, T <= 1600 K, "Fill in any missing details" | 1 turn, `ready` at once; not launched | n/a | n/a | draft is vacuous (P0-1) | n/a | 0 | 0 | 0.0151 |
| A1 (short prompt) | Web: compact rocket combustor and nozzle, wall <= 1600 K | 4 questions, Auto-fill with 0 answers, 8 assumed defaults | 12, `STALLED_CIRCUIT_BREAKER` | none certified | n/a | 0 | 0 | 0 | 0.1396 |
| A2 | Web: flywheel rotor, no numbers | 4 questions; 1 chip; round 2 asked only the other 3 at $0; Auto-fill | 6, `PARETO_CONVERGED_CERTIFIED` | 100% | 0.0 (1 point) | 0 | 0 | 0 | 0.0227 |
| A3 | Web: Betz rotor, C_p >= 0.65 | 1 question (raw diagnostic); Auto-fill; "kept exactly" warning | 1, `DEFINITIVE_INFEASIBILITY_CERTIFIED` | n/a | max C_p = 16/27 < 0.65, confirmed | 0 | 0 | 0 | 0.0207 |
| B1 base | Web, planner off: 2-layer cryogenic stack | goal mode | 4, `PARETO_CONVERGED_CERTIFIED` | 100% / 100% | 0.0 (116 points) | 0 | 0 | 0 | 0.0108 |
| B1 revision | Web, `@project`, chip `0.005 m` | 1 question, 4 valid chips; `POST /revisions` | 4, `PARETO_CONVERGED_CERTIFIED` | 100% / 100% | 0.0 (114 points) | 0, lineage ok | 0 | 0 | 0.0119 |
| B2 | Web, `@project`, areal-mass gap, Auto-fill | 3 questions; Auto-fill; `POST /revisions` with no extra click | 5, `PARETO_CONVERGED_CERTIFIED` | 100% / 100% | 0.0 (114 points) | 0, lineage ok | 0 | 0 | 0.0167 |
| B3 | Web, `@project:<A3>`, relax to C_p >= 0.45 | 1 turn, `ready`; false "your stated limits" warning | 4, `DEFINITIVE_INFEASIBILITY_CERTIFIED` | 100% / 100% | certificate is right for the sealed law, wrong for the request | 0, lineage ok | 0 | 0 | 0.0134 |
| B4 | Web: `/status`, `/audit`, `/probe`, Ask, Cancel plan | slash commands make 0 planner calls | no run launched | n/a | Ask answers match the record | n/a | one 422 console error | 0 | 0.0084 |
| C1 | CLI: busbar plate, implicit balance, `W/(m^2*K^(5/4))` | `INIT_LOCK` sealed first time | 3, `PARETO_CONVERGED_CERTIFIED` | 100% / 100% (53/53) | objectives 0.0; slack 2.4e-9 K | 0 | n/a | 0 | 0.0108 |
| C2 `auto-frontier` | CLI: finite-time Landauer, E <= 5e-26 J at 10 mK | correct 3-member MUS | 1, infeasible (exit 2) | n/a | floor 9.57e-26 J, confirmed | 0 | n/a | 0 | 0.0106 |
| C2 `shbt` | CLI: same goal | same MUS | 1, infeasible (exit 2) | n/a | same | 0, `0x18` checked | n/a | 0 | 0.0155 |
| C3 | Web and API | no model calls | n/a | n/a | exports: 0.0 | see below | 0 | 0 | 0 |

### Numeric details

- B1 extremes: minimum heat flux 35.68 W/m^2 (equals 223/6.25). Minimum total thickness 0.05085 m.
- B1 revision: minimum total thickness fell from 0.05085 m to **0.047725 m** (analytic value) with `d_2 >= 0.005`. Minimum heat flux stayed at 35.68 W/m^2.
- B2: the 20 kg/m^2 budget is active and raises minimum heat flux to 68.4399 W/m^2 (analytic value).
- C1: certified minimum area 0.3195632538 m^2 against an analytic 0.3195632538 m^2 (difference 2e-16). Certified minimum emissivity 0.6624706006 (difference 3e-11). Only **4.75%** of the box is feasible. The solver is `DEUFLHARD_NEWTON_ANDERSON`; differential parity maximum relative error is 9.9e-16. No false `0x17`.
- Optimizer approximation (information only): some certified frontier points are dominated by dense-grid points by at most 0.3% to 0.7% of the objective range.

### B1 verification detail

- Chips offered: `0.005 m`, `0.002 m`, `0.001 m`, `0.0005 m`. All are positive and below 0.01 m; there is no "keep current" chip.
- `Auto-fill & Run` is shown on the follow-up card. At 1280x800 and 760x800 no control is clipped or overlapping, and the page does not scroll sideways.
- No "That is not in the project record" reply.
- Parent SHA-256 manifest (51 files, excluding `chat_history.jsonl`, `-wal`, `-shm`) is identical after B1 and after B2.
- `changes_vs_parent` for the revision: only `d_2.lo` changed numerically (plus reworded descriptions, P3-5).

### C3 detail

| Check | Result |
| --- | --- |
| Reload during a live run (A2, cycle 4) | cycle-done lines 1 to 6 with no duplicates; counter `6 / 40`; no raw JSON or Cargo output |
| `bundle.zip` | `audit` exit 0 after following `VERIFY.md` step 2 (exit 5 before it, P3-6) |
| `sim.zip` Python, Rust, C++20 | all build and run; all 116 B1 Pareto points reproduced with 0.0 relative error |
| Ledger against SQLite, every live workspace | parity everywhere; 0 `PENDING`; 0 dangling; reserved $0 |
| `DELETE` parent with children | `409 HAS_CHILDREN` naming both children |
| One byte flipped in a vault artifact (copy) | `audit` exit 6 (`VAULT_DIGEST_MISMATCH`); revision returns `409 PARENT_AUDIT_FAILED`; no child created |
| KaTeX and Markdown | no `.katex-error`; two rendering defects (P2-4) |

---

## 4. Deep Dive: `Auto-fill & Run` Reliability

**Thermal-ceiling behaviour.** No `AUTO_MODEB_BOX_INFEASIBLE` reached the user in A1, and no mid-identifier truncation such as `A_e_` was seen. The user's `<= 1600 K` appeared verbatim in both drafts. The failure is elsewhere:

- In the first draft the limit was applied to a locked constant equal to 1600 K, while the computed chamber temperature was at least 2633 K (P0-1).
- In the launched draft a coolant pressure-drop law had the wrong dimension and was sealed unchecked (P1-1).
- Of 12 cycles, 3 committed. 4 were `PROPOSAL_UNTRANSLATABLE`, 3 `FALSUM_INCONCLUSIVE_UNVERIFIED` and 2 `REJECTED_L1_UNIT_DIMENSION_MISMATCH`. This was the only live test that exercised the Pro proposal loop, so it is the only yield sample.

**Partial-answer determinism.** A2 behaved as designed: round 2 asked only the three unanswered questions, cost $0, and the chosen objective chip survived into the locked `TaskSpec`. The same short-circuit ignores typed free-text replies (P1-6).

**User-impossible passthrough.** A3 kept `C_p >= 0.65` and certified the minimal, correct core `[box:a, definition:C_p, constraint:cp_floor]`. The passthrough also skips every check on the AI's own assumptions, which let a wrong tip-speed law through (P0-2).

**Assumption quality** (A2, B2, A3):

- A2 assumed a solid-disk inertia (`J = 1/2 m R^2`) for a thin rim (about `m R^2`), so stored energy is understated by about half.
- A2 stress and tip-speed constraints are inactive everywhere, so the "Pareto front" is one point.
- B2 described `rho_1 = 200 kg/m^3` as a "low-density aerogel-type" layer, while its own clarification chips offered 60 kg/m^3 for that description.

---

## 5. Deep Dive: Follow-Ups and Linked Revisions

| Aspect | Observed |
| --- | --- |
| Session continuity | Chip reply stayed in the plan session and launched a revision. Cancel plan released the session. Cancel does not clear the message history (P1-2). |
| Directional chips | Correct in B1. The question text was garbled (P3-3). |
| Follow-up `Auto-fill & Run` | B2 launched `POST /revisions` in one click with `AI-completed` and `Assumed defaults (3)`. |
| Bound widening coverage | 100% of the widened box, no sliver contraction. |
| Gap-hypothesis composition | B2 added `rho_1`, `rho_2`, the areal-mass law, constraint and subsystem, and compiled `def_areal_mass_upper_bound`. The revision made one model call (the technology specification). **No Pro hypothesis was generated**, because the planner supplied the closed form. |
| Infeasible-parent recovery | Permitted correctly from a `0x17` parent, but the child stayed infeasible (P0-2). |
| Parent immutability | Held in every case (SHA-256 manifests and `lineage.ok`). |
| Preservation of unchanged values | Held in the live runs. **Nothing enforces it** when the follow-up contains words such as "relax" or "lower" (P1-5). |

---

## 6. Detailed Issue Register

All root causes are under `artifax_agent/`. **No issue or proposed fix touches the frozen `hypo_verify/` core.** "Offline reproduction" means zero tokens: a scripted fake planner, and for UI cases the real `app.js` in Chromium with mocked API responses.

### P0-1. A user limit can be satisfied vacuously

- **Reproduce:** planner on; submit the A1 first prompt.
- **Evidence (live):** `ready` on turn 1. Sealed-to-be constant `T_tot = 1600 K` with constraint `T_tot <= 1600 K`, which is always true. The same draft computes `T_ch = T_in + eta_c*Q_heat/c_p` with `T_in = 2100 K`, so `T_ch` is at least 2633 K and up to about 18,100 K over the box. The constraint description says `T_tot` equals `T_ch`. Offline, `run_engine_preflight` returned no blocks and `draft_to_task_spec` sealed it. It was not launched.
- **Root cause:** `web/provenance.py:349-369` (`lost_user_limits`) accepts any constraint with a matching comparator and value, even when its metric depends on no design variable. `web/planner.py:625-641` rejects constant objectives but not constant constraints.
- **Fix (universal):**
  1. In the box model, compute the design variables each hard constraint's metric depends on, through definitions, governing equations and implicit unknowns.
  2. If the set is empty, block with a new finding `CONSTRAINT_INDEPENDENT_OF_DESIGN`, in both planner preflight and engine preflight.
  3. In `lost_user_limits`, count a limit as kept only through a constraint that depends on the design (the existing variable-bound branch stays).
- **Offline test:** fixture of this draft expects a block and a lost-limit entry; a design-dependent temperature constraint passes; a limit expressed as a variable bound passes.
- **Live test:** repeat the prompt; every sealed hard constraint depends on at least one design variable.

### P0-2. AI assumptions can produce a certified infeasibility that is reported as the user's

- **Reproduce:** run A3, then tag it and ask to relax to `C_p >= 0.45`.
- **Evidence (live):**
  - The A3 planner sealed `V_tip = 2*pi*lambda_ratio*V_wind` (tip speed is `lambda_ratio*V_wind`) and an assumed `tip_speed_max = 80 m/s`. The law gives at least 226 m/s over the box.
  - A3 showed `tip_speed_max` as assumed, but not the law.
  - B3 then certified certificate `4766da3e15e9` with the core `[box:V_wind, law:V_tip, constraint: V_tip <= 80]`. `C_p` is not in it.
  - The planner warned: "Your stated limits cannot all hold under the stated physics." That is false. With `V_tip = lambda_ratio*V_wind` (36 to 72 m/s) the request is feasible.
- **Root cause:**
  - `web/planner.py:1862-1871` returns no errors once the user's constraints alone are infeasible, so the remaining assumptions are never checked.
  - `web/provenance.py:263-266` classifies any constraint that matches the parent as user-stated (similarly for constants and bounds at lines 247 and 256), so a parent's AI assumption becomes "the user's" in the revision.
  - `web/planner.py:2105-2107` words the warning accordingly.
- **Fix (universal, no certificate change):**
  1. Allow passthrough only if the draft **without** the user's impossible constraints is itself feasible. Otherwise keep repairing assumed values.
  2. Persist the provenance of every constant, bound, constraint and law at seal time in web metadata, and inherit it into revisions. Assumed items stay assumed.
  3. Name in the warning which items are user-stated and which are assumed.
  4. When a `0x17` core contains an assumed item, the verdict card says "infeasible given these assumptions", lists them, and offers to revise them.
  5. Show assumed laws, not only assumed values, under "Assumed defaults".
- **Offline test:** A3 draft fixture does not pass through; a parent with assumed `tip_speed_max` keeps that label in the revision; a purely user-stated impossibility still passes through.
- **Live test:** A3 still certifies `0x17`; B3 ends `*_CERTIFIED` with exit 0.

### P1-1. Dimension check silently skipped, so a wrong law is sealed and the run stalls

- **Reproduce:** A1 short prompt, then `Auto-fill & Run`.
- **Evidence (live):** sealed `dP_cool = m_dot_c * L_ch / (rho_c * K_perm * A_ch)` declared in Pa; its dimension is 1/s. Viscosity `mu_c` was declared and never used. Cycle 2 reported `L1_UNIT_DIMENSION_MISMATCH` on it. Verdict `STALLED_CIRCUIT_BREAKER` at cycle 12 after $0.132365.
- **Root cause:** `composition/rhs_expr.py:435-465` (`symbol_units_from_task`) omits governing-equation left-hand symbols such as `A_ch`. Lines 476 and 482 then skip the check whenever any symbol is unknown.
- **Fix:** register units for bare-symbol governing-equation left-hand sides. Where a symbol is still unknown, record a finding instead of skipping silently. Run the same check in planner preflight so the repair turn sees it. The function also runs at gate time, so replay sealed workspaces before release, to confirm resume is unaffected.
- **Offline test:** this definition with `A_ch` from an equation raises a dimension error at lock; the version with `mu_c` locks.
- **Live test:** repeat the prompt; no `L1_UNIT_DIMENSION_MISMATCH` on a locked definition.

### P1-2. After Cancel plan, `Auto-fill & Run` plans the cancelled goal

- **Reproduce (offline, browser):** submit goal A, press Cancel plan, submit goal B, press `Auto-fill & Run` on the new card.
- **Evidence:** the request `draft` is goal A.
- **Root cause:** `static/app.js:1277-1284` (`originalPlannerGoal` returns the first user message), used at `1470-1471`; Cancel (`1621-1636`) does not reset the history, which is cleared only when the tag changes (`799-803`).
- **Fix:** store the originating goal on each plan session and card, and read it from there. Clear `plannerMessages` when a session is cancelled or completed.
- **Offline test:** Playwright case above asserts goal B. **Live test:** add it to B4.

### P1-3. A new-run card launches a revision of whatever is tagged at click time

- **Reproduce (offline, browser):** plan a new design, tag another project, press that card's Run button. Or press the same button twice.
- **Evidence:** `POST /api/v1/projects/<tagged>/revisions`. A second press posts a revision of the project the first press created.
- **Root cause:** `static/app.js:1798` falls back to `state.taggedId`.
- **Fix:** fix the parent (or "no parent") when the card is rendered, use only that, and disable the button after a successful launch.
- **Offline test:** both cases assert `POST /run` once. **Live test:** covered by the same browser flow.

### P1-4. The Physics selector is ignored on planner launches

- **Reproduce (offline):** choose Auto-frontier or SHBT, then plan and `Auto-fill & Run`.
- **Evidence:** the proposal says `recommended_physics_profile: "standard"` and `/run` is posted with `standard`.
- **Root cause:** `static/app.js:1795` prefers the recommendation, which defaults to `standard`; the planner does not echo the requested profile.
- **Fix:** the server sets the recommendation to the requested profile when it is not the default. The client overrides an explicit user choice only after telling the user.
- **Offline test:** planner unit test per profile and a Playwright payload assertion. **Live test:** one `auto-frontier` plan asserting the run manifest profile.

### P1-5. A tagged revision can silently change locked parent values

- **Reproduce (offline):** follow up "relax the lower bound of d_2, keep everything else unchanged" and return a draft that also changes `k_1` 0.03 to 0.02 and the flux cap 150 to 500.
- **Evidence:** `ready=True` with and without auto-complete; the only warning is that constraints are inactive. The live planner behaved correctly in B1 and B2, so this is a missing guard rather than an observed corruption.
- **Root cause:** `web/provenance.py:371` disables all parent-constraint protection when the follow-up matches `_RELAX_RE` (line 48, which includes "lower", "reduce", "change"). `service/lifecycle.py:272-299` records `changes_vs_parent` and enforces nothing on the planner path.
- **Fix:** derive the items the follow-up and answers actually target (names and descriptions), pin all other constants, bounds, constraints and laws to the parent, and show the diff on the card before launch. Require confirmation for any change outside the target set.
- **Offline test:** the fixture above is blocked or restored; the B1 follow-up passes with only `d_2.lo`. **Live test:** B1 and B2 assert the numeric diff.

### P1-6. Typed replies to a multi-question card are ignored

- **Reproduce (offline):** answer one of three questions, then type a reply twice.
- **Evidence:** the same two questions return each time with **0 model calls**.
- **Root cause:** `web/planner.py:1702-1713` short-circuits whenever any answer exists and questions remain; `static/app.js:1916-1923` records typed text as an answer only when exactly one question is pending.
- **Fix:** take the short-circuit only when this turn added a structured answer. Otherwise send the text to the planner with the clarification state.
- **Offline test:** a typed reply causes one model call and the question list changes. **Live test:** type a two-part answer in a round-2 card.

### P2-1. Some certified parents cannot be revised through Auto-fill

- **Evidence (offline):** a parent law using `exp()` fails with `AUTO_MODEB_TRANSCENDENTAL_EXPRESSION`; a parent constant in MPa fails with "express values and bounds in coherent SI". Each fails closed after 4 planner calls.
- **Root cause:** `web/planner.py:575-586` and `342-363` judge inherited content as if newly invented.
- **Fix:** exempt laws and constants that equal the sealed parent's.
- **Test:** both fixtures reach `ready`; a newly invented transcendental law is still rejected. Live: revise one such parent.

### P2-2. The planner rejects implicit balances that the engine supports

- **Evidence (offline):** a user-stated busbar balance fails Auto-fill with `AUTO_MODEB_UNBACKED_METRIC` / `SYMBOL_NOT_CLOSED` after 4 calls. A direct plan asks: "The draft still violates PLANNER_DRAFT_INVALID: Use 2–3 objectives, 3–5 design variables and 1–3 physical sanity constraints; got (2, 2, 1). How should it be restated?" C1 shows the engine solves such a balance.
- **Root cause:** `web/planner.py:597-623` forbids cycles regardless of who wrote them; `342-363` applies invented-draft size limits to a user-specified problem; `2114-2132` turns validator text into a question.
- **Fix:** allow implicit relations the user wrote; apply size limits only to planner-invented content; never show validator codes as questions.
- **Test:** the busbar fixture reaches `ready`. Live: run the C1 goal through `Auto-fill & Run`.

### P2-3. Tagging a finished project shows a phantom run card

- **Reproduce (live):** load the page and tag the completed B1 project.
- **Evidence:** card reads `$0.00 / $0.00 (0%)`, `Cycle 0`, with **Pause and Stop enabled**. The API reports `CERTIFIED_PARETO`, cycle 4, $0.0108.
- **Root cause:** `static/app.js:1235-1245` creates the card when `detail.run` exists but fills it only from a stream, which starts only for `RUNNING`.
- **Fix:** hydrate the card from `detail` (verdict, cycle, budget) and enable Pause and Stop only for `RUNNING`.
- **Test:** Playwright against a seeded completed workspace; live: repeat the step.

### P2-4. Two math-rendering defects in the Inspector

- **Evidence (live, C1):**
  - The dossier emits `(T_s - T_amb)^(5/4)` in LaTeX without braces, so only `(` is superscripted.
  - The technology specification shows literal `$0.319563$` and `$0.95$`.
- **Root cause:** `docs_writer/dossier.py:85-86` braces only numeric exponents; `static/app.js:165` and `237` treat a closed `$number$` pair as currency.
- **Fix:** brace balanced parenthesised exponents as `^{...}`. Treat `$...$` as currency only when text follows the number inside the pair.
- **Test:** unit test for `^(5/4)` and `^(-1)`; `renderMarkdown("$0.95$")` renders math while "`$1.50 and $2`" stays text. Live: C3 inspection of C1. Unit strings such as `m^2` in tables are also shown with a raw caret; format them in the same pass.

### P2-5. `/probe` fails bare and silently invents missing inputs

- **Evidence (live):** bare `/probe` returns `422 body.point: Dictionary should have at least 1 item after validation, not 0`. `/probe d_1=0.1` succeeds as `CertifiedInDomain` with 51.46 W/m^2 and `d_tot = 0.18`, having set `d_2 = 0.08` without saying so.
- **Root cause:** `static/app.js:1860-1870`; `web/schemas.py:443`; `service/readonly.py:348` fills missing variables with midpoints.
- **Fix:** bare `/probe` prints usage with variable names and bounds; the response echoes the full point used and marks defaulted values.
- **Test:** API test for a partial point; Playwright for bare `/probe` with no console error.

### P2-6. Degenerate or weak assumed models launch with little warning

- **Evidence (live, A2):** stress and tip-speed constraints inactive everywhere, a one-point front, and a solid-disk inertia law for a rim rotor.
- **Root cause:** `web/planner.py` box analysis reports inactive constraints only as a soft warning; nothing flags a front that cannot trade off.
- **Fix:** before launch, state deterministically "no constraint is active" and "the objectives do not conflict", and list the assumed laws. In auto-complete, give one repair turn.
- **Test:** fixture with inactive constraints shows both notes. Live: repeat A2.

### P3 items

| ID | Issue and evidence | Root cause | Fix and test |
| --- | --- | --- | --- |
| P3-1 | Log lines read "Cycle 1 done · model updated · 0.00": every `$` is stripped | `web/log_projector.py:103` calls `control/input_normalizer.py:66`, whose `_MATH_DELIM` (line 49) removes any `$` | Keep `$` before a digit in log text only; unit test `sanitize_log_text` |
| P3-2 | Dossier "Total charged spend" excludes the technology specification: revisions read `$0.000000` although about $0.005 was charged | `docs_writer/dossier.py:147`; the dossier is written first | Label it "engine spend, excluding technology specification"; assert the label |
| P3-3 | Clarification questions expose raw, truncated solver text (A3: "lambda_tsr spans [0.02, 1000] ... lambda…", no chips); B1's question included "6.94e-16 m margin is not the issue" | `web/planner.py:1873-1878`; model wording | Build the question from constraint descriptions and offer chips; snapshot test |
| P3-4 | Under `shbt`, a core with only classical laws is labelled `CONDITIONAL_SHBT_MODEL`, and the specification says the laws are "in that pack" | `control/fsm.py:1931` (scope follows the profile); generated prose | Keep the conservative scope; state that the core has no pack law; assert it for a classical core |
| P3-5 | Revisions reword unchanged descriptions, adding noise to `changes_vs_parent` | `service/lifecycle.py:283-295` | Copy parent descriptions for unchanged items; assert B1 diff is one field |
| P3-6 | `artifax audit` on an unpacked bundle exits 5 until the snapshot database is copied by hand | bundle layout and `VERIFY.md` | Let `audit` read the snapshot when the database is absent; test on an unzipped bundle |

---

## 7. Prioritized Action Plan

| Milestone | Items | Exit criterion |
| --- | --- | --- |
| M1: no wrong certified results | P0-1, P0-2 | New offline fixtures pass; A1 draft is blocked; B3 ends `*_CERTIFIED` |
| M2: seal only checked laws | P1-1 | A1 short prompt no longer stalls on a dimension error; sealed workspaces still audit and resume |
| M3: the UI runs what the user asked for | P1-2, P1-3, P1-4, P2-3 | Playwright cases for cancel, tag-switch, double-click, profile and completed-card |
| M4: follow-ups respect the parent and the user | P1-5, P1-6, P2-1 | Offline fixtures pass; live B1 and B2 diffs contain only targeted changes |
| M5: planner breadth and quality | P2-2, P2-6 | C1 goal succeeds through `Auto-fill & Run`; degeneracy notes shown |
| M6: rendering and polish | P2-4, P2-5, P3-1 to P3-6 | C3 inspection is clean |

After M1 and M2, rerun A1, A3 and B3 live several times each. A single sample per test cannot show how often the planner invents a wrong law.

---

## 8. Limits of This Audit

- One live sample per scenario. Model output varies, so a pass is not a reliability rate.
- P1-2 to P1-6, P2-1 and P2-2 were reproduced offline with a scripted planner, not with the live model.
- The SHBT escalation path of `auto-frontier` was not reached: the classical core made escalation unnecessary.
- The C1 workspace was created by the CLI and copied into the served directory for Inspector checks.
- Live access used a session proxy that injects the provider credential. No key was read, printed or written.
- Temporary workspaces, exports and screenshots were deleted after the audit, so this report is the only retained record.
