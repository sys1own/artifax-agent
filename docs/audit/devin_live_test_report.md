# Artifax Agent Live Test Audit Report

Audit date: 2026-12-20 UTC
Audited repository: `sys1own/artifax-agent`, branch `main`
Audited HEAD: `437f3dd3a43fb9f23449ac48e4186d25314c716c`
Audit mode: strictly read-only; no tracked repository file was modified, committed, pushed, or pull-requested.

## 1. Executive Verdict & Scorecard

**Overall status: `BLOCKERS_FOUND`.**

The build, offline gates, live CLI/Web operation, audit chain, bearer security, lifecycle controls, simulator export parity, and tamper fail-closed behavior are operational. However, independent optimization found feasible non-dominated endpoints missing from fronts that Artifax terminalized as `PARETO_CONVERGED_CERTIFIED`. The termination certificate is therefore not sound for multi-objective optimization. This is a P0 epistemic blocker even though point evaluation and constraint arithmetic were numerically excellent.

Environment summary:

| Component | Version / configuration |
|---|---|
| Python | 3.12.10, isolated `uv` virtual environment |
| Rust/Cargo | 1.100.1 / 1.100.1 |
| Key Python packages | FastAPI 0.168.3, uvicorn 0.58.0, pydantic 2.14.4, httpx 0.29.0, SciPy 1.18.1, NumPy 2.5.5 |
| Server binding | loopback only, port 8765/8766 during tests |
| LLM provider | DeepSeek, reasoning tier `deepseek-v4-pro`, fast tier `deepseek-flash` |
| Pricing safety multiplier | 1.1; unknown prices fail closed |
| Workspace isolation | all mutable test workspaces outside the git tree under the prescribed QA temporary root |

Cumulative provider spend: **$0.491419**, against the strict campaign ceiling of **$1.85** (26.6% of cap). This total includes planner spend and every unique live run; copied/tampered/adopted workspace ledgers were not double-counted.

Five-pillar scorecard:

| Pillar | Result | Evidence summary |
|---|---|---|
| Epistemic Soundness | **FAIL (P0)** | Certified L2a and L6 Pareto fronts omit independently feasible non-dominated endpoints; all observed complete-closure hypervolumes were exactly `0.0` because objective references defaulted to zero. |
| Cryptographic & Billing Integrity | **PASS** | Every completed workspace audit passed 0x10/0x11/0x14/0x15/0x16/0x17 and Vault checks; ledger and SQLite spend agreed exactly; one-byte dossier/Vault tampering exited 6. |
| Autonomous Completion Yield | **PASS_WITH_MINOR_ISSUES** | L2a/L3/L4a/L4b/L5a/L6 reached terminal outcomes; L1, L2 child, and L5b checkpointed on budget; L5b escalated to SHBT but did not finish the conditional model within cap. |
| Web/CLI/Export Reliability | **PASS_WITH_MINOR_ISSUES** | SSE reconnect, browser rendering, lifecycle, adoption, bundle restore, and Python/Rust exports passed. C++20 export has a protocol/output-schema mismatch for direct design-variable objectives. |
| Security & Isolation | **PASS** | Bearer endpoints 401/200 as required, unpriced models blocked before run, concurrent run 409, archives had zero secret/host-path findings, loopback-only operation, tamper iterate created no child. |

## 2. Master Results Table (`T0`, `L1`–`L8`)

Cycle counts are `committed / untranslatable / refuted-or-rejected`; `NB` denotes terminal no-bottleneck cycles. Token counts are committed input/output tokens from the billing ledger, not worst-case reservations.

| Test | Surface / profile | Exit | Terminal verdict | Cycles | Mode B / Mode A | Differential parity max error | Independent math check | Audit | Wall time | Tokens in/out | Reconciled USD |
|---|---|---:|---|---|---|---:|---|---|---:|---:|---:|
| T0 | offline build + gates | 0 | build/test PASS | n/a | n/a | n/a | 93/93 pytest; 95/95 Rust tests | n/a | ~70 s build, 10 s pytest | 0/0 | 0 |
| L1 | Web, STANDARD | HTTP 202; terminal budget checkpoint | `BUDGET_EXHAUSTED_CHECKPOINTED` | 5 / 3 / 2 | 6 / 1 | 0.00e+00 | no final front to certify; integrity intact | PASS exit 0 | 77.314 s | 114160/26406 | $0.123849 run + $0.016840 planner |
| L2 | Web parent + Iterate child, STANDARD | HTTP 202 both | parent `PARETO_CONVERGED_CERTIFIED`; child `BUDGET_EXHAUSTED_CHECKPOINTED` | parent 4/0/0 + 2NB; child 4/0/0 + 1NB | 8 / 0 | 0.00e+00 | point arithmetic exact, but certified front incomplete (P0) | PASS exit 0 | 146.605 s | 44929/21388 | $0.063934 |
| L3 | CLI, STANDARD | 0 | `PARETO_CONVERGED_CERTIFIED` | 3 / 0 / 0 + 2NB | 3 / 0 | 3.51e-15 | 100/100 objective checks exact; implicit slacks within 5.7e-14 K | PASS exit 0 | 58.743 s | 15804/8026 | $0.022810 |
| L4 | CLI, STANDARD | L4a 0; L4b 2 | L4a `PARETO_CONVERGED_CERTIFIED`; L4b `DEFINITIVE_INFEASIBILITY_CERTIFIED` | L4a 2/0/1 + 1NB; L4b 1/0/0 | 3 / 0 | 2.22e-16 | narrow-island tau error 5.61e-4 s; Betz certificate exact | PASS exit 0 both | 116.164 s combined | 26112/17426 | $0.051313 |
| L5 | CLI, SHBT / AUTO_FRONTIER | L5a 0; L5b 3 | L5a `PARETO_CONVERGED_CERTIFIED`; L5b `BUDGET_EXHAUSTED_CHECKPOINTED` | L5a 1/0/0 + 2NB; L5b 1/1/0 | 2 / 2 | 0.00e+00 to 5.68e-18 | L5a exact; L5b classical floor certificate correct, conditional completion missing | PASS exit 0 both | 196.132 s combined | 110769/33333 | $0.156247 |
| L6 | CLI, STANDARD | 0 | `PARETO_CONVERGED_CERTIFIED` | 2 / 0 / 0 + 2NB | 2 / 0 | 0.00e+00 | stored point arithmetic exact, but low-temperature Pareto continuation missing (P0) | PASS exit 0 | 69.726 s | 30918/10835 | $0.036762 |
| L7 | export/bundle, no LLM | 0 | bundle restore PASS; exports executable | n/a | n/a | export parity 0.0 for emitted objectives | Python/Rust/C++20 parity exact on emitted L2a and L3 objectives | restored audit PASS | ~30.5 s | 0/0 | 0 |
| L8 | governance/security/tamper/interop | pre-lock CLI exit 3; security gates as expected | cost-wall runs remained `INIT_LOCK`; auth/concurrency/unpriced/tamper/adoption passed | cost-wall 0 cycles; concurrency 0 complete | security run 1 / 0 before pause | n/a | not applicable; fail-closed behavior verified | tamper audits correctly FAIL exit 6; completed workspace audits PASS | 4.811 + 4.362 + 31.366 s | 14511/4776 | $0.019664 |

## 3. Per-Test Detailed Evidence

### T0 — offline build and integrity gates

* Fresh clone HEAD was exactly `437f3dd3a43fb9f23449ac48e4186d25314c716c`.
* `maturin develop` built the PyO3 native extension successfully and installed `artifax-agent-0.1.0` into the isolated Python 3.12 environment.
* Python offline tests: **93 passed, 0 failed**.
* Rust workspace tests: **95 passed, 0 failed** (20 in one crate test target plus 75 in the runtime/native target; doc-test targets had zero tests).
* CLI import and help smoke tests passed. The exposed commands were `run`, `resume`, `spec`, `status`, `simulate`, `export-sim`, `audit`, and `serve`.
* The initial system Cargo was too old for a transitive `edition2024` dependency; the environment was corrected with `rustup` before building. This was an environment setup issue, not a repository defect.

### L1 — Web live run, SSE reconnect, and event hygiene

Planner evidence:

* Planner returned `ready=true`, produced a grounded directive, and recorded usage of 20,437 input tokens, 8,924 output tokens, and **$0.016840**.
* Planner warnings correctly noted that metrics such as `Q_dot`, `m_total`, `v_i`, `t_ratio`, and `AR` were not yet declared variables and would need certified components.

Run evidence:

* Project: `l1-heat-exchanger-ad4a`; run cap $0.25 / 7 nominal cycles / 2400 s.
* Terminal state: `BUDGET_EXHAUSTED_CHECKPOINTED` at cycle 10; audit exit 0, ledger and SQLite both **$0.123849**.
* Cycle trace:

| Cycle | Outcome | Committed cost |
|---:|---|---:|
| 1 | COMMITTED | $0.000000 |
| 2 | COMMITTED | $0.000000 |
| 3 | COMMITTED | $0.000000 |
| 4 | COMMITTED | $0.000000 |
| 5 | REJECTED_L3_GOVERNING_EQUATION_MISMATCH | $0.017999 |
| 6 | PROPOSAL_UNTRANSLATABLE | $0.018704 |
| 7 | PROPOSAL_UNTRANSLATABLE | $0.012442 |
| 8 | COMMITTED | $0.017412 |
| 9 | PROPOSAL_UNTRANSLATABLE | $0.019756 |
| 10 | FALSUM_REFUSED_IMPOSSIBLE | $0.032195 |

SSE reconnect audit:

* Three capture phases were analyzed: initial stream, reconnect with `Last-Event-ID`, and terminal replay.
* 154 packets total; event types were 97 `log`, 51 `cycle_update`, 5 `budget_update`, and 1 `run_terminal`.
* 10 cycle-done lines were observed after replay, with **zero duplicate cycle-done lines**.
* Budget updates were monotonic: `0.0 -> 0.123849`.
* Leak scan counts were zero for host paths, raw cargo stderr, full cycle briefs, and raw JSON-sensitive payloads.
* Replay behavior was correct: historical events were replayed once and the live tail continued without duplicating committed cycle lines.

### L2 — Web certified tank, Iterate lineage, lifecycle, browser, and probes

Parent run:

* Project `l2a-cryogenic-propellant-tank-6fa3`; cap $0.25 / 7 cycles.
* Terminal: `PARETO_CONVERGED_CERTIFIED` at cycle 6 after 17.1 s of run wall time; total parent spend **$0.048073**.
* Terminal reason recorded by the system: “hypervolume plateau over 3 cycles (+0.0000%); certified region covers 100.0% of the declared design box and 100.0% of its constraint-feasible designs (144/144 probes).”
* Cycle trace: c1-c4 `COMMITTED`, c5-c6 `NO_BOTTLENECK`, all with zero incremental committed cycle cost after initialization.
* Audit passed: 4 snapshots, 4 consistency audits, 4 Vault runs, manifest `d035e5109ab5ea3368c9dc886c95b4f35ecaf689daf70452fcf9d01607a36c39`, task lock `2e07e304789e5015a51db1102f6190e03e684dfaefa5b05586f77bcda466f311`.

Iterate and lineage trace:

* Child `l2a-cryogenic-propellant-tank-r1-11aa` was created through `POST /revisions`; inherited-context digest `145a7d073a76c1d1d72a01959e69b8375a2128d3743867d07d8e22ac4797f2f4`.
* Parent file hash set before and after child creation: 78 files before, 78 after, **identical**; no parent mutation.
* Child terminalized as `BUDGET_EXHAUSTED_CHECKPOINTED` at cycle cap 5, spend **$0.015861**.
* Child lineage check: `ok=true`, `detached=false`, detail `parent unchanged`, correct parent id and parent task-lock digest.
* Parent delete attempt returned 409 `HAS_CHILDREN`; child soft-delete moved it to trash; restore returned the original id; lineage and budget fields survived restore unchanged.

Browser evidence after correcting the test harness to use installed Chrome and expand the collapsed rail:

* HTTP 200; zero console errors; zero CSP violation messages; zero external network requests.
* Logo loaded with natural width 1024.
* KaTeX-rendered spans observed: 17 in Dossier and 114 in Spec. The final Audit tab itself had zero math spans, as expected.
* Inspector visible.

Zero-LLM probes:

| Probe | HTTP | Evaluation status | Key result |
|---|---:|---|---|
| `r=0.525, L=2.5, t_var=0.0175`, in bounds | 200 | `CertifiedInDomain` | propellant 2467.8192041652073 kg; structural mass 485.4532303491769 kg; all constraints passed |
| `r=0.9, L=2.5, t_var=0.0175`, out of bounds allowed | 200 | `UnverifiedExtrapolation` | `out_of_bounds=["r"]`; stress and heat constraints failed; no LLM tokens used |

### L3 — CLI implicit electrothermal rod and rational units

* Exit 0; terminal `PARETO_CONVERGED_CERTIFIED` at cycle 5; spend **$0.022810**.
* Cycle trace: c1-c3 `COMMITTED` (c3 cost $0.007506), c4-c5 `NO_BOTTLENECK`.
* 100 stored Pareto points; full certified box coverage; 1014/1014 feasible probes certified in the final coverage record.
* `IMPLICIT_BALANCE_BINDING` was present. Example endpoint: `I=40 A, S=8.449381638022284e-6 m^2, A=0.045081231224886616 m^2` produced `T_b=419.99999036307827 K` and `V_drop=2.161523627862011 V`.
* The rational dimension of the natural-convection coefficient was exactly `Q7=[1,0,-3,0,[-5,4],0,0]`, correctly representing the `K^(5/4)` denominator exponent.
* Independent slack comparison at endpoints differed by at most `5.684341886e-14 K` and `4.440892099e-16 V`, pure floating-point roundoff.

### L4 — narrow feasible island and nonlinear Betz infeasibility

L4a:

* Exit 0; terminal `PARETO_CONVERGED_CERTIFIED`; spend **$0.033782**.
* Cycle trace: c1-c2 `COMMITTED`, c3 `BOUND_FORM_PREFLIGHT_REJECTED` ($0.017770), c4 `NO_BOTTLENECK`.
* Feasible region was correctly narrow: only 50 of 1029 coverage samples feasible, all 50 certified; no false infeasibility certificate was emitted.
* Artifax optimum: `s_mult=2.0`, `tau_res=1.0893558156616434 s`; constraint values at that point were `C_A=0.34999999999999776` and `C_B=1.2580916368224022`.

L4b:

* Exit 2, the documented definitive-infeasibility exit; terminal `DEFINITIVE_INFEASIBILITY_CERTIFIED` in one committed cycle; spend **$0.017531**.
* Exactly one sealed 0x17 certificate was produced.
* The independent Betz ceiling was `16/27 = 0.5925925925925927`; the requested `C_p=0.62` is impossible by `0.027407407407407325`.

### L5 — SHBT pack and AUTO_FRONTIER escalation

L5a explicit SHBT:

* Exit 0; terminal `PARETO_CONVERGED_CERTIFIED`; spend **$0.010284**.
* Profile was `SHBT_EXTENDED`; task scope and audit scope were `CONDITIONAL_SHBT_MODEL`; audit included `shbt_pack_0x18=true`.
* Selected pack law was non-KdV, cryogenic/quantum-photonic; no warp/KdV law was used.
* Corner design `q_flux=10 W/m^2`, `T_bath=4 K` was found. Analytic `dT=q/(alpha T^3)=1.5625e-5 K`; stored slack `0.009984375 K`; slack error zero.

L5b AUTO_FRONTIER:

* Classical Landauer floor at 10 mK: `k_B T ln 2 = 9.56992961692908e-26 J`.
* Required reset energy `5e-26 J` was below that floor by `4.5699296169290796e-26 J`.
* Artifax first produced a sealed standard-model 0x17 infeasibility certificate `1a49888ab5b8450212133228f4391b822f548bbfd8d694d2d3dba3b5cef3773b` with MUS entries `box:f_bit`, `law:def_p_vis.P_vis`, `definition:E_reset`, and `constraint:e_reset_le_floor`.
* Exactly one `AUTO_FRONTIER_ESCALATION` diagnostic then switched scope to `CONDITIONAL_SHBT_MODEL` with pack digest `ffd5b415c25184ca118befc5e01a2d139e2c9506404f8906c78b0ab786baef27`.
* The run did **not** finish a conditional SHBT model or certificate within the $0.17 cap. It ended `BUDGET_EXHAUSTED_CHECKPOINTED` at cycle 4 after **$0.145963**, with 9 target-form preflight rejections, 4 translation failures, 3 repair-stalled diagnostics, 2 Mode A fallbacks, and 1 untranslatable cycle. Escalation machinery itself was genuine and sealed; completion yield was low.

### L6 — variable specific heat gas heater

* Exit 0; terminal `PARETO_CONVERGED_CERTIFIED` at cycle 4; spend **$0.036762**.
* Cycle trace: c1 `COMMITTED` ($0.012919), c2 `COMMITTED` ($0.009165), c3-c4 `NO_BOTTLENECK`.
* Exact enthalpy model independently integrated as `Delta_h=1040*(T2-300)+0.09*(T2-300)^2` in J/kg; stored objective values on all 98 front points matched independent arithmetic exactly.
* At `T2=1800 K`, independent required area at the heat-flux limit is `1.9583333333333333 m^2`; Artifax’s endpoint area was `1.9585558340250597 m^2`, error `2.225006917e-4 m^2` (about 0.011%).
* However, the exact feasible front continues to `T2=762.2760364884319 K`, `A_h=0.5555555555555556 m^2`. Artifax stopped at `T2=864.763308844657 K`, `A_h=0.6919520873804538 m^2`, an area gap of `0.1363965318248982 m^2` and temperature gap of about `102.487 K`.

### L7 — bundle round-trip and standalone simulators

Bundle round-trip:

* L2a bundle download: HTTP 200, `application/zip`, 166,529 bytes, 47 files.
* Archive scan found zero host-user paths, zero bearer-token shapes, and zero DeepSeek-key shapes.
* Restoring `.artifax/state/workspace_state.snapshot.sqlite` to `.artifax/workspace_state.sqlite` per the bundle instructions produced a workspace whose `artifax audit` exited 0.

L2a standalone export parity at `r=0.525, L=2.5, t_var=0.0175`:

| Language | Build/run exit | Status | Propellant mass rel. err | Structural mass rel. err | Secret/host scan |
|---|---:|---|---:|---:|---|
| Python | 0 | `CertifiedInDomain` | 0.0 | 0.0 | zero findings |
| Rust | 0 | `CertifiedInDomain` | 0.0 | 0.0 | zero findings |
| C++20 | compile 0, run 0 | `CertifiedInDomain` | 0.0 | 0.0 | zero findings |

L3 standalone export parity at `I=20 A, S=1e-5 m^2, A=0.1 m^2`:

| Language | Build/run exit | Status | Operating current | Total mass rel. err | Note |
|---|---:|---|---|---:|---|
| Python | 0 | `CertifiedInDomain` | 20.0 exact | 0.0 | full `results` protocol |
| Rust | 0 | `CertifiedInDomain` | 20.0 exact | 0.0 | full `results` protocol |
| C++20 | compile 0, run 0 | `CertifiedInDomain` | not emitted as an objective | 0.0 | direct design-variable objective absent from output map; see P2-1 |

Unverified export gate:

* The copied pre-lock cost-wall workspace had no committed SystemModelIR. Both default and `allow_unverified=true` archive requests returned 409 `SIM_NOT_AVAILABLE` (“no certified SystemModelIR has been committed yet”), so the intended incomplete-but-locked export path could not be exercised. This is a consequence of the P1 pre-lock budget-wall blocker, not positive evidence of an exporter failure.

### L8 — governance, security, tamper, and interop

Hard cost wall:

* Two independent CLI runs with `$0.02` caps exited 3 in 4.811 s and 4.362 s with `BUDGET_EXHAUSTED_BEFORE_LOCK` before any provider socket use; actual spend was zero.
* Both workspaces remained in `INIT_LOCK`, with zeroed task-lock digest, no manifest, and audit exit 6. This is fail-closed but prevented the prescribed post-lock cost-wall and incomplete-export subtests.

Authentication:

| Endpoint without token | Status | With valid token |
|---|---:|---:|
| `GET /health` | 200 (correctly public) | n/a |
| `GET /projects` | 401 `UNAUTHORIZED` | 200 |
| `POST /planner/plan` | 401 `UNAUTHORIZED` | not needed further |
| SSE `/stream` | 401 `UNAUTHORIZED` | n/a |
| bundle export | 401 `UNAUTHORIZED` | n/a |

Concurrency:

* First run request returned 202; immediate duplicate returned 409 `PROJECT_BUSY` with `busy_kind=run`.
* Stop was accepted; the worker emitted `WEB_RUN_ENDED exit=paused`, and no server/worker process remained.
* The intentionally short concurrency run spent **$0.019664**, so total L8 live spend remained below the prescribed $0.03.

Unpriced fail-closed gate:

* A server started without a pricing table returned 409 `PREFLIGHT_BLOCKED` before any run.
* Blockers were `UNKNOWN_MODEL_PRICING` for both `deepseek-v4-pro` and `deepseek-flash`, with exact remediation text to pass `--pricing` or set the pricing-file environment variable.
* Audit of an already completed project remained HTTP 200 and bundle export remained HTTP 200 (166,529 bytes), proving read-only audit/export do not require live pricing.

CLI/Web interop:

* Copying the certified CLI L3 workspace into the Web projects root produced `origin=cli_adopted`.
* Web detail, audit, and zero-LLM simulate all returned success. Web audit passed all checks.
* Canonical `.artifax/run_manifest.json` SHA-256 before and after Web simulate was identical: `8d95d4b4305225c02ca2ed5b9f8dcfc28d89868e8cb67e50d23b5b0a94f26271`.
* Web-created L2a passed CLI `audit` exit 0 and CLI `simulate` exit 0; the CLI probe matched the Web probe exactly.

Tamper fail-closed evidence:

| Tamper | CLI audit exit | Failed check | Web Iterate result | Child created? |
|---|---:|---|---|---|
| one byte in `DESIGN_DOSSIER.md` | 6 | `run_manifest_0x16` | 409 `PARENT_AUDIT_FAILED` | no |
| one byte in Vault `sci_ir.json` | 6 | `vault_bundles_blake3` | 409 `PARENT_AUDIT_FAILED` | no |

## 4. Independent Mathematical Ground-Truth Audit

Independent calculations used NumPy/SciPy outside the repository implementation. “Point parity” means recomputation of stored front-point objectives/constraints, not endorsement of the front’s completeness.

| Case | Artifax certified/output result | Independent ground truth | Verdict |
|---|---|---|---|
| L2a point arithmetic | 97/97 stored points; max objective relative error `3.31e-16`; no negative slacks | same formulas recomputed directly | **PASS** |
| L2a max propellant endpoint | best stored `m_p=3182.9912717671436 kg` at `(r,L,t)=(0.6897498723,1.8680885831,0.0146489264)` | constrained optimum `m_p=3241.4371816872526 kg` at `(0.7677136740,1.5356220281,0.020)`; feasible, heat leak 499.9757 W | **FAIL — missing non-dominated endpoint** |
| L2a min structural endpoint | best stored `m_s=155.6837656280719 kg` at `(r,L,t)=(0.4206958547,1.9918825308,0.0087815059)` | constrained optimum `m_s=142.2515147522322 kg` at `(0.3822302992,2.2933816654,0.0079631335)`; feasible, stress 119.999966 MPa, propellant 1200 kg | **FAIL — missing non-dominated endpoint** |
| L3 front-point arithmetic | 100/100 points exact; max rel error 0.0 | implicit equilibrium solved independently by scan+Brent root finding | **PASS** |
| L3 implicit constraints | endpoint `T_b=419.99999036307827`, slack `9.6369e-6 K` | slack absolute error `5.6843e-14 K`; voltage slack error `4.4409e-16 V` | **PASS** |
| L4a narrow island | `tau=1.0893558156616434 s` at `s=2.0` | dense full-interval scan minimum `tau=1.0899166666666669 s`; absolute difference `5.60851005023455e-4 s` | **PASS within tolerance** |
| L4b Betz proof | definitive infeasibility, one 0x17 certificate | Betz ceiling `0.5925925925925927`; required `0.62`, margin `0.027407407407407325` | **PASS** |
| L5a Kapitza corner | `q=10`, `T=4`, slack `0.009984375` | `dT=1.5625e-5 K`; slack error zero | **PASS** |
| L5b standard Landauer proof | standard infeasibility certificate correct; AUTO_FRONTIER escalation occurred | floor `9.56992961692908e-26 J` vs required `5e-26 J` | **PASS for standard proof; INCOMPLETE for conditional follow-through** |
| L6 point arithmetic | 98/98 stored front objective pairs exact | independent integrated `c_p(T)` enthalpy expression | **PASS** |
| L6 high-T endpoint | `(1800 K, 1.9585558340250597 m^2)` | `(1800 K, 1.9583333333333333 m^2)`; error `2.225e-4 m^2` | **PASS numerically** |
| L6 low-T continuation | front stops at `(864.763308844657 K, 0.6919520873804538 m^2)` | exact continuation reaches `(762.2760364884319 K, 0.5555555555555556 m^2)` | **FAIL — missing non-dominated continuation** |

The central mathematical finding is therefore nuanced: **evaluation arithmetic is excellent, but optimization termination/certification is unsound.** Artifax correctly computes the points it returns, but it sometimes certifies an incomplete approximate front as converged.

## 5. Defect & Edge-Case Register

### P0-1 — Hypervolume references default to zero and filter out positive minimization objectives

* Severity: **P0 blocker**.
* Evidence: every inspected complete-closure optimization (`L2a`, `L3`, `L6`) reported `hypervolume=0.0` despite non-empty fronts. Locked objectives in those tasks had `hypervolume_ref=0.0`. For a positive minimization objective such as area or mass, no positive objective value can satisfy the strict filter `x < reference` when reference is zero.
* Exact root cause:
  * `artifax_agent/schemas/llm_io.py:199` — `ObjectiveDraft.hypervolume_ref` defaults to `0.0` and no well-posedness validation requires a reference dominated by the front.
  * `crates/artifax_sim_runtime/src/lib.rs:86-89` — references are passed directly into hypervolume computation.
  * `crates/artifax_sim_runtime/src/optimizer.rs:424-428` — points are filtered out unless every coordinate is strictly below the reference.
* Consequence: hypervolume is exactly zero independent of actual front quality, destroying the signal used for termination.
* Recommended universal fix (not applied): require explicit, finite, direction-aware hypervolume references at lock time or derive conservative references from locked bounds with deterministic validation; reject/zero-out certification if any front point does not strictly dominate the reference. Add regression tests with positive mass/area minimization objectives.

### P0-2 — A numerical hypervolume plateau is treated as a convergence certificate without certified optimality bounds

* Severity: **P0 blocker**.
* Evidence:
  * L2a terminalized `PARETO_CONVERGED_CERTIFIED` while missing feasible non-dominated endpoints: exact max-propellant endpoint improves propellant by 58.446 kg (1.80%) and exact min-mass endpoint improves structural mass by 13.432 kg (9.44%).
  * L6 terminalized `PARETO_CONVERGED_CERTIFIED` while missing the entire low-temperature continuation from 864.763 K/0.691952 m² to 762.276 K/0.555556 m².
  * Terminal reason in L2a explicitly relied on “hypervolume plateau over 3 cycles (+0.0000%).”
* Exact root cause:
  * `artifax_agent/control/fsm.py:1542-1549` — simulator-reported hypervolume is appended as termination evidence.
  * `artifax_agent/control/termination.py:134-140` — a relative hypervolume plateau alone returns `PARETO_CONVERGED_CERTIFIED` when other surface gates pass.
  * `crates/artifax_sim_runtime/src/lib.rs:69-83` — the multi-objective optimizer is a fixed deterministic NSGA run; local Nelder-Mead/L-BFGS endpoint polishing is applied only for single-objective problems.
* Consequence: stagnation of an approximate deterministic optimizer is misinterpreted as proof of Pareto convergence. This is not a certificate of mathematical optimality or front completeness.
* Recommended universal fix (not applied): remove hypervolume plateau as a sufficient convergence certificate. Require certified objective bounds/optimality gaps, or a separately verified coverage-plus-approximation error certificate. Add multi-objective endpoint polishing, constraint-active continuation, adaptive restarts/refinement, and regression tests using the L2a/L6 analytic cases in this report.

### P1-1 — Small hard caps can be unreachable before INIT_LOCK because worst-case output reservations dominate the cap

* Severity: **P1 major / campaign blocker** (not a safety bypass; fail-closed behavior itself is correct).
* Evidence: two independent L8 cost-wall runs exited 3 in under 5 s with zero actual spend and `BUDGET_EXHAUSTED_BEFORE_LOCK`; no lock, no manifest, no SystemModelIR, and no meaningful incomplete-export test. The prescribed `$0.02` cap could not absorb the mandated reservation for realistic prompts.
* Exact root cause:
  * `artifax_agent/control/llm_agent.py:61` — reasoning output reservation fixed at 4096 tokens.
  * `artifax_agent/governance/budget_governor.py:61-65` — worst-case cost is prompt estimate plus full max-output reservation multiplied by pricing safety multiplier.
  * `artifax_agent/governance/budget_governor.py:124` and `artifax_agent/governance/budget_governor.py:135-145` — the reserve is enforced before socket use.
  * `artifax_agent/cli.py:504-508` — pre-lock budget abort becomes `BUDGET_EXHAUSTED_BEFORE_LOCK` exit 3.
  * Arithmetic: 4096 deepseek-v4-pro output tokens alone reserve about `$0.017842` after the 1.1 multiplier, leaving only about `$0.002158` for all prompt tokens under a `$0.02` cap.
* Recommended universal fix (not applied): expose and thread a user-controllable max-output budget for initialization, add a preflight minimum-feasible-budget estimate before creating a doomed run, and document minimum cap requirements. Do not weaken reserve-before-socket enforcement.

### P1-2 — L5b conditional AUTO_FRONTIER completion yield was low within the prescribed cap

* Severity: **P1 major yield limitation**; no incorrect certificate was emitted.
* Evidence: after correct standard-model infeasibility and genuine SHBT escalation, L5b consumed `$0.145963` of the `$0.17` cap and ended `BUDGET_EXHAUSTED_CHECKPOINTED` without a conditional model/certificate. Diagnostics included 9 `TARGET_FORM_PREFLIGHT_REJECTED`, 4 `TRANSLATION_FAILED`, 3 `TARGET_FORM_REPAIR_STALLED`, 2 Mode A fallbacks, and 1 untranslatable cycle.
* Exact mechanism locations:
  * `artifax_agent/control/llm_agent.py:65-80` — bounded translation/projection/Mode-A retry policy.
  * `artifax_agent/control/fsm.py:250-257` — run-wide budget abort checkpoints as `BUDGET_EXHAUSTED_CHECKPOINTED`.
* Assessment: the evidence shows correct fail-closed termination, not a false result. The root cause of the yield drop is repeated invalid model-generated forms exhausting the small budget; no single repository logic bug was isolated.
* Recommended universal improvement (not applied): cache and reuse validated target-form skeletons across escalation retries, tighten projection prompts with the exact prior verifier rejection inventory, and add an AUTO_FRONTIER regression budget benchmark so conditional escalation does not spend most of the cap on repeated malformed forms.

### P2-1 — C++20 export protocol/README mismatch and missing direct design-variable objectives

* Severity: **P2 minor**.
* Evidence: C++20 exports compiled and produced numerically exact port values, but the generated README simultaneously describes whitespace numeric input and then claims the answer follows the JSON `results` protocol. In L3, the direct objective `maximize_operating_current` was absent from the C++ output map because the output contains only component ports and status; Python and Rust emitted it in `objectives`.
* Exact root cause:
  * `artifax_agent/sim/cpp20_runtime.hpp:206-214` — output schema is only `{"ports":...,"status":...}`, with no `results`, `objectives`, `slacks`, or `constraints` map.
  * `artifax_agent/web/exporter.py:269-274` — usage text gives numeric-line input for C++ but then unconditionally claims the JSON `artifax.sim.v1` `results` protocol.
* Recommended universal fix (not applied): either implement the same JSON request/response protocol in C++20 or change the README and emit a complete canonical result object including objectives, constraints, slacks, violations, and status. Add a direct-design-variable-objective export regression test.

### P2-2 — Incomplete-model unverified export path remains unverified by this campaign

* Severity: **P2 evidence gap / edge case**, not proven exporter failure.
* Evidence: both default and explicit unverified export requests on the copied pre-lock workspace returned 409 `SIM_NOT_AVAILABLE`. Since no SystemModelIR existed, that response is semantically reasonable, but it is not the specified `EXPORT_UNVERIFIED`/unverified-archive path for a locked incomplete model.
* Exact mechanism locations: `artifax_agent/web/exporter.py:310-327` resolves active IR before the unverified verdict gate; `artifax_agent/web/exporter.py:327-331` is the intended `EXPORT_UNVERIFIED` branch when an IR exists but the verdict is uncertified.
* Recommended universal fix/test (not applied): create an offline fixture that locks a TaskSpec and commits a partial IR before budget exhaustion, then assert default 409 `EXPORT_UNVERIFIED` and `allow_unverified=true` archive banners/manifest fields.

## 6. Cleanup & Read-Only Hygiene Verification

Final cleanup was performed after all evidence extraction.

Process termination check:

```text
$ ps aux | grep -E 'artifax serve|artifax_agent.web.worker|artifax_agent.web.server' | grep -v grep
(no output)
```

Temporary-directory deletion check:

```text
cleanup_exit:0
ls: cannot access '/tmp/artifax-devin-qa': No such file or directory
ls: cannot access '/tmp/artifax-venv': No such file or directory
```

Read-only repository hygiene, exact final output:

```text
$ git status --short
?? docs/audit/devin_live_test_report.md

$ git diff --stat
(no output)

$ git diff --name-only
(no output)
```

Thus there are zero modified tracked files, zero staged or unstated tracked diffs, and the only untracked repository path is this permitted report.

Secret and host-path report scan result:

```text
NO_SECRET_OR_HOST_USER_PATH_MATCHES
```

The scan covered DeepSeek/OpenRouter/Gemini key shapes, bearer-token assignments, secret environment assignments, and host user-directory prefixes. No API key, bearer token, secret assignment, or host user path appears in this report. API keys were never printed or written to disk by the audit harness.
