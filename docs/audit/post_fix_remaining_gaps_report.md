# Post-fix remaining gaps report

Companion to `comprehensive_live_edge_case_audit.md`. Branch `claude/serene-davinci-a1rcek`, code at `e0c8b67`.

## 1. Verdict

**Held. Not pushed to `main`.** The work on `G1`, `G2` and `/probe` is implemented and the offline gates pass, but the
live `A1b` gate fails.

| Id | Gap | State | Blocks push |
|---|---|---|---|
| G1 | `A1b` (short rocket prompt) must reach a valid certified design in 3 of 4 draws | **0 of 4** | yes |
| G2 | A wrong but plausible AI-assumed law can be certified | narrowed, not closed; now needs user approval | yes (see 3) |
| - | `/probe` added files to a certified workspace | **closed** (75 files, 0 changed, live) | no |

Draft pull request: https://github.com/sys1own/artifax-agent/pull/7

## 2. What was built

| Item | Where |
|---|---|
| Reasoning-tier derivation in prose, then fast-tier projection, when the AI must invent laws or a draft fails on physics | `web/physics_stage.py`, `web/planner.py:1755` |
| Independent review of AI-assumed laws on 3 operating points; rejected laws are repaired, else fail closed | `web/planner.py:2282` |
| Negative temperature, mass, pressure, density, area, length, speed, power and efficiency above 1 are rejected | `web/box_feasibility.py:887` |
| `Auto-fill & Run` stops at a review card when laws are assumed; `Approve Assumptions & Run` launches once | `static/app.js` |
| Dossier and verdict card state that certification is conditional on the assumed laws | `docs_writer/dossier.py`, `static/app.js` |
| `/probe` and Pareto reads build and read outside the workspace | `service/readonly.py` |

## 3. Blocking gaps

### G1. `A1b` does not complete

Prompt: "Design a compact rocket combustor and nozzle keeping wall temperature <= 1600 K.", then `Auto-fill & Run`.

**Before the review was tightened** (one draw, not counted below): the review passed, the user gate was approved and the
run ended `PARETO_CONVERGED_CERTIFIED` with an **invalid** model. It used the area ratio where a pressure ratio belongs
in the thrust law, left out the choked-flow factor in the mass-flow law, and computed a wall heat balance that nothing
enforced (residual 1.72 MW/m^2 at the certified point). Audit exit 0 and error 0 show that the numbers match the laws,
not that the laws are right.

**Four fresh draws after the review was tightened:**

| Draw | Outcome | What stopped it | Planner / run USD |
|---|---|---|---|
| 1 | failed closed | review rejected exit temperature and pressure laws that were throat formulas | 0.094 / - |
| 2 | failed closed | unit check: a quantity with units raised to a non-constant power | 0.064 / - |
| 3 | failed closed | review rejected an unenforced wall balance and two dependent free variables | 0.115 / - |
| 4 | approved, `STALLED_CIRCUIT_BREAKER` | specific impulse was constant (design variables cancel) | 0.087 / 0.064 |

No draw certified a broken law, but none certified anything. Draw 4's model also had two faults the review missed: the
expansion ratio was free although the pressure ratio was fixed, and the wall limit used the coolant-side surface.

Root cause: a coupled propulsion model needs an implicit area-Mach relation and non-rational exponents. AI-invented
models may not use implicit balances (`web/planner.py:225`) and the verifier needs constant exponents, so the model
writer keeps reaching for shortcuts. Planner intermediate drafts are not logged, so it is unknown whether the
derivation or the projection introduced each error.

### G2. The review is a judgement, not a proof

It caught wrong laws in draws 1 and 3, and on a re-run it rejected the invalid model above. It still missed faults in
draw 4 and in the `A1a` draw (which omits pressure thrust while exit Mach number and pressure ratio are both free);
neither of those certified. The human approval gate is the remaining safeguard: in every draw that showed the card,
nothing launched before approval. The card says "Verified by independent physics check (a model review, not a proof)";
"verified" is stronger than the evidence supports.

### Remediation options

1. **Log each derivation and draft** (workspace or planner ledger). Without this, the next G1 attempt is guesswork.
2. **Let an AI-invented model use an implicit balance** when the user approves it on the review card. This removes the
   main pressure towards shortcut laws.
3. **Use the reasoning tier for the projection too** on coupled models. Costs more; untested.
4. **Narrow the G1 goal** to failing closed or asking, for problems that need implicit gas dynamics.

## 4. Defects found by live testing and fixed

| Defect | Fix | Re-checked live |
|---|---|---|
| Hidden thinking used the whole output budget of the reasoning tier (12000 and 16384 tokens, empty answers) | thinking off for derivation and review | yes |
| Review passed the area-ratio and unenforced-balance faults | term-by-term and closure review; unused balance rejected (`box_feasibility.py:933`) | yes (same model rejected) |
| Run stalled on an objective whose design variables cancel | numeric constancy check (`box_feasibility.py:973`) | no; checked offline on the stalled model |
| The user's implicit heat balance was replaced by linearised laws and certified after approval (likely caused by the new derivation prompt) | verbatim rule in both prompts; missing equations rejected (`provenance.py:226`) | yes |

## 5. Other live results

"Error" is the largest relative difference between certified points and an independent Python re-solve of the sealed laws.

| Test | Result | Points | Error | Audit exit |
|---|---|---|---|---|
| Busbar, laws and objectives stated | certified from the card, no assumed laws | 105 | not re-run | 0 |
| Busbar, objectives omitted, `Auto-fill & Run` (after the fix) | one click, no assumed laws, user's balance kept | 105 | 0 | 0 |
| `A3` Betz `C_p >= 0.65` | definitive infeasibility | - | - | 0 |
| `B3` revision to `C_p >= 0.45` | certified, lineage ok | 1 | 0 | 0 |
| `B1` base | certified | 116 | 0 | 0 |
| `B1` `/probe`, bare and partial | 75 files, 0 added or changed | - | - | 0 |
| `B1` revision with thinner layer two | only `d_2` lower bound changed, 100% coverage, lineage ok | 113 | 0 | 0 |
| `A1a` draw 1 | approved, `BUDGET_EXHAUSTED_CHECKPOINTED` at the test's 10-cycle cap | - | - | 0 |
| `A1a` draw 2 | **not run**: the 0.80 USD planner day cap was reached | - | - | - |

- `B1` revision: the planner proposed 0.001 m directly, so no chip was offered to click.
- Parents were unchanged apart from their chat log.
- Browser console errors, page errors and external requests: 0.
- Pending billing reservations: 0 in the kept ledgers; all ten workspaces match their databases. One call that was cut
  off when the server was stopped to fix the thinking defect left a reservation of 0.073 USD.
- Spend: 1.226 USD reconciled plus that 0.073 reservation, at most **1.30 of the 1.50 cap**; about 1.05 million input
  and 0.33 million output tokens, at peak-hour prices.
- The fixes in section 4 landed between runs, so earlier rows ran on earlier code.
- `A2`, `B2`, `B4`, `C3` and the Auto-frontier launch were not repeated this round.

## 6. Non-blocking caveats

- **Planner latency.** One `Auto-fill` request with invented physics took up to about 200 s. A browser may drop a
  request after about 5 minutes; not observed.
- **Planner cost** with invented physics was 0.06 to 0.11 USD a draw, so a 0.80 USD day cap allows about 7 such draws.
- **User-equation detection is textual** (`web/provenance.py:226`). An example equation in the goal that is not meant
  as a law makes `Auto-fill` fail closed.
- **The unused-balance check** only sees a top-level difference.
- **CLI `simulate` still builds inside the workspace** (`artifax_agent/cli.py:288`); only the web reads were moved.
- **New-design detection is a word heuristic** (`web/revision_scope.py:567`).
- **Implicit balances get no degeneracy check** (`web/box_feasibility.py:786`).
- **`A3` certificates include the assumed range of `a`.** The conclusion holds for any `a` in [0, 1].

## 7. Offline gates

Run locally on `e0c8b67` after the live test data was deleted. `main` had not moved, so no rebase was needed.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 97 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff --select F821,PLW1514` | clean |
| `pytest -m "not live"` | 2736 passed, 1 skipped, 3 deselected |
| Import DAG, frozen core and web tests | 314 passed |

No file under `hypo_verify/` and not `tests/frozen_core_manifest.json` differs from `main`.
