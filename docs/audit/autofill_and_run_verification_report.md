# Auto-fill & Run live verification report

## Verdict

**PASS — all three scenarios certified on the same executable revision.** The user-approved vessel rerun closed the remaining release gate: Chromium selected the original fixed-volume preference, the sealed task enforced it, and the run certified. The heat sink and bracket passed in the preceding round. No application or test code changed between these runs.

### Fixed-volume vessel rerun

The unchanged prompt first returned clarification but did not offer a fixed-volume or fixed-capacity chip. No answer was submitted and no run launched. On the single retry, the prompt asked the planner to offer the original chip without preselecting it. Chromium selected exactly one displayed chip: **“Minimize total vessel mass at fixed internal volume.”** Round 2 asked only the unanswered questions and cost zero tokens. One **Auto-fill & Run** click created and launched the run with a $0.11 cap, up from $0.05 in the preceding round.

The sealed task retained the exact selected text, locked `internal_volume = 0.01 m^3`, and defined `L_cyl = internal_volume / (pi * r_in^2)` so length was not an independent design variable. The mass objective uses that derived length, and the task separately enforces `pi * r_in^2 * L_cyl = internal_volume`.

| Attempt | Result | Cycles / retries / commits | HV | Input / output tokens | Reconciled USD |
|---|---|---:|---:|---:|---:|
| Original prompt | No qualifying chip; no launch | — | — | 5,993 / 409 | $0.0022887 |
| Fixed-volume retry | `PARETO_CONVERGED_CERTIFIED` | 7/12 / 0 / 5 | 0.000025 | 32,677 / 8,094 | $0.0195159 |

The successful retry used 28,048 input / 4,594 output planner tokens ($0.0139272) and 4,629 input / 3,500 output run tokens ($0.0055887). Audit exited 0. Browser counts were **0/0/0** (console/CSP/external requests); SSE showed no duplicate cycles, malformed cycle fraction, or raw JSON/Cargo leaks. SQLite and JSONL reconciled with zero pending reservations. Screenshots: `vessel-fixed-retry-2-clarification.png` and `vessel-fixed-retry-2-result.png`.

**Cumulative:** 606,709 input tokens, 136,401 output tokens, **$0.46006674 of the $0.60 cap**, including both attempts above.

After rerun cleanup, Cargo passed 22 and 75 tests, the import DAG/frozen-core/web suite passed 204 tests in 80.97s, Node syntax and Ruff passed, and the frozen-core diff remained empty. The full non-live result below still applies because this update changes only the report. The live workspace and verification environment were removed; no spawned live processes remained.

## Planner repairs following the three-scenario HOLD

| Defect | Repair and zero-token coverage |
|---|---|
| A dimensional mismatch did not locate the expression to fix. | `composition/rhs_expr.py` reports the innermost offending expression and the definition or governing-equation side that contains it. The bounded auto-fill regeneration passes the diagnostic back to the planner. A test rejects `(length + 1)*width*depth` and accepts the regenerated dimensionally valid law. |
| Generated directive prose and structured design-variable bounds contradicted each other. | `web/planner.py` can regenerate the directive from the structured candidate and original request, then reruns the entire preflight on the text actually shipped. Independent checks also compare explicit user-written intervals with the final structured bounds even if the AI omitted them in its prose. Tests cover repaired assumed prose and rejection of drift from explicit user bounds. |
| Round 2 lost structured evidence of the selected chip, and ready proposals could omit its fixed requirement. | `static/app.js` carries earlier structured answers through Round 2. `web/planner.py` includes exact objective selections in the locked directive and rejects recognized fixed-quantity tradeoffs if the matching objective lacks a dependency on the corresponding fixed constant. Tests check browser transport, rejection of prose-only preservation, and the sealed task. The dependency check is structural, not a proof of arbitrary prose semantics. |
| A selected optimization metric could depend only on fixed inputs, making the requested tradeoff unsweepable. | The auto-fill Mode B check traces objective inputs through their definitions and rejects an objective with no dependency on the design variables. The mock-planner regression verifies bounded regeneration. |
| A correlated difference of powers produced a certified enclosure spanning zero, preventing downstream division even though the original terms were correlated. | `control/direct_definition.py` factors exact differences of squares and fourth powers with a structurally visible additive gap. Replaying the saved vessel laws showed the factored forms pass real Mode B preflight; a zero-token regression tests the deterministic fast path. The verifier still checks the factored form normally. |
| A generated governing equality constrained independent inputs as if they were already related. | `web/planner.py` rejects a sampled counterexample to an equality over the fixed and swept inputs before launch and sends it into bounded repair. A regression rejects an equality that holds only at the midpoint while accepting an identity. This screen is not a proof; Level 3 remains unchanged. |

### Preceding repair-pass Chromium scorecard

| Scenario | Verdict | UI cycles / retries / commits | HV | Input / output tokens (planner + run) | Reconciled USD |
|---|---|---:|---:|---:|---:|
| Passive heat sink | `PARETO_CONVERGED_CERTIFIED` | 5/12 / 0 / 3 | 0.2661555030632587 | 16,291 / 5,176 | $0.0110985 |
| Composite pressure vessel | `BUDGET_EXHAUSTED_CHECKPOINTED` | 9/12 / 1 / 7 | 0 | 65,051 / 10,962 | $0.0500820 |
| Aluminum cantilever bracket | `PARETO_CONVERGED_CERTIFIED` | 5/12 / 0 / 3 | 0.022613496707062433 | 25,170 / 6,759 | $0.0156618 |

All three launched automatically, returned audit exit 0, showed no duplicate cycles or raw JSON/Cargo output, had browser errors **0/0/0** (console/CSP/external requests), and reconciled SQLite/JSONL with zero pending reservations. This round used a **$0.05 run cap per scenario** to contain cumulative spend; it did not use the larger per-scenario ceilings in the original specification. Evidence images are named `repair-equality-{1,2,3}-{clarification,result}.png`.

The vessel used one objective chip and zero-token Round 2. The exact text “Minimize vessel mass, maximize internal volume at the target pressure” survived in the sealed task, alongside both objectives and `p_target = 30000000 Pa`. This does not demonstrate the original fixed-volume requirement live. The terminal event names the cost axis, handled in `control/fsm.py:259`; the last completed retry also recorded `E_DIMENSIONAL_MISMATCH` in a generated vessel-mass formula. The evidence does not establish that this formula alone caused non-certification.

Across browser attempts, **568,039 input tokens, 127,898 output tokens, and $0.43826214 of the $0.60 cap** were reconciled, including $0.0450888 from the preceding verification round. The final three scenarios accounted for $0.0768423 of that total. The live workspace was removed and no spawned verification server, worker, or browser remained.

### Repair-pass offline checks

| Gate | Result |
|---|---|
| Cargo release, after live workspace cleanup | 22 and 75 tests passed; both doc-test targets ran 0 tests |
| Maturin release build with web extras | Installed `artifax-agent-0.1.0` |
| Node syntax and selected Ruff checks | Exit 0; Ruff reported `All checks passed!` |
| Focused Mode B, decomposition, and planner tests | 38 passed in 31.04s |
| Import DAG, frozen core, and web suite, after live workspace cleanup | 204 passed in 109.69s |
| Full non-live suite, after live workspace cleanup | 2,603 passed, 1 skipped, 3 deselected in 1,138.95s (18:58) |
| Frozen-core diff and hygiene | 0 bytes in frozen-core diff; scans found no credential or host-path indicators, environment files, temp artifacts in the changes, or README emoji |

## Prior revision: decomposition and uniqueness findings

| Finding | Before | Change and evidence |
|---|---|---|
| Decomposition progress | A certified commit without top-level metric closure counted as fixation. | `control/fsm.py` and `control/loop_recovery.py` recognize novel certified outputs in a decomposition rung or on a dependency path to an open metric. The first two qualifying commits get credit; another auxiliary commit cannot reset the cap. Offline tests cover the Cycle 7 commit and subsequent stall on auxiliary spam. |
| Next-cycle wiring | The solver could re-derive an already certified law. | `control/cycle_brief.py` highlights the component, output, SI unit, and available domain for direct wiring. The Cycle 8 regression checks the exact handoff. |
| Prior-relation rejection | Inlining an upstream relation could recreate the prior canonical model family even with different names. A generic inconclusive outcome hid the specific recovery signal. | The real verifier rejected the inlined test form; the downstream sweep in `control/direct_definition.py` used the certified upstream output and passed all eight admission gates. The test also checks the actual FSM dispatch, structured reason, next brief, and wire. This establishes the reproduced failure and repair offline, not the outcome of a fresh live pressure-vessel run. |
| Delegated draft validation | Multiple definitions of one metric could silently compete. | `web/planner.py` rejects conflicting definitions without rejecting canonical equivalents. Existing partial-continuation and preference tests remain unchanged. |

### Prior revision live scorecard

| Test | Verdict, cycles, retries, commits, HV | Preference, audit, browser and billing checks | Input/output tokens and USD |
|---|---|---|---|
| Passive heat sink | No run; dimension mismatch blocked draft | Browser 0/0/0; no run audit; 0 pending planner reservations | Planner 30,343 / 6,377, $0.0167553; run 0 / 0, $0 |
| Composite pressure vessel | `PARETO_CONVERGED_CERTIFIED`; 7/12 cycles, 0 retries, 5 commits; HV 0.004521707680182074 | Zero-token Round 2 (q2, q3, q4); one Auto-fill, create, and launch; SSE clean; audit exit 0; browser 0/0/0; SQLite/JSONL run parity, 0 pending; exact tradeoff **failed** | Planner 12,638 / 2,454, $0.0067362; run 4,849 / 3,548, $0.0057123; total $0.0124485 |
| Aluminum cantilever bracket | No run; numeric fidelity blocked draft | Browser 0/0/0; no run audit; 0 pending planner reservations | Planner 29,954 / 5,749, $0.015885; run 0 / 0, $0 |

Browser counts are console errors / CSP violations / external requests. The planner's SQLite and JSONL totals both reconcile to **$0.0393765**. Including the run, total current spend was **$0.0450888 of $0.60**, for **77,784 input and 18,128 output tokens**, with zero pending reservations. Historical spend below is from the previous revision.

### Blockers identified in that prior revision

- **Heat sink:** `artifax_agent/service/engine_preflight.py:210` rejected a draft that added a length to a dimensionless quantity (`L1_UNIT_DIMENSION_MISMATCH`). After bounded repair, `artifax_agent/web/planner.py:1477` returned the non-runnable proposal. The available evidence identifies the validation stage and dimension conflict, not the exact generated subexpression.
- **Pressure vessel:** The selected chip was “Minimise vessel mass (kg) at a given stored-gas capacity”. The accepted lock minimized total mass and wall mass per area, with stress constraints but no capacity requirement. The ready-proposal path in `artifax_agent/web/planner.py:1495–1541` accepted this structured draft without a verified semantic match to that selection. This run did not enter the original decomposition/uniqueness failure path; the offline regression exercises that path independently.
- **Bracket:** `artifax_agent/service/engine_preflight.py:237` reported `LOCK_NUMERIC_FIDELITY` against the generated directive, including a directive width range of `w in [0.5, 2]` versus the lock's `[0.01, 0.06] m`. The same bounded planner path returned a non-runnable proposal. The validator blocked the disagreement rather than relaxing numeric fidelity.

### Prior revision offline gate status

| Gate | Result |
|---|---|
| Release Cargo workspace tests | 22 + 75 passed; 0 failed; both doc-test targets had 0 tests |
| Maturin release with web extras | Installed successfully |
| Node syntax and Ruff (`F821,PLW1514`) | Exit 0; Ruff: `All checks passed!` |
| Import DAG, frozen core, web suite | 198 passed |
| Focused decomposition, uniqueness, implicit balance, and conditional supersession | 17 passed |
| Complete non-live pytest suite | 2596 passed, 1 skipped, 3 deselected in 1100.22 s |
| Frozen-core diff | 0 bytes |

### Prior revision post-cleanup gates

The isolated live workspace was removed and no spawned server, worker, or Playwright Chromium process remained before these checks.

| Gate | Result |
|---|---|
| Release Cargo workspace tests | 22 + 75 passed, 0 failed; both doc-test targets had 0 tests |
| Node syntax | Exit 0 |
| Ruff (`F821,PLW1514`) | `All checks passed!` |
| Complete non-live pytest suite | 2596 passed, 1 skipped, 3 deselected in 1182.34 s |
| Import DAG, frozen core, web suite | 198 passed in 123.88 s |
| Frozen core and hygiene | 0 bytes of frozen-core diff; scans found no credential indicators, private host paths, or staged or untracked environment files. No live artifacts in the repository; README documents Auto-fill & Run and contains no emoji. |

## Historical verification for the previous revision

The prior revision was held: Live Test 1 passed end to end, but Live Test 2 ended `STALLED_CIRCUIT_BREAKER`. The figures and cleanup statements below apply only to that revision.

### Previous before vs. after

| Item | Before the correction round | After correction round | Status |
|---|---|---|---|
| Partial answers | A partially answered clarification could close prematurely instead of asking only unanswered questions. | Round 2 is deterministic, consumes zero planner tokens, asks exactly the remaining question IDs, and still exposes `Auto-fill & Run`. | Resolved and live-verified |
| Cycle counter | Raw retries could display confusing fractions such as `8 / 6`. | Browser displays substantive cycles and retries separately; both live runs displayed `Cycle 6 / 12` or `Cycle 7 / 12`, never `raw > max`. | Resolved and live-verified |
| SSE/log rendering | Duplicate `Cycle N done`, raw JSON, or Cargo lines could leak. | Both live browser runs had zero duplicate cycle lines, zero raw JSON lines, and zero Cargo lines. | Resolved and live-verified |
| Auto-complete draft hostility | Delegated drafts could be lockable but verifier-hostile, over-large, case-colliding, algebraically redundant, or infeasible in their own box. | Exact compactness, deterministic Mode-B compatibility checks, duplicate governing-definition canonicalization, case-collision renaming, and closed-box feasibility feedback were added. | Improved; not sufficient universally |
| Heat-sink live run | Previously stalled before useful certified convergence. | Final Live Test 1 reached `PARETO_CONVERGED_CERTIFIED` in 6 substantive cycles. | Resolved in the required live test |
| Pressure-vessel live run | Previously stalled. A pre-final experiment did converge, but the final-revision rerun still ended `STALLED_CIRCUIT_BREAKER`. | Final Live Test 2 committed four components and decomposed one hard relation, but the loop controller misclassified the decomposition stage as no progress and halted. | **Unresolved** |

### Previous Live Test 1 — zero-answer passive heat sink

| Check | Result |
|---|---|
| Prompt | `Design a passive heat sink.` |
| Clarification card | Rendered cleanly; `Auto-fill & Run` visible; layout defect count 0 |
| Request sequence | Exactly 1 `auto_complete: true` planner POST, 1 project-create POST, 1 run POST |
| AI-completed card | Rendered with collapsible `Assumed defaults (8)` containing concrete SI assumptions |
| Terminal verdict | **`PARETO_CONVERGED_CERTIFIED`** |
| Cycles | 6 substantive / 12 cap, 0 retries |
| Committed components | 4 |
| SSE/browser hygiene | 36 log lines, 0 duplicate cycle lines, 0 raw JSON lines, 0 Cargo lines, 0 bad cycle fractions |
| Console/CSP/external browser errors | 0 / 0 / 0 |
| `artifax audit` | exit 0; SQLite spend == JSONL ledger spend == `$0.0061644`; 0 pending reservations |
| Planner tokens/cost | 12,527 input + 1,748 output; `$0.005856` |
| Run tokens/cost | 4,548 input + 4,000 output; `$0.0061644` |
| Test total | **`$0.0120204`**, far below the `$0.20` run cap and overall cap |

### Previous Live Test 2 — partial objective-tradeoff pressure vessel

| Check | Result |
|---|---|
| Prompt | `Design a lightweight cylindrical composite pressure vessel for storing compressed nitrogen gas safely.` |
| Round 1 selection | `Minimise vessel mass for a fixed stored gas mass` |
| Deterministic continuation | Pass: Round 2 asked exactly the remaining IDs `q1`, `q3`, `q4`; continuation planner cost was `$0` |
| Round 3 | Did not appear |
| Request sequence | Exactly 1 `auto_complete: true` planner POST, 1 project-create POST, 1 run POST |
| Objective-preference preservation | Pass structurally: locked objectives are `min_shell_mass` (`MINIMIZE m_shell`) and `max_stored_gas_mass` (`MAXIMIZE m_gas`) |
| Terminal verdict | **`STALLED_CIRCUIT_BREAKER`** — strict gate failure |
| Cycles | 7 substantive / 12 cap, 0 retries |
| Committed components | 4 |
| SSE/browser hygiene | 57 log lines, 0 duplicate cycle lines, 0 raw JSON lines, 0 Cargo lines, 0 bad cycle fractions |
| Console/CSP/external browser errors | 0 / 0 / 0 |
| `artifax audit` | exit 0; SQLite spend == JSONL ledger spend == `$0.03214374`; 0 pending reservations |
| Planner tokens/cost | 27,286 input + 4,000 output; `$0.012986` |
| Run tokens/cost | 31,363 input + 8,050 output; `$0.03214374` |
| Test total | **`$0.04512974`**, below the `$0.20` run cap but failing the terminal-outcome gate |

### Previous stall forensics

The final pressure-vessel run made real progress before halting:

1. Cycles 1, 3, 4, and 7 committed certified components.
2. Cycles 2, 5, and 6 repeatedly failed to certify liner stress as `FALSUM_INCONCLUSIVE_UNVERIFIED`, with `UNIQUENESS_FAILED:UNRESOLVED_PRIOR_RELATION` for `def_liner_yield_stress`, `polymer_gas_liner`, and `liner_thin_wall_stress`.
3. The rung-2 decomposition at cycle 7 correctly produced the atomic intermediate `N_liner = p_fill*R_in`; its consistency audit passed L1-L4 with parity 32/32 and maximum relative error 0.
4. That intermediate did not yet close the still-open `sigma_liner` bottleneck, so the progress delta remained empty. `artifax_agent/control/fsm.py:1925-1930` passes `progress=bool(delta)` into the loop controller, treating a certified decomposition stage as no progress.
5. `artifax_agent/control/loop_recovery.py:237-239` then classified cycles 6-7 as `BOTTLENECK_FIXATION`; `artifax_agent/control/loop_recovery.py:188-191` only clears escalation when that narrowed progress flag is true.
6. The controller escalated to rung 4 and halted with: `physics stagnation: no certified progress across the open bottlenecks after 3 recovery step(s) applied (COMMITTED, FALSUM_INCONCLUSIVE)`.

This is a control-loop accounting bug, not a negative physics certificate: a certified atomic decomposition stage must count as progress or otherwise reset the fixation ladder long enough to compose the next layer.

### Previous cost accounting

| Scope | Input tokens | Output tokens | Reconciled USD |
|---|---:|---:|---:|
| Final Live Test 1 planner + run | 17,075 | 5,748 | `$0.0120204` |
| Final Live Test 2 planner + run | 58,649 | 12,050 | `$0.04512974` |
| All live planner calls in the isolated workspace | 156,290 | 27,888 | `$0.080353` |
| All live run attempts, including defect-exposure/debug attempts | 43,470 | 19,184 | `$0.04913664` |
| **Cumulative total charged against the fresh authorization** | **199,760** | **47,072** | **`$0.12948964`** |

Cumulative spend remained below the hard `$0.55` ceiling by `$0.42051036`. The planner daily ledger also remained below its `$0.12` server cap at `$0.080353`.

### Previous post-cleanup offline hard gates

| Gate | Exact result |
|---|---|
| `cargo test --workspace --release` | 22 passed + 75 passed; 0 failed; both doc-test targets 0 tests |
| `node --check artifax_agent/static/app.js` | exit 0, no output |
| `python -m ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | `All checks passed!` |
| `PYTHONUTF8= python -m pytest -m "not live" -q` | **2592 passed, 1 skipped, 3 deselected** in 1652.59s |
| `python -m pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/ -q` | **197 passed** in 107.40s |
| Frozen-core diff | `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json` emitted exactly 0 bytes |
| Hygiene | 0 key shapes, 0 bearer tokens, 0 secret assignments, 0 host user paths, 0 `.env` files; README emoji count 0 |

The isolated live workspace was deleted completely. No `artifax serve` or live-verification browser/harness process remained before the offline gates began.

## Push decision

The vessel rerun cleared the earlier HOLD. The release decision is to publish the updated report on `devin/1797787540-autofill-verification` and fast-forward `origin/main` after the post-cleanup checks.
