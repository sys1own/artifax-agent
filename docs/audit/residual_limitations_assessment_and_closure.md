# Residual limitations: assessment and closure

Baseline: `50cf13e` (the `OPERATIONAL` state of `post_push_fix_verification_report.md`). Scope: the six residual
limitations of its section 6 (R1 to R6 below) and the offline-only or policy-bounded items I-21, I-22, I-24 and I-26.

## 1. Executive assessment

| Item | Status | Before | After |
| --- | --- | --- | --- |
| R1 Rust export warnings | `CLOSED_VERIFIED_LIVE` | Generated code warned (`unused_parens`) and carried a blanket `allow` | `allow` removed; `RUSTFLAGS="-D warnings"` build exits 0; 64-point parity with the workspace, max relative difference 0.0 |
| R2 Extreme-anchor extent | `CLOSED_VERIFIED_LIVE` | `V-E3c-1` min `T_s` 323.20 K | 323.0438 K (independent truth 323.0435 K), excess mass 0.0000% |
| R3 I-23 `t_var` leaks | `CLOSED_VERIFIED_LIVE` (boundary in section 4) | Probe panel, `/probe`, planner copy and `Ask` showed `t_var` | None on the live page, in probe output or in `Ask` answers |
| R4 `V-E2a` spec fallback | `CLOSED_VERIFIED_LIVE` | Deterministic fallback | `flash_llm`, first draft, m = 1731.13 kg, grounding gate unchanged |
| R5 Direction-check false positives | `MITIGATED_WITH_BOUNDARY` | Revision-delta sentences rejected | `V-E3c-1` passed on the first draft; one conservative rejection remained in `L4` |
| R6 Infeasibility advice | `CLOSED_VERIFIED_LIVE` (prose boundary) | Could suggest renegotiating `R_L` bounds | Section 6 names only the two constraints and says the `R_L` bounds are not a cause |
| I-21 Budget-axis wording | `CLOSED_VERIFIED_LIVE` | "on axis" plumbing wording | "budget cap reached: the spending limit (cost_usd)" |
| I-22 Multi-select chips | `MITIGATED_WITH_BOUNDARY` | Few wordings recognised | More wordings recognised; no multi-select question was emitted live |
| I-24 Certified vs. sampled coverage | `INTENTIONAL_EPISTEMIC_BOUNDARY` | No pointer to a certified edge | Dossier says when a listed design sits on one; no box is widened |
| I-26 Planner prose checks | `CLOSED_VERIFIED_LIVE` (one live run) | `100 cm`, `2 MPa`, `3 times`, `25%`, `2x` flagged as conflicts | Not flagged; no contradiction warning on the live card |

## 2. Forensic findings (line numbers at `50cf13e`)

- **R1.** `artifax_agent/sim/lowering.py:51` wrapped every expression in parentheses;
  `artifax_agent/sim/rust_emitter.py:93` hid other warnings with a crate-wide `allow`. Redundant parentheses are now
  dropped where Rust would warn, and imports and parameters are emitted only when used.
- **R2.** The cause was not seeding, step size or clamping. `tight_front`
  (`crates/artifax_sim_runtime/src/optimizer.rs:1016`) removes points dominated within a tolerance, and that relation
  is not transitive: where one objective is flat, the true end of the front was removed. No box-corner seeding was
  added. Each objective's extreme is now kept and then tightened while holding it fixed.
- **R3.** `artifax_agent/static/app.js:2162`, `:2618`, the planner response path and served documents printed the sealed
  names. One mapping (`display_symbols`, `with_user_symbols`) is applied at presentation and input only. Sealed IR,
  digests and simulator keys are unchanged.
- **R4.** The packet was not missing the optimum. The writer copied a value as printed (6 significant figures) and the
  number gate compared it with the unrounded value, reading it as unsealed. The gate's numeric universe
  (`artifax_agent/docs_writer/spec_context.py:198`) now includes the printed values. Evaluated constraint values and
  certified outputs were also added to the packet.
- **R5.** `artifax_agent/docs_writer/tech_spec.py:338` treated any "raised / lowered" sentence as a sensitivity claim.
  Sentences that only report a from-to change, with no effect or consequence words, are now skipped.
- **R6.** `box:R_L` is formally in the V-E2b unsatisfiable core, because it excludes a division by zero. Core membership
  therefore cannot decide what is worth relaxing. A second Z3 query widens one bound far beyond its box: if the system
  stays unsatisfiable, that bound cannot help.

## 3. Live wheel verification

Non-editable release wheels, installed outside the checkout, DeepSeek. Defects found during the run were fixed, the
wheel was rebuilt and the affected check repeated, so the checks span several commits (last column).

| Check | Result | Run cost / cap | Wheel commit |
| --- | --- | --- | --- |
| `L1` `V-E1` | First attempt **failed**: `BUDGET_EXHAUSTED_CHECKPOINTED` (A1) | $0.1170 / $0.12 | `6ff64e0` |
| `L1` `V-E1` after A1 | Certified; parent of every `V-E3c-1`; one front point 0.40% heavy (A2) | $0.0159 / $0.12 | `2021707` |
| `L1` `V-E1` after A2 | Certified; 96 points, excess 0.0000%, min mass 0.716867 kg (truth 0.716871) | $0.0202 / $0.12 | `4ae9942` |
| `L1` `V-E3c-1` | Certified; min `T_s` 323.0438 K, min mass 0.921500 kg, excess 0.0000%, parent files unchanged, spec on first draft | $0.0097 / $0.10 | `354f2a1` |
| `L1` probe and `Ask` | `t` everywhere; `/probe t=0.005 R=0.10 H=0.25` returns 2.968805 kg and passes all limits; `Ask` correct after A6 and A7 | < $0.01 | `1757a35`, `f17525d` |
| `L1` Rust export | Warning-free build, parity 0.0 | $0 | `f17525d` |
| `L2` `V-E2a` | Certified; m = 1731.134 kg, R = 0.941875 m, t = 0.033824 m; `flash_llm` | $0.0266 / $0.15 | `f17525d` |
| `L3` `V-E2b` | `DEFINITIVE_INFEASIBILITY_CERTIFIED`; advice limited to the two constraints | $0.0099 / $0.10 | `f17525d` |
| `L4` storage tank | Questions, then Auto-fill, review card, `Approve Assumptions & Run`; certified, 100% certified coverage | $0.0330 run / $0.25 | `f17525d` |
| Plan card after A8 | Three unstated limits named | planner only | `a821f0e` |

Every `V-E3c-1` follow-up ran against the `2021707` workspace, whose draft named the wall thickness `t` (locked as
`t_var`). The last `V-E1` draft happened to name it `t_wall`, so it could not exercise I-23. Each follow-up computes its
own front.

Across all 10 workspaces, with the final wheel (`5c9d84d`): `artifax audit` exit 0, 0 pending reservations, SQLite
equal to JSONL. Final page load: 0 console, page, CSP, external-request and HTTP errors. Earlier in the session there
was one console error, the HTTP 500 of A5.

Reconciled spend: workspaces $0.286704 + planner $0.127008 = **$0.413712** of the $0.80 cap.

## 4. Permanent and remaining boundaries

- Free-form prose is not formally proved. The gates check sealed numbers, verdict words, supported directions and
  relaxation advice; other claims can still be wrong.
- The direction check is conservative. In `L4` it rejected a first draft containing a hypothetical "A revised study with
  a lower bound between ..." sentence; the log truncates it, so whether that was a false positive is not established.
  The second draft passed. Cost: one repair call.
- I-24: a certified box is never widened after the fact. Live coverage was 100%, so the new dossier note is verified
  offline only.
- I-22: a question is multi-select only if its wording says so, and the planner is not instructed to say so.
- `t_var` remains in sealed files, downloaded bundles, and the exported simulator's keys and README, because those are
  the canonical names that digests and the simulator protocol use.
- Auto-fill can still invent a limit (`L4`: `V >= 0.5 m^3`). It is now named on the card. The model's own list of
  defaults is still capped at 8 lines, so some assumed constants may appear only in the directive text and sealed
  documents.

## 5. Further defects found during live verification (all fixed)

| Id | Defect | Origin | Fix |
| --- | --- | --- | --- |
| A1 | A unit written `W m^-2 K^(-5/4)` made the number-fidelity gate report `-2` as lost, blocking implicit-balance binding | earlier | Units are locked in quotient form when the dimension is identical |
| A2 | Keeping each extreme (R2) also kept an untightened one: 0.40% excess mass on a `V-E1` front | this pass | Each extreme is tightened while its objective is held |
| A3 | A certified implicit balance was treated as unreceipted, costing a repair call | earlier | The packet records which component's vault blueprint certifies the equation |
| A4 | An untagged slash command was sent as a new paid directive ($0.0304) | earlier | Refused in the composer with a short message |
| A5 | `/simulate` on a project with nothing sealed returned HTTP 500 | earlier | Returns `NO_ACTIVE_MODEL` |
| A6 | `Ask` received the first three front points as a "sample" and misread the coolest design | earlier | It receives each objective's best point |
| A7 | `Ask` applied point #1's margins to another point | earlier | Each listed point carries its own margins |
| A8 | The plan card omitted limits the user never stated | earlier | Up to four are named, in addition to the eight default lines |

The full offline suite also caught a signature change made in this pass (`design_variable_name`), which was reverted
to its original form. One existing expectation changed on purpose: an auto-completed draft in
`tests/artifax/web/test_planner_auto_complete.py` invents `depth <= 0.18 m`, so its card now has 4 lines, not 3.

## 6. Files changed

`artifax_agent/`: `sim/lowering.py`, `sim/rust_emitter.py`, `docs_writer/{spec_context,tech_spec,dossier}.py`,
`consistency/infeasibility.py`, `governance/budget_governor.py`, `schemas/engine_contract.py`,
`service/{lock,readonly,lineage,draft_lint,tech_spec_service}.py`, `web/{planner,project_store,server,schemas}.py`,
`static/app.js`. `crates/artifax_sim_runtime/src/optimizer.rs`. Tests: three new files under `tests/artifax/`, plus
`web/conftest.py` and `web/test_planner_auto_complete.py`. No change under `hypo_verify/` or to
`tests/frozen_core_manifest.json`.

## 7. Post-cleanup offline gates

Run on Linux after the temporary wheel environment, projects and processes were removed.

| Gate | Result |
| --- | --- |
| `cargo test --workspace --release` | 102 passed, 0 failed |
| `node --check artifax_agent/static/app.js` | pass |
| `ruff check --select F821,PLW1514` | pass |
| Import DAG, frozen core, two-stage separation, web tests | 410 passed |
| `pytest -m "not live"` with `PYTHONUTF8` unset | 3006 passed, 1 skipped |
| `hypo_verify/` and `tests/frozen_core_manifest.json` diff | empty |

Pull request CI then passed on Ubuntu, Windows and macOS. The first macOS job failed one test,
`tests/test_edge4_fixes.py::test_waveguide_boundary_is_certified_with_micro_scale_constants`, with an incomplete-run
certificate; neither that test nor `hypo_verify/` changed, and it passed when the job was re-run once. The log truncates
the failure reason, so the cause is not established (a solver budget on a slow runner is the likely one).
