# Artifax Initial Test Sequence: Strictly Read-Only Audit (`T0`–`T6`)

## 1. Executive summary and readiness verdict

**Verdict: `BLOCKERS_FOUND`**

| Item | Value |
|---|---|
| Audited commit | `0e20150282f05b75f918369ec8bf04cecad4da66` (equal to `origin/main`) |
| Branch checked out | `claude/nice-noether-rwzj0j` |
| Cumulative reconciled spend | **$0.919178** of the $2.50 ceiling (engine $0.642567, planner $0.276611) |
| Code, test or frozen-core changes | none |
| Models | `deepseek-v4-pro` (reasoning), `deepseek-flash` (fast) |

The offline gates are green, billing is exact, and linked revisions never touched their parents. The blockers are:

1. A `DEFINITIVE_INFEASIBILITY_CERTIFIED` result rests on a physical law the model invented (P0-1).
2. Infeasible runs export a simulator labelled `"certified": true` (P1-1).
3. The LLM wiring fallback sealed pumping power into a heat-rate input (P1-2).
4. Open-ended `Auto-fill & Run` produced no certified design in four attempts across `T4A` and `T4B` (P1-5, P1-6, P1-7).

### Five-pillar scorecard

| Pillar | Result | Basis |
|---|---|---|
| 1. Soundness | **FAIL** | P0-1, P1-2, P1-3. The certified optima checked (`T1`, `T2`, `T6B`, `T6C`, `T6D`) match independent math. |
| 2. Billing and budget | **PASS** | SQLite equals the ledger in every workspace, 0 `PENDING` rows, the $0.05 wall held at $0.047149. |
| 3. Security and integrity | **PASS** (partial scope) | 0 CSP violations, 0 external requests, delete guard holds, parent hashes unchanged. Auth and tamper tests were not part of this sequence. |
| 4. Packaging and exports | **FAIL** | Bundle and `T1` sim exports pass; the infeasible-run export gate does not (P1-1). |
| 5. Yield on unseen physics | **FAIL** | `T4A` 0 of 2, `T4B` 0 of 2, `T6A` resume stalled. |

### Method and limits of this audit

- Web tests used `artifax serve --runner process` driven by Chromium/Playwright with Locator assertions. `T5A` and `T5B` used the CLI.
- Prices came from a temporary pricing file using the README's documented values ($1.32/$3.96 and $0.30/$1.20 per million tokens). They were not checked against provider billing.
- The API credential was injected by the environment's network proxy. No key was read, printed or written.
- The full test suite ran while live tests were running; it passed.
- Web runs have no process exit code visible to the client. Exit codes shown for them are mapped from the verdict (`schemas/errors.py:17`): certified 0, infeasible 2, budget 3, stalled 4.
- Repeats, each counted in the spend: `T4A` and `T4B` were retried once to capture response bodies; `T6C` was run twice (the second run to exercise approval); the `Cancel plan` and delete-guard steps of `T6E` were redone because the first test script was wrong.
- In `T6A` the auditor pressed `Stop` on an unwanted revision child.
- Not exercised: `cpp20` export, wheel packaging, bearer-token auth, tamper detection.

## 2. Offline baseline scorecard (`T0`)

| Gate | Result |
|---|---|
| `git status` at start | clean |
| `cargo test --workspace --release` | 97 passed (22 + 75), 0 failed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | all checks passed |
| `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/` | 325 passed |
| `pytest -m "not live"` with `PYTHONUTF8` unset | 2795 passed, 1 skipped, 3 deselected, 0 failed (37 min 42 s) |
| `GET /api/v1/health` | 200 (native core, z3, cargo, SHBT seal all OK); no config blockers |
| First browser load | 0 console errors, 0 page errors, 0 CSP violations, 0 external requests |

## 3. Master live test matrix

Cycles are `committed / untranslatable / refuted-or-rejected`; `NB` is a no-bottleneck cycle, `BR` a bound-form preflight rejection, `INC` an inconclusive cycle. "B/A" counts LLM proposals in Mode B and fallbacks to Mode A; deterministic bindings cost no tokens.

| Test | Result | Surface | Profile | Verdict (exit) | Cycles; B/A | Cap / spend (USD) | Tokens in/out | Wall |
|---|---|---|---|---|---|---|---|---|
| T1 beam | **PASS with issues** | Web | Standard | `PARETO_CONVERGED_CERTIFIED` (0) | 3/0/0, 1 BR, 1 NB; 1/0 | 0.15 / 0.015874 | 11297/4896 | 70 s |
| T2 heat exchanger | **PASS with issues** | Web | Standard | `PARETO_CONVERGED_CERTIFIED` (0) | 5/2/0, 2 NB; 4/0 | 0.30 / 0.148026 | 115466/33685 | 7.3 min |
| T3A Carnot | **FAIL** | Web | Standard | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | 1/2/0, 2 INC; 4/2 | 0.15 / 0.116356 | 86962/20811 | 3 min |
| T3B rod | **FAIL** (export gate only) | Web | Standard | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | 1/0/0; 0/0 | 0.15 / 0.011990 | 8680/4724 | 33 s |
| T4A battery, try 1 | **FAIL** | Web | Standard | none, HTTP 422 | no run | 0.25 / 0.0233 planner | 25375/7645 | 39 s |
| T4A battery, try 2 | **FAIL** | Web | Standard | `STALLED_CIRCUIT_BREAKER` (4) | 7/2/0, 2 INC; 4/2 | 0.25 / 0.079441 + 0.0551 planner | 75020/12515 run | 249 s |
| T4B quadrotor, try 1 | **FAIL** | Web | Standard | none, nothing launched | no run | 0.25 / 0.0969 planner | 111240/27949 | 124 s |
| T4B quadrotor, try 2 | **FAIL** | Web | Standard | none, nothing launched | no run | 0.25 / 0.0505 planner | 82424/15137 | 63 s |
| T5A hover actuator | **PASS with issues** | CLI | Auto-Frontier | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | certificate at cycle 1 | 0.25 / 0.024704 | 18208/7820 | 61 s |
| T5B MAR-312X shunt | **FAIL** | CLI | SHBT | `PARETO_CONVERGED_CERTIFIED` (0) | 1/0/0, 1 BR, 1 NB; 1/0 | 0.25 / 0.027338 | 17606/7568 | 68 s |
| T6A budget + resume | **FAIL** | Web | Standard | cap: `BUDGET_EXHAUSTED_CHECKPOINTED` (3); resume: `STALLED_CIRCUIT_BREAKER` (4) | 9/5/2, 1 cut off by the cap; 8/1 | 0.05 → 0.20 / 0.179573 + 0.003143 child | 177229/35137 | 377 s |
| T6B iterate | **PASS** | Web | Standard | `PARETO_CONVERGED_CERTIFIED` (0) | 3/0/0, 1 BR, 1 NB; 1/0 | 0.18 / 0.014151 | 11094/4292 | 51 s |
| T6C follow-up auto-fill | **PASS with issues** | Web | Standard | `PARETO_CONVERGED_CERTIFIED` (0) | 4/0/0, 2 NB; 0/0 | 0.20 / 0.005836 + 0.0370 planner | 4282/3793 run | 67 s |
| T6D recover infeasible | **PASS with issues** | Web | Standard | `PARETO_CONVERGED_CERTIFIED` (0) | 2/0/0, 1 BR, 1 NB; 1/0 | 0.15 / 0.016134 | 14932/6342 | 48 s |
| T6E commands and guards | **PASS** | Web | Standard | no run | n/a | 0.02 / 0.0138 planner | 40051/1460 | about 1 min |

Planner total: 371723 input and 72440 output tokens, $0.276611 of the $0.30 daily cap.

### Evidence quality per test

| Test | Parity max rel. error | Certified coverage (box / feasible) | Independent ground truth | `TECH_SPEC` grounding | `artifax audit` | Browser errors |
|---|---|---|---|---|---|---|
| T1 | 2.1e-16 | 100% / 100% | 12.81223 kg, deflection-bound; agrees to ≤1e-6; probe error ≤1.9e-16 | ok, `flash_llm` | 0 (10/10) | 0 |
| T2 | 5.2e-15 | 100% / 100% (56/56 probes) | ε-NTU parity 1e-15; front `P_pump` suboptimality max 2.6%, median 0.7% | ok, `flash_llm` | 0 (10/10) | 0 |
| T3A | 0 | n/a | proof rests on a non-physical law (P0-1) | ok, `flash_llm` | 0 | 0 |
| T3B | 0 | n/a | correct: r_min = 0.025231 m > 0.015 m | ok, `flash_llm` | 0 | 0 |
| T4A try 2 | 0 | not certified | n/a | ok, `flash_llm` | 0 | 0 (try 1: 1 console line, the 422) |
| T4B | n/a | n/a | n/a | n/a | n/a | 0 |
| T5A | n/a | n/a | correct: 5000 W / c = 1.67e-5 N ≪ 100 N | ok, `flash_llm` | 0 | n/a (CLI) |
| T5B | 0 | 100% / 100% (1033/1033) | arithmetic correct (20049.9996 W); inputs invented (P1-3) | ok, `flash_llm` | 0 (10/10 incl. `shbt_pack_0x18`) | n/a (CLI) |
| T6A | 3.5e-16 | not certified | n/a | cap phase skipped (budget); resume ok | 0; stopped child 6 | 0 |
| T6B | 5.3e-17 | 100% / 100% | 22.710804267 kg, matches to ~1e-12 | ok, `flash_llm` | 0 | 0 |
| T6C | 3.5e-17 | 100% / 100% | 17.018788715 kg at θ = 0.008 rad, matches | ok, `flash_llm` | 0 | 0 |
| T6D | 0 | 100% / 100% (225/225) | r = 0.0252313252 m, m = 15.700000 kg, matches | ok, `flash_llm` | 0 | 0 |

Every workspace with a ledger had SQLite spend equal to ledger spend and 0 `PENDING` rows. The `409` and one `422` console lines in `T6E` came from the auditor's own delete probes.

### Required checks that passed

- `T1`: sim export in `python` and `rust` ran standalone and reproduced the analytic values; dossier 9 and spec 53 KaTeX nodes, 0 `.katex-error`.
- `T2`: one mid-run reload reconnected SSE with 0 duplicate `Cycle N done` lines and no raw JSON or Cargo output. 99-point front spanning 150000–324320 W; no `PINNED_SPINE_OVER_CAP`, no reserved-`pi` rejection, no extrapolation leak seen.
- `T3A`, `T3B`: every number was locked verbatim.
- `T1`–`T4` Standard workspaces and `T5A`: no SHBT pack sealed (`shbt_pack_blake3` null) and no SHBT banner.

## 4. Deep dive: Flash planner and `Auto-fill & Run` (`T4A`, `T4B`, `T6C`)

| Behaviour | Observed |
|---|---|
| Round-1 card | Rendered in 4–7 s with 4 concrete questions; `Submit Answers`, `Auto-fill & Run`, `Cancel plan` with no overlap or clipping. |
| Double-click protection | **Pass.** `Resolving specs…`, button disabled, exactly one `auto_complete` request. |
| Deterministic partial continuation (`T4B`) | **Pass.** One chip answered; Round 2 asked only the three remaining questions, cost $0.0000, kept `Auto-fill & Run`. No Round 3. |
| Preference preservation (`T4B` try 2) | The draft kept both objectives (maximise endurance, minimise noise). Nothing was locked, so preservation in `0x10` could not be verified. |
| Auto-launch | Does not launch when the AI wrote governing laws: the card shows `Approve Assumptions & Run`. This is documented (`README.md:176`) and intentional, and differs from the mission's expectation of a zero-click launch. The label `Auto-fill & Run` suggests otherwise (P3). |
| Deterministic preflight | It did fail closed on an infeasible box and a dimension error (`T4B`). It does not catch unphysical but dimensionally valid laws (P2-9). |
| `Assumed defaults` quality | Constants in `T4A` were plausible (3.7 V, 25 mΩ, 298.15 K). One assumed law was unphysical (P2-9). `T6C` assumed a correct tip-rotation formula, but its list contradicted the launched spec on one run (P2-8). |
| Cost of a failed attempt | $0.050–$0.097 per `T4B` attempt, with nothing runnable. |

Failure modes seen: raw schema error (P1-5), nothing launched (P1-6), launched then stalled (P1-7).

## 5. Deep dive: follow-ups and `@project:<id>` lifecycle (`T6A`–`T6E`)

| Area | Observed |
|---|---|
| Budget wall | **Pass.** Halted at $0.047149 of $0.05, 0 `PENDING`, audit 0; tech spec skipped with a stated reason. |
| Natural-language resume | **Fail.** `Auto → Iterate` created a child project with the sentence as its design goal (P1-4). |
| Explicit `Resume` button | Resumed in place at cycle 11 without re-running cycles 1–9, stayed within $0.20, audit 0, then stalled (P2-1). |
| `Iterate` (`T6B`) | **Pass.** `L`, `F` and both bounds preserved; titanium optimum exact. |
| Follow-up card (`T6C`) | **Pass.** Stayed in the plan session; not captured by read-only `Ask`. |
| Recovery from `0x17` parent (`T6D`) | **Pass** numerically; stale parent text and constant (P2-5). |
| Parent immutability | `T1`: 64 files, tree digest `09311bc805de96a1` unchanged after `T6B`, `T6C` (twice) and `T6E`. `T3B`: 41 files, `fff35e027d77082f` unchanged after `T6D`. Lineage `ok: true` on every child. Excluded from hashing: `chat_history.jsonl`, `-wal`, `-shm`. |
| Slash commands | **Pass.** `/status`, `/spec`, `/dossier`, `/pareto`, `/probe`, `/audit`, `/export` cost $0.00; probe 32.4 kg equals the analytic value. |
| Bundle round trip | **Pass.** 38 files; extracted copy audits with exit 0, with or without restoring the SQLite snapshot by hand. |
| Read-only `Ask` | **Pass.** Correct binding constraint, no run, parent unchanged. |
| `Cancel plan` | **Pass.** Card controls disabled; the next message was sent as a fresh `ask` with one message and no clarification state. |
| Delete guard | **Pass.** `DELETE` without `detach_children` returned `409 HAS_CHILDREN`. |

## 6. Deep dive: epistemic honesty and profile separation (`T3A`, `T3B`, `T5A`, `T5B`)

**`T3A`.** The certificate's unsatisfiable core is `10000 <= Q_in <= 100000`, `eta = 1 - (T_C/T_H)*(1 + Q_in/Q_in_max)`, `eta >= 0.62`. The middle line is not a physical law and the user never stated it. `W_net` was never bound. `TECH_SPEC.md` passed grounding and calls it "the only certified law producing efficiency". The task happens to be truly infeasible (Carnot gives 0.50), so the verdict is right for a wrong reason.

**`T3B`.** Sound core: `r` in [0.005, 0.015], `sigma = F/(pi r^2)`, `sigma <= 250e6`. The run card correctly says the result holds given the assumed law. The export gate fails (P1-1).

**`T5A`.** Started in `STANDARD` and proved classical infeasibility first. No SHBT branch was forked: the model had put the photon relation `F = P_in/c` into the lock itself, so the engine classified it `TASKSPEC_LOCK_CONTRADICTION` and recorded `AUTO_FRONTIER_ESCALATION_SKIPPED` (P2-4). The physics is correct. No SHBT leakage.

**`T5B`.** The pack loaded fail-closed, audit passed 10/10, and the `CONDITIONAL_SHBT_MODEL` banner appears in all three documents. However, the pack contains no MAR-312X thermal-shunt material (its "MAR-312" entries concern an annihilation power law), and no pack law was admitted, so the L1/L3 SHBT gates had nothing to check (P1-3).

## 7. Severity-ranked issue register

Fix designs stay outside `hypo_verify/`, add no domain-specific rules, weaken no gate, keep the layer DAG, the two-stage Pro/Flash split, strict CSP and `BudgetGovernor` accounting. They are proposals; none has been implemented or tested.

### P0-1. An invented law can be a premise of a definitive infeasibility certificate

- **Test / repro:** `T3A`; submit the heat-engine directive in Standard.
- **Evidence:** certificate `ea9d42e3…`, `CERTIFIED_LAWS`, `law_vault_runs {"law:eta_model.eta": "nl_7c503f3d1cc09419"}`, core as quoted in section 6. API `assumed_laws []`. Offline, the prover still returned certified infeasibility with that law after the thresholds were changed in memory to Carnot-feasible values (`eta >= 0.47`, `W >= 1000`; and `0.46`, `4600`). That shows what the prover does once the law is admitted, not that the model would propose it for such a task.
- **Root cause:** `artifax_agent/consistency/infeasibility.py:501-515` excludes only unlicensed pinned parameters from the premises; every other committed component law is treated as fact (`control/fsm.py:828`). Falsum certifies the mathematics of a stated formula, not that the formula is physics. `hypo_verify/` is not at fault.
- **Fix:** allow only user-stated equations and definitions locked from them as unconditional premises. If the core needs any other law, do not emit `DEFINITIVE_INFEASIBILITY_CERTIFIED`: record a conditional result that names each assumed law in the certificate summary, dossier, spec, run card and `assumed_laws`, and keep searching for another model of that quantity.
- **Offline test:** a fixture with an LLM-authored law in the core must not yield the definitive verdict; the same core with the law locked from user text must.
- **Live test:** `T3A` ends either with a proof from user-stated or definitional premises, or with a clearly conditional result that lists the law.

### P1-1. Infeasible runs export a simulator marked certified

- **Test / repro:** `T3A`, `T3B`; `GET …/export/sim.zip?lang=python` without override.
- **Evidence:** HTTP 200 for both; manifest `"certified": true`, `"audit_ok": true`. Expected `409 EXPORT_UNVERIFIED`. The `T3A` package runs the invented law.
- **Root cause:** `artifax_agent/web/exporter.py:331` and `web/project_store.py:663` treat any verdict ending in `_CERTIFIED` as exportable, which includes the infeasibility verdict. `docs/specs/ARTIFAX_WEB_UI_SPEC.md` §8.2/D5 states the same literal rule.
- **Fix:** define one shared set of design-certified verdicts (from the exit-code table, exit 0 only) and use it in both places; correct the spec.
- **Offline test:** parametrise every terminal verdict against the export gate and `allowed` flags.
- **Live test:** `T3B` export returns 409; `T1` export stays 200.

### P1-2. LLM wiring fallback binds unrelated quantities that share a unit

- **Test / repro:** `T6A`, after `Resume`; observed at cycles 13 and 15. It depends on model output.
- **Evidence:** `WIRING_AMBIGUOUS {"dtx_counterflow_gap_difference.Q": []}` (no deterministic candidate), then the model answered `def_p_pump.P_pump -> …Q`. The component **committed** and the sealed model contains that edge: heat rate fed by pumping power. Cycle 13 tried the same for `Q_dot` and was stopped only because the ranges did not overlap (`L2_DISJOINT_VALIDITY_DOMAIN`). The bad output fed no objective or constraint in this run, so no reported number changed.
- **Root cause:** `artifax_agent/control/fsm.py:1758` accepts any proposed wire whose SI dimension matches. The stricter name rule used for metric binding (`control/direct_definition.py:124`, `may_read_as_metric`) is not applied here.
- **Fix:** when deterministic matching finds zero candidates, reject a wire whose source symbol the lock uses as a different quantity (apply `may_read_as_metric`-style exclusion to input ports). Leave the port unbound and report it, rather than guessing.
- **Offline test:** feed this exact `WiringIntent` to the gate and expect refusal; keep a legitimate renamed-symbol case passing.
- **Live test:** rerun the heat exchanger and assert no wire joins two differently named locked quantities.

### P1-3. Material constants are invented, sealed as locked and certified

- **Test / repro:** `T5B`; CLI, `--physics-profile shbt`.
- **Evidence:** the goal gives no numbers. The lock holds `k_MAR312X = 401 W/(m*K)` (the value usually quoted for copper), `T_max_SHBT = 300 K`, `T_sink = 250 K` and all variable bounds. The dossier lists them as "locked constant" with no assumption notice. The certified optimum drives `T_shunt` to 250.000001 K, so the shunt carries about 4e-4 W while "heat-rejection margin" reads 20050 W.
- **Root cause:** `artifax_agent/control/llm_agent.py:539` (`init_lock`) accepts model-chosen constants for an under-specified goal. Provenance is recorded only by the web worker (`web/assumptions.py`, `record_sealed_run`), never by the CLI, and the dossier notice covers laws only (`docs_writer/dossier.py:199`).
- **Fix:** classify every sealed constant and bound as user-stated, pack-sourced or AI-assumed at lock time in both CLI and web; show AI-assumed values in every document and card. For a named material or part absent from the goal and the sealed pack, stop and ask, or require explicit opt-in.
- **Offline test:** a goal with no numbers yields every constant marked assumed, and SHBT mode refuses an unknown named material.
- **Live test:** `T5B` asks for the material data or prints it as assumed; no unqualified certification.

### P1-4. "Resume this run…" creates a revision

- **Test / repro:** `T6A`; on a `BUDGET_CAPPED` project type `Resume this run with the updated budget cap.`
- **Evidence:** chip read `Auto → Iterate`, button `Create revision`; `POST …/revisions` sent the sentence as the directive; a child started `INIT_LOCK`.
- **Root cause:** `artifax_agent/static/app.js:29-39` resumes only on empty text; any other non-question becomes `iterate`.
- **Fix:** for a resumable project, a message that contains no design change (no quantity, bound or comparator) should show an explicit `Resume` / `Create revision` choice before any spend. Also reject, server-side and before `INIT_LOCK`, a revision that targets no locked item.
- **Offline test:** intent table covering resume phrasings and real change requests.
- **Live test:** `T6A` step 3 issues `POST …/resume`, or asks.

### P1-5. One extra key in planner output discards the whole auto-fill

- **Test / repro:** `T4A` try 1 (model-dependent).
- **Evidence:** HTTP 422 `PLANNER_BAD_OUTPUT`: `directive.regime_notes: Extra inputs are not permitted`, `retryable: false`; the raw validator text appears on the card. $0.0233 spent.
- **Root cause:** `artifax_agent/web/planner.py:1006-1036` uses `extra="forbid"`; after one repair (`planner.py:2001-2012`) the first call at `planner.py:2018` lets the error propagate, unlike the later repair path at `planner.py:2030-2034`.
- **Fix:** drop unknown keys deterministically and list them in `repairs_applied`, keeping required fields and types strict; catch the error at 2018 and return the standard failure proposal with `failure_guidance`.
- **Offline test:** stubbed output with an extra key produces a proposal; an unparsable output produces guidance, not a raw 422.
- **Live test:** repeat `T4A`.

### P1-6. Auto-fill could not draft a runnable quadrotor problem

- **Test / repro:** `T4B`, 2 of 2 attempts.
- **Evidence:** try 1: "a drafted law has units that do not check out". Try 2: `AUTO_MODEB_BOX_INFEASIBLE` (best thrust 2.68 N against 6.13 N) and `L1_UNIT_DIMENSION_MISMATCH` on `rotor_power_relation` (`kg*m/s^3` declared as W). The UI showed only "no design in the drafted ranges meets every limit".
- **Root cause:** the repair loop (`web/planner.py:2019-2045`) exhausts without fixing a dimensionally wrong derived law; the infeasibility that follows from that law becomes the headline reason.
- **Fix:** run dimension checks on derived laws first and send the offending law back to the derivation step before any feasibility search; skip bound-widening advice while a dimension error is open; show the first concrete finding on the card. Keep the fail-closed outcome.
- **Offline test:** replay a draft with a wrong rotor-power dimension; assert the dimension error is reported first and repair is targeted.
- **Live test:** `T4B` reaches the approval card in at least 4 of 5 attempts.

### P1-7. A simple product law is refused and the run stalls

- **Test / repro:** `T4A` try 2; also reproducible offline at no cost.
- **Evidence:** `LOCKED_LAW_SYNTHESIS_REFUSED … SIGNIFICANCE_UNCERTIFIED` for `E_usable = E_rated * depth_of_discharge`; four LLM attempts then failed `CONTRACT_AUDIT_FAILED:CONSTRAINING`; `STALLED_CIRCUIT_BREAKER` at $0.079. Offline, forms with the depth fraction as a searched variable were refused across several bounds and ranges; forms with it fixed as a constant passed.
- **Root cause:** `artifax_agent/control/fsm.py:764` (`_try_locked_law_dag`) has no alternative route when the verifier refuses a locked identity. The refusal originates in the PARAM_SWEEP significance audit, `hypo_verify/research/meaningfulness.py:2921-2940` (frozen; no change proposed, and the exact criterion was not traced further).
- **Fix:** on this refusal for an exact locked equation, try the deterministic definition-binding route with the chain composed to design variables and constants (whether that route passes this case still needs checking), and do not spend LLM calls re-proposing the same refused form.
- **Offline test:** the battery TaskSpec certifies `E_usable` or halts immediately with an accurate reason and no further spend.
- **Live test:** repeat `T4A`.

### P1-8. First runs omit the AI-assumed-law notice from the documents

- **Test / repro:** any new goal-mode web run (`T1`, `T2`, `T3A`, `T3B`).
- **Evidence:** `DESIGN_DOSSIER.md` of those four runs has no notice; revisions and the resumed run do. In `T1` the dossier was written at 15:41:20 and the provenance record at 15:41:31.
- **Root cause:** `artifax_agent/web/worker.py:174` calls `record_sealed_run` after the agent returns, while `docs_writer/dossier.py:45-66,199` reads it during the run. The CLI never calls it.
- **Fix:** write provenance immediately after `INIT_LOCK`, from a layer both CLI and web use.
- **Offline test:** stubbed run; the first dossier contains the notice.
- **Live test:** `T1` dossier and spec list the assumed laws.

### P2 issues

| ID | Test | Problem and evidence | Root cause | Fix | Regression tests (offline / live) |
|---|---|---|---|---|---|
| P2-1 | T6A, T2 | Implicit LMTD forms failed `DENOMINATOR_POLE` in cycle 9 and, after resume, in cycles 12, 16 and 17, and the run stalled. `T2` also lost 2 Pro cycles ($0.059) on LMTD forms (an unverified denominator proof and a falsification). The directive says to restrict a box the proposer cannot change. | `control/failure_hints.py:48`; `control/llm_agent.py:824` | Say the box is locked and ask for a form whose denominators cannot vanish. | Hint text and routing / resume `T6A` converges. |
| P2-2 | T1, T5B | Optimality-bound claim with 3 or more `max` operands rejected `ALGEBRAIC_EXECUTABLE_MISMATCH`; offline 4 of 12 operand orders pass, the emitted one does not. `T6B` and `T6D` show the same outcome code (text not checked). | `control/bound_claim.py:59` against `hypo_verify/research/default_verification.py:74` (frozen) | Choose an operand order by local preflight before submitting. | 3-operand case certifies / no `BR` cycle in `T1`. |
| P2-3 | T5A | `m_dot = 0` was locked as `m_dot >= 0`. | comparators are only `<= >= < >` (`schemas/task_spec.py:84`) | Lock an equality as a governing equation or a `<=`/`>=` pair, and check no user `=` is lost. | Lock fixture / `T5A` shows both sides. |
| P2-4 | T5A | Escalation was skipped because the model placed `F = P_in/c` in the lock; the reason says no certified law was involved, although the premise is AI-chosen. | `control/fsm.py:2056-2065` | Mark lock equations the user did not state as assumed, say so in the certificate reason, and base the skip on user-stated premises only. | Two stubbed locks, same outcome / `T5A` records an explicit decision. |
| P2-5 | T6D | Certified child's regime still says the model "is infeasible" with a 2.0 kg limit, and keeps constant `m_max = 2 kg` beside `m <= 25 kg`. | `web/revision_scope.py:447` copies the parent regime unconditionally; unchanged constants are kept | Rebuild the regime from the child's sealed items; drop or update constants that mirror a changed limit. | Revision fixture / `T6D` documents have no stale text. |
| P2-6 | T6A | `Stop` during `INIT_LOCK` recorded `BUDGET_EXHAUSTED_CHECKPOINTED`, offered `resume`, and `audit` exits 6 (`task_lock_0x10`, `run_manifest_0x16`). The stopped card shows the budget verdict. | `web/worker.py:197-212` | Record an interrupted state with `next: ["start"]`; audit should treat a never-locked workspace as not applicable, not tampered. | Stop-before-lock test / same in browser. |
| P2-7 | T1, T5B, T5A | Grounding passed unsupported statements. `T1`: deflection lever is "roughly 120 % of the bound lever per unit" (true: about 60% per unit, 50% per 1%). `T5B`: "the verdict reason states that no SHBT pack law is in the minimal core" (it does not; the text echoes a prompt rule). `T5A`: calls an uncertified equation "certified". | `docs_writer/tech_spec.py:233` checks numbers and tables, `:152` also accepts power-of-ten rescalings; prompt rule at `:386` | Include the conditional prompt rule only when its condition holds; verify or forbid derived ratios; forbid "certified" for items without a receipt. | Three sentences as negative fixtures / regenerate specs. |
| P2-8 | T6C | Run 2: `Assumed defaults` and the message still claim `b` lower bound 0.02 m, though the card also says the parent's 0.03 m was kept; an unrequested "minimise tip rotation" objective was added; mass rose 12.81 → 17.02 kg after "reduce the beam mass further". Run 1 kept the objective set but did not say mass must rise. | `web/planner.py:864-885` syncs only `name = number` and `[lo, hi]` text; `:2655-2666` | Reconcile assumptions with restored values; flag added objectives; state when a new limit forces the old optimum to worsen. | Draft fixture / `T6C` card is self-consistent. |
| P2-9 | T4A | Approved "AI-reviewed" law `penalty_factor = 0.2 + 0.8 r²/(r² + 0.01)` makes pack efficiency rise with discharge rate. It was not certified or wired into any objective. | AI review is a model judgement; `web/planner.py:2019-2045` has no check for unexplained coefficients | List every unsourced numeric coefficient as its own assumption, and drop laws that feed no objective or constraint. | Draft fixture / `T4A` card lists coefficients. |
| P2-10 | T2 | Dittus–Boelter used at Re ≈ 6100–7100 across the front (normally quoted for Re ≳ 1e4); no check or dossier note. Shell-side resistance neglected (the spec does say so). | no validity-range field is required of assumed correlations | Require a declared validity range for empirical laws, enforce it or disclose it as unverified. | Law with a range outside the box is flagged / `T2` notes it. |

### P3 issues

| ID | Test | Problem | Location and fix | Regression test |
|---|---|---|---|---|
| P3-1 | T4A, T6C | `Auto-fill & Run` stops for approval. | `static/app.js:1900`; rename to "Auto-fill & Review" when laws are AI-authored. | Label follows response. |
| P3-2 | T2 | Run card lists "16 AI-assumed governing laws" with repeated `Q_dot`. | assumed-law list; de-duplicate by symbol. | Count equals unique symbols. |
| P3-3 | T1, T2 | Restored (finished) run card shows an empty black log strip. | `static/app.js:1055` (`hydrateRunCard`); replay or hide the strip. | Reload snapshot. |
| P3-4 | T1 | Dossier renders `sigma_max`, `rho`, `delta_max` as italic words. | `docs_writer/dossier.py:76-85`; map Greek names generically. | Renderer unit test. |
| P3-5 | T1 | `PROGRESS_LOG` "Top bottleneck" differs from the bottleneck a deterministic cycle addressed; odd backticks in a verifier diagnostic. | progress writer; log the addressed id and escape diagnostics. | Golden log. |
| P3-6 | T4A | Stall from projection failures is labelled "physics stagnation". | `control/loop_recovery.py:128`; classify by failure class. | Projection-only stall reason. |
| P3-7 | T6C | Internal wording "corrected to coefficient 6" in a user assumption; "b lower bound: 0.03 -> 0.02" reads as a change although 0.03 was kept. | `web/planner.py:2663`; say "kept 0.03; ignored proposed 0.02". | String test. |
| P3-8 | T2 | Two trailing cycles with no bottleneck (also `T6C`). | termination; stop at the first empty frontier if plateau rules allow. | Cycle-count test. |
| P3-9 | code reading only | The chosen budget preset is not persisted across reload, while `Resume` sends the current preset, so a tight cap could be raised silently. Not exercised live. | `static/app.js:409`; show the cap on the button or default to the project's cap. | Reload then resume. |

## 8. Prioritized roadmap and read-only hygiene

| Milestone | Issues | Exit criterion |
|---|---|---|
| M1 certification truth | P0-1, P1-1, P1-2 | No definitive verdict or export from unstated laws; no cross-quantity wire. |
| M2 provenance and disclosure | P1-3, P1-8, P2-3, P2-4, P2-5, P2-7 | Every AI-chosen value and law is marked in every surface; documents match the sealed spec. |
| M3 auto-fill and yield | P1-5, P1-6, P1-7, P2-1, P2-2, P2-8, P2-9 | `T4A` and `T4B` certify in at least 4 of 5 attempts; `T6A` resume converges. |
| M4 lifecycle and UI | P1-4, P2-6, P2-10, P3 | `T6A` passes end to end. |

Because P0-1 and P1-2 concern what a seal means, M1 should land before any further yield tuning.

### Read-only hygiene verification

- `git rev-parse HEAD` and `origin/main`: both `0e20150282f05b75f918369ec8bf04cecad4da66`.
- `git status --short`: only `?? docs/audit/initial_test_sequence_readonly_report.md`.
- `git diff --stat`: empty.
- The checks above were made before publishing. Afterwards, at the request of the session's stop hook, this report alone was committed and pushed to `claude/nice-noether-rwzj0j`. Nothing was pushed to `main`.
- Server, worker and browser processes started by the audit: stopped; 0 remaining.
- Temporary staging directory (projects, CLI runs, exports, pricing file, build cache, virtual environment) and pytest temporary directory: deleted. The evidence files quoted here went with them.
- This report contains no API key, bearer token or local host path.
