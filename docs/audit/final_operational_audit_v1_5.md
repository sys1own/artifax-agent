# Final Operational Certification Audit v1.5

Starting point: `1614400` (ahead of the v1.4 audit commit `6655be7`; M1 - M4 were NOT on disk and were implemented here).
Everything is on branch `claude/kind-bohr-w1pi2t` (draft PR #3). **No push to `origin main` was made.**

Method: every live stage ran from `cwd=<TEMP>` against a real, non-editable release wheel
(`maturin build --release`, manylinux_2_35, CPython 3.13) installed into a fresh venv outside the git tree.
`artifax_agent.__file__` and `hypo_verify.__file__` both resolved under `<TEMP>/wheel_venv/lib/python3.13/site-packages/`.
Provider: `deepseek` (`deepseek-v4-pro` reasoning, `deepseek-flash` translation), pricing file outside git, shared cargo target
outside git. The wheel was built three times: once after a crash found by the first live attempt (N2), once after the
repository owner extended the frozen-core authorization to `positive.py` (R1 below), and the final wheel carries both. Runs of
V-T1, V-T2 and the first V-T3 / V-T4 ran on the second wheel; V-T5a, V-T5b and the V-T3 / V-T4 re-runs ran on the final wheel.
The temp tree, all servers and all browsers were removed at the end (section 8).

## 1. Final Operational Sign-Off Verdict

**`CONDITIONALLY_OPERATIONAL` - the release gate did NOT pass. No push to `origin main` was made and `README.md` was not edited.**

Nine of nine items are implemented and offline-verified; eight are also verified live against independent ground truth (P1-A,
P1-B, P2-1, M1 - M4, the stuck-`DRAFT` hole). The former blocker R1 (a second absolute-scale refusal in the frozen core) was fixed
under an explicit owner authorization and V-T5a / V-T5b now pass live. The remaining blocker, **R2 (V-T3 implicit busbar yield,
1 of 4 live runs certified through the reasoning route)**, was then addressed with a deterministic zero-LLM implicit-balance binding
(`artifax_agent/control/implicit_binding.py`, section 5). Live, the route fired in 3 of 5 fresh locks and certified the one run that
could finish inside its cap (V-T3 route run 1: 4 cycles, 0 untranslatable, 32/32 parity max rel err 2.78e-15, matches independent
ground truth, audit passes, 0.0264 USD). The other live runs on the new route either fell through before the final two fixes (a
lock that left `rho_Tb` / `A_s` undefined; a lock that split the balance over defining equations; a rejected-by-L1 first version) or
were stopped by the cap. **The 1.40 USD live budget is spent (1.3808 USD), so the final wheel's behaviour on the chained-equation lock
shape is verified offline against the real locked specification (zero tokens, full Mode B fast path) but not live, and one live
success is not a yield estimate.** Per the release gate that is not enough for `OPERATIONAL`.

| Pillar | v1.4 | v1.5 |
|---|---|---|
| 1. Soundness (no false `*_CERTIFIED` / false `0x17`, ground-truth math) | PASS, but P1-A coverage defect | **PASS**: every certified or infeasibility-certified run matches independent ground truth, 0 false certifications in any live run; coverage now gated |
| 2. Billing and budget (ledger == SQLite, 0 `PENDING`) | PASS | **PASS**: ledger == SQLite in every workspace, 0 `PENDING`; total 1.3808 USD of the 1.40 cap |
| 3. Security and integrity (auth, tamper, leaks, frozen core, DAG) | PASS | **PASS offline** (`test_security`, `test_frozen_core`, `test_import_dag`, `test_layering`); the live tamper/auth matrix (T6) was not re-run in v1.5 |
| 4. Packaging and exports (wheel, bundle round trip, parity) | PASS | **PASS**: wheel built and installed outside the tree, bundle 200 + restored audit 9/9; the 3-language export parity matrix was not re-run live |
| 5. Yield and capability across unseen physics (T3, T5a, T5b) | FAIL (P1-B, P1-C) | **PARTIAL**: T5a (1e-12 m and 1e-13 m scales) and T5b certified live; T3 certified 2 of 9 live runs (R2: 1 of 1 completed run on the new route, 1 of 8 otherwise) |

Aggregate `PROPOSAL_UNTRANSLATABLE`: **22 of 92 cycles = 23.9 %** over every live run including the superseded ones (v1.4: 26.7 %),
target <= 25 % met; **15 of 56 = 26.8 % over the runs on the post-`positive.py` wheels only** (the V-T3 runs that fell through to the reasoning route and the
pinned V-T5b account for it), which is over the target. The new route runs at 0 of 6 cycles untranslatable.

## 2. Live Results (V-T1 - V-T5b)

USD is the reconciled SQLite `budget_reservations` sum and equals the JSONL ledger in every row (exact parity, 0 `PENDING`).
Tokens are in / out. Brute force is an independent numpy grid (90^3 for the hull, bisection for the scalar tasks) over the
**locked** box and the same locked equations.

| Stage | Surface / profile | Verdict | Exit | Cycles (committed / untranslatable / refuted) | Certified box coverage | Parity | Ground truth | `artifax audit` | Tokens | USD |
|---|---|---|---|---|---|---|---|---|---|---|
| V-T1 | Web, `--runner process`, STANDARD, hull 3 vars / 2 objectives | `PARETO_CONVERGED_CERTIFIED` | UI | 5 (3 / 0 / 0) | 100.0 % box, 100.0 % of feasible (448/448) | 32/32 | min mass 14.6359 kg == brute force; max range 1,227,490.6 m == brute force (+0.000 %); 105/105 front points feasible, objective rel err 1e-15; **HV 99.36 % of brute force** (v1.4: 95.9 %) | 9/9; restored `bundle.zip` (HTTP 200, 171,508 B) 9/9 | 47,990 / 17,591 | 0.0644 |
| V-T2 | Web `Iterate`: `v` widened to [1.2, 4.5], `P_tot <= 220 W`; `USER_STOP` at cycle 2, Resume | `PARETO_CONVERGED_CERTIFIED` | UI | 9 (6 / 2 / 0; 1 rejected `L4_PORT_SUBSUMPTION_BROKEN`) | **75.2 % box / 82.2 % feasible at cycles 3, 5 and 8 (gate blocked convergence), 100 % / 100 % (298/298) at cycle 9** | 32/32 | min mass 14.6359 == brute force; max range 1,477,770.7 m == brute force (-0.000 %); 110/110 feasible; HV 99.25 %; front spans `v` 1.2 - 1.93 (the whole feasible span) | child 9/9, parent 9/9, lineage `parent unchanged`, parent manifest hash identical before/after | 134,246 / 31,405 | 0.1456 |
| V-T3 | CLI, STANDARD, `K^(5/4)` + `exp` + `T^4` implicit busbar | `PARETO_CONVERGED_CERTIFIED` | 0 | 4 (2 / 0 / 0) | 99.8 % box, 100.0 % of feasible (1009/1009) | **32/32, max rel err 0** | `T_bus(0.04 m, 450 A)` = 320.80972300593885 K vs independent bisection 320.8097230059376 K; 99/99 front points truly feasible; HV 99.94 % of the analytic frontier; I = 600 A reached at w = 0.02896 m, mass 1.5563 kg vs analytic 1.5566 | 9/9 | 28,477 / 9,108 | 0.0370 |
| V-T4a | CLI, narrow island (`tau * exp(-tau) >= 0.36`) | `PARETO_CONVERGED_CERTIFIED` | 0 | 2 (1 / 0 / 0) | 100 % / 100 % (86/86) | - | tau = 0.8060843159708238 vs bisection 0.8060843159708175 (rel 8e-15); no false `0x17` | 9/9 | 12,655 / 3,904 | 0.0188 |
| V-T4b | CLI, Betz ceiling (`Cp >= 0.62`) | `DEFINITIVE_INFEASIBILITY_CERTIFIED` | 2 | 1 (1 / 0 / 0) | - | - | max Cp = 16/27 = 0.5926 < 0.62; MUS {`box:a`, `law:def_maximize_cp.Cp`, `constraint:cp_ge_062`}, `Z3_QF_NRA_MUS`, `law_vault_runs` non-empty | 9/9 | 3,089 / 838 | 0.0044 |
| V-T5a (superseded, pre-fix) | CLI, `shbt`, sigma_sq = 1.75e-12 m, sigma_ba = 0.39e-12 m, first wheel | `STALLED_CIRCUIT_BREAKER` | 4 | 6 (1 / 3 / 0) | - | - | every form refused `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS` (frozen `positive.py` absolute floor); 0 `IDENTIFIABILITY_FAILED` (v1.4: all rejections) | 10/10 | 92,829 / 19,747 | 0.1137 |
| V-T5a (rescaled, second wheel) | CLI, `shbt`, sigma_sq = 8.0e-12 m, sigma_ba = 1.7e-12 m, `P = 2.5e-4 r^2 W` | `PARETO_CONVERGED_CERTIFIED` | 0 | 4 (2 / 0 / 0) | 100 % / 100 % (967/967) | - | u* = 4.332982594181446e-12 m vs analytic 4.332982594050e-12 (rel 3e-11); r* = 1.548801 vs 1.548813; 0 `IDENTIFIABILITY_FAILED` | **10/10** (`shbt_pack_0x18`), `CONDITIONAL_SHBT_MODEL` banner present | 8,067 / 2,787 | 0.0139 |
| V-T5b (superseded, pre-fix) | CLI, `auto-frontier`, pinned `T_b = 0.010 K`, `E_reset <= 5e-26 J`, first wheel | `STALLED_CIRCUIT_BREAKER` | 4 | 5 (0 / 2 / 0) | - | - | `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS` (the `positive.py` floor) and `FORMAL_EVIDENCE_UNVERIFIED` | 9/9 | 76,139 / 16,372 | 0.0876 |
| V-T5a (final wheel) | CLI, `shbt`, sigma_sq = 1.75e-12 m, sigma_ba = 0.39e-12 m (original goal) | `PARETO_CONVERGED_CERTIFIED` | 0 | 3 (3 / 0 / 0) | 100 % box, 100 % of feasible (967/967) | - | `minimize_u` = 9.7547748843164e-13 m vs analytic 9.754774878396085e-13 m (rel 6e-10); r* = 1.50128 vs 1.501224; 0 `IDENTIFIABILITY_FAILED`, 0 `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS` | **10/10** (`shbt_pack_0x18`), `CONDITIONAL_SHBT_MODEL` banner | 7,483 / 2,683 | 0.0123 |
| V-T5b (final wheel, goal as written, pinned `T_b`) | CLI, `auto-frontier`, `T_b = 0.010 K` pinned | `STALLED_CIRCUIT_BREAKER` | 4 | 5 (0 / 2 / 0) | - | - | **structural limitation, not scale**: a pinned point law cannot be formed into a universal sweep claim (`FORMAL_EVIDENCE_UNVERIFIED` / `OUTSIDE_FORM`); see section 5, L1 | 9/9 | 54,868 / 11,870 | 0.0600 |
| V-T5b2 (final wheel, `T_b` in [0.010, 0.020] K, `f_bit` in [1e9, 1e11]) | CLI, `auto-frontier`, `E_reset <= 5e-26 J` | `DEFINITIVE_INFEASIBILITY_CERTIFIED` | 2 | 4 (1 / 2 / 0) | - | - | k_B T ln2 at 10 mK = 9.5697e-26 J > 5e-26 J: infeasible, matches; MUS {`box:T_bath`, `law:c_erasure_energy_landauer.E_reset`, `constraint:reset_energy_cap`}, `Z3_QF_NRA_MUS`, `law_vault_runs` non-empty; **live `AUTO_FRONTIER_ESCALATION` at cycle 3 into `CONDITIONAL_SHBT_MODEL`** | **10/10** (`shbt_pack_0x18`) | 42,185 / 10,539 | 0.0482 |
| V-T3 re-run 1 (final wheel) | CLI, STANDARD, same goal, cap 6 cycles | `BUDGET_EXHAUSTED_CHECKPOINTED` | 3 | 7 (2 / 1 / 0) | - | - | no certification; rejections `L1_UNBOUND_PINNED_PARAMETER`, `ORACLE_DIMENSION_MISMATCH`, `L3_CROSS_MODEL_CONTRADICTION` | 9/9 | 69,117 / 18,450 | 0.0751 |
| V-T3 re-run 2 (final wheel) | same | `STALLED_CIRCUIT_BREAKER` | 4 | 6 (1 / 2 / 0) | - | - | no certification; `E_DIMENSIONAL_MISMATCH` (`equations:eq_balance_T_b`), `FALSUM_CYCLE_TOKEN_CAP` | 9/9 | 126,957 / 33,790 | 0.1542 |
| V-T3 re-run 3 (final wheel) | same | `STALLED_CIRCUIT_BREAKER` | 4 | 6 (1 / 2 / 0) | - | - | no certification; `L2_DISJOINT_VALIDITY_DOMAIN`, `FORMAL_EVIDENCE_UNVERIFIED`, `E_DIMENSIONAL_MISMATCH` | 9/9 | 123,242 / 30,534 | 0.1430 |
| V-T3 route run 1 (final-1 wheel) | CLI, STANDARD, same goal; deterministic implicit-balance binding fired at cycle 2 (`IMPLICIT_BALANCE_BINDING`) | `PARETO_CONVERGED_CERTIFIED` | 0 | 4 (2 / 0 / 0; 2 `UPPER_BOUND_NOT_COMPOSABLE`) | 100 % box, 100 % of feasible (1009/1009) | **32/32, max rel err 2.78e-15**, `DEUFLHARD_NEWTON_ANDERSON` | corner point w = 0.0289498 m at I = 600 A equals the independent analytic corner 0.02894983 m; reported margins match independent `363 - T_b` bisection to 2.4e-4 K over the 20 listed points (6-digit w rounding); `T_b(0.04, 450)` = 320.8097230059376 K (independent); worst listed point is 1.6 % below the analytic max-current frontier, full HV not re-measured | 9/9 | 13,945 / 5,562 | 0.0264 |
| V-T3 route run 2 (final-1 wheel) | same; lock split the balance over 8 defining equations with a named exponent `n_conv` | `BUDGET_EXHAUSTED_CHECKPOINTED` | 3 | 4 (2 / 1 / 0) | - | - | route did not fire (single-equation builder); fell through to the reasoning route; this lock shape is what the final fix covers (verified offline against this exact locked spec) | 9/9 | 47,346 / 15,162 | 0.0539 |
| V-T3 first route attempt (first wheel) | same, lock shape with a single balance equation | `STALLED_CIRCUIT_BREAKER` / `BUDGET_EXHAUSTED_CHECKPOINTED` | 4 / 3 | 6 / 6 | - | - | one lock left `rho_Tb` and `A_s` undefined (unsolvable, correctly not bound); the other fired the route but was refused `L1_UNBOUND_PINNED_PARAMETER` (two invented rescaling parameters; fixed: the form now pins only locked constants) | 9/9 | 183,777 / 48,835 | 0.2156 |
| V-T3 route run 3 (final wheel) | same, cap 0.03 USD | `BUDGET_EXHAUSTED_CHECKPOINTED` | 3 | 2 (1 / 0 / 0) | - | - | route fired in cycle 1 and committed (L1 - L4 pass, differential 1.55e-15); the cap, not the verifier, stopped it | 9/9 | 4,638 / 2,850 | 0.0111 |
| V-T4a re-run (final wheel) | CLI, narrow island | `PARETO_CONVERGED_CERTIFIED` | 0 | 2 | 100 % / 100 % (86/86) | - | settling cost 0.8060843159708238 (same as bisection to 1e-14) | 9/9 | 12,941 / 3,316 | 0.0153 |
| V-T4b re-run (final wheel) | CLI, Betz ceiling | `DEFINITIVE_INFEASIBILITY_CERTIFIED` | 2 | 1 | - | - | sealed `0x17` certificate `9d39bf4c57b9158a` | 9/9 | 3,113 / 980 | 0.0047 |
| aborted | Web, first attempt (crash N2) and a hull task with a degenerate front, both discarded | `FAILED` / paused | - | - | - | - | - | - | 49,922 / 19,287 | 0.0755 |

**Cumulative live spend: 1.3808 USD of the 1.40 cap** (0.5609 USD on the first two wheels, 0.5129 USD on the final-wheel T3/T4/T5 runs, 0.3070 USD on the route runs; 1,143,026 tokens in, 305,610 out; planner not used). The superseded T5a / T5b runs (0.2013 USD) and the route runs that fell through are included. No run exceeded its cap; ledger == SQLite and 0 `PENDING` in every workspace.
Live browser audit (V-T1 and V-T2): 0 console errors, 0 page errors, 0 CSP violations, 0 external requests, logo
`naturalWidth` 1024, 26 `.katex`, 0 `.katex-error`.

Live evidence that P1-A works as designed: in V-T2 the loop reached `EVALUATE_TERMINATION` at cycles 3, 5 and 8 with the
objective hypervolume flat (it would have converged under v1.4) and the gate held it open at 75.2 % of the box; it converged
only after a component re-certified the full widened `v` range (cycle 9, 100 %). The dossier of both runs contains the new
"Certified Design-Space Coverage" table.

## 3. Closure Table

| Item | Status | Files changed | Offline tests |
|---|---|---|---|
| M1 inspector tab race | **CLOSED** (live-verified, browser) | `artifax_agent/static/app.js` (`inspectorLoadSeq`) | `tests/artifax/web/test_inspector_tab_race.py` (fails with the fix reverted) |
| M2 `Iterate` delta drift | **CLOSED** | `artifax_agent/service/revision.py`, `lifecycle.py` | `test_v14_revision_delta_identity.py` |
| M3 sci-notation / fractional exponents in `LOCK_NUMERIC_FIDELITY` | **CLOSED** (V-T3, V-T5a locked `5.670374419e-8`, `K^(5/4)`) | `artifax_agent/service/lock.py` | `test_v14_lock_scientific_notation_fidelity.py` |
| M4 `\text{unit}` groups | **CLOSED** | `artifax_agent/service/lock.py` | `test_v14_lock_text_unit_fidelity.py` |
| P1-A coverage gate | **CLOSED** (live, V-T1/V-T2/V-T3) | new `artifax_agent/sim/coverage.py`; `consistency/pipeline.py` (`L2_CERTIFIED_COVERAGE_CONTRACTION`); `control/bottleneck.py` (global `B2`); `control/termination.py`, `control/fsm.py` (gate); `docs_writer/dossier.py`, `reporter.py` (disclosure); `web/log_projector.py` | `test_v15_certified_coverage_gate.py` (10 tests; reproduces T2-r2: 1.56 % box, `B2` fires with nearest gain <= 0.01, convergence blocked, dossier discloses) |
| P1-B identifiability scale invariance | **CLOSED** (live: V-T5a at 1e-12 m and 1e-13 m, V-T5b2 at 1e-26 J; 0 `IDENTIFIABILITY_FAILED`, 0 `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS`) | `hypo_verify/research/default_verification.py` (`scale_invariant_sensitivity_rows`) and, under the owner's second single-file authorization ("Authorize positive.py"), `hypo_verify/research/positive.py:154-163` (`_require_sensitive`: the absolute `1e-12 * max(1.0, ...)` floor became `1e-12 * max(|margin|)`, relative to the margin's own magnitude); `tests/frozen_core_manifest.json` (both entries, dated v1.5 notes, previous upstream sha256 recorded) | `tests/test_identifiability_scale_invariance.py` (46 pass): true Landauer-scale bounds (4.6e-26, 4.7e-26) certify over a narrow and a 5 mK - 300 K range, a false bound is still falsified, flat margins are refused at every scale, and the dead-parameter traps (`1e-26 + 0*p`, `1e-26*(1+1e-15*p)`, `1.0 + 1e-16*p`) still fail closed |
| P1-C fractional-exponent yield | **MITIGATED, not yet demonstrated at scale**: guidance and hints (first run certified 1 of 4 through the reasoning route) plus the deterministic implicit-balance binding (live 1 of 1 completed) | `artifax_agent/control/form_projection.py` (guidance rule, `dimensional_repair_hint`, `_fractional_base_hint`, `ORACLE_DIMENSION_MISMATCH` hint); new `artifax_agent/control/implicit_binding.py` and its call in `control/fsm.py` (`_try_deterministic_proposal`, route (C)) | `test_v15_fractional_yield_and_optimizer.py` (corpus: `K^(5/4)`, `kg^(1/2)/m`, `K^(-5/4)`, `exp`+`T^4` implicit balance, `ln`/`exp` of a dimensional argument); `test_v15_implicit_balance_binding.py` (13 tests, below) |
| P2-1 frontier accuracy | **CLOSED** (live HV 99.36 % / 99.25 % / 99.94 %, was 95.9 %) | `crates/artifax_sim_runtime/src/optimizer.rs` (boundary seeding, feasible archive, Tchebycheff Nelder-Mead polish, farthest-point thinning to 96), `lib.rs` | Rust `moo_hv_matches_brute_force_on_smooth_3var_problem` (4 seeds >= 99 %; the unpolished optimizer was ~10 % low on 2 of 4 seeds) and the Python brute-force test through a real simulator |
| T1 stuck-`DRAFT` | **HARDENED** (not reproduced in 5 live project creations) | `artifax_agent/static/app.js` (`startNewProject`: idempotency keys, bounded retry, rollback of an unstarted project, directive restore, in-flight guard) | `test_inspector_tab_race.py::test_failed_run_start_rolls_back...` |

Frozen-core diff against `1614400` (`git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json`): **only**
`hypo_verify/research/default_verification.py`, `hypo_verify/research/positive.py` (second single-file authorization, given in the session after
the first report) and `tests/frozen_core_manifest.json`. No `_native/`, `runtime/`, `verification/`,
`compiler/`, gate or Claim Lock file was touched. The stuck-`DRAFT` analysis: polling is read-only `GET`s and cannot clobber
`/run`; the real hole was a non-atomic create-then-run with no rollback, which is what was closed. The original v1.4 occurrence
is still unreproduced.

## 4. Offline Gates

All Python gates were re-run after the last code change (`implicit_binding.py` and its tests), with `PYTHONUTF8` unset.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 20 + 75 passed, 0 failed (includes the new `moo_hv_matches_brute_force_on_smooth_3var_problem`); not re-run after the last change, which is Python-only (the release wheel was rebuilt and compiled the Rust crate) |
| `maturin develop --release` | OK |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | All checks passed |
| `pytest -m "not live and not serial" -n 4` | **2176 passed, 2 skipped** (the strict R1 xfail became five passing tests; 13 new implicit-binding tests) |
| `pytest -m "serial and not live" -n 0` | **144 passed** |
| `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/ tests/artifax/test_two_stage_llm_separation.py` | **149 passed** (browser tests need `ARTIFAX_CHROMIUM`) |
| `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json` | only `default_verification.py`, `positive.py` and `tests/frozen_core_manifest.json` |

New permanent tests (all zero-token): `test_v14_lock_scientific_notation_fidelity.py`, `test_v14_lock_text_unit_fidelity.py`,
`test_v14_revision_delta_identity.py`, `web/test_inspector_tab_race.py`, `test_v15_certified_coverage_gate.py`,
`test_identifiability_scale_invariance.py`, `test_v15_fractional_yield_and_optimizer.py`, `test_v15_free_text_subsystem_name.py`.
Every existing Falsum trap, capability and meaningfulness test passes unchanged, and the new tiny-scale dead-parameter traps
(`1e-26 + 0*p`, `1e-26*(1+1e-15*p)`, `1.0 + 1e-16*p`) still fail closed with `IDENTIFIABILITY_FAILED`.

## 5. Remaining Issues / Missing Pieces

### R2 (P1, blocks `OPERATIONAL`, mitigated): V-T3 implicit busbar certified 1 of 4 times through the reasoning route

* Evidence before the fix: the reasoning route certified the implicit busbar in its first live run and failed in all three re-runs on the
  final wheel (`BUDGET_EXHAUSTED_CHECKPOINTED`, `STALLED_CIRCUIT_BREAKER` twice; 5 of 19 cycles `PROPOSAL_UNTRANSLATABLE`). No run was
  falsely certified and none hit `IDENTIFIABILITY_FAILED` or `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS`: a yield failure, not an unsoundness
  and not a `positive.py` regression.
* Raw evidence (`events.jsonl`): `compile pass 'lowering' rejected the form: E_DIMENSIONAL_MISMATCH (equations:eq_balance_T_b):
  Incompatible dimensions in add: (1,2,-3,0,-5/4,0,0) vs (1,2,-3,...)` (a watt term carrying a stray `K^(-5/4)` added to a plain watt term);
  `DERIVED_DOMAIN_UNBOUNDED` on `(T_b - T_a)^1.25`; `E_UNSUPPORTED_SYNTAX`; `E_SCHEMA` (duplicate names); `TAUTOLOGICAL_TARGET`;
  `ORACLE_DIMENSION_MISMATCH`; `L1_UNBOUND_PINNED_PARAMETER`; `L2_DISJOINT_VALIDITY_DOMAIN`; `FORMAL_EVIDENCE_UNVERIFIED` (division by a
  non-proven denominator). The verifier was right each time; the reasoning model chose a fixed-point map or an unlocked gain constant and the
  translator mis-declared the fractional-power coefficient.
* What was built (Layers 2 - 4 only, no frozen-core change): `artifax_agent/control/implicit_binding.py`, called from
  `control/fsm.py::_try_deterministic_proposal` as route (C) next to the existing direct-definition binding. A locked governing equation
  (inlining `definition_expr` metrics and other equations of the form `symbol = expr`, and writing dimensionless named exponents such as
  `n_conv` as literals) that determines a constrained state is encoded as the one `FIXED_POINT_STABILITY` form the verifier accepts:
  `expr = 0.001 * U * N / D` with `U` a locked same-unit constant (so `expr` carries the unknown's exact unit), `N = lhs - rhs` oriented so
  the net rate decreases through the root, and `D` the balance side at the fixed state `unknown := c * U` with subtrahends dropped (a
  provably positive scale). No parameter is invented (Level 1 licence: only locked constants are pinned); bracket and bound come from a
  numeric scan of the locked equation over the locked box (lowest root at each probe, exactly one root inside the bracket, one orientation,
  bound strictly inside the bracket). Anything outside that class returns None and the reasoning route runs unchanged. The dry compile
  and the real Falsum run still decide, so a false bound is falsified, never certified.
* Verified: 13 zero-token tests, among them the K^(5/4) + `exp` + `T^4` busbar through the real Mode B fast path, the swapped-side
  orientation, a falsified wrong bound, real-lock naming, and the chained-equation lock with a named exponent; the builder was also run
  offline on the four real locks recorded in the live workspaces (three build and certify through the full fast path; the fourth
  leaves `rho_Tb` and `A_s` undefined and is correctly refused). Live: certified V-T3 route run 1 (above). Each live iteration found a real
  defect that was fixed before the next: two invented rescaling parameters (`L1_UNBOUND_PINNED_PARAMETER`), a denominator the prover
  could not show nonzero, the single-equation limitation.
* What is NOT shown: the budget (1.3808 of 1.40 USD) ran out before the final wheel could finish a full run on the chained-equation lock
  shape, so the final code has one live cycle (route run 3, committed, differential 1.55e-15) and the full-run evidence is the first
  route's single certified run. That is not a yield estimate. A second batch of three to five V-T3 runs on the release wheel (about
  0.03 USD each when the route fires) is the missing evidence; it needs budget beyond the 1.40 USD cap.
* Residual risk: a lock that leaves a symbol undefined, uses an unknown that is not above a same-unit reference constant, or whose
  equation has several roots inside the bracket is not bound and falls back to the reasoning route, i.e. to the old 1-in-4 behaviour.

### L1 (P2, documented limitation): a pinned point law cannot be a Mode B claim

V-T5b as originally written pins `T_b = 0.010 K`. A universal sweep claim needs at least one swept input with a non-degenerate interval,
so `FORMAL_EVIDENCE_UNVERIFIED` / `OUTSIDE_FORM` ends the run (`STALLED_CIRCUIT_BREAKER`, 2 of 5 cycles untranslatable). With `T_b` in
[0.010, 0.020] K the same physics certifies `0x17` and escalates live (V-T5b2). This is a property of the sweep form, independent of scale.
A product-level fix is to widen a pinned design parameter by a deterministic epsilon-box in the lock, which was not attempted.

### Previously R1 (RESOLVED): second absolute-scale refusal in the frozen core

`hypo_verify/research/positive.py:154-163` refused every TRUE-bound claim whose margin spanned <= 1e-12 in absolute units
(`CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS`). After the owner's explicit authorization it is relative to the margin's magnitude. Live: V-T5a
and V-T5b2 certify at 1e-12 m and 1e-26 J, 0 refusals of that code. Anti-gaming: a flat margin (`1e-26 + 0*p`), a roundoff-flat margin and a
false bound are still refused at every scale (`test_identifiability_scale_invariance.py`), and all trap, capability and meaningfulness tests pass.

* Likely sibling (seen offline, not reached live, outside the authorization): `hypo_verify/research/sealed_plan.py:117` reports
  `TAUTOLOGICAL_TARGET` for claims whose coefficients are >= 1e12, so huge-scale laws may need the same treatment.
* Not re-run live in v1.5: the T6 security/tamper matrix and the 3-language export parity matrix (offline tests pass).

## 6. New Findings From This Campaign

* **N1 (P2, not fixed): the lock can silently replace a declared bound.** The goal said `L` between 1.0 and 3.0 m; the locked TaskSpec
  has `L in [0.6, 2.8]` plus `length_min/max` constraints (the slenderness-implied box, 4 * 0.15 .. 8 * 0.35). `check_numeric_fidelity`
  (`artifax_agent/service/lock.py:122`) only checks that each goal figure survives *somewhere* in the draft (here 1.0 and 3.0 survive in
  other values), not that it is bound to the same variable. Soundness is intact (the user sees the locked box; every ground-truth check
  in section 2 uses the locked box) but the declared design space was not honoured. A binding-aware check is the follow-up.
* **N2 (P1 when it happens, FIXED): worker crash on a free-text required subsystem.** The first live web attempt died in cycle 1 with
  `WORKER_ERROR: ValidationError ... target_subsystem ... input_value='composite hull shell'`. The zero-LLM direct-definition binding and
  the parent re-certification used `required_subsystems[0]` verbatim as a slug (`artifax_agent/control/fsm.py:378` and `:454`). Both now
  go through `normalize_slug`. Regression: `tests/artifax/test_v15_free_text_subsystem_name.py` (4 cases; all 4 fail without the fix).
  The wheel was rebuilt before the reported runs.
* **N3 (P3): the iterate loop is slow to extend.** In V-T2 two proposals were untranslatable and one was rejected
  `L4_PORT_SUBSUMPTION_BROKEN`; the gate then held the loop open for 6 cycles at 0.146 USD. The idea of trying the parent's forms over the
  child's widened box first (a deterministic widened recertification) is recorded but not implemented.
* A hull task whose range and mass both improve toward the smallest hull has a one-point front (degenerate); the first hull goal was
  discarded for that reason and replaced by a battery-volume trade-off. Not a product defect.

## 7. Release Gate Decision

Not all release criteria are demonstrated (R2: the new deterministic route certified the one V-T3 run that could finish, but the live
budget ran out before a yield could be measured on the final wheel; the post-`positive.py` untranslatable rate is 26.8 %), so per the gate: no
`OPERATIONAL` claim, no README change and **no push to `origin main`**. The patches, tests and this report are committed on the development
branch `claude/kind-bohr-w1pi2t` (draft PR #3). Everything else on the checklist passed: 0 false certifications, V-T2 full box, V-T5a and
V-T5b live, billing parity, all offline gates, the wheel build. The one missing piece is a second live V-T3 batch on the release wheel.

## 8. Cleanup

Every `artifax serve`, worker and Chromium process started by this campaign was stopped (0 orphans verified), and the whole
temp tree (wheel venv, `dist/`, `projects/`, `cli_runs/`, `exports/`, `pricing.json`, cargo targets, goal files, scratch) was deleted
after the last measurement. No API key, `.env`, token or host path was written to disk or to this report.
