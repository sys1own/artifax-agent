# Initial test sequence: hardening sprint fix verification report

## 1. Decision

**`PASS_OPERATIONAL`, with the known limits in sections 2 and 3. Pushed to `main` on the owner's instruction.**

The `P0` and each cited `P1` defect have a fix with offline tests. The sprint first held because `T4A` (open-ended
battery auto-fill) certified only 1 of 3 live draws. After the optimiser fix in section 2, 3 of 3 fresh draws
certified. Section 2 says what that does and does not show.

| Item | Value |
|---|---|
| Base (`origin/main`) | `0e20150282f05b75f918369ec8bf04cecad4da66` |
| Frozen core (`hypo_verify/`, manifest) | unchanged |
| Live spend | **$1.5171** of $2.00 ($1.3112 in the sprint, $0.2059 in the follow-up; engine plus planner) |
| New tests | 96 Python cases in 6 new files, 1 Rust test |

## 2. The `T4A` result

### What failed

| Draw | Result | Cause |
|---|---|---|
| 1 | launched nothing | The AI physics review rejected a correct `Delta_T` closed form, claiming wrong units. |
| 2 | `PARETO_CONVERGED_CERTIFIED` | — |
| 3 | 30 cycles (24 with nothing to do), `BUDGET_EXHAUSTED_CHECKPOINTED` | The optimiser never verified the front's extreme points. |

- **Draw 1:** `web/planner.py` and `web/physics_stage.py` now put a units-based rejection back to the reviewer with the
  exact unit proof. Tested offline only; no later live draw met the same rejection.
- **Draw 3, idle loop:** `control/termination.py` now ends such a run with `STALLED_CIRCUIT_BREAKER` and the reason.

### Optimiser fix (`crates/artifax_sim_runtime/src/optimizer.rs`)

Offline, fronts with curved limits in 3 to 5 variables failed endpoint verification. One sweep of the search directions
(74 at three variables, more above) is close to the evaluation budget of each search, the anchors got three restarts,
and the reported endpoints got one pass/fail scan with no chance to follow an improvement.

- Reported endpoints are now followed until they stop improving (bounded), then verified with the same 1e-3 scan.
- A front that needed this extra work must also survive restarts that cross infeasible space. Without that second test
  the longer search certified endpoints that brute force beat by 10 to 12%.
- The flag is now decided on the reported endpoints. An intermediate anchor that failed no longer vetoes it.

Random constrained problems not used for tuning (360 runs):

| Measure | Result |
|---|---|
| Previously verified fronts | 313, all bit-identical |
| Previously unverified fronts | 47, all now verified |
| Newly verified endpoints beaten by 1.5M random samples by more than 1e-3 | 0 of 94 |

### Live re-run

Three fresh `T4A` draws: all `PARETO_CONVERGED_CERTIFIED` (6, 5 and 8 cycles), endpoint verification yes, `sim.zip`
200, audit passed, 0 browser errors, 0 `PENDING` rows.

**This does not show that the fix resolved draw 3.** Replaying all three draws with the old optimiser also verifies
them, with identical anchor values. Draw 3's workspace was deleted before this follow-up, so its cause is not
confirmed. One of today's draws was also a very thin model (energy proportional to mass, with AI-assumed bounds that
allow a 29-tonne pack): certification covers the model the AI assumed, not its realism.

## 3. Known limits (none is a `P0`)

| Gap | Evidence | Next step |
|---|---|---|
| Frozen core: `hypo_verify/research/uniqueness.py:739` raises `KeyError` when an archived claim declared an input its expressions do not use (caught at `research/pipeline.py:1261`). | `T6A` draw `7e8a`: `FORMAL_EVIDENCE_UNVERIFIED: 'N_t'` until the budget ran out. | Worked around: new claims drop unused inputs (`control/sound_bounds.py`). Vaults that already hold such a claim stay affected. Needs an owner-approved frozen-core fix. |
| `T5B` with "representative values are acceptable" does not converge. | exit 4, `WIRING_UNRESOLVED` and `PROPOSAL_UNTRANSLATABLE`. The acceptance points (no unqualified invented constant, no leaked prompt rule, SHBT banners, audit) all held. | Investigate wiring for pack-law inputs. |
| `T6A` depends on model choices. | One draw locked a laminar `Nu = 4.36` and ended conditionally infeasible (disclosed as AI-assumed). One draw hit the `KeyError` above. The draw on fixed code passed. | Repeat draws before relying on it. |
| The endpoint check is a local test, so a "verified" endpoint need not be the best one. This predates the sprint. | 5 of 626 previously verified endpoints in the offline set were beaten by random sampling (worst 13%). | Apply the restart challenge to every front. It changes results that verify today, so it needs its own decision. |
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
| `T4A` | pass on the re-run: 3 of 3 certified (first attempt 1 of 3; section 2) |
| `T4B` | pass: 2 of 2 certified, preference preserved |
| `T5A` | pass: conditional infeasibility, `m_dot` locked both ways, escalation skip explained |
| `T5B` | acceptance points pass; opt-in run stalls (section 3) |
| `T6A` | pass on the draw run against the fixed code; see section 3 |
| `T6C` | pass: certified child, parent hash unchanged |
| `T6D` | pass: `r = 0.0252313` (analytic `0.0252313`), clean child regime, parent hash unchanged |

Audit passed on every workspace at the end of the live runs, with 0 `PENDING` rows. The browser runs that were
checked had 0 console, CSP or external-request errors.

Only the `T4A` re-run ran on the final code. Most other live runs predate the last commits of the sprint. The optimiser
change does not alter any front that already verified. Raw live evidence was deleted with the temporary directory.

## 6. Behaviour changes to review

- A conflict that rests on any AI-written law is now `CONDITIONAL_INFEASIBILITY_CERTIFIED` (exit 2). One existing
  adversarial test expected the old definitive verdict and was rewritten.
- A user-written symbol longer than the verifier reads is refused at lock (`TASK_SYMBOL_TOO_LONG`); long AI-chosen
  names are abbreviated.

## 7. Offline gates after cleanup

Run with the optimiser fix in place. The only later code change is the new Rust test using `libm::pow`, after which the
crate's 23 tests passed again.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 98 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff check ... --select F821,PLW1514` | pass |
| `pytest -m "not live"` with `PYTHONUTF8` unset | 2891 passed, 1 skipped |
| `git diff 0e20150 -- hypo_verify/ tests/frozen_core_manifest.json` | empty |
