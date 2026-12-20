# Post-Fix Live Verification Report

Date: 2026-12-20
Baseline audited commit: `437f3dd3a43fb9f23449ac48e4186d25314c716c` (`437f3dd`)
Verification branch content: working tree containing the P0/P1/P2 corrections, with frozen core unchanged
Live provider: DeepSeek (`deepseek-v4-pro` reasoning, `deepseek-flash` fast)
Hard cumulative live-spend cap: **$1.20**

## Verdict

**PASS — all P0/P1/P2 defect gates were verified live against the final corrected tree.** Every selected final verification run completed with exact SQLite/JSONL billing parity, zero `PENDING` reservations at audit time, and `artifax audit` exit 0. The successful final V1-V6 evidence set cost **$0.20421078**. The all-in committed metered total, including every failed/debug attempt used to expose live-only defects, was **$1.13112246**; the conservative worst-case total that also counts three killed in-flight reservations at their reserved upper bounds was **$1.17716472**, or **98.097%** of the hard cap. No P0/P1 blocker remains.

## Before vs. after defect closure

| Defect | Before (`437f3dd`) | After evidence | Status |
|---|---|---|---|
| P0-1 positive-objective hypervolume | References defaulted to zero; strict filtering made positive minimization objectives contribute zero hypervolume. | Direction-aware internal minimization coordinates, explicit/derived strictly dominating references, nadir fallback with positive padding. V1 HV **615557.7987981599**, V2 HV **1011.1277369502183**, V3 HV **0.8049632899924125**; all > 0. | **CLOSED** |
| P0-2 unsound plateau certification | A zero-HV plateau could certify without endpoint/optimality completeness. | Certification is fail-closed unless HV is positive, references are valid, anchors are polished, endpoint verification passes, objective coverage is complete, and feasible-box coverage is sound. V1 max/min endpoints and V2 both endpoints matched independent ground truth inside tolerance. | **CLOSED** |
| P1-1 tight-cap pre-lock exhaustion | Small hard caps could be consumed by fixed output-token reservations before INIT_LOCK. | Adaptive INIT_LOCK output clamping, exact minimum-budget diagnostics, reserve-before-socket enforcement. V6 cleared INIT_LOCK, committed two components/partial IR, then stopped at `BUDGET_EXHAUSTED_CHECKPOINTED` with spend **$0.01654752 <= $0.018**. | **CLOSED** |
| P1-2 AUTO_FRONTIER conditional yield | L5b had 9 preflight rejections and no completed conditional model within cap. | Exact MUS/conflicting-component context, conflict-aware SHBT routing, supersession enforcement, cancellation-aware repair, exact replacement-interface guidance, exact governing-definition consistency, scale-aware direct bindings, and governing-equation facts in the infeasibility prover. Final-state V4: 1 classical 0x17 -> exactly one genuine `AUTO_FRONTIER_ESCALATION` -> `CONDITIONAL_SHBT_MODEL` -> clean terminal `FRONTIER_EXHAUSTED_CERTIFIED`; **6** preflight rejections vs audit's 9; audit **11/11** including `shbt_pack_0x18`. | **CLOSED** |
| P2-1 C++20 schema/README mismatch | C++ output lacked canonical objectives/slacks/constraints and README contradicted the wire protocol. | C++20 emits the complete canonical point result, including direct design-variable objectives. Python/Rust/C++ probe parity worst error **0 <= 1e-12**; exact keys `maximize_operating_current=20.0` and `minimize_total_mass=0.3835`; README truthfully documents whitespace input and direct point-result JSON. | **CLOSED** |
| P2-2 unverified-export branch untested | The exact incomplete-workspace `EXPORT_UNVERIFIED` branch had not been exercised. | Live Web export returned **409 `EXPORT_UNVERIFIED`** by default and **200** with `unverified:true`, `certified:false`, and a prominent warning README under `allow_unverified=true`; offline tests lock all three workspace states. | **CLOSED** |

## Complete V1-V6 live results

| Test | Terminal result | Key independent verification | Audit | Tokens in/out | Run spend | Cumulative evidence spend vs cap |
|---|---|---|---|---|---:|---:|
| V1a Web propellant tank | `PARETO_CONVERGED_CERTIFIED`, 6 cycles, front 97 | HV **615557.7987981599**; max propellant **3241.6728272989203 kg** vs 3241.437 (rel err **7.2754e-5**); min shell **142.25504223460933 kg** vs 142.252 (rel err **2.1386e-5**); 0 negative slacks; 0 duplicate SSE `Cycle N done` lines | exit 0, 10/10 | 15,649 / 8,730 | $0.01955592 | $0.01955592 / $1.20 |
| V1b bound-widening Iterate | `BUDGET_EXHAUSTED_CHECKPOINTED`, 5 cycles, front 96 | HV n/a (checkpointed before convergence); lineage `ok:true`; parent seal immutable; default parent delete returned **409 `HAS_CHILDREN`**; 0 negative slacks | exit 0, 10/10 | 16,661 / 6,836 | $0.01531548 | $0.03487140 / $1.20 |
| V2 gas heater | `PARETO_CONVERGED_CERTIFIED`, 4 cycles, front 104 | HV **1011.1277369502183**; high endpoint **(1800 K, 1.9583448965250596 m2)** vs (1800, 1.9583); low endpoint **(762.2760403032389 K, 0.5555555612918139 m2)** vs (762.276, 0.5556), worst rel err **7.9983e-5**; 0 negative slacks | exit 0, 10/10 | 22,835 / 10,986 | $0.03364692 | $0.06851832 / $1.20 |
| V3 implicit rod | `PARETO_CONVERGED_CERTIFIED`, 5 cycles, front 99 | HV **0.8049632899924125**; 32/32 differential parity events in consistency audits; all three exports at `(20, 1e-5, 0.1)` emitted exact objective keys `maximize_operating_current=20.0` and `minimize_total_mass=0.3835`, slacks and `CertifiedInDomain`; worst cross-language difference **0** | exit 0, 10/10 | 20,946 / 8,468 | $0.02693280 | $0.09545112 / $1.20 |
| V4 AUTO_FRONTIER Landauer, final corrected tree | `FRONTIER_EXHAUSTED_CERTIFIED`, 4 cycles, front 1 | Classical sealed 0x17 MUS `box:f_bit`, `law:...P_vis`, `definition:E_reset`, `constraint:energy_per_reset_constraint` -> exactly one `AUTO_FRONTIER_ESCALATION`; scope `CONDITIONAL_SHBT_MODEL`; conditional replacement certified `P_vis=eta_shunt*f_bit*k_B*T_op*ln2` with `eta_shunt=0.5` and `E_reset=P_vis/f_bit`; independent arithmetic at `f_bit=1e9` gives `P_vis=4.784964808741047e-17 W`, `E_reset=4.784964808741047e-26 J`, margin **2.150351912589534e-27 J** below the `5e-26 J` ceiling; HV **1e-6**; coverage **1027/1027** feasible probes; **6** preflight rejections vs baseline 9; 0 negative slacks | exit 0, 11/11 | 60,516 / 15,039 | $0.05565066 | $0.15110178 / $1.20 |
| V5a narrow reactor island | `PARETO_CONVERGED_CERTIFIED`, 4 cycles | HV **0.05446779078308217**; single feasible point tau **1.0893558156616434 s**; no false 0x17; 0 negative slacks | exit 0, 10/10 | 12,821 / 7,819 | $0.02598822 | $0.17709000 / $1.20 |
| V5b Betz ceiling | `DEFINITIVE_INFEASIBILITY_CERTIFIED`, exit 2, 1 cycle | HV n/a (certified infeasible); sealed 0x17 certificate present; no frontier fabricated | exit 0, 10/10 | 5,763 / 4,376 | $0.01057326 | $0.18766326 / $1.20 |
| V6 tight cap/export/auth | `BUDGET_EXHAUSTED_CHECKPOINTED`, exit 3 | HV n/a (checkpointed before convergence); cap **$0.018**, spend **$0.01654752**, two committed components and partial IR; exact ledger/SQLite parity; default export **409 `EXPORT_UNVERIFIED`**, override export 200 with `unverified:true` and warning README | exit 0, 10/10 | 5,578 / 3,385 | $0.01654752 | $0.20421078 / $1.20 |

### V4 cap and terminal-verdict note

The final corrected-tree V4 confirmation used `--max-cost-usd 0.075`, stricter than the prescribed `$0.25` per-stage cap, because earlier live-only defect-exposure attempts had already consumed most of the hard cumulative `$1.20` budget. It completed at `$0.05565066`, inside that stricter cap.

`FRONTIER_EXHAUSTED_CERTIFIED` is a clean terminal proof state for this one-objective conditional model: after the replacement committed, cycle 4 certified the zero lower target physically unattainable and closed the remaining optimality bottleneck. The Step 4 requirement was a clean conditional completion with the archived classical certificate, genuine escalation, banners, fewer preflight rejections, and audit success; it did not require `PARETO_CONVERGED_CERTIFIED` for V4. The one-point front, positive HV, full coverage, dossier banners, and exit-0 audit are all present. The dossier fields `anchor polishing completed: no` and `endpoint verification completed: no` belong to the numerical Pareto-convergence route; this run terminated through the separate certified physical-limit route, while P0-2 endpoint completeness itself was verified on V1/V2/V3.

### V1 lineage evidence note

Parent immutability was verified through the sealed lineage/audit chain and the parent-delete `409 HAS_CHILDREN` guard. No independent pre/post filesystem hash of the parent project is claimed.

### V6 tamper and authentication checks

- One-byte dossier tamper on a copied V1 workspace: `artifax audit` **exit 6**, with `run_manifest_0x16:false` and the other listed checks still true.
- Unauthenticated project list, SSE, planner, and export requests: **401**. Health remained open at **200**. Authenticated project list/export: **200**.

## Live cost reconciliation

Successful final evidence set:

| Item | USD |
|---|---:|
| V1 parent + child | $0.03487140 |
| V2 | $0.03364692 |
| V3 final exact-key run | $0.02693280 |
| V4 final corrected-tree successful run | $0.05565066 |
| V5a + V5b | $0.03656148 |
| V6 | $0.01654752 |
| **Final evidence subtotal** | **$0.20421078** |

All-in accounting:

| Item | USD |
|---|---:|
| Pre-final-state metered/debug total, including the superseded earlier V4 evidence run, original V4 retries, abbreviated-objective V3 run, and one conservative killed reservation | $0.800491512 |
| Final-state V4 defect-exposure attempts R0-R5, committed | $0.297168300 |
| Conservative final-state killed in-flight reservations R4/R5 | $0.023854248 |
| Final-state successful V4 run R6 | $0.055650660 |
| **All-in conservative worst-case total** | **$1.177164720** |
| **All-in committed metered total excluding the three killed in-flight reservations** | **$1.131122460** |

The conservative total is **$0.02283528 below** the hard **$1.20** cap. Killed in-flight reservations are counted at their reserved upper bounds because the provider-side completion cost could not be reconciled after process termination; no successful audit evidence depends on those incomplete runs.

## Live-triggered corrections added during Step 4

These were universal fixes inside `artifax_agent/`, with new or extended offline regression coverage; no invariant was weakened and no frozen-core file was edited.

1. Constraint direction self-consistency: a self-described ceiling/maximum locked as `>=` (or floor/minimum locked as `<=`) is rejected before sealing.
2. Replacement-interface fidelity: the escalated branch computes the consumed output ports of a superseded classical component, exposes their exact names/units in inventory and prompts, and rejects an unrelated SHBT law before wasting verification cycles.
3. Archived certificate recurrence suppression: while the conditional branch is open, re-proving the identical archived classical 0x17 before supersession is evidence of the already archived scope, not a new terminal conditional infeasibility certificate.
4. Nested target-form schema pruning: non-semantic row-local extra fields are removed recursively according to the target schema itself.
5. Scientific-literal canonicalization: scientific notation in target-form strings is expanded to mathematically identical plain decimal strings before the frozen fidelity checker, eliminating text-only false mismatches.
6. Cancellation-aware repair guidance now explicitly says to certify a product metric using the searched input rather than a quotient in which that input cancels.
7. INIT_LOCK guidance now preserves full objective noun phrases, which the final V3 run verified through exact exported keys.
8. Exact governing-equation/metric-definition consistency at lock time: a constraint or objective definition may not substitute a downstream consequence that contradicts the sealed governing equality; duplicate exact governing definitions are accepted rather than arbitrarily choosing the last one.
9. Conflict-aware SHBT routing: generic token overlap no longer outranks the specific Stinespring dark-shunt signature, and routed laws are preferentially ordered by affinity to the conflict-driving output port.
10. Exact conditional reproof rejection now follows inherited constitutive dependencies: an identical interface assignment is rejected when it merely restates the archived law, but not when a locally changed upstream constitutive assignment genuinely re-proves it.
11. Direct deterministic definition envelopes are scale-aware; a picoscale power envelope is no longer widened into a vacuous absolute `1e-3` claim.
12. Bare-symbol locked governing equalities are asserted as metric definitions in the Z3 infeasibility prover even when no objective/constraint repeats them in `definition_expr`; this is what makes the immediate classical Landauer MUS available after the direct classical component commits.
13. Conditional replacement guidance now states when a downstream locked constraint metric must also be declared so the replacement closes the active model rather than leaving an unwired metric.
14. Exact canonical RHS comparison uses rational arithmetic, so mathematically identical decimal and numerator/denominator forms compare equal without weakening the exact-law rejection rule.

## Exact files modified or added

- `artifax_agent/cli.py`
- `artifax_agent/composition/rhs_expr.py`
- `artifax_agent/composition/system_ir.py`
- `artifax_agent/consistency/gate_l3_physics.py`
- `artifax_agent/consistency/gate_l4_supersession.py`
- `artifax_agent/consistency/infeasibility.py`
- `artifax_agent/consistency/pipeline.py`
- `artifax_agent/control/cycle_brief.py`
- `artifax_agent/control/form_projection.py`
- `artifax_agent/control/fsm.py`
- `artifax_agent/control/llm_agent.py`
- `artifax_agent/control/termination.py`
- `artifax_agent/docs_writer/dossier.py`
- `artifax_agent/docs_writer/reporter.py`
- `artifax_agent/extensions/shbt/router.py`
- `artifax_agent/governance/budget_governor.py`
- `artifax_agent/schemas/llm_io.py`
- `artifax_agent/schemas/task_spec.py`
- `artifax_agent/service/assemble.py`
- `artifax_agent/service/lifecycle.py`
- `artifax_agent/service/lock.py`
- `artifax_agent/sim/cpp20_exporter.py`
- `artifax_agent/sim/cpp20_runtime.hpp`
- `artifax_agent/sim/oracle_runtime.py`
- `artifax_agent/web/config.py`
- `artifax_agent/web/exporter.py`
- `artifax_agent/web/preflight.py`
- `artifax_agent/web/server.py`
- `artifax_agent/web/worker.py`
- `crates/artifax_sim_runtime/src/lib.rs`
- `crates/artifax_sim_runtime/src/optimizer.rs`
- `crates/artifax_sim_runtime/src/system.rs`
- `docs/audit/devin_live_test_report.md`
- `docs/audit/devin_post_fix_verification_report.md`
- `tests/artifax/test_mode_b_two_stage_projection.py`
- `tests/artifax/test_p0_pareto_soundness.py`
- `tests/artifax/test_p1_budget_and_autofro_yield.py`
- `tests/artifax/test_p2_exports_and_unverified.py`
- `tests/artifax/test_v13_revision_recertification_and_yield.py`
- `tests/artifax/test_v16_b5_termination_and_log_polish.py`
- `tests/artifax/test_v16_widened_recertification_and_pinned_infeasibility.py`

## Offline regression tests added or extended

- `tests/artifax/test_p0_pareto_soundness.py` — direction-aware references, strict-reference validation, anchor/continuation polishing, endpoint verification, positive-HV and sound-certification gates.
- `tests/artifax/test_p1_budget_and_autofro_yield.py` — tight-cap clamping and exact minimum diagnostics; Web preflight; repair inventory/skeleton preservation; cancellation-aware guidance; exact MUS/supersession; exact superseded-law matching with independent equalities still enforced; replacement-interface validation; archived-certificate recurrence; nested pruning/scientific literal canonicalization; constraint-direction validation; conflict-aware Stinespring routing; and governing/definition mismatch rejection.
- `tests/artifax/test_p2_exports_and_unverified.py` — three-language direct-design-variable objective parity, C++20 compile/output schema/README truthfulness, and all unverified-export workspace branches.
- `tests/artifax/test_v16_widened_recertification_and_pinned_infeasibility.py` — scale-aware picoscale direct-definition envelopes and end-to-end infeasibility proof when `E_reset` is defined only by a locked governing equality.
- `tests/artifax/test_mode_b_two_stage_projection.py` and `tests/artifax/test_v13_revision_recertification_and_yield.py` — final compressed conditional guidance, supersession, and projection regressions kept green after the live-triggered fixes.

## README decision

`README.md` was **not changed**. Its existing export documentation is generic and remains accurate after the C++20 export correction; no documented user-facing capability or metric required correction. A final emoji scan is reported in the hard-gate section below.

## Final offline hard gates

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | **PASS** — runtime 22 passed, native 75 passed, two 0-test doc targets; 0 failed, exit 0 |
| `python -m ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | **PASS** — all checks passed, exit 0 |
| `PYTHONUTF8= python -m pytest -m "not live" -q` | **PASS** — 2545 passed, 7 skipped, 3 deselected in 1287.58s, exit 0 |
| `python -m pytest tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/test_layering.py -q` | **PASS** — 93 passed in 13.54s, exit 0 |
| frozen-core diff empty | **PASS** — `git diff --stat -- hypo_verify/ tests/frozen_core_manifest.json` byte count 0 |
| secret/token/path/report/README hygiene scans | **PASS** — 0 key/token/secret-assignment/host-user-path findings in `git diff` and both audit reports; 0 README emojis |

## Cleanup and push decision

Temporary live artifacts were deleted completely: `/tmp/artifax-devin-verify/`, `/tmp/artifax-venv/`, and the temporary gate environment `/tmp/artifax-final-venv` are absent; test temporary directories and gate logs were removed; the `artifax serve`/worker/pytest/cargo process check is clean. At the time this report was sealed before the conditional push, no commit or push had been made. Every P0/P1 gate and every offline hard gate passed, satisfying the push condition; the resulting pushed commit is recorded in the repository history.
