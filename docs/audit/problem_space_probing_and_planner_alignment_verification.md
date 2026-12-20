# Problem-space probing and planner-to-engine alignment: verification report

Scope: milestones M1 (one engine contract and preflight shared by the Planner and `INIT_LOCK`), M2 (problem-space map, structured
failure hints, deterministic target-attainability probe B6), M3 (verdict, brief, dossier and audit plumbing) and M4 (zero-token
tests), followed by a budget-capped live campaign against DeepSeek.

## 1. Files

Created: `schemas/engine_contract.py`, `composition/engine_contract_build.py`, `service/engine_preflight.py`,
`schemas/problem_space.py`, `control/problem_space.py`, `control/failure_hints.py`, `control/limit_probe.py`,
`tests/artifax/test_problem_space_probing.py`, `tests/artifax/test_planner_engine_alignment.py`.

Modified: `service/{lock,lock_domain,lifecycle,readonly}.py`, `control/{capability_preflight,form_projection,bottleneck,fsm,
termination,cycle_brief,llm_agent}.py`, `schemas/{errors,llm_io}.py`, `web/{planner,preflight,schemas,server,worker,
log_projector,project_store}.py`, `docs_writer/{dossier,reporter,tech_spec,spec_context}.py`, `static/app.js`, `README.md`, and
three existing tests whose expectations the new design intentionally changed (planner now answers `clarify` instead of returning
an unusable draft; lifecycle wiring now lives in `engine_preflight`).

Not touched: `hypo_verify/`, `tests/frozen_core_manifest.json` (empty `git diff --stat`), SQLite DDL, `0x15` sealed payloads.

## 2. Refinements and how each was verified

| Refinement | Implementation | Test |
| --- | --- | --- |
| 1. Dimensionless `W(x)` and soundness gates | `limit_probe.explain_attainability`: every `max` argument divided by a positive scale; gates for closed objective, fidelity >= 2 with coverage, locked constants | `test_b6_attainability_mixed_si_units` (watt objective, Pa constraint, K and Pa inputs; `preflight_form(..., deep=True)` passes) |
| 2. Live-frontier check | `FRONTIER_EXHAUSTED_CERTIFIED` needs closure, non-empty front, no contradictions, coverage, empty live filtered ranking, all mapped bottlenecks terminal, and one proven limit | `test_frontier_exhausted_requires_empty_live_rank`, `test_frontier_exhausted_terminates_cleanly` |
| 3. Supersession invalidation | `LimitProvenance.component_ids`; `ProblemSpace.on_supersession` re-opens a `CERTIFIED_LAWS` limit as `PARTIALLY_BOUNDED`, keeps the proof as history; `TASKSPEC_ONLY` and 0x17 stay absorbing | `test_certified_laws_limit_reopens_on_supersession` |
| 4. Web layering | contract in `schemas`, builder in `composition`, re-exported from `service.engine_preflight`; `web/*` never imports `composition` | `test_import_dag_and_layering`, plus the unchanged `test_import_dag.py` and `test_layering.py` |
| 5. S6 bound and S9 scope | S6 capped at 6000 ms (warn, never an HTTP timeout); S9 compares the draft with the Planner's drafted directive text only | `test_planner_s9_open_ended_delegated_prompt` |

## 3. Deviations from the specification (stated plainly)

1. `INTRINSICS` and `RHS_FUNCTIONS` are not equal: `RHS_FUNCTIONS` is a strict subset. P1 asserts
   `INTRINSICS == supported_functions() == contract.functions` and `RHS_FUNCTIONS` subset of the contract.
2. Spec item 14 (promote the metric-port lint to BLOCK) was not implemented; it remains a warning.
3. P10 checks the engine-side revision-delta rejection and that the revision path runs the shared preflight. The Planner does not
   itself check a delta against `@project:<id>`.
4. Block caps are A1200, B1000, C750, P1000, D650, E1150 (sum 5750); E stays above 1000. The rejection memory still lives in Block C
   rather than moving into Block P.
5. Verifier limits found while building B6: a three-way nested `Max` is refused by the verifier's algebra check
   (`ALGEBRAIC_EXECUTABLE_MISMATCH`), and a `Max` dominated by the objective gap fails identifiability. B6 therefore tries the
   full `W` claim first and falls back to the strictly stronger objective-only claim; when neither verifies, the probe is skipped
   (`ATTAINABILITY_PROBE_SKIPPED`) and nothing is promoted.
6. Not implemented: class-aware remediation text in `loop_recovery`, the stall breakdown by hint kind in `termination`, the
   `brief_version = 2` marker, and automatic wiring of `ProblemSpace.rebuild` (the legacy-workspace rebuild exists and is tested, but
   the FSM does not call it; a workspace without a map simply starts an empty one and cannot promote older evidence).

## 4. Offline gates

Run after `git pull --rebase origin main` (origin/main had no newer commits) on the final tree:

| Gate | Result |
| --- | --- |
| `cargo test --workspace --release` | 95 passed, 0 failed (20 + 75, plus two empty harnesses) |
| `maturin develop --release` | installed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | all checks passed |
| `pytest -m "not live and not serial" -n 4` (UTF-8 mode unset) | 2370 passed, 6 skipped, 0 failed |
| `pytest -m "serial and not live" -n 0` (UTF-8 mode unset) | 144 passed, 5 skipped, 0 failed |
| `test_import_dag.py`, `test_frozen_core.py`, `web/test_layering.py` | 93 passed |
| `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json` | empty |

New tests: `test_problem_space_probing.py` holds T1 to T14 (T12 is a static check that the audit pointer code is present and
additive; the tamper-and-fail path is exercised only by the live audits that passed), `test_b6_attainability_mixed_si_units`,
`test_certified_laws_limit_reopens_on_supersession`, `test_frontier_exhausted_requires_empty_live_rank`, three FSM wiring tests for
B6 and PL-1, and the regression tests listed in section 5. `test_planner_engine_alignment.py` holds P1 to P11 and
`test_planner_s9_open_ended_delegated_prompt`. Together 52 test cases (parametrised cases counted), all passing.

## 5. Live verification (DeepSeek, `deepseek-v4-pro` reasoning, `deepseek-flash` fast; cap USD 1.50 total, USD 0.45 per scenario)

| Scenario | Attempts | Result of the passing attempt | Cycles | Limit / hint | Audit | Tokens in / out | USD |
| --- | --- | --- | --- | --- | --- | --- | --- |
| L1 tight limit plus solvable second objective | 3 | `FRONTIER_EXHAUSTED_CERTIFIED`, exit 0 | 4 | `B6:thermal_efficiency` `PHYSICAL_LIMIT_CERTIFIED`, `DUAL_MODE2B_INTERVAL_BB`, vault run `nl_10add7efbea3aa12`, target 0.62; dossier section 8 present | exit 0, `problem_space_pointers` true | 6,778 / 4,436 | 0.0108 |
| L2 interval-dependency friction | 2 | `GOAL_ACHIEVED_CERTIFIED`, exit 0 | 3 | `INTERVAL_DEPENDENCY_OVERAPPROXIMATION` hint emitted; no limit, no `STALLED_CIRCUIT_BREAKER` | exit 0 | 27,473 / 8,570 | 0.0309 |
| L3 ambiguous planner prompt to engine hand-off | 1 plan, 2 runs | planner: `clarify`, then `ready=True` with `preflight_digest`, `contract_digest`, `StructuredHandoff`; run 2 `GOAL_ACHIEVED_CERTIFIED` | 2 | `INIT_LOCK` passed on attempt 1, zero `LOCK_*` diagnostics | exit 0 | 22,691 / 9,304 (run 2) | 0.0296 |

Failed earlier attempts, kept in the total:

| Attempt | Outcome | Tokens in / out | USD |
| --- | --- | --- | --- |
| L1 attempt 1 | `STALLED_CIRCUIT_BREAKER` (projection errors on the efficiency law) | 117,960 / 23,301 | 0.1557 |
| L1 attempt 2 | `STALLED_CIRCUIT_BREAKER` (the agent stated a Carnot inequality instead of an explicit law) | 94,178 / 20,639 | 0.0963 |
| L2 attempt 1 | `STALLED_CIRCUIT_BREAKER` (formal-division refusal not recognised as interval friction) | 103,645 / 23,031 | 0.0994 |
| L3 run 1 (same hand-off) | `STALLED_CIRCUIT_BREAKER` (modelling difficulty, hand-off itself locked cleanly) | 94,174 / 20,299 | 0.1005 |

Planner calls (L3, two rounds): 24,911 in / 6,563 out, USD 0.0153.

Total live spend: engine runs USD 0.5232 plus planner USD 0.0153 = **USD 0.5386**, against the USD 1.50 cap.

L3 detail: round 1 returned `kind="clarify"` and asked to reduce a finite-element field request to a lumped model (the
unsupported spatial PDE class). After the answer, round 2 returned a ready directive carrying one non-blocking
`UNSUPPORTED_CLASS_SPATIAL_PDE_FEM` warning (the cue appears only in the earlier conversation turn).

### Defects the live runs exposed (fixed offline, each with a regression test)

* Verifier projection codes (`E_GAMED_CLAIM_DEMOTION`, `E_NUMERIC_LITERAL_LOST`, `PLANNING_VALIDATION_FAILED`) fell on a generic
  "split the law" directive; they now have specific formulation hints.
* The verifier's "formal division requires a domain-proven nonzero denominator" refusal was not classified as interval-dependency
  friction, so the agent was not told to factor the denominator.
* A hint row for the JCS "integer outside 2^53" rejection recursed; fixed, and the code is now a formulation hint.
* The preflight offender list for undefined symbols returned message words instead of the symbol names.
* Two hint codes duplicated each other for one failure; the generic one is now skipped when a specific one exists.

## 6. Caveats

* L1 passed only after the goal stated the efficiency formula explicitly. With the efficiency law left to the agent, two attempts
  stalled before any limit probe could run. The probe, promotion, termination and audit path is verified live; the agent's ability
  to discover such a law unaided on this problem is not.
* Live outcomes depend on model sampling: L1, L2 and L3 each needed more than one attempt (three, two and two respectively for
  the run).
* S6 on the Planner is bounded at 6000 ms, so a hard nonlinear infeasibility instance is reported as an undecided warning there and
  decided later by the engine's own prover.
* The B6 probe is skipped, not guessed, when the verifier refuses both claim shapes; a target that is physically unattainable but not
  expressible in a form the verifier accepts is therefore not promoted to a limit.
