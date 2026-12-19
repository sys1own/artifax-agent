# Final Operational Certification Audit v1.6

Starting point: `e3dfaf7` on branch `claude/kind-bohr-w1pi2t` (draft PR #3), which carried every v1.5 change. Five
universal Layer 2 - 5 fixes were added (R2, N1, N3, L1, B5 with the Web log polish), four more defects were found by the live
campaign and fixed the same way, and each change is locked by a permanent zero-token offline test.

Method: every live stage ran from `cwd=<TEMP>` against a real, non-editable release wheel (`maturin build --release`,
manylinux_2_35, CPython 3.13) installed into a fresh venv outside the git tree. `artifax_agent.__file__` resolved under
`<TEMP>/wheel_venv/lib/python3.13/site-packages/`. Provider: `deepseek` (`deepseek-v4-pro` reasoning, `deepseek-flash`
translation), pricing file outside git (`1.32/3.96` and `0.30/1.20` USD per 1M input/output tokens), shared cargo target
outside git, `--runner process` plus Playwright/Chromium for the Web stages. The provider key was never read from, written to
or printed in the workspace (the host injects it at the network proxy). The wheel was rebuilt five times as live findings were
fixed (section 6 says which wheel ran what); **every stage in the C4 / T6 matrix and the final confirmation runs below ran on the
final wheel**, built from the commit that precedes this report.

## 1. Final Operational Sign-Off Verdict

**`OPERATIONAL`** - all five pillars pass, all offline gates are green and the frozen-core diff is limited to the three
already-authorized files.

| Pillar | v1.4 | v1.5 | v1.6 |
|---|---|---|---|
| 1. Soundness (0 false certifications, ground-truth math) | PASS, P1-A coverage defect | PASS | **PASS**: 0 false `*_CERTIFIED` / `0x17` in any live run; every certified run matched independent ground truth (section 2) |
| 2. Billing and budget (ledger == SQLite, 0 `PENDING`) | PASS | PASS (1.3808 of 1.40 USD) | **PASS**: ledger == SQLite in every workspace; cost wall `exit 3` at 0.0120 USD of a 0.02 cap with 0 `PENDING`; total **0.7028 of 1.20 USD** |
| 3. Security and integrity (auth, tamper, leaks, frozen core, DAG) | PASS | PASS offline only | **PASS live and offline**: token 401/200, `PROJECT_BUSY`, `PREFLIGHT_BLOCKED`, 1-byte tamper `exit 6` and `409 PARENT_AUDIT_FAILED`, import DAG and frozen-core tests green |
| 4. Packaging and exports (wheel, bundle, 3-language parity) | PASS | PASS (parity not re-run) | **PASS**: wheel outside the tree, `bundle.zip` 200 + restored audit 9/9, 3-language `sim.zip` parity max rel err `0.0` on V-T1 and on the implicit-Newton V-T3 |
| 5. Yield and capability across unseen physics | FAIL | PARTIAL (V-T3 2 of 9) | **PASS**: V-T3 busbar 3 of 3 + 1 of 1 on the final wheel; unseen implicit PTC heater certified (after one defect fix, 2 of 2 since); V-T2 100 % of feasible coverage at 0 LLM cycles; V-T5a / V-T5b live |

Aggregate `PROPOSAL_UNTRANSLATABLE`: **7 of 106 cycles = 6.6 %** over every live run including the superseded pre-fix runs
(v1.4: 26.7 %, v1.5: 23.9 %); **0 of 43** over the final-wheel certified set.

## 2. Live Results (C1 - C4)

Every certified result below was checked against independent ground truth (bisection on the locked physics, analytic corners,
or a 70^3 brute-force grid). `audit` is the number of passing checks in `artifax audit` (9 for a STANDARD run, 10 when
`shbt_pack_0x18` is checked). "Wheel" is the build that ran it: W1 = first, W2 = after `TASK_SYMBOL_TOO_LONG`, W5 = final.

### C1 - V-T3 implicit busbar yield and an unseen implicit task (cap 0.10 USD each)

| Run | Wheel | Verdict (exit) | Cycles (commit / untranslatable) | Coverage | Parity (L1 - L4 audit) | Ground truth | audit | Tokens in / out | USD |
|---|---|---|---|---|---|---|---:|---|---:|
| busbar run 1 | W1 | `PARETO_CONVERGED_CERTIFIED` (0) | 4 (2 / 0) | 100 % box, 100 % of feasible (1009/1009) | 32/32, max rel err 0 | `T_b(0.04 m, 450 A)` = 320.80972300593754 K == independent bisection 320.80972300593754 K | 9/9 | 14,232 / 8,286 | 0.0192 |
| busbar run 2 | W1 | same (0) | 4 (2 / 0) | 100 % / 100 % (1009/1009) | 32/32 | same T_b, identical to the digit | 9/9 | 7,031 / 4,789 | 0.0115 |
| busbar run 3 | W1 | same (0) | 4 (2 / 0) | 100 % / 100 % (1009/1009) | 32/32 | same T_b | 9/9 | 11,778 / 6,357 | 0.0173 |
| busbar run 4 | W5 | same (0) | 4 (2 / 0) | 100 % / 100 % (1009/1009) | 32/32 | same T_b; also reproduced by `python -I`, `cargo run`, `g++` and `clang++` exports | 9/9 | 7,500 / 4,750 | 0.0127 |
| unseen ceramic PTC heater, attempt 1 | W1 | `STALLED_CIRCUIT_BREAKER` (4) | 5 (0 / 2) | - | - | the deterministic route fired in cycle 1 but the lock named a constant `resistance_temperature_coefficient` (34 characters) and the verifier envelope rejects symbols over 32 (`FALSUM_INPUT_REJECTED`) | 9/9 | 63,477 / 19,742 | 0.0739 |
| unseen heater, attempt 2 | W2 | `PARETO_CONVERGED_CERTIFIED` (0) | 3 (1 / 0) | 100 % / 100 % (908/908) | 32/32, max rel err 7.5e-15 | `T_p(60 V, 0.05 m)` = 448.18348197974 K vs independent bisection 448.18348197974484 K; `T_p(60 V, 0.03 m)` = 496.0785430839175 K vs 496.07854308419 K | 9/9 | 7,019 / 4,259 | 0.0110 |
| unseen heater, final-wheel repeat | W5 | `PARETO_CONVERGED_CERTIFIED` (0) | 3 (1 / 0) | 100 % / 100 % | 32/32 | same | 9/9 | 7,177 / 5,096 | 0.0123 |

The unseen task (`K^(-5/4)` coefficient, `exp` PTC resistance, `T^4` radiation, a state-dependent balance, two design variables
and a `T <= 450 K` constraint that bisects the box) was written after the code was frozen and never run before the campaign.
Yield on the first batch (W1, four fresh runs including the unseen task): **3 of 4 = 75 %**; after the one defect found
(`TASK_SYMBOL_TOO_LONG`, section 6) the next three runs (busbar 4, heater W2 and W5) certified **3 of 3**; busbar 3 of 3 on W1 and 1 of 1 on W5. Zero `UPPER_BOUND_NOT_COMPOSABLE` cycles
in any of these runs.

### C2 - Web UI V-T1 and the widened V-T2 (`--runner process` plus Playwright, final wheel)

| Run | Verdict | Cycles | Coverage | Ground truth | audit | USD |
|---|---|---|---|---|---:|---:|
| V-T1 hull (3 vars, `L in [1.0, 3.0]`, mass and range, `M_hull <= 30 kg`) | `PARETO_CONVERGED_CERTIFIED` | 4 (2 commits through `DIRECT_DEFINITION_BINDING`, 0 untranslatable) | 100 % box, 100 % of feasible (992/992) | locked box exactly `L [1, 3] m` (N1); min mass 5.0893800988 kg == brute force; **HV 99.18 %** of the 70^3 brute-force front; 104/104 front points feasible | 9/9; `bundle.zip` HTTP 200 (94,033 B), restored audit 9/9 | 0.0139 |
| V-T2 Linked Revision (`v in [1.2, 4.5]`, adds `P_tot <= 220 W`) | `PARETO_CONVERGED_CERTIFIED` | 5 (cycle 1: `PARENT_COMPONENT_RECERTIFICATION` with `box: CHILD_WIDENED`, 0 LLM; 0 untranslatable) | **100 % box, 100 % of feasible (394/394)** | **HV 99.33 %** of brute force over the widened box, 107/107 front points feasible | 9/9; parent audit still 9/9 and parent manifest `445fbd5e...` unchanged | 0.0159 |
| USER_STOP then Resume (UI Stop button, then UI Resume) | `PARETO_CONVERGED_CERTIFIED` after resume | stop at cycle 2, `USER_STOP` checkpoint | - | - | 9/9, 0 `PENDING` after stop and after resume | 0.0195 |

Browser audit (V-T1 inspector): 7 live `.katex` spans, **0 console errors, 0 page errors, 0 CSP violations, 0 external requests**.
Chat log box (replayed through `/stream?once=true`): every `Cycle N done` precedes `Cycle N+1 - diagnosing`, `Writing the design
dossier...` is followed by exactly one `Pareto front converged and certified`, and the last rejected target line carries no
`; retrying`. No `B5` cycle was dispatched in any final run.

### C3 - V-T5b pinned `T_b = 0.010 K` (the goal as written) and V-T5a (cap 0.15 / 0.10 USD)

| Run | Wheel | Verdict (exit) | Proof | audit | USD |
|---|---|---|---|---:|---:|
| V-T5b pinned, sample 1 | W2 | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | `Z3_QF_NRA_MUS` with MUS `{box:f_bit, law:def_p_vis.P_vis, definition:E_reset, constraint:reset_energy_limit}`, **`law_vault_runs` non-empty**, 0 constants mutated; live `AUTO_FRONTIER_ESCALATION` into `CONDITIONAL_SHBT_MODEL`; analytic `k_B T ln 2` = 9.5697e-26 J > 5e-26 J | 10/10 | 0.0168 |
| V-T5b pinned, samples 3 - 5 | W5 | same (2), 3 of 3 | the same MUS shape, `law_vault_runs` non-empty, one live `AUTO_FRONTIER_ESCALATION` each | 10/10 each | 0.0152, 0.0152, 0.0172 |
| V-T5b pinned, sample 2 | W5 | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | a different lock: the lock LLM collapsed `E_reset` to the constant definition `k_B * T_b * ln(2)`, so the existing `TASKSPEC_LOCK_CONTRADICTION` path certified (sound, sealed, no escalation, `fsm.py:1271`) | 10/10 | 0.0119 |
| V-T5a SHBT sensor at 1e-13 m | W2 and W5 | `PARETO_CONVERGED_CERTIFIED` (0) | 100 % / 100 % (909/909); `sigma_x(r_max = 2.8284271247)` = 1.034350564834234e-13 m == `1.75e-12 * exp(-sqrt(8))`; `shbt_pack_0x18` checked | 10/10 | 0.0153, 0.0125 |

V-T5b: 4 of 5 final-wheel samples took the composed `CERTIFIED_LAWS` route and escalated; the fifth is a correct but different
proof (see section 5, G1).

### C4 - T6 security, tamper, cost wall and export parity (final wheel)

| Check | Result |
|---|---|
| `sim.zip` `python -I run_oracle.py` vs `artifax simulate` (8 points, V-T1 and implicit busbar) | max rel err **0.0** on both |
| `sim.zip` `cargo run --release --offline` | max rel err **0.0** on both |
| `sim.zip` `g++ -std=c++20 -O2 -fno-fast-math` (and `clang++`, same `T_b` to the digit) | max rel err **0.0** on both |
| `bundle.zip` round trip | HTTP 200, restore + `artifax audit` 9/9 |
| Uncertified project `sim.zip` | `409 EXPORT_UNVERIFIED` (verdict `BUDGET_EXHAUSTED_CHECKPOINTED`) |
| 1-byte tamper in `DESIGN_DOSSIER.md` | `artifax audit` exit **6**; `sim.zip` `409 AUDIT_FAILED`; revision `409 PARENT_AUDIT_FAILED` (`run_manifest_0x16`) |
| 1-byte tamper in a Vault `sci_ir.json` | `artifax audit` exit **6**; revision `409 PARENT_AUDIT_FAILED` (`vault_bundles_blake3`) |
| `$0.02` cost wall | exit **3**, `BUDGET_EXHAUSTED_CHECKPOINTED`, spent **0.0120 USD**, 0 `PENDING` (3 `COMMITTED`), audit passes |
| `ARTIFAX_API_TOKEN` | no token 401, wrong token 401, correct token 200, `/api/v1/health` open |
| `409 PROJECT_BUSY` | second `run` and `resume` on a running project |
| Unpriced model | `409 PREFLIGHT_BLOCKED` (`UNKNOWN_MODEL_PRICING`) and the banner disables `#send` |
| CLI to Web adoption | a CLI busbar workspace copied into `--projects-dir` lists as `cli_adopted`, `CERTIFIED_PARETO`, exports in 3 languages |

### Spend

Reconciled from the hash-chained ledgers of the 26 distinct workspaces (copies excluded): **0.7028 USD** (553,528 input /
208,645 output tokens) against the **1.20 USD** cap, `--runner process` servers included. Of that, 0.427 USD went to runs that
exposed the defects in section 6 or were superseded by a later wheel (kept in the tables, not hidden).

## 3. Closure Table

| Item | Status | Files | Offline tests |
|---|---|---|---|
| R2 lock completeness and `implicit_binding.py` hardening | **CLOSED** (live: 3 of 3 implicit runs since the length gate, 4 of 4 busbar runs overall) | `service/lock.py` (`undefined_symbols`, `check_symbol_completeness`, `TASK_UNDEFINED_SYMBOL`, `TASK_SYMBOL_TOO_LONG`), `control/implicit_binding.py` (iterative-DFS cycle detection, depth 32, unit-consistent anchor, multi-root fallback), `control/direct_definition.py` (chained definitions, builtin `pi`), `control/fsm.py` route (B) | `test_v16_lock_completeness_and_bound_fidelity.py` (14), `test_v15_implicit_balance_binding.py` (13), `test_v16_widened_recertification_and_pinned_infeasibility.py::test_chained_definitions_and_the_builtin_pi_...` |
| N1 binding-aware bound fidelity | **CLOSED** (live: `L [1, 3] m` honoured exactly) | `service/lock.py` (`check_variable_bound_fidelity`, SI-converted lock values in `_draft_numbers`) | same file: `[0.6, 2.8]` rejected although 1.0 and 3.0 appear elsewhere, `[1000, 3000] mm` accepted, five clause shapes |
| N3 zero-LLM widened parent recertification | **CLOSED** (live: `CHILD_WIDENED` in cycle 1, 394/394, 0.0159 USD vs 0.1419 USD before) | new `control/widened_recert.py`, `control/fsm.py` route (A), diagnostic `PARENT_WIDENED_RECERTIFICATION_REFUSED` | `test_v16_widened_...py` (13): widened certification at 0 tokens, dry-compile refusal falls back in the same cycle, exactly one parent-box retry, builtin `pi` in the envelope |
| L1 sound pinned-constant composition | **CLOSED** (live: `CERTIFIED_LAWS`, `law_vault_runs` non-empty, 4 of 5, `T_b` untouched) | `consistency/infeasibility.py` (`definition:{port}` assertions, `const_call` interval over-approximation of `ln(2)`), `control/bottleneck.py` (B1 dependency ranking), `control/direct_definition.py`, `control/fsm.py` route (D) | same file: dependency ranking, certified `0x17`, feasible cap never certified, `AUTO_FRONTIER_ESCALATION`, 16-digit literal guard |
| B5 termination hygiene | **CLOSED** (live: 0 `UPPER_BOUND_NOT_COMPOSABLE` in every final run) | `control/bottleneck.py` (no scalar `B5` for 2 or more objectives) | `test_v16_b5_termination_and_log_polish.py` (10) |
| Web log polish | **CLOSED** (live: ordering, single verdict line, no trailing `; retrying`) | `web/log_projector.py`, `web/event_bridge.py`, `control/llm_agent.py` (`max_attempts` / `final` on the rejection event) | same file; `test_p3_log_projection_accuracy.py`, `test_p2_planner_and_web_polish.py` updated for the corrected cycle label |
| T6 matrix | **CLOSED** (section 2, C4) | no code change | live |

## 4. Offline Gates (`PYTHONUTF8` unset, Linux x86_64, Python 3.13, Rust 1.97, final tree)

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 95 passed (75 Falsum native, 20 `artifax_sim_runtime`) |
| `maturin develop --release` and `maturin build --release` | built and installed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | clean |
| `pytest -m "not live and not serial" -n 4` | 2214 passed, 1 skipped |
| `pytest -m "serial and not live" -n 0` | 144 passed |
| `tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/ tests/artifax/test_two_stage_llm_separation.py` | 149 passed (with a Chromium path supplied through `ARTIFAX_CHROMIUM`) |
| `git diff --stat origin/main -- hypo_verify/ tests/frozen_core_manifest.json` | exactly `default_verification.py`, `positive.py`, `tests/frozen_core_manifest.json` (owner-authorized in v1.5); **no edit under `hypo_verify/` in v1.6** |

New tests this sprint: 37 (`14 + 13 + 10`) plus 3 updated expectations.

## 5. Remaining Issues / Missing Pieces

None of these blocks the release; they are recorded so the next audit can start from them.

* **G1 - V-T5b lock shape (`control/fsm.py:1271`).** When the lock LLM writes `E_reset` as the constant expression
  `k_B * T_b * ln(2)` instead of `P_vis / f_bit`, the sound `TASKSPEC_LOCK_CONTRADICTION` path certifies infeasibility without a
  Vault law, and `AUTO_FRONTIER` is skipped by design ("no SHBT law can resolve it"). 1 of 5 final-wheel samples. The app cannot
  force which of the two equivalent locks the model writes; the composed route covers the other four.
* **G2 - `rhs_expr` is excluded from the symbol-completeness gate (`service/lock.py`, `undefined_symbols`).** A constraint
  right-hand side may name an open B1 component output, so rejecting it would refuse valid locks. Governing equations and every
  `definition_expr` are checked.
* **G3 - verifier literal limit.** A decimal literal with more than 15 significant digits lowers to a rational whose
  denominator exceeds 2^53 - 1 and RFC 8785 canonicalisation rejects it (`FALSUM_INPUT_REJECTED`). The deterministic routes
  now decline such a definition (`direct_definition._has_unrepresentable_literal`) and leave it to the reasoning route; the frozen
  core is untouched.
* **G4 - re-claiming a falsified relation.** After Falsum falsifies a relation, claiming the same relation again in the same
  workspace returns `UNIQUENESS_FAILED:UNRESOLVED_PRIOR_RELATION`, so a runtime fallback after falsification cannot succeed. N3
  therefore relies on the zero-token dry compile (`preflight_form(deep=True)`) refusing a false widened claim before it is sent.
* **G5 - frozen-core boundary left as documented.** `hypo_verify/.../sealed_plan.py:117` (`>= 1e12`) is untouched and remains a
  known offline boundary.
* **G6 - multi-objective models converge by plateau only.** With no scalar `B5` for 2 or more objectives, a closed multi-objective
  model settles through the three-cycle zero-token `NO_BOTTLENECK` plateau, never through a physical ceiling.
* **G7 - simulator optimizer reports corners approximately.** `artifax simulate --optimize` returned `sigma_x = 1.0384e-13 m`
  for V-T5a (the exact corner is 1.0344e-13 m, a 0.4 % optimizer gap); the certified model itself is exact at the corner.

## 6. New Findings From This Campaign (all fixed, each with an offline test)

| # | Found by | Defect | Fix | Test |
|---|---|---|---|---|
| F1 | C1 heater attempt 1 (W1), 0.0739 USD | `INIT_LOCK` accepted a 34-character constant name; the verifier envelope allows 32, so the first committed route died with `FALSUM_INPUT_REJECTED` and the run stalled | `TASK_SYMBOL_TOO_LONG` gate in `draft_to_task_spec` (Call 2 retries with a shorter name) | `test_lock_rejects_identifiers_the_verifier_envelope_cannot_carry` |
| F2 | C2 V-T1 log replay (W2) | the terminal verdict line was projected twice (terminal STATE, then `WEB_RUN_ENDED`, with the tech-spec lines between them) | per-stream `finalize_logged` de-duplication in `web/event_bridge.py` | `test_terminal_verdict_line_is_not_repeated_after_the_tech_spec_lines` |
| F3 | C2 V-T2 (W3), 0.1419 USD | the N3 envelope re-derivation could not evaluate the builtin `pi` (`A_f = pi*D^2/4`), kept the parent's 300 W bound on the wider box and Falsum refused it, falling back to 9 LLM cycles | builtin constants in the evaluation environment of `widened_recert._rederive_bound` | `test_a_formula_using_the_builtin_pi_still_gets_a_rederived_envelope_bound` |
| F4 | C2 V-T1 resume (W3), 0.0907 USD | `M_hull = rho_hull * pi * D * L * t_wall` and the chained `R = E_batt / P_tot * v` were never bound by the zero-LLM route (builtin `pi`, chained definitions), so a V-T1 run could spend nine reasoning cycles and stall | route (B) falls back to `build_definition_sweep_form` (inlines the chain, accepts `pi`) | `test_chained_definitions_and_the_builtin_pi_are_certified_by_the_deterministic_route` |

Observation, not a defect: a `USER_STOP` checkpoint is reported with verdict `BUDGET_EXHAUSTED_CHECKPOINTED` and reason
`stopped by user (USER_STOP)`; `Resume` continues it in place with 0 `PENDING` reservations.

## 7. Release Gate Decision

Gate conditions and evidence:

1. 0 false certifications: met (section 2, ground-truth column).
2. V-T3 implicit yield >= 75 % over >= 4 fresh runs and the unseen implicit task certified: met (3 of 4 on the first batch, 3 of 3
   after the one fixed defect; the unseen heater certified on both later runs).
3. Aggregate `PROPOSAL_UNTRANSLATABLE` <= 20 %: met (6.6 %).
4. V-T2 100 % coverage, V-T5a and V-T5b live with the pinned `T_b`: met (394/394; V-T5b 4 of 5 composed `0x17` with escalation, 5 of 5
   certified infeasible).
5. T6 100 % green on the exact final wheel: met.
6. All offline gates green and the frozen-core diff limited to the three authorized files: met.

**Decision: `OPERATIONAL`.** `README.md` was updated (no emojis) and `claude/kind-bohr-w1pi2t` is merged into `main`.

## 8. Cleanup

Every `artifax serve` process, worker and Chromium instance was terminated (0 orphans checked with `pgrep`), and the temp tree
(`dist/`, `wheel_venv/`, `projects/`, `cli_runs/`, `exports/`, `goals/`, `pricing.json`, the shared `cargo_target/`) was deleted
completely. No API key, `.env`, token or host path was written to the repository.
