# Live Operational Status Audit v2: Operational Hardening Sprint (v1.2)

Follow-up to `operational_status_audit_v1.md` (audit of `main` @ `631a2d0`, verdict `NOT_YET_OPERATIONAL`). v1.2
implements the universal fixes for every `P0`, `P1` and `P2` finding that can be closed without touching the frozen
trust core, locks each with a permanent zero-token offline regression test, then re-verifies the previously failed or
unproven scenarios on the live DeepSeek API (`deepseek-v4-pro` reasoning tier, `deepseek-flash` fast tier; audit pricing
`$1.32 / $3.96` and `$0.30 / $1.20` per 1M input / output tokens) through both the CLI and the Web Workspace
(`artifax serve --runner process`). Every live run passed explicit `--max-cost-usd`, `--max-cycles` and a shared
`--cargo-target-dir`, all outside the git tree. No file under `hypo_verify/` and not `tests/frozen_core_manifest.json`
was modified (`git diff --stat` empty).

---

## 1. Operational verdict

### Verdict: `CONDITIONALLY_OPERATIONAL`

All four `P0` blockers are closed and verified, including live. The system now certifies true infeasibility from a
certified law, refuses to certify a feasible problem, exports a self-verifying `bundle.zip`, locks a linked revision
without drifting its parent, and runs real work through the process runner on a proxied host. It is not unconditional
because of two open architectural gaps (section 5) that bound what "certified" means and what can be locked:

1. **Metric definitions are not machine-locked (soundness-relevant).** A committed component is proved true *as the
   model stated it*; nothing proves it is the formula the goal stated. Live evidence: one `L-A3d` attempt certified
   `drag_proxy = M * R_n` for a goal that said `M^2 * R_n` (optimum `0.05` instead of `0.25`). The final attempt happened
   to be correct, so this is a coverage gap, not a fixed defect.
2. **Fractional SI exponents cannot be locked** (the unchanged `P1-3` residual): goals containing, for example, the raw
   Sutton-Graves constant fail with a guided error and exit `5`, not a silent corruption.

### Pillar scorecard (v1 vs v1.2)

| Pillar | v1 (`631a2d0`) | v1.2 | Basis (v1.2) |
|---|---|---|---|
| Epistemic soundness | **FAIL** | **PARTIAL** | 0 false `0x17` in 12 live CLI/Web runs; `L-A4a` certifies the true Stefan-Boltzmann infeasibility from a certified law (`law_vault_runs` non-empty); lock literals now exact (`R_0`, `k_w`, `S_shunt = 100/1089` verified). Open: metric definitions are prose (section 5.1) |
| Cryptographic and billing integrity | **PASS** | **PASS** | `artifax audit` exit `0` on every live workspace (9/9, SHBT 10/10); ledger equals SQLite; `0` `PENDING` after pause; `bundle.zip` now round-trips through `artifax audit` |
| Autonomous task completion yield | **FAIL** | **PARTIAL** | re-tested goals reaching a certified outcome: `5 of 6` CLI scenarios (`L-A3d`, `L-A4a`, `L-A5a`, the SHBT law run, `L-A5b`) vs `1 of 10` goals in v1; the two web runs ended at their cycle caps with a certified model; `PROPOSAL_UNTRANSLATABLE` fell from 71% of cycles (20 of 28) to 30% (18 of 60, every v1.2 live workspace, free cycles included); committed cycles rose from 14% to 38% (23 of 60) |
| Web Workspace stability | **PARTIAL** | **PASS** | `bundle.zip` `200`, worker keeps proxy env, `PROJECT_BUSY` on a concurrent run, ordered `Cycle N done`, zero console errors, zero CSP violations, zero external requests |
| Opt-in SHBT readiness | **PARTIAL** | **PASS** | a sealed `shbt_pack.v1` law is instantiated deterministically and admitted through Vault Manifest v2 live (`shbt_kdv_warp_stability_power`, optimum `6857.5004 W`, audit `10/10`); `AUTO_FRONTIER` no longer escalates a pure lock contradiction |

### Before and after

| Metric | v1 | v1.2 |
|---|---|---|
| False `0x17` certifications | 1 (`A3d`) | **0** |
| `bundle.zip` on a real Falsum project | `409 EXPORT_BLOCKED` | **`200`, restore + `artifax audit` exit `0` (9/9)** |
| Cycles that reached Falsum and verified | 2 of 28 (7%) | 27 of 60 (45%); web `L-A1`: 6 of 10 verified, 4 committed; CLI `L-A3d` final: 3 of 3 committed |
| `PROPOSAL_UNTRANSLATABLE` share | 71% (20 of 28) | 30% (18 of 60); 39% (13 of 33) in the final-code set |
| Mode A fallback fires | 0 | fired live in 6 workspaces |
| Linked revision preserves parent lock | no (`Q`, `T_in`, footprint, fluid all drifted) | **yes, byte-for-byte; only the two requested constraints added** |
| Live SHBT law admitted through Vault Manifest v2 | 0 | **1 law by id (`SHBT_LAW_INSTANTIATED`) plus 1 task-stated law** |
| Total live spend | `$0.4858` | **`$1.003` of the `$1.50` ceiling** (runs `$0.996` + planner `$0.007`) |

---

## 2. Live verification results

Every row is a reconciled ledger total (JSONL ledger equals SQLite `budget_reservations`). "Mode A" counts Falsum NL calls
used by the restored `MODE_B_FALLBACK_MODE_A`. Goals for `L-A3d`, `L-A4a`, `L-A5a` and `L-A5b` were re-authored (the v1
prompt files are not part of the repository); `L-A3d` was run with the heating law stated in integer-dimension form
because the unfolded form is the documented fractional-exponent gap (row `L-A3d (raw)`).

| Scn | Surface | Exit | Terminal verdict | Cycles | Commits | `audit` | Tokens in / out | USD |
|---|---|---:|---|---:|---:|---|---:|---:|
| `L-A1` cold plate (planner -> `TaskSpecDraft` -> run) | Web | [3] | `BUDGET_EXHAUSTED_CHECKPOINTED` (cycle cap, 6 substantive + 4 free) | 10 | 4 | 9/9 | 127,459 / 31,076 | 0.1444 |
| `L-A1` `bundle.zip` | Web | `200` | restore + `artifax audit` exit `0` (9/9); no host path inside | | | 9/9 | | |
| `L-A1` `sim.zip` python and rust | Web | `0` | identical probe results outside the server | | | | | |
| `L-A2` `@project:L-A1` `Iterate`, pause, resume | Web | [3] | `BUDGET_EXHAUSTED_CHECKPOINTED` | 10 | 4 | 9/9 (parent and child) | 149,310 / 34,033 | 0.1903 |
| `L-A3d (raw)` Sutton-Graves unfolded | CLI | 5 | structured JSON `TASK_UNIT_FRACTIONAL_DIMENSION` at `INIT_LOCK` | 0 | 0 | | 10,053 / 3,951 | 0.0132 |
| `L-A3d` (integer-dimension form), final code | CLI | 0 | `GOAL_ACHIEVED_CERTIFIED` | 3 | 3 | 9/9 | 30,357 / 8,481 | 0.0367 |
| `L-A3d` earlier attempt, before the numeric-gate fix | CLI | 0 | `PARETO_CONVERGED_CERTIFIED` (wrong objective `0.05`, see 5.1) | 7 | 2 | 9/9 | 89,899 / 18,752 | 0.1204 |
| `L-A4a` Stefan-Boltzmann radiator, final code | CLI | 2 | `DEFINITIVE_INFEASIBILITY_CERTIFIED`, `0x17`, `CERTIFIED_LAWS` | 1 | 1 | 9/9 | 7,938 / 2,657 | 0.0110 |
| `L-A5a` `--physics-profile shbt`, `S_shunt = 100/1089` | CLI | 0 | `PARETO_CONVERGED_CERTIFIED`, `S_shunt` locked `0.0918274` | 4 | 1 | 10/10 | 25,396 / 6,551 | 0.0348 |
| SHBT law by id (no formula in the goal), final code | CLI | 0 | `PARETO_CONVERGED_CERTIFIED`, optimum `6857.5004 W` | 4 | 2 | 10/10 | 29,271 / 7,938 | 0.0390 |
| `L-A5b` `--physics-profile auto-frontier` (lock-only contradiction) | CLI | 2 | `DEFINITIVE_INFEASIBILITY_CERTIFIED`, `TASKSPEC_LOCK_CONTRADICTION`, escalation skipped | 1 | 0 | 9/9 | 2,451 / 982 | 0.0040 |
| Diagnostic and pre-fix runs (six runs that each drove one fix below, plus one lock-only failure) | CLI | | see section 3 | | | | | 0.4022 |
| Flash planner (3 calls) | Web | | | | | | | 0.0070 |
| **Total** | | | | | | | | **1.003** |

Findings per scenario:

- **`L-A1`.** `E_ALIAS_COLLISION`: 0 (v1: present in 4 of 6 cycles). Four components committed with both objectives bound; the certified
  Pareto frontier is non-empty (`R_th` about `0.032 K/W`, `P_pump` about `11 W` at the box edge). SSE replay: 90 `log`,
  63 `cycle_update`, 1 `run_terminal`; `Cycle N done` lines arrive in order; 0 consecutive duplicate log lines; 0 leak
  candidates; console errors 0, CSP violations 0, external requests 0, logo `naturalWidth` 1024. A concurrent second
  `POST /run` returned `409 PROJECT_BUSY`. The worker kept the host proxy variables (v1 crashed here).
- **`L-A2`.** The child's sealed lock equals the parent's constants (`Q_heat 400`, `T_in 310`, `L_fp 0.06`,
  `W_fp 0.05`, `H_ch`, fluid properties), variables, objectives and constraints, plus exactly two added constraints
  (`T_base <= 355 K`, `DeltaP <= 25000 Pa`) and their two constants, recorded in `changes_vs_parent.json`. Pause at cycle 2:
  `0` `PENDING` reservations; resume ran to the cap; the parent directory hash is identical before and after; both
  workspaces audit 9/9. Limit: the child did not reach a certified feasible design inside `$0.19`, because no
  component producing `T_base` or `DeltaP` was admitted (the dossier states "No certified feasible design yet").
- **`L-A3d`.** The first live attempt locked `R_0 = 0.001`, `k_w = 3.39`, `R_ref = 0.05`, `M_ref = 1` for goal values
  `0.005`, `20`, `0.03`, `3.39`, and sealed a `0x17` over the drifted constants. Root cause: the numeric-fidelity gate
  matched a bare figure against any decade of any other value. Fixed; the final attempt locked every constant
  exactly and certified `M = 5`, `R_n = 0.01`, objective `0.25 = M^2 * R_n`. Not exercised: the coupled implicit
  wall-temperature balance (Newton path); the certified laws are conservative envelopes.
- **`L-A4a`.** `T_s` is now a locked design variable `[0, 300] K`; the committed law
  `Q = epsilon*sigma*A*(T_s^4 - T_bg^4)` makes `Q >= 1200 W` infeasible (maximum `about 436 W`); one cycle, `$0.011`.
- **`L-A5a`.** `S_shunt` is exact. One SHBT component admitted through Vault Manifest v2 under
  `CONDITIONAL_SHBT_MODEL`. The goal spelled the relation out, so Call 1 derived it rather than naming a pack law; the
  by-id path is the next row.
- **SHBT by id.** Cycle 1: `SHBT_LAW_INSTANTIATED` (`shbt_kdv_warp_stability_power`, box `beta_s in [1, 100]`), zero
  projection tokens; both components `VERIFIED_DISCOVERY` with `epistemic_scope = CONDITIONAL_SHBT_MODEL`.
- **`L-A5b`.** The v1 vacuous escalation is gone: a certificate that rests on no certified law is reported as
  `TASKSPEC_LOCK_CONTRADICTION` and `AUTO_FRONTIER` does not fork. The by-law escalation branch is covered offline only.

---

## 3. Checklist of every v1 finding

`FIXED_VERIFIED` means closed by code plus a permanent offline test; the "Live" column names the live scenario that
confirmed it, where one exists. The new offline tests are in `tests/artifax/`.

### P0

| Item | Status | Fix (files) | Offline tests | Live |
|---|---|---|---|---|
| `P0-1` false `0x17` | `FIXED_VERIFIED` | `consistency/pinned_params.py` (new), `gate_l1_static.py` (`L1_UNBOUND_PINNED_PARAMETER`), `infeasibility.py` (unlicensed laws excluded, `find_feasibility_witness`, `INFEASIBILITY_WITNESS_CONFLICT`) | `test_p0_1_infeasibility_soundness.py` (8) | `L-A3d`, `L-A4a` |
| `P0-2` `bundle.zip` 409 | `FIXED_VERIFIED` | `control/fsm.py` `_portable_envelope` (relative `vault_dir`), `web/exporter.py` (vault members archived without the `.hypo` segment), `service/readonly.py` `_vault_view` | `test_p0_2_bundle_export_real_falsum_workspace.py` (2) | `L-A1` |
| `P0-3` revision locks a different problem | `FIXED_VERIFIED` | `service/revision.py` (new, `TaskSpecDelta` deterministic merge), `service/lifecycle.py` `_revise_lock`, `service/lineage.py`, `control/llm_agent.py` `revise_lock`, `schemas/llm_io.py` | `test_p0_3_revision_lock_fidelity.py` (6) | `L-A2` |
| `P0-4` proxy env stripped | `FIXED_VERIFIED` | `web/run_manager.py` allow-list, `governance/provider_errors.py` (unsent errors refunded, bounded backoff), `web/worker.py` `_mark_crashed` | `test_p0_4_worker_proxy_and_crash_accounting.py` (6) | `L-A1`, `L-A2` |

### P1

| Item | Status | Fix (files) | Offline tests | Live |
|---|---|---|---|---|
| `P1-1` untranslatable yield, alias collisions, dead Mode A | `FIXED_VERIFIED` | `control/cycle_brief.py` (Block E cap bug: the v1 cap of 400 dropped the whole directive; rejection memory in Block C), `form_projection.py` `disambiguate_case_collisions`, `llm_agent.py` fallback keyed `target:subsystem` with synthesized brief, `fsm.py` `wiring_dimension_error` and `_bind_addressed_metric` (the v1 B1 binding compared lowercase roles to uppercase names and never ran), repair-stall stop | `test_p1_lock_fidelity_and_yield.py` | `L-A1` (0 alias collisions), Mode A fired in 6 workspaces |
| `P1-2` Call-1 truncation | `FIXED_VERIFIED` | `llm_agent.py` `REASONING_MAX_OUTPUT_TOKENS = 4096`, `finish_reason` check, `REASONING_TRUNCATED` / `REASONING_CONTINUED`, one continuation | `test_p1_lock_fidelity_and_yield.py` | seen live in the SHBT law run |
| `P1-3` lock fidelity | `FIXED_VERIFIED` for literals and case; **`OPEN_ARCHITECTURAL_GAP`** for fractional dimensions | `service/lock.py` `check_numeric_fidelity` (exact for bare figures; unit scale only for figures written with a unit; the sealed regime text counts as stated), `case_collisions`, `FRACTIONAL_DIMENSION_HINT`, `INIT_LOCK_TRANSLATION_ATTEMPTS = 3`, LOCK RULES in the `init_lock` brief, `schemas/llm_io.py` `normalize_label_id` | `test_p1_lock_fidelity_and_yield.py` | `L-A5a`, `L-A3d`; fractional case: `L-A3d (raw)` |
| `P1-4` vacuous `AUTO_FRONTIER` | `FIXED_VERIFIED` | `control/fsm.py` (`TASKSPEC_LOCK_CONTRADICTION`, escalation only with certified laws) | `test_p1_lock_fidelity_and_yield.py`; `tests/artifax/shbt/test_shbt_e2e_and_auto_frontier.py` | `L-A5b` |
| `P1-5` trivial slices and plateau convergence | `FIXED_VERIFIED` | `control/termination.py` (objective coverage required), `fsm.py` (aux-only commits do not reset the stall breaker), `readonly.probe_point` `incomplete_model`, `web/exporter.py` | `test_p1_lock_fidelity_and_yield.py`, `test_p2_planner_and_web_polish.py` | `L-A1` (both objectives bound) |
| `P1-6` cycle budget burned by untranslatable proposals | `FIXED_VERIFIED` | `governance/budget_governor.py` `check_cycle_cap(free_cycles=)` (hard bound 2x `max_cycles`), `fsm.py` `untranslatable_cycles`; per-cycle token caps now fail the cycle, not the run (`CYCLE_SCOPED_AXES`) | `test_p1_lock_fidelity_and_yield.py` | `L-A1` (6 substantive + 4 free cycles) |

### P2

| Item | Status | Fix | Offline tests |
|---|---|---|---|
| `P2-1` planner `task_id` / raw 422 | `FIXED_VERIFIED` | `web/planner.py` `normalize_task_id`, one bounded schema-repair re-ask, `PLANNER_BAD_OUTPUT` | `test_p2_planner_and_web_polish.py` |
| `P2-2` runnable-looking invalid directive | `FIXED_VERIFIED` | `DirectiveProposal.draft_errors`, `static/app.js` disables Run Directive | `test_p2_planner_and_web_polish.py` |
| `P2-3` `budget_fit` pessimistic | not addressed (low severity) | live `L-A1`: estimate `$0.18-$0.55` vs actual `$0.14` | none |
| `P2-4` non-monotonic spend meter | `FIXED_VERIFIED` | `event_bridge.py` committed-only `spent_usd`, `pending_reserved_usd`, `app.js` monotonic meter | `test_p2_planner_and_web_polish.py` |
| `P2-5` crash billing and status | `FIXED_VERIFIED` | see `P0-4`; `FAILED` status | `test_p0_4_worker_proxy_and_crash_accounting.py` |
| `P2-6` log noise and ordering | `FIXED_VERIFIED` | `event_bridge.py` `_closed_before`, `_dedupe`, `log_projector.py` | `test_p2_planner_and_web_polish.py` |
| `P2-7` `PROJECT_BUSY` wording | `FIXED_VERIFIED` | `web/server.py` | `test_p0_4_worker_proxy_and_crash_accounting.py` |
| `P2-8` simulator usage and incomplete model | `FIXED_VERIFIED` | `web/exporter.py` `_sim_usage_lines`, `SimulateOut.incomplete_model` | `test_p2_planner_and_web_polish.py` |
| `P2-9` composer label and duplicate toast | `FIXED_VERIFIED` | `static/app.js` | `test_p2_planner_and_web_polish.py` |
| `P2-10` CLI lock-failure contract | `FIXED_VERIFIED` | `cli.py` `_emit_error`: structured JSON, exit `5` | `test_p1_lock_fidelity_and_yield.py` |
| `P2-11` KaTeX on live content | not addressed | dossiers still contain no math | seeded offline test unchanged |
| `P2-12` graceful shutdown | `FIXED_VERIFIED` | `cli.py` `serve --graceful-shutdown-s` (default 5) | `test_p2_planner_and_web_polish.py` |

### M4 (`A5a`)

`FIXED_VERIFIED`. `HypothesisProposal.shbt_law_id` / `shbt_domain_box` (null under `STANDARD`),
`OuterLLMAgent._instantiate_shbt_law` (deterministic instantiation of the sealed `mode_b_target_form_template`, zero LLM tokens),
FSM validation against the routed laws and the law's own box. Tests: `test_m4_shbt_mode_b_template_admission.py` (5, including
a Rust-compiled campaign that audits `shbt_pack_0x18`, and `STANDARD` having no route to a pack law). Live: by-id admission, audit 10/10.

### Fixes found by the live campaign (each with an offline test)

| Live finding | Fix | Test |
|---|---|---|
| Numeric gate accepted `0.005 -> 0.001`, `20 -> 3.39` (any-decade tolerance) | exact match for bare figures | `test_a_bare_figure_is_not_kept_alive_by_an_unrelated_decade_of_another_value` |
| A certified component whose output name differs from the metric symbol stayed unwired, so no certificate (`L-A4a`) | working deterministic binding, single non-dimensionless output only | `test_addressed_metric_is_bound_to_a_differently_named_output_and_its_siblings` |
| Flash wired a dimensionless variable to a temperature port | dimension-aware wiring validator names the sources that fit | `test_wiring_dimension_check_names_the_sources_that_fit` |
| Capitalised `constraint_id` failed all 3 lock attempts | `normalize_label_id` | `test_constraint_and_objective_ids_are_normalised_not_rejected` |
| A bounded free input (`T_s`) was left undeclared | LOCK RULE 6 | covered by the live `L-A4a` rerun |
| Per-cycle token cap ended the whole run with 70% of the dollars unused | `CYCLE_SCOPED_AXES` | `test_a_token_cap_hit_by_any_reservation_in_a_cycle_fails_that_cycle_and_the_run_continues`, `test_a_per_cycle_token_cap_inside_falsum_fails_the_cycle_not_the_run` |
| Mode B repair repeated an identical diagnostic | `TARGET_FORM_REPAIR_STALLED` stop | `test_prose_fallback_only_after_a_second_failed_projection_of_the_same_claim` |

---

## 4. Offline hard gates (final tree)

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 94 passed |
| `maturin develop --release` | built and installed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | clean |
| `pytest -m "not live and not serial" -n 4` | 1977 passed, 1 skipped |
| `pytest -m "serial and not live" -n 0` | 144 passed |
| `tests/test_import_dag.py` + `tests/test_frozen_core.py` | 87 passed |
| `tests/artifax/web/` (includes Playwright smoke and `test_layering.py`) | 40 passed |
| `git diff --stat -- tests/frozen_core_manifest.json hypo_verify/` | empty |

New regression tests in this sprint: 65 (`8 + 2 + 6 + 6 + 20 + 18 + 5`) across seven files, plus the edits to eight existing tests listed in the commit.

---

## 5. Larger architectural issues (not hacked around)

### 5.1 Objective and constraint definitions are prose, not locked (soundness-relevant)

- **Evidence.** `L-A3d`, attempt 3: goal "minimize the drag proxy `M^2 * R_n`". The lock stored
  `MINIMIZE drag_proxy [m]` with only a `metric_port`. Call 1 then proposed `drag_proxy = M * R_n`; Falsum certified that
  law (it is a true statement about itself), it was committed, and the run converged at `0.05`. The correct value is `0.25`.
  The final attempt chose `M^2 * R_n` and achieved the goal, so the failure is probabilistic.
- **Root cause.** `schemas/task_spec.py` `ObjectiveSpec` (and the constraint left-hand side) carries only a port name.
  Certification proves a component's law against its own claim; nothing ties that law to the formula the user wrote.
- **Why not patched here.** A real fix changes the sealed `0x10` TaskSpec schema and the composition gates: an
  optional `definition_expr` on objectives and derived metrics, locked at `INIT_LOCK`, plus an equivalence check
  (Z3 or the Rust runtime on a sampled grid) between the definition and the admitted component output. Changing the sealed
  schema invalidates every historical digest, and any string-matching shortcut would be prompt-specific.
- **Interim mitigation.** Operators should read the Active Verified Subsystem Graph in `DESIGN_DOSSIER.md`: it prints
  each admitted law.

### 5.2 Fractional SI exponents (`P1-3` residual)

- **Evidence.** `L-A3d (raw)`: `TASK_UNIT_FRACTIONAL_DIMENSION: kg^(1/2)*m^(3/2)*s^(-3)`, exit `5`, `$0.0132`.
- **Root cause.** The task-level dimension is an integer `Q^7` vector (`schemas/task_spec.py`, `service/lock.py`), while
  `hypo_verify/ir/unit_algebra.py` already carries rational exponents internally. Allowing rationals at the TaskSpec layer
  changes the sealed schema and the Rust emitter signatures (frozen).
- **Behaviour now.** A guided error with the integer-dimension grouping convention in the lock brief (rule 4) and the CLI
  error JSON. A compliant restatement (`q = q_ref * sqrt(R_ref / R_n) * (M / M_ref)^3`) locks and runs.

### 5.3 Coupled implicit balances are still unproven live

No live run reached the Newton / Anderson implicit-component path: the `L-A3d` laws are conservative closed-form
envelopes, and the `q_cond` component is an upper-bound envelope wired to the constraint. The Rust implicit solver and
32-point parity on an implicit strongly connected component remain proven offline only. Next milestone: a live scenario
whose goal requires the implicit wall-temperature balance as an equality law.

### 5.4 Frozen `write_scanned_zip` silently drops `.hypo` path segments

`hypo_verify/research/zip_export.py` excludes any path containing a `.hypo` segment, which is why vault files were listed in the
manifest but absent from every bundle in v1. v1.2 works around it in the artifax layer (the exporter archives vault members
without the segment; `service/readonly._vault_view` rebuilds the layout for `artifax audit`). The right fix is in the frozen
exporter and was out of scope by rule.

### 5.5 Residual yield limits

- `PROPOSAL_UNTRANSLATABLE` is still common on multiphysics goals (roughly one cycle in three). The 32-slot single-blueprint
  limit (`TOO_MANY_SLOTS`) did not reappear in the web runs because Call 1 now decomposes, but it remains a hard solver limit.
- A Mode A fallback call is expensive (about 7-8k input tokens each); `L-A2` spent `$0.078` on one inconclusive Mode A cycle.
- `L-A2` shows that a revision adding metrics no existing component produces needs several cycles of new models; the
  `$0.25` / 5-cycle cap was not enough to certify a feasible child design.

---

## 6. Hygiene

All live workspaces, the pricing file, project directories and the shared cargo target lived in OS temp storage outside the
git tree and were deleted, together with the spawned `artifax serve` process and the headless browser, before the commit.
No API key was printed, logged or written: the proxy-injected host needs none and a placeholder value satisfied the client.
