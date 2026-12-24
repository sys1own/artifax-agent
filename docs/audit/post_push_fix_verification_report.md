# Post-push fix verification report

## Verdict: `OPERATIONAL`

All seven `P1` items (`I-01` to `I-07`) and the critical `P2` items (`I-08` to `I-17`) from
`post_push_comprehensive_audit.md` are fixed and were checked live on a non-editable release wheel. No `P0` was found.
Nothing under `hypo_verify/` or `tests/frozen_core_manifest.json` changed. Residual limitations are listed in section 6;
none is `P0` or `P1`.

- Baseline: `41fbd9cb3370e081235f360902b8882170665350`
- Live wheel: web scenarios on `8665039`; CLI scenarios, tamper matrix and exports on `5c37095`
- Live spend: **$0.5878** of $1.60 (33 ledgers, 0 open reservations, 0 `PENDING` rows in 38 workspaces)

## 1. Offline gates (after temporary directories were removed)

Run on `5c37095`; later commits change only this report.

| Gate | Result |
| --- | --- |
| `cargo test --workspace --release` | 101 passed |
| `node --check artifax_agent/static/app.js` | clean |
| `ruff check ... --select F821,PLW1514` | clean |
| DAG, frozen-core, two-stage and web tests | 402 passed |
| `pytest -m "not live"` with `PYTHONUTF8` unset | 2963 passed, 1 skipped |
| diff of `hypo_verify/` and `tests/frozen_core_manifest.json` | empty |

## 2. Scorecard

| ID | Before (`41fbd9c`) | After | Status |
| --- | --- | --- | --- |
| I-01 | follow-up crashed | only `H.hi` and the `T_s` limit change | `FIXED_VERIFIED` |
| I-02 | edited verdict or front passed audit | exit 6 and web flag for all three edits | `FIXED_VERIFIED` |
| I-03 | `>=` printed as `=` | comparators intact | `FIXED_VERIFIED` |
| I-04 | wrong derived numbers, inverted physics | unsealed figures refused; fallback to deterministic text | `FIXED_VERIFIED` (see section 6) |
| I-05 | inverted shadow price | +3455.87 per unit loosening of `eta >= 0.8` | `FIXED_VERIFIED` |
| I-06 | user laws and bounds marked AI-assumed | no false item in the final pass | `FIXED_VERIFIED` |
| I-07 | narrow island never found | exact optimum certified | `FIXED_VERIFIED` |
| I-08 | two tasks merged into one | refused before cycle 0 | `FIXED_VERIFIED` |
| I-09 | 69% slack called binding | reported as not binding | `FIXED_VERIFIED` |
| I-10 | 39 dimension rejections, $0.289 | 0 rejections, $0.0193 | `FIXED_VERIFIED` |
| I-11 | child spec failed with `VERDICT_MISMATCH` | recovery child passed on the first draft | `FIXED_VERIFIED` |
| I-12 | front points up to 3.8% dominated | 0.0001% at most | `FIXED_VERIFIED` |
| I-13 | undisclosed second objective | one objective kept | `FIXED_VERIFIED` |
| I-14 | `/probe` hid violations | violated constraint named with value and limit | `FIXED_VERIFIED` |
| I-15 | no pack law admitted | `shbt_kdv_warp_stability_power` admitted | `FIXED_VERIFIED` |
| I-16 | `m_dot = 0` dropped | locked as a constant | `FIXED_VERIFIED` |
| I-17 | raw text cut mid-sentence | complete sentences | `FIXED_VERIFIED` |
| I-18 | regime cut mid-word | no mid-word cut | `FIXED_VERIFIED` |
| I-19 | stale limit in the label | label built from the current limit; stable id kept | `FIXED_VERIFIED` |
| I-20 | terse `SIM_NOT_AVAILABLE` | error names the verdict | `FIXED_VERIFIED` |
| I-21 | "axis falsum" shown | plain phrase per axis | `FIXED_VERIFIED` (offline) |
| I-22 | single-select "select all" chips | multi-select | `FIXED_VERIFIED` (offline only) |
| I-23 | `t_var` in user-facing text | planner lists and `/probe` input use the user's symbol | `OPEN_GAP` (partial) |
| I-24 | sampled coverage read as proof | labelled as sampled; box widening not done | `FIXED_VERIFIED` / `SKIPPED_BY_POLICY` |
| I-25 | two READMEs, compiler warning | one README, `g++ -Wall -Werror` clean | `FIXED_VERIFIED` |
| I-26 | prose contradicts numbers | deterministic warnings added | `FIXED_VERIFIED` (offline only) |

`I-24` box widening was skipped because it changes what gets certified.

## 3. Live re-test results

Ground truth comes from an independent solver (bisection and direct optimization), not from the product.

| Test | Result | Against ground truth | Spend |
| --- | --- | --- | --- |
| `V-E1` enclosure | certified | 96 points, excess mass 0.0000%, min mass 0.716867 (truth 0.716871) | $0.0193 |
| `V-E3c-1` verbatim follow-up | certified revision | excess 0.0001%, min mass 0.921500 (truth 0.921503), parent hashes unchanged | $0.0156 |
| `/probe` and `Ask` | correct | `T_s` = 509.2 K reported as violating 380 K; `t/R` not binding | $0.0028 |
| `V-E2a` pressure hull | certified | R 0.941875, t 0.033824, m 1731.134 (truth 0.94187, 0.033824, 1731.13) | $0.0348 |
| `V-E2b` DC source | certified infeasible | correct | $0.0184 |
| `V-E3c-2` relaxed recovery | certified | R_L 1.6, P_L 921.6 (exact), parent hashes unchanged | $0.0133 |
| `V-E2c` merged tasks | refused before lock | expected | $0.0086 |
| `V-E3b` tank planner | certified | mass 3.760688 (truth 3.760574, 0.003%) | $0.0155 |
| `V-E4a-1` restated SHBT law | certified, 14/14 checks | beta_s 54.0047646 (exact) | $0.0170 |
| `V-E4b` `m_dot = 0` | certified infeasible | correct | $0.0124 |
| `V-E5b` cap, resume | checkpoint, then certified in place | mass 1.786861 (truth 1.786861) | $0.0296 |
| `V-E5c` tamper matrix | all three exit 6 | `VERDICT_TAMPERED`, `STATE_TAMPERED`, `PARETO_TAMPERED` | $0 |
| Exports | python, rust, cpp20 agree | worst relative difference 1.7e-16 | $0 |

- Every audited run passed `artifax audit`; the tampered copies failed as intended.
- `V-E5b` used a cantilever prompt. `V-E1` now certifies inside a $0.014 cap, so it cannot reach the $0.05 wall. The
  resume check ran on wheel `7bbc80b`; later commits do not touch resume.
- A natural-language "Resume this run" showed `Resume` / `Create revision` and spent nothing before the choice.
- Browser: 0 page errors, 0 CSP violations, 0 external requests. One console entry: the `422` from the `/probe` defect
  in section 4 (item 6), fixed before the final pass.

## 4. Defects found by the live runs and fixed in this pass

Offline tests did not show these. Items marked "earlier" predate this pass.

1. The spec rounded the speed of light to 299792000.0.
2. A refactored form of the user's heat balance was marked AI-assumed.
3. (earlier) A law written during a run was certified with no AI-assumed notice.
4. (earlier) A typed `@project:<id>` not picked from the list was dropped and a new project started.
5. A revision re-marked the parent's user-stated law as assumed.
6. `/probe` rejected the user's own symbol `t`, then reported it as defaulted.
7. The direction check refused a correct statement about loosening a limit.
8. (earlier) A number inside a formula was read as the user's bound, upgrading an invented value to user-stated.
9. The planner card listed a user-stated minimum volume as an assumed default.
10. (earlier) A single-objective optimum was never polished: a certified answer was 8.4% heavy. This was the most
    serious finding.
11. An expression the user had bounded (`t / R`) was marked AI-assumed.
12. A budget stop during the lock did not mention the budget.
13. The translator dropped `m_dot = 0` in one run; the premise is now restored deterministically.

## 5. Epistemic and architectural invariants

No dimensional, numeric-fidelity or grounding check was weakened to raise yield. One check was narrowed (item 7) and
still refuses the opposite claim. The import DAG, layering, two-stage split, CSP and budget conservation tests pass.

## 6. Residual limitations

- **Qualitative prose.** Grounding checks numbers and stated directions, not all reasoning. One `V-E2b` draft on this
  branch suggested renegotiating the variable bounds, which cannot help that problem.
- **Conservative direction check.** It can refuse a true sentence (for example one describing what a revision changed),
  which costs one repair call of about $0.005.
- **Deterministic fallback.** The `V-E2a` spec fell back to deterministic text because the model kept computing stresses.
- **I-23.** `t_var` still appears on the point-probe panel labels, in the planner's rename warning and in `Ask` answers.
- **Front extent.** The widened front ends at 323.20 K; 323.04 K is attainable.
- **Rust export.** The generated crate builds with a compiler warning. It was not part of `I-25` and was not examined.
