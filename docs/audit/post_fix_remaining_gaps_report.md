# Post-fix remaining gaps report

Companion to `comprehensive_live_edge_case_audit.md`. Code at `d3b8cfd`.

## 1. Verdict

**SHIPPED TO MAIN by the owner's decision, with documented scope boundaries. The targeted live check did not pass.** The
three closing fixes are in and the offline gates pass. The push was first held, because the agreed rule required the live
check; the owner then chose to ship anyway.

| Check | Gate | Result |
|---|---|---|
| 1. Flywheel `Auto-fill & Run` to certified completion | review card, approve, certify | **not reached** (two draws) |
| 2. Rocket prompt soundness | fail closed, or certify a valid model | **failed**: a wrong law reached approval, the run stalled |
| 3. CLI `simulate` immutability | 0 files added or changed | passed |

Draft pull request: https://github.com/sys1own/artifax-agent/pull/7

## 2. Open risk shipped with this release

### The AI review can pass a wrong law that decides a user limit (check 2)

The sealed wall law was

`T_wall = T_coolant + ((h_gas * t_wall / k_wall) + 1.0)^(-1.0) * (T_flame - T_coolant)`

With the sealed constants (`h_gas` 4600, `k_wall` 30, `T_flame` 3200 K, `T_coolant` 300 K) and `t_wall` 6 to 12 mm:

| Relation | Wall temperature over the range | Meets `<= 1600 K` |
|---|---|---|
| Sealed law | 1320 to 1810 K | yes, for thicker walls |
| Hot-side series resistance, `b = h*t/k`: `T_c + b/(1+b) * (T_f - T_c)` | 1690 to 2180 K | never |

The sealed law gives the coolant side's share of the temperature drop to the hot wall. The review accepted it after one
repair pass (`web/planner.py:2338`, prompt at `web/physics_stage.py:99`), the card showed it as AI-reviewed, and the test
script approved it. Nothing was certified: the run ended `STALLED_CIRCUIT_BREAKER` with no Pareto points and audit exit 0.
The stall came from three model proposals the verifier could not take (one carried an integer outside the RFC 8785 range,
one an undefined symbol, one a schema error), not from the law being caught.

So the only safeguard that held by design is the reader of the review card. This is the `G2` residual: the review is
advisory.

### The flywheel check was not completed (check 1)

- Draw 1 failed closed: the review rejected an air-drag law and a disk-stress law, both rightly.
- Draw 2 hit the 0.30 USD planner day cap set for this check before a draft was ready. The cap was not raised.

The honest wording and the approval gate were exercised live on check 2's card instead: nothing launched before the click,
one launch after it, and the dossier carried the provenance notice. Certification of an approved AI-assumed model was not
re-run in this pass (it was in the previous one, error 0).

## 3. Closing fixes in this pass

| Fix | Where |
|---|---|
| Review badge reads "AI-reviewed (not formally proved — inspect assumed laws before running)"; dossier and verdict card say any formal certification holds only conditional on the listed AI-assumed laws | `static/app.js`, `docs_writer/dossier.py`, `web/planner.py` |
| CLI `simulate` reads a private database copy and builds in the probe cache outside the workspace | `cli.py`, `service/readonly.py` |
| A failed `Auto-fill & Run` shows one plain sentence of why and what to do, no validator output (`draft_errors` stays in the API) | `web/planner.py:928`, `web/schemas.py`, `static/app.js` |
| Stage and rejection code per planner attempt at `logger.debug`, no draft or provider text | `web/planner.py` |

## 4. Targeted live check

Real web server, process runner, Chromium, DeepSeek, `--planner-max-cost-usd 0.30`.

| Test | Result | Planner / run USD | Audit exit |
|---|---|---|---|
| Flywheel, draw 1 | failed closed with the new guidance | 0.078 / - | - |
| Rocket, one draw | approved, `STALLED_CIRCUIT_BREAKER` | 0.091 / 0.069 | 0 |
| Flywheel, draw 2 | stopped on the planner day cap | 0.076 / - | - |
| Cryogenic stack, planner off (made to give check 3 a certified workspace) | certified, 116 points, ground-truth error 0 | - / 0.013 | 0 |
| `simulate`, `simulate --point`, `simulate --optimize` on the certified workspace | 75 files, 0 added or changed | - | 0 |
| The same on the stalled rocket workspace | 117 files, 0 added or changed | - | 0 |

- Spend: **0.328 USD of the 0.50 cap**; 320,435 input and 86,662 output tokens.
- Browser console errors, page errors and external requests: 0.
- Pending billing reservations: 0. Both project ledgers match their databases.
- No ground-truth check exists for an AI-assumed model this pass, because none certified.

## 5. Earlier live rounds

Rocket prompt "Design a compact rocket combustor and nozzle keeping wall temperature <= 1600 K.":

| Round | Draws | Outcomes |
|---|---|---|
| First (before the review existed) | 6 | 5 failed closed; 1 certified a wall at -500 K (fixed) |
| Second, first review prompt | 1 | certified a wrong thrust law and an unenforced wall balance (prompt then tightened) |
| Second, tightened review | 4 | 3 failed closed; 1 approved, stalled on a constant objective (check added) |
| This pass | 1 | approved, stalled, wrong wall law (section 2) |

The other scenarios of the previous round passed and were not repeated: busbar with stated and omitted objectives, `A3`
infeasibility, `B3` revision, `B1` base and revision, `/probe` immutability.

## 6. Documented scope boundaries and non-blocking caveats

- **Coupled gas dynamics and non-rational exponents.** AI-invented models cannot express implicit balances or
  non-constant exponents. Such prompts usually fail closed, **but not always**: a draft with explicit shortcut laws can
  still reach the review card, as in section 2. Stating the governing equations is the reliable route: a user's implicit
  balance is solved as written, as the busbar test showed.
- **The LLM law review is advisory.** `Approve Assumptions & Run` and the dossier provenance notice are the safeguard for
  AI-assumed laws.
- **Planner latency and cost with invented physics.** 80 to 200 s and 0.06 to 0.12 USD a draw.
- **The daily-cap refusal reports `cost_usd` 0** although the turn had spent money (`web/planner.py:2748`). The ledger
  is correct.
- **Noisy card warnings** on AI drafts: a constant named `gamma` is flagged as the gamma function, and defined metrics
  are listed as needing a component.
- **New-design detection is a word heuristic** (`web/revision_scope.py:567`).
- **User-equation detection is textual** (`web/provenance.py:226`).
- **Implicit balances get no degeneracy check** (`web/box_feasibility.py:786`).
- **`A3` infeasibility certificates include the assumed range of `a`.** The conclusion holds for any `a` in [0, 1].
- **The unused-balance check** only sees a top-level difference (`web/box_feasibility.py:933`).

## 7. Offline gates

Run locally on `d3b8cfd` after the live test data was deleted. `main` had not moved, so no rebase was needed.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 97 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff --select F821,PLW1514` | clean |
| `pytest -m "not live"` | 2747 passed, 1 skipped (opt-in network test), 3 deselected |
| Import DAG, frozen core and web tests | 325 passed |

No file under `hypo_verify/` and not `tests/frozen_core_manifest.json` differs from `main`.

## 8. Owner decision

Shipped on 2026-12-22 with check 1 not reached and check 2 failed. The previous `main` had neither the law review nor the
approval step. For AI-assumed laws, the advisory review plus the reader of the approval card is the safeguard: read every
assumed law before approving it.
