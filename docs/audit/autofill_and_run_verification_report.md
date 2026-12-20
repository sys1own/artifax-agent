# Auto-fill & Run live verification report

## Verdict

**HOLD — not pushed to `origin main`.** Live Test 1 passed end to end, but the final-revision Live Test 2 ended `STALLED_CIRCUIT_BREAKER`. The strict push gate therefore fails even though browser hygiene, deterministic continuation, objective-preference preservation, and `artifax audit` passed.

## Before vs. after

| Item | Before the correction round | After correction round | Status |
|---|---|---|---|
| Partial answers | A partially answered clarification could close prematurely instead of asking only unanswered questions. | Round 2 is deterministic, consumes zero planner tokens, asks exactly the remaining question IDs, and still exposes `Auto-fill & Run`. | Resolved and live-verified |
| Cycle counter | Raw retries could display confusing fractions such as `8 / 6`. | Browser displays substantive cycles and retries separately; both live runs displayed `Cycle 6 / 12` or `Cycle 7 / 12`, never `raw > max`. | Resolved and live-verified |
| SSE/log rendering | Duplicate `Cycle N done`, raw JSON, or Cargo lines could leak. | Both live browser runs had zero duplicate cycle lines, zero raw JSON lines, and zero Cargo lines. | Resolved and live-verified |
| Auto-complete draft hostility | Delegated drafts could be lockable but verifier-hostile, over-large, case-colliding, algebraically redundant, or infeasible in their own box. | Exact compactness, deterministic Mode-B compatibility checks, duplicate governing-definition canonicalization, case-collision renaming, and closed-box feasibility feedback were added. | Improved; not sufficient universally |
| Heat-sink live run | Previously stalled before useful certified convergence. | Final Live Test 1 reached `PARETO_CONVERGED_CERTIFIED` in 6 substantive cycles. | Resolved in the required live test |
| Pressure-vessel live run | Previously stalled. A pre-final experiment did converge, but the final-revision rerun still ended `STALLED_CIRCUIT_BREAKER`. | Final Live Test 2 committed four components and decomposed one hard relation, but the loop controller misclassified the decomposition stage as no progress and halted. | **Unresolved** |

## Final Live Test 1 — zero-answer passive heat sink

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

## Final Live Test 2 — partial objective-tradeoff pressure vessel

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

## Exact stall forensics

The final pressure-vessel run made real progress before halting:

1. Cycles 1, 3, 4, and 7 committed certified components.
2. Cycles 2, 5, and 6 repeatedly failed to certify liner stress as `FALSUM_INCONCLUSIVE_UNVERIFIED`, with `UNIQUENESS_FAILED:UNRESOLVED_PRIOR_RELATION` for `def_liner_yield_stress`, `polymer_gas_liner`, and `liner_thin_wall_stress`.
3. The rung-2 decomposition at cycle 7 correctly produced the atomic intermediate `N_liner = p_fill*R_in`; its consistency audit passed L1-L4 with parity 32/32 and maximum relative error 0.
4. That intermediate did not yet close the still-open `sigma_liner` bottleneck, so the progress delta remained empty. `artifax_agent/control/fsm.py:1925-1930` passes `progress=bool(delta)` into the loop controller, treating a certified decomposition stage as no progress.
5. `artifax_agent/control/loop_recovery.py:237-239` then classified cycles 6-7 as `BOTTLENECK_FIXATION`; `artifax_agent/control/loop_recovery.py:188-191` only clears escalation when that narrowed progress flag is true.
6. The controller escalated to rung 4 and halted with: `physics stagnation: no certified progress across the open bottlenecks after 3 recovery step(s) applied (COMMITTED, FALSUM_INCONCLUSIVE)`.

This is a control-loop accounting bug, not a negative physics certificate: a certified atomic decomposition stage must count as progress or otherwise reset the fixation ladder long enough to compose the next layer.

## Cost accounting

| Scope | Input tokens | Output tokens | Reconciled USD |
|---|---:|---:|---:|
| Final Live Test 1 planner + run | 17,075 | 5,748 | `$0.0120204` |
| Final Live Test 2 planner + run | 58,649 | 12,050 | `$0.04512974` |
| All live planner calls in the isolated workspace | 156,290 | 27,888 | `$0.080353` |
| All live run attempts, including defect-exposure/debug attempts | 43,470 | 19,184 | `$0.04913664` |
| **Cumulative total charged against the fresh authorization** | **199,760** | **47,072** | **`$0.12948964`** |

Cumulative spend remained below the hard `$0.55` ceiling by `$0.42051036`. The planner daily ledger also remained below its `$0.12` server cap at `$0.080353`.

## Post-cleanup offline hard gates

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

No commit or push was made. The required condition “both live tests pass without `STALLED_CIRCUIT_BREAKER`” is false. The exact remaining cause is the decomposition-progress accounting path documented above.
