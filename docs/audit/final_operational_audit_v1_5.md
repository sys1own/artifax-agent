# Final Operational Certification Audit v1.5

Starting point: `1614400` (ahead of the v1.4 audit commit `6655be7`; working tree was clean, M1 - M4 were NOT on disk and were
implemented here). Everything below is uncommitted on branch `claude/kind-bohr-w1pi2t`. **No push to `origin main` was made.**

Method: every live stage ran from `cwd=<TEMP>` against a real, non-editable release wheel
(`maturin build --release`, manylinux_2_35, CPython 3.13) installed into a fresh venv outside the git tree.
`artifax_agent.__file__` and `hypo_verify.__file__` both resolved under `<TEMP>/wheel_venv/lib/python3.13/site-packages/`.
Provider: `deepseek` (`deepseek-v4-pro` reasoning, `deepseek-flash` translation), pricing file outside git, shared cargo target
outside git. The wheel was rebuilt once, after a crash found by the first live attempt (section 6, N2), and all reported runs
are from the rebuilt wheel. The temp tree, all servers and all browsers were removed at the end (section 8).

## 1. Final Operational Sign-Off Verdict

**`CONDITIONALLY_OPERATIONAL` - the release gate did NOT pass. No push to `origin main` was made and `README.md` was not edited.**

Seven of the eight items closed and were verified live against independent ground truth (P1-A, P1-C, P2-1, M1 - M4, the
stuck-`DRAFT` hole, and the identifiability half of P1-B). One P1 blocker remains and it is outside the authorization of this
task: the frozen core has a **second absolute-scale gate** (`hypo_verify/research/positive.py:154-159`) that refuses every
TRUE-bound claim whose margin spans <= 1e-12 in absolute units. Landauer-scale laws (1e-26 J) can therefore never be certified,
so V-T5b (`0x17` then live `AUTO_FRONTIER_ESCALATION`) is **not demonstrated live** (section 5).

| Pillar | v1.4 | v1.5 |
|---|---|---|
| 1. Soundness (no false `*_CERTIFIED` / false `0x17`, ground-truth math) | PASS, but P1-A coverage defect | **PASS**: 6 of 6 certified runs match independent ground truth, 0 false certifications; coverage now gated |
| 2. Billing and budget (ledger == SQLite, 0 `PENDING`) | PASS | **PASS**: ledger == SQLite in 10 of 10 workspaces, 0 `PENDING`, total 0.5609 USD of the 1.40 cap |
| 3. Security and integrity (auth, tamper, leaks, frozen core, DAG) | PASS | **PASS** offline (`test_security`, `test_frozen_core`, `test_import_dag`, `test_layering`); live tamper/auth matrix (T6) not re-run in v1.5 |
| 4. Packaging and exports (wheel, bundle round trip, parity) | PASS | **PASS**: wheel rebuilt, installed outside the tree, bundle 200 + restored audit 9/9; the 3-language export parity matrix was not re-run live |
| 5. Yield and capability across unseen physics (T3, T5a, T5b) | FAIL (P1-B, P1-C) | **PARTIAL**: T3 0 of 4 cycles untranslatable (v1.4: 4 of 6) and certified; T5a-class at 1e-12 m certified; T5b structurally blocked by `positive.py` |

Aggregate `PROPOSAL_UNTRANSLATABLE`: **7 of 36 cycles = 19.4 %** (v1.4: 26.7 %), target <= 25 % met. All 7 are in T5a (3), T5b (2)
and T2 (2); both T5 groups are the `positive.py` refusal, not model yield. T3, the v1.4 yield failure, is 0 of 4.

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
| V-T5a | CLI, `--physics-profile shbt`, sigma_sq = 1.75e-12 m, sigma_ba = 0.39e-12 m (first attempt) | `STALLED_CIRCUIT_BREAKER` | 4 | 6 (1 / 3 / 0) | - | - | not reachable: every form refused `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS` (the combined margin spans 0.78e-12 <= the 1e-12 floor). **0** `IDENTIFIABILITY_FAILED` (v1.4: all rejections) | 10/10 | 92,829 / 19,747 | 0.1137 |
| V-T5a (rescaled) | CLI, `shbt`, sigma_sq = 8.0e-12 m, sigma_ba = 1.7e-12 m, `P = 2.5e-4 r^2 W` | `PARETO_CONVERGED_CERTIFIED` | 0 | 4 (2 / 0 / 0) | 100 % / 100 % (967/967) | - | u* = 4.332982594181446e-12 m vs analytic 4.332982594050e-12 (rel 3e-11); r* = 1.548801 vs 1.548813; 0 `IDENTIFIABILITY_FAILED` | **10/10** (`shbt_pack_0x18`), `CONDITIONAL_SHBT_MODEL` banner present | 8,067 / 2,787 | 0.0139 |
| V-T5b | CLI, `--physics-profile auto-frontier`, Landauer `E_reset = 9.57e-26 J` vs `<= 5e-26 J` | `STALLED_CIRCUIT_BREAKER` | 4 | 5 (0 / 2 / 0) | - | - | **not certified**: `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS` and (pinned `T_b`) `FORMAL_EVIDENCE_UNVERIFIED`; no `0x17`, no `AUTO_FRONTIER_ESCALATION` | 9/9 | 76,139 / 16,372 | 0.0876 |
| aborted | Web, first attempt (crash N2) and a hull task with a degenerate front, both discarded | `FAILED` / paused | - | - | - | - | - | - | 49,922 / 19,287 | 0.0755 |

**Cumulative live spend: 0.5609 USD of the 1.40 cap** (453,414 tokens in, 121,039 out; planner not used). No run exceeded its cap.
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
| P1-B identifiability scale invariance | **PARTIALLY CLOSED** | `hypo_verify/research/default_verification.py` (`scale_invariant_sensitivity_rows`), `tests/frozen_core_manifest.json` (dated entry; the file was previously unpinned) | `tests/test_identifiability_scale_invariance.py` (37 pass + 1 strict xfail documenting the residual). `IDENTIFIABILITY_FAILED` no longer occurs live; the residual is section 5 |
| P1-C fractional-exponent yield | **CLOSED** (V-T3 0 of 4 untranslatable, 32/32 parity, Newton-Anderson) | `artifax_agent/control/form_projection.py` (guidance rule, `dimensional_repair_hint`, `_fractional_base_hint`, `ORACLE_DIMENSION_MISMATCH` hint) | `test_v15_fractional_yield_and_optimizer.py` (corpus: `K^(5/4)`, `kg^(1/2)/m`, `K^(-5/4)`, `exp`+`T^4` implicit balance, `ln`/`exp` of a dimensional argument) |
| P2-1 frontier accuracy | **CLOSED** (live HV 99.36 % / 99.25 % / 99.94 %, was 95.9 %) | `crates/artifax_sim_runtime/src/optimizer.rs` (boundary seeding, feasible archive, Tchebycheff Nelder-Mead polish, farthest-point thinning to 96), `lib.rs` | Rust `moo_hv_matches_brute_force_on_smooth_3var_problem` (4 seeds >= 99 %; the unpolished optimizer was ~10 % low on 2 of 4 seeds) and the Python brute-force test through a real simulator |
| T1 stuck-`DRAFT` | **HARDENED** (not reproduced in 5 live project creations) | `artifax_agent/static/app.js` (`startNewProject`: idempotency keys, bounded retry, rollback of an unstarted project, directive restore, in-flight guard) | `test_inspector_tab_race.py::test_failed_run_start_rolls_back...` |

Frozen-core diff (`git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json`): **only**
`hypo_verify/research/default_verification.py` and `tests/frozen_core_manifest.json`. No `_native/`, `runtime/`, `verification/`,
`compiler/`, gate or Claim Lock file was touched. The stuck-`DRAFT` analysis: polling is read-only `GET`s and cannot clobber
`/run`; the real hole was a non-atomic create-then-run with no rollback, which is what was closed. The original v1.4 occurrence
is still unreproduced.

## 4. Offline Gates

All gates were re-run after the last code change (the N2 fix and the log-projector frame), with `PYTHONUTF8` unset.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 20 + 75 passed, 0 failed (includes the new `moo_hv_matches_brute_force_on_smooth_3var_problem`) |
| `maturin develop --release` | OK |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | All checks passed |
| `pytest -m "not live and not serial" -n 4` | **2155 passed, 1 skipped, 1 xfailed** (the xfail is the strict R1 marker) |
| `pytest -m "serial and not live" -n 0` | **144 passed** |
| `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/` | **145 passed** (frozen core 65, DAG, layering, two-stage LLM separation included in the suites above) |
| `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json` | only `hypo_verify/research/default_verification.py` and `tests/frozen_core_manifest.json` |

New permanent tests (all zero-token): `test_v14_lock_scientific_notation_fidelity.py`, `test_v14_lock_text_unit_fidelity.py`,
`test_v14_revision_delta_identity.py`, `web/test_inspector_tab_race.py`, `test_v15_certified_coverage_gate.py`,
`test_identifiability_scale_invariance.py`, `test_v15_fractional_yield_and_optimizer.py`, `test_v15_free_text_subsystem_name.py`.
Every existing Falsum trap, capability and meaningfulness test passes unchanged, and the new tiny-scale dead-parameter traps
(`1e-26 + 0*p`, `1e-26*(1+1e-15*p)`, `1.0 + 1e-16*p`) still fail closed with `IDENTIFIABILITY_FAILED`.

## 5. Remaining Issues / Missing Pieces

### R1 (P1, blocks `OPERATIONAL`): second absolute-scale refusal in the frozen core

* Where: `hypo_verify/research/positive.py:154-159` (`_require_sensitive`), called at `:258`; the same code at `:269`.
  `if max(values) - min(values) <= 1e-12 * max(1.0, abs(max(values)), abs(min(values))): raise _Refused("CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS")`.
* Evidence: after the v1.5 identifiability fix, a Landauer sweep with a **true** bound (`E_erase >= 4.6e-26 J`, `T_b` 5 - 10 mK) and the
  same sweep over 5 mK - 300 K both return `CLAIM_OBSERVABLE_INSENSITIVE_TO_INPUTS`; the identical claim in `yJ` units fails only because of
  a mis-scaled bound. Live: V-T5b cycles 2 - 5 and V-T5a (first attempt) cycles 2 - 6 all end in this code (0 `IDENTIFIABILITY_FAILED`).
  The range check is absolute, so any quantity whose whole margin spans <= 1e-12 (Landauer 1e-26 J, cryogenic watts, sub-picometre
  metrology differences) is refused regardless of how strongly it depends on the inputs. The strict xfail
  `test_known_gap_true_bound_tiny_scale_law_is_not_yet_certifiable` pins it.
* Why it is not fixed here: the single-file authorization covers `default_verification.py` only.
* Missing piece: make the floor relative (`1e-12 * max(|values|)` without the `1.0`, or a per-observable characteristic scale as in
  `scale_invariant_sensitivity_rows`), as an explicit frozen-core release with a manifest bump and a falsification regression suite.
  Until then V-T5b (`0x17` then `AUTO_FRONTIER_ESCALATION`) cannot pass live. The offline escalation tests still pass.
* Likely sibling (seen offline, not reached live): `hypo_verify/research/sealed_plan.py:117` reports `TAUTOLOGICAL_TARGET` for claims whose
  coefficients are >= 1e12, so huge-scale laws may need the same treatment.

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

Not all release criteria passed (R1), so per the gate: no `OPERATIONAL` claim, no README change and **no push to `origin main`**. The
offline-tested patches and this report are on disk, uncommitted.

## 8. Cleanup

Every `artifax serve`, worker and Chromium process started by this campaign was stopped (0 orphans verified), and the whole
temp tree (wheel venv, `dist/`, `projects/`, `cli_runs/`, `exports/`, `pricing.json`, cargo targets, goal files, scratch) was deleted
after the last measurement. No API key, `.env`, token or host path was written to disk or to this report.
