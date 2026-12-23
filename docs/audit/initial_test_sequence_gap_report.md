# Initial test sequence: hardening sprint gap report

## 1. Decision

**`HELD_GAP_REPORT`: nothing was pushed to `main`.** The work is on `claude/nice-noether-rwzj0j` (draft PR #10).

The `P0` and each cited `P1` defect have a fix with offline tests. The push gate also requires every live re-test to
pass cleanly, and `T4A` (open-ended battery auto-fill) certified a design in only 1 of 3 draws.

| Item | Value |
|---|---|
| Base (`origin/main`) | `0e20150282f05b75f918369ec8bf04cecad4da66` |
| Last code commit | `fea5496` |
| Frozen core (`hypo_verify/`, manifest) | unchanged |
| Live spend | **$1.3112** of $2.00 (269 committed calls, 0 unsettled; engine plus planner) |
| New tests | 96 cases in 6 new files |

## 2. Open blocker

### P1: open-ended auto-fill does not certify reliably (`T4A`)

| Draw | Result | Cause |
|---|---|---|
| 1 | launched nothing | The AI physics review rejected a correct `Delta_T` closed form, claiming wrong units. |
| 2 | `PARETO_CONVERGED_CERTIFIED` | — |
| 3 | 30 cycles (6 committed, 24 with nothing to do), `BUDGET_EXHAUSTED_CHECKPOINTED` at $0.0058 | The optimiser never verified the front's extreme points. |

- **Draw 1** is addressed in `web/planner.py` and `web/physics_stage.py`: a units-based rejection is reviewed once more
  with the statement that units were already checked exactly. This has offline tests only. No later live draw met the
  same rejection, so it is unproven.
- **Draw 3** has two parts.
  - The endless loop is fixed (`control/termination.py`): the run now ends `STALLED_CIRCUIT_BREAKER` and says why.
    Replaying the stuck workspace ended after 5 more cycles, with no extra spend and a clean audit.
  - The missing certificate is **not fixed**. `crates/artifax_sim_runtime/src/optimizer.rs:918-945` allows three
    restarts of the endpoint check and left `endpoint_verified = false`, so
    `_multiobjective_pareto_sound` (correctly) withholds the certificate. Why the search did not settle was not
    investigated. `crates/` was outside this sprint's edit scope. It is not frozen core.
- **Smallest safe next step:** rebuild a draw-3 style problem as an offline optimiser fixture, find why the endpoint
  search keeps improving, and fix the search without loosening the 1e-3 acceptance test. Then re-run `T4A` three times.

## 3. Other gaps (none is a `P0`)

| Gap | Evidence | Next step |
|---|---|---|
| Frozen core: `hypo_verify/research/uniqueness.py:739` raises `KeyError` when an archived claim declared an input its expressions do not use (caught at `research/pipeline.py:1261`). | `T6A` draw `7e8a`: `FORMAL_EVIDENCE_UNVERIFIED: 'N_t'` until the budget ran out. | Worked around: new claims drop unused inputs (`control/sound_bounds.py`). Vaults that already hold such a claim stay affected. Needs an owner-approved frozen-core fix. |
| `T5B` with "representative values are acceptable" does not converge. | exit 4, `WIRING_UNRESOLVED` and `PROPOSAL_UNTRANSLATABLE`. The acceptance points (no unqualified invented constant, no leaked prompt rule, SHBT banners, audit) all held. | Investigate wiring for pack-law inputs. |
| `T6A` depends on model choices. | One draw locked a laminar `Nu = 4.36` and ended conditionally infeasible (disclosed as AI-assumed). One draw hit the `KeyError` above. The draw on fixed code passed. | Repeat draws before relying on it. |
| `P2-2` residual. | `T1` had no `ALGEBRAIC_EXECUTABLE_MISMATCH`; one such event appeared in the `T6D` run and was not investigated. | Reproduce from a three-operand `max` claim. |
| `P3-8` skipped by policy. | Trailing no-bottleneck cycles feed the hypervolume-plateau rule; stopping earlier would change what certifies. | None proposed. |

## 4. Issue checklist

"Verified" means an offline test and, where a test ID is given, a live observation.

| ID | Status | Verification |
|---|---|---|
| P0-1 invented law seals definitive infeasibility | fixed, verified | `T3A`, `T3B` now conditional with premises named; Carnot-feasible counterexample offline |
| P1-1 infeasible runs export a certified simulator | fixed, verified | `T3A`, `T3B`: `sim.zip` 409; every verdict offline |
| P1-2 cross-quantity wiring | fixed, verified | offline; no such wiring in `T6A` |
| P1-3 invented material constants | fixed, verified | `T5B` refuses without opt-in |
| P1-4 "Resume" creates a revision | fixed, verified | `T6A`: choice offered, no project before choosing |
| P1-5 one extra planner key discards auto-fill | fixed, verified | offline; no raw 422 in any live draw |
| P1-6 quadrotor auto-fill not runnable | fixed, verified | `T4B` 2 of 2 certified |
| P1-7 product law refused, run stalls | fixed, verified | `T4A` draw 2 committed `E_usable`. The cause was an identifier longer than the verifier reads, not the law |
| P1-8 first runs omit the AI-assumed notice | fixed, verified | `T1`, `T3B` |
| P2-1 `DENOMINATOR_POLE` steering | fixed, verified | offline; `T6A` passing draw |
| P2-2 multi-operand `max` preflight | fixed, residual above | `T1` |
| P2-3 `m_dot = 0` weakened | fixed, verified | `T5A` |
| P2-4 escalation reason | fixed, verified | `T5A` |
| P2-5 stale child regime | fixed, verified | `T6D` |
| P2-6 `Stop` before lock | fixed, verified | live `Stop`: interrupted, `next: ["start"]`, audit passed |
| P2-7 unsupported grounded statements | fixed, verified | `T3A`, `T5A`, `T5B` |
| P2-8 assumption text contradicts the launched spec | fixed, last wording change offline only | `T6C` |
| P2-9 unsourced coefficients, unused laws | fixed, verified | offline; `T4A` draw 2 listed its assumptions |
| P2-10 correlation validity | fixed, verified | `T2`: fitted exponents 0.8 disclosed as unverified |
| P3-1, P3-3, P3-4, P3-5, P3-6, P3-7, P3-9 | fixed | offline; `P3-1` and `P3-4` also seen live |
| P3-2 duplicated laws on the run card | fixed, no dedicated test | `static/app.js` `renderAssumedLaws` |
| P3-8 trailing cycles | skipped by policy | see section 3 |

## 5. Live re-test scorecard

| Test | Result |
|---|---|
| `T1` | pass: `PARETO_CONVERGED_CERTIFIED`, `b = 0.03`, `h = 0.0790879`, `m = 12.8122` (matches analytic), `sim.zip` 200 |
| `T2` | pass: `PARETO_CONVERGED_CERTIFIED` after resume (13 cycles; a 12-cycle cap stops it first), `sim.zip` 200 |
| `T3A` | pass: `CONDITIONAL_INFEASIBILITY_CERTIFIED`, `sim.zip` 409 |
| `T3B` | pass: conditional, not definitive, because the stress law is AI-assumed |
| `T4A` | **fail: 1 of 3 draws certified** (section 2) |
| `T4B` | pass: 2 of 2 certified, preference preserved |
| `T5A` | pass: conditional infeasibility, `m_dot` locked both ways, escalation skip explained |
| `T5B` | acceptance points pass; opt-in run stalls (section 3) |
| `T6A` | pass on the draw run against the fixed code; see section 3 |
| `T6C` | pass: certified child, parent hash unchanged |
| `T6D` | pass: `r = 0.0252313` (analytic `0.0252313`), clean child regime, parent hash unchanged |

Audit passed on every workspace at the end of the live runs, with 0 `PENDING` rows. The browser runs that were
checked had 0 console, CSP or external-request errors.

Most live runs predate the last three commits. The final `T2` run and `T4A` draw 3 ran on `f625067`. `fea5496` was
checked only by replaying the draw-3 workspace. Raw live evidence was deleted with the temporary directory.

## 6. Behaviour changes to review

- A conflict that rests on any AI-written law is now `CONDITIONAL_INFEASIBILITY_CERTIFIED` (exit 2). One existing
  adversarial test expected the old definitive verdict and was rewritten.
- A user-written symbol longer than the verifier reads is refused at lock (`TASK_SYMBOL_TOO_LONG`); long AI-chosen
  names are abbreviated.

## 7. Offline gates after cleanup

Run at `fea5496`; the only later change is this report.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 97 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff check ... --select F821,PLW1514` | pass |
| Import DAG, frozen core, two-stage, web tests | 388 passed |
| `pytest -m "not live"` with `PYTHONUTF8` unset | 2891 passed, 1 skipped |
| `git diff 0e20150 -- hypo_verify/ tests/frozen_core_manifest.json` | empty |
