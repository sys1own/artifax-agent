# Post-fix remaining gaps report

Companion to `comprehensive_live_edge_case_audit.md`. Branch `claude/serene-davinci-a1rcek`, code at `63e6156`.

## 1. Verdict

**Held. Not pushed to `main`.** All 20 audit items (`P0-1`..`P3-6`) are implemented and the offline gates pass, but one
live gate fails and one P0-class gap is only partly closed:

| Id | Gap | Severity | Blocks push |
|---|---|---|---|
| G1 | `A1b` (short rocket prompt, Auto-fill & Run) never reaches a physically valid certified run | P1 | yes |
| G2 | A wrong but dimensionally valid, positive AI-assumed law can still be certified | P0 class | yes |

Draft pull request: https://github.com/sys1own/artifax-agent/pull/7

## 2. Blocking gaps

### G1. `A1b` does not complete

Prompt: "Design a compact rocket combustor and nozzle keeping wall temperature <= 1600 K.", then `Auto-fill & Run`
with no answers. The gate asks for a certified completion.

| Draw | Code | Outcome |
|---|---|---|
| 1 | `a5c81c6` or earlier | Failed closed: box infeasible, best wall temperature 2816.67 K |
| 2 | `a5c81c6` or earlier | Failed closed: unit mismatch in the wall-temperature constraint |
| 3 | `27fbdbd` | Certified, but **invalid**: wall temperature -500 K counted as meeting `<= 1600 K` |
| 4 | `27fbdbd` | Failed closed: unit mismatch (`kg/(m^2 s)` declared as K) |
| 5 | `27f8801` | Failed closed: box infeasible, best wall temperature 1988.89 K |
| 6 | `27f8801` | Failed closed: unit mismatch inside the drafted wall-temperature law |

No draw produced a valid certified design. Draws 1, 2 and 4 to 6 launched nothing, which is the safe behaviour. The
`A1a` prompt was better: draw 1 failed closed, draw 2 certified.

Root cause: the planner model writes the governing wall-temperature law itself (`artifax_agent/web/planner.py:218`).
For this problem its laws are usually dimensionally wrong or infeasible. Three repair turns
(`artifax_agent/web/planner.py:114`, loop at `:2207`) and one independent redraft (`:2301`) do not fix it.

### G2. Plausible but wrong assumed laws can still be certified

The deterministic checks now reject design-independent limits, unit errors, infeasible assumed boxes, and assumed laws
that drive a temperature, mass, area, volume or density below zero (`artifax_agent/web/box_feasibility.py:830`).
None of them can tell that a positive, dimensionally correct law is physically wrong. Live example: the certified
`A1a` draw sets exit Mach number equal to the nozzle area ratio, which is not the isentropic area-Mach relation. Its
numbers match that law exactly, and the law is labelled assumed, but the law itself is wrong.

The negative-value check is also narrow: it covers upper limits and minimised objectives only, temperature limits only
from 100 K up, and no other quantity kinds.

This is the case the push rule names: wrong-law invention that cannot be closed without a deeper design change.

### Remediation options

1. **Review before launch (recommended first).** When a draft holds assumed governing laws, `Auto-fill & Run` stops at
   the card and asks for one confirmation. Small change in `static/app.js`; it changes the one-click behaviour.
2. **Independent law check.** A second model call derives each assumed law without seeing the first, and the two must
   agree numerically at sample points before the draft is ready.
3. **Stronger model for repair.** Escalate the repair turns and redraft to the engine's larger model. Cheap to try for
   G1; does nothing for G2.
4. A built-in library of vetted laws would be domain hardcoding, which the project rules exclude.

## 3. Non-blocking caveats

- **New-design detection is a word heuristic** (`artifax_agent/web/revision_scope.py:567`). A request is treated as a
  new run only if it opens like "Design a ..." and names nothing of the parent's. Other phrasings stay revisions.
- **Implicit balances get no degeneracy check.** `degeneracy` (`artifax_agent/web/box_feasibility.py:784`) now says
  nothing about conflicting objectives when a limit needs the implicit solve.
- **`/probe` builds its simulator inside the project** (`artifax_agent/service/readonly.py:374`), adding files to a
  certified workspace. The audit still passes.
- **`A3` infeasibility certificates include the assumed range of `a`.** The card says "infeasible given these
  assumptions". The conclusion holds for any `a` in [0, 1], because `4a(1-a)^2 <= 16/27`.
- **Sample sizes are one to six per scenario.** A pass is not a reliability rate.
- The server's daily planner cap (`--planner-max-cost-usd 0.40`) was nearly used up, so no further `A1b` draws ran.

## 4. Defects found by live testing and fixed

| Defect | Commit | Re-checked live |
|---|---|---|
| A wall at -500 K was certified as meeting `<= 1600 K` | `27f8801` | draws 5 and 6 |
| A respelled unit (`rad/s` to `1/s`) was listed as a change | `ef7de93` | yes |
| Unrequested constants needed no confirmation; "relax the constraint" counted as asking to add | `26c4e39` | yes |
| A respaced formula was listed as a change | `569fd37` | yes |
| A new design sent under a tag had the parent's variables and laws restored into it (introduced by the `P1-5` fix) | `f0b7579` | yes |
| "Objectives do not conflict" was claimed for an implicit-balance problem whose front trades off | `63e6156` | yes |

## 5. Live scorecard

Real web server, process runner, Chromium. "Error" is the largest relative difference between certified points and an
independent Python recomputation of the sealed laws.

| Test | Result | Points | Error | Audit exit |
|---|---|---|---|---|
| `A1a` draw 1 | failed closed | - | - | - |
| `A1a` draw 2 | certified (see G2) | 118 | 0 | 0 |
| `A1b`, six draws | **fail** (see G1) | - | - | - |
| `A2` flywheel, chip then typed reply | certified | 96 | 6.4e-15 | 0 |
| `A3` pair 1 and 2 | definitive infeasibility | - | - | 0 |
| `B3` pair 1 | certified, parent unchanged | 6 | 0 | 0 |
| `B3` pair 2 | certified, parent unchanged | 1 | 0 | 0 |
| `B1` base and chip revision | certified, parent files identical | 116, 114 | 0 | 0 |
| `B2` areal-mass revision | certified, parent files identical | 116 | 0 | 0 |
| `B4` probe, cancel, card, new design | pass after the fix above | - | - | - |
| `C1` implicit busbar, Auto-fill | certified, matches analytic minima | 98 | 0 | 0 |
| `C3` Inspector rendering, unzipped bundle audit | pass | - | - | 0 |
| Auto-frontier launch | `AUTO_FRONTIER` in run manifest | 114 | 0 | 0 |

- Lineage check on all four revisions: ok, parent unchanged.
- Browser console errors: 0. External requests: 0.
- Pending billing reservations: 0. Every workspace's ledger matches its database.
- Spend: 0.523451 USD of the 1.80 cap (planner 0.427620, runs 0.095831); 912,992 input and 201,360 output tokens.

## 6. Offline gates on `63e6156`

Run locally after the live test data was deleted.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 97 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff --select F821,PLW1514` | clean |
| `pytest -m "not live"` | 2692 passed, 1 skipped, 3 deselected |
| Import DAG, frozen core and web tests | 270 passed |

CI on the same commit: Ubuntu and Windows pass. The macOS job did not run: GitHub never assigned it a runner.

No file under `hypo_verify/` and not `tests/frozen_core_manifest.json` differs from `main`.
