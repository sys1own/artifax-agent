# Post-push comprehensive edge-case audit (E0–E5)

Audit date: 2026-12-24. Method: strictly read-only audit of a fresh non-editable release wheel installed outside the
git checkout. No product code, test, spec or config was changed. All staging lived in a temporary directory outside the
repository (written below as `<audit-dir>`) and was deleted afterwards.

## 1. Executive summary and readiness verdict

**Verdict: `BLOCKERS_FOUND`.**

- **Audited commit:** `41fbd9cb3370e081235f360902b8882170665350` (`origin/main`; 0 ahead, 0 behind).
- **Reconciled spend:** **$0.876** of the $2.20 ceiling (engine ledgers $0.8326, planner $0.0434).
- **No false certification was observed.** Both infeasible problems were certified infeasible from user premises, the
  narrow-island miss stalled rather than certifying, and every certified objective value checked against an independent
  Python solver matched it.
- **What blocks an `OPERATIONAL` verdict:**
  - An ordinary `@project` bound-widening follow-up crashes (I-01).
  - `artifax audit` passes a workspace whose verdict or Pareto values were edited, and the web API serves them as
    certified (I-02).
  - The Technology Specification rewrites `>=` as `=`, passes wrong derived numbers and inverted physics through its
    grounding gate, and prints an inverted shadow-price direction (I-03, I-04, I-05).
  - Laws and bounds the user typed are labelled AI-assumed (I-06).

| Pillar | Rating | Basis |
| --- | --- | --- |
| Soundness (certificates) | **Pass** | No false `0x17` and no false design certificate. Prose layers are wrong in places (I-03 to I-05). |
| Billing and budget | **Pass** | Ledger equals SQLite in every workspace, 0 `PENDING` at rest, every cap respected, unpriced models fail closed. |
| Security and integrity | **Partial** | Auth, concurrency and most tamper cases pass. Verdict and Pareto rows are unsealed (I-02). |
| Packaging and exports | **Pass** | Wheel is self-contained. `python`, `rust` and `cpp20` exports agree with ground truth to `<= 4.5e-13`. |
| Unseen-physics yield | **Partial** | Narrow island missed (I-07), implicit balance wastes most of its budget (I-10), revision crash (I-01). |

## 2. Offline and clean-wheel scorecard (E0, $0.00)

| Gate | Result |
| --- | --- |
| `git fetch && git status` | clean, `HEAD == origin/main == 41fbd9c` |
| `cargo test --workspace --release` | **98 passed**, 0 failed (23 + 75) |
| `node --check artifax_agent/static/app.js` | pass (Node 22.24.0) |
| `ruff check ... --select F821,PLW1514` | all checks passed |
| DAG + frozen core + two-stage + web suites | **361 passed**, 8 skipped |
| `pytest -m "not live"` (`PYTHONUTF8` unset) | **2863 passed**, 10 skipped, 3 deselected, 0 failed |
| 8 browser test files (after installing Python Playwright) | **29 passed** |
| `maturin build --release` from a fresh clone | wheel built (346 entries: 30 static, 13 SHBT pack, 7 sim-runtime crate, schema, C++20 runtime; no `__pycache__`/`target`) |
| Installed import location | package and native module resolve inside the wheel venv's `site-packages`, not the checkout |
| `GET /api/v1/health` | 200: native core, z3, cargo, SHBT seal OK (the payload has no `artifax_sim_runtime` field; the runtime was proven by the compiles in E1–E5) |
| Page load | 0 console errors, 0 page errors, 0 CSP violations, 0 external requests |

Python 3.13.18, cargo 1.97.0. Nine of the ten full-suite skips are browser tests that lacked Python Playwright (run
separately above); one needs an opt-in environment variable. The full suite ran while live stages were running.

## 3. Master live edge-case matrix (E1–E5)

Provider DeepSeek (`deepseek-v4-pro` reasoning, `deepseek-flash` translation, planner and spec). Web exit codes are the
CLI equivalents of the sealed verdict. `C/U/I/NB` = committed / untranslatable / Falsum-inconclusive / no-bottleneck
cycles. **0 refuted cycles and 0 bound-repair cycles in every run.** Browser telemetry over the whole web session:
**0 console errors, 0 page errors, 0 CSP violations, 0 external requests**. `PENDING == 0` and SQLite == JSONL held in
every workspace at rest.

### 3.1 Run outcomes and cost

| ID | Surface / profile | Cap | USD | Tokens in/out | Wall | Verdict (exit) | Audit |
| --- | --- | ---: | ---: | --- | ---: | --- | --- |
| E1 | web / standard | 0.35 | 0.2892 | 204835 / 45538 | 491 s | `PARETO_CONVERGED_CERTIFIED` (0) | 0 |
| E2a | web / standard | 0.18 | 0.1312 | 102751 / 18771 | 175 s | `STALLED_CIRCUIT_BREAKER` (4) | 0 |
| E2b | web / standard | 0.12 | 0.0137 | 6441 / 5478 | <10 s | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | 0 |
| E2c | web / standard | 0.05 | 0.0364 | 32635 / 9411 | 75 s | `BUDGET_EXHAUSTED_CHECKPOINTED` (3) | 0 |
| E3a | web planner / standard | 0.25 | 0.0065 + planner | 5742 / 4000 | 23 s | certified (0) | 0 |
| E3b | web planner / standard | 0.15 | 0.0048 + planner | 4243 / 2911 | 17 s | certified (0) | 0 |
| E3c-1 | web revision of E1 | 0.20 | 0.0049 | 8005 / 640 | – | **crashed at `INIT_LOCK`** | 0 (never locked) |
| E3c-1′ | same revision, rephrased | 0.18 | 0.0074 | 7905 / 2885 | 54 s | certified (0) | 0 |
| E3c-2 | web revision of E2b | 0.06 | 0.0190 | 16081 / 7649 | 34 s | certified (0) | 0 |
| E4a-1 | CLI / shbt, law restated | 0.15 | 0.0205 | 14814 / 6181 | 79 s | certified (0) | 0, `shbt_pack_0x18` true |
| E4a-2 | CLI / shbt, pack law only | 0.12 | 0.0252 | 20361 / 6646 | 86 s | certified (0) | 0, `shbt_pack_0x18` true |
| E4a-neg | CLI / shbt, fictional material | 0.05 | 0.0065 | 6146 / 1694 | 24 s | refused `NAMED_PART_PROPERTIES_UNKNOWN` (5) | 0 |
| E4b | CLI / auto-frontier | 0.20 | 0.0104 | 7950 / 4215 | 47 s | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2) | 0 |
| E5a | second server, bearer auth | 0.05 | 0.0161 | 10483 / 4818 | 24 s | certified (0) | 0 |
| E5b | web, capped then resumed | 0.05 → 0.25 | 0.2363 | 140340 / 37564 | 352 s | `BUDGET_EXHAUSTED_CHECKPOINTED` (3) | 0 |
| E5b-stop | web, `Stop` in `INIT_LOCK` | 0.05 | 0.0044 | 1201 / 717 | – | `INIT_INTERRUPTED` | 0 (never locked) |

E3c total (two successful and one crashed revision plus planner calls) was about $0.037 against the $0.25 combined cap.

### 3.2 Cycles, verification quality and grounding

| ID | Cycles C/U/I/NB | Mode B→A fallbacks | Max parity rel. err | Certified box / feasible | Independent ground truth | `TECH_SPEC.md` gate / spot check |
| --- | --- | ---: | ---: | --- | --- | --- |
| E1 | 3/4/3/2 | 3 | 1.3e-15 | 99.8% / 100% (523/523) | values `<= 2.7e-13`; front points up to 3.8% dominated | pass / **wrong claims** (I-04) |
| E2a | 4/2/2/0 | 2 | 7.2e-14 | – | optimum missed | pass / not spot-checked |
| E2b | certificate at cycle 1 | 0 | – | – | infeasibility correct | pass / **wrong numbers** (I-04) |
| E2c | 2/1/0/0 + capped cycle | 1 | 0 | – | – | pass / not spot-checked |
| E3a | 4/0/0/2 | 0 | 0 | 100% / 100% (958/958) | `<= 2.2e-7` (locked rounded σ) | pass / `\dot m_{dot}` typo |
| E3b | 4/0/0/2 | 0 | 0 | 100% / 100% (665/665) | 0; min mass 4.36341 kg exact | pass / not spot-checked |
| E3c-1′ | 3/0/0/2 | 0 | 0 | 99.8% / 100% (428/428) | values `<= 2.6e-13`; front up to 4.2% dominated | pass / not spot-checked |
| E3c-2 | 2/0/0/1 (+1 preflight reject) | 0 | 0 | 100% / 100% (83/83) | exact: 1.6 ohm, 921.6 W, 0.8 | **fail → fallback** (I-11); **inverted shadow price** (I-05) |
| E4a-1 | 1/0/0/1 (+1 preflight reject) | 0 | 0 | 100% / 100% (551/551) | β = 54.004764556, exact | pass / banners present |
| E4a-2 | 1/0/0/1 (+1 preflight reject) | 0 | 0 | 53.7% / 100% (551/551) | β = 54 vs 54.004765 (8.8e-5 low) | pass / banners present |
| E4b | certificate at cycle 1 | 0 | – | – | F_max = 1.668e-5 N, correct | pass / `>=` printed as `=` (I-03) |
| E5b | 2/1/2/0 + capped cycles | 3 | 0 | not converged | – | pass / not spot-checked |

## 4. Feature verification deep dives

### 4.1 Implicit coupling, fractional SI and three-language export (E1)

- **Passed:** `W/(m^2*K^(5/4))` locked intact; the temperature balance certified as `IMPLICIT_RESIDUAL` and compiled to
  `DEUFLHARD_NEWTON_ANDERSON`; 32-point parity `<= 1.3e-15`; one mid-run reload re-attached with 12 unique
  `Cycle N done` lines and no raw JSON or Cargo text; Inspector KaTeX had 0 `.katex-error`, rendered `^{5/4}` and Greek
  symbols; no empty log strip on the restored card.
- **Export parity passed:** `python`, `rust` (offline build) and `cpp20` (`g++ -std=c++20`) were built and run at a
  Pareto point and an interior point. Objectives, constraints and slacks matched independent truth with maximum absolute
  error 0.0 to 4.5e-13.
- **Shortfalls:** 39 dimension rejections before convergence (I-10); dominated front points (I-12); false AI-assumed
  banner (I-06).

### 4.2 Soundness boundaries (E2)

- **E2a:** never false-certified, but never found the island. Independent optimum: R = 0.94187 m, t = 0.033824 m,
  m = 1731.13 kg; feasible share of the box 2.73% (the brief estimated 5–8%). The binding limit on `t/R` is membrane
  stress, not buckling. Root cause in I-07.
- **E2b:** correct certificate `261a6529b3e81a62` (`Z3_QF_NRA_MUS`) from user premises only. `sim.zip?lang=python`
  returned `409 SIM_NOT_AVAILABLE`, with and without `allow_unverified=true`, not the `EXPORT_UNVERIFIED` the brief
  expected, because no model exists to export. This is safe behavior (I-20 covers the contract wording).
- **E2c:** **not rejected.** The two tasks merged into one lock (`solid_rod_and_heat_engine`) with an undefined `eta`
  (I-08). It failed closed only by running out of budget. 0 `PENDING` at rest.

### 4.3 Planner, `Auto-fill` and follow-up lifecycle (E3)

- **E3a passed:** typed free text (600 W, 800 W/m²) was parsed; the second round cost $0; `Auto-fill` stopped at
  **Approve Assumptions & Run** with no silent launch; assumed laws and 8 defaults listed; the button disabled on the
  first click; one run; dossier carries the AI-assumed notice. The free text was typed into a different question than
  the chip, because a chip and free text on the same question are mutually exclusive.
- **E3b:** no clarification card appeared, so there was no `Auto-fill & Run` button; the draft went straight to
  **Approve Assumptions & Run** (two clicks, not one). The planner added an objective the user never asked for (I-13).
- **E3c targeted revision:** the requested phrasing crashed (I-01). The rephrased control ("Change the upper bound of H
  to 0.60 m ...") showed only `H.hi` and the `T_s` limit changed, constants pinned, lineage `ok: true`.
- **E3c recovery from `0x17`:** exact optimum, no "infeasible" or 1200 W wording in the regime; the constraint **id**
  still reads `load_power_at_least_1200_w` (I-19).
- **Parents unchanged:** SHA-256 manifests of E1 (93 files) and E2b (14 files) were identical before and after.
- **Slash commands:** `/status`, `/spec`, `/dossier`, `/pareto`, `/audit`, `/export` worked at 0 tokens; bare `/probe`
  printed usage with no 422; `/probe` left E1 byte-identical; partial `/probe` marked the defaulted `t_var`. `/probe`
  hides constraint failures (I-14).
- **`Cancel plan`:** returned the composer to a clean state; the next question carried no stale messages. Its answer
  contained a false "binding" claim (I-09).
- **Delete guard:** `DELETE` with `confirm` and without `detach_children` returned `409 HAS_CHILDREN`.

### 4.4 Physics profiles (E4)

- **E4a:** the sealed law `shbt_kdv_warp_stability_power` was admitted through the vault (component
  `sealed_shbt_pack_law_stability_power`, run `nl_d4b5ecb88bfb56d5`) only when the goal did **not** restate the formula
  (I-15). `CONDITIONAL_SHBT_MODEL` banners appeared in dossier, progress log and spec. The fictional material was
  refused rather than given invented constants.
- **E4b:** started and stayed `STANDARD_PHYSICS`, certified classical `0x17`, logged
  `AUTO_FRONTIER_ESCALATION_SKIPPED` (`TASKSPEC_LOCK_CONTRADICTION`), no SHBT digest in the manifest. The premise
  `m_dot = 0 kg/s` is absent from the lock (I-16).

### 4.5 Security, concurrency, interrupts and integrity (E5)

- **Auth passed:** 401 with no token, a wrong token, the wrong scheme or a query-string token; 200 with the bearer
  header; `/`, static files and `/health` open; `/docs` and `/openapi.json` 404. The token appeared in no file.
- **Concurrency passed:** second `/run`, `/resume` and bundle export on a running project each returned
  `409 PROJECT_BUSY`.
- **Unpriced model passed:** `/config` listed `UNKNOWN_MODEL_PRICING`, the UI showed the banner with send disabled, and
  `/run` returned `409 PREFLIGHT_BLOCKED`.
- **Budget wall passed:** $0.0466 of $0.05, checkpointed, audit 0. The sentence "Resume this run with the updated budget
  cap." offered **Resume** or **Create revision** and created nothing. The $0.25 cap persisted across reload. Resume
  continued in place at cycle 4 without re-running cycles, but hit $0.25 without converging (I-10).
- **Pre-lock `Stop` passed:** the in-flight reasoning call finished and was billed ($0.0044), then
  `INIT_INTERRUPTED`, `next: ["start"]`, 0 `PENDING`, audit `INTERRUPTED_BEFORE_LOCK` passed.
- **Bundle audit passed:** the unpacked `bundle.zip` audited with exit 0 directly, with no host paths or key material.
- **CLI to web adoption passed:** both copied CLI workspaces listed as `cli_adopted`, served dossier, spec, Pareto and
  audit, and audited with exit 0.

**Tamper matrix (on copies of E1):**

| Altered item | `artifax audit` | Note |
| --- | --- | --- |
| billing ledger (1 byte) | **6** | web revision: `409 PARENT_AUDIT_FAILED`; sim export: `409 AUDIT_FAILED` |
| run manifest (1 byte) | **6** | |
| `DESIGN_DOSSIER.md` (1 byte) | **6** | |
| vault module, manifest, report (1 byte each) | **6** | |
| SQLite task spec (one value) | **6** `task_lock_0x10` | |
| SQLite model snapshot (one value) | **6** `SNAPSHOT_TAMPERED` | |
| SQLite `terminal_verdict` | **0 (undetected)** | I-02 |
| SQLite `fsm_state` | **0 (undetected)** | I-02 |
| SQLite Pareto objective values | **0 (undetected)** | I-02 |
| `TECH_SPEC.md`, `PROGRESS_LOG.md`, `events.jsonl`, web sidecars | 0 | outside the seal; the spec says so itself |

Raw byte flips in SQLite pages that hold no row data also pass, which is expected.

## 5. Severity-ranked issue register

No `P0` (false certificate, secret leak or money loss) was found. No fix below requires editing frozen `hypo_verify/`.
Layers follow `tests/test_import_dag.py`.

### P1

#### I-01 — Targeted revision crashes for a one-letter variable first mentioned inside a formula (E3c-1)

- **Repro:** parent = E1 (its goal writes `A_ht = 2*pi*R*H + pi*R^2` before the variable ranges). Follow up with
  `Widen the cylinder height upper bound to H in [0.10, 0.60] m and tighten peak surface temperature to T_s <= 365 K.`
- **Evidence:** run "crashed"; `TranslationFailed: INIT_LOCK: LOCK_NUMERIC_FIDELITY ... H in [0.1, 0.6] m (the lock
  binds H in [0.1, 0.4] m)`, cut mid-sentence in the UI; 3 LLM attempts billed. Reproduced offline: targeted bounds are
  empty; deleting the formula from the parent goal yields `{('H','hi')}`.
- **Root cause:** `artifax_agent/web/revision_scope.py:150-165` (`_goal_phrase` takes the first occurrence with any
  preceding label, here `2*pi*R*`, and then filters it to nothing) and `:205-219` (`_named` recognizes a one-letter
  symbol only before `<>=`, "bound", "range" or after "of/on", so `H in [..]` does not count). The guard (`:307`)
  reverts the requested change, and `artifax_agent/service/lifecycle.py:174-225` asks the LLM to fix a revert the LLM
  cannot influence.
- **Fix (L5):** use the first occurrence that yields a non-empty phrase; also treat `X in [`, `X ∈`, and
  "upper/lower bound of X" as naming X. When the only preflight failure is a number that the guard itself reverted,
  stop without retries and return `REVISION_CHANGE_UNCLEAR` naming the item.
- **Tests:** offline, a parent goal with symbols inside a formula, asserting `('H','hi')` for both phrasings and no
  change for untargeted items; assert 0 retries on a guard revert. Live: E3c-1 verbatim.

#### I-02 — Audit does not bind the verdict, run state or Pareto rows (E5c)

- **Repro:** copy a certified workspace; `UPDATE runs SET terminal_verdict='DEFINITIVE_INFEASIBILITY_CERTIFIED'`, or
  change objective values in `pareto_frontier`; run `artifax audit`; open it in the web UI.
- **Evidence:** audit exit 0, `passed: true`. The edited verdict is listed as `CERTIFIED_INFEASIBLE`. The edited front
  is served by `/pareto` (first point 0.6169 kg instead of 0.7169 kg) under `PARETO_CONVERGED_CERTIFIED`.
- **Root cause:** `artifax_agent/service/readonly.py:259-265` compares only task-lock, dossier and model digests with
  the sealed manifest, although `artifax_agent/storage/run_manifest.py:23-33` already seals `fsm_state`. Pareto rows
  (`readonly.py:342`) are in no seal.
- **Fix (L0, L4, L5):** in audit, require `manifest.fsm_state == runs.fsm_state` and agreement with
  `terminal_verdict`. Seal a canonical digest of the active model's Pareto rows in the manifest at finalize and
  recompute it in audit. For older manifests without the field, report the front as unsealed instead of passing it
  silently. Web reads of a workspace that fails audit should carry a visible failure badge.
- **Tests:** the three tamper cases above must exit 6; an old manifest must still audit. Live: repeat E5c.

#### I-03 — The specification turns `>=` into `=` (E3c-2, E4b)

- **Evidence:** regime printed as `limits: P_L = 800 W, eta = 0.8`; in E4b the writer itself reported an "internal
  tension" between `F >= 100 N` and goal prose it received as `F = 100 N`.
- **Root cause:** `artifax_agent/docs_writer/spec_context.py:230` deletes every `>` as Markdown, used at `:734-735` on
  goal text, regime and termination reason.
- **Fix (L5):** strip `>` only as a line-leading blockquote marker, or map `>=` to `≥` before sanitizing.
- **Tests:** packet goal and regime keep `>=`, `>` and `<=`; blockquote and HTML stripping still work.

#### I-04 — The grounding gate passes wrong derived numbers and inverted physics (E1, E2b)

- **Evidence (E1, gate passed at 100% anchor coverage):** "raising the radius at fixed thickness relaxes the ratio" —
  inverted, since `t/R >= 0.025` tightens as R grows. It also suggests (paraphrased) that widening the lower thickness
  bound would release the value, although the value sits above that bound.
- **Evidence (E2b, gate passed):** power-feasible window `0.2 <= R_L <= 0.8 ohm` (correct roots 0.168 and 0.952);
  maximum efficiency inside it `0.6667` (correct 0.704); the text `R_L = 0.8 ohm (lower) and R_L = 0.2 ohm?`; a wrong
  relaxation threshold.
- **Root cause:** `artifax_agent/docs_writer/tech_spec.py:279-352` checks verdict tokens, anchors, table
  contradictions, percentages and leaks. Nothing checks other derived numbers or directional claims, and the prompt
  (`:373-374`) invites "derived" quantities.
- **Fix (L5):** render feasibility intervals, relaxation thresholds and direction-of-change statements
  deterministically from the sealed model and sensitivities; extend the `UNVERIFIED_RATIO` rule to any number that is
  neither a packet value nor a unit conversion of one. Do not let the writer compute.
- **Tests:** replay both wrong paragraphs as fixtures and require rejection; a correct deterministic section passes.

#### I-05 — Shadow price for a `>=` limit is printed with the wrong direction (E3c-2)

- **Evidence:** "Shadow price of the `electrical_transfer_efficiency_at_least_0_80` limit: -3455.87 of
  `maximize_load_power` per unit loosening." Loosening η from 0.80 to 0.79 raises maximum power to about 955.5 W.
- **Root cause:** `artifax_agent/docs_writer/spec_context.py:600-604` computes the derivative with respect to the limit
  **value** but describes it as "per unit loosening"; `tech_spec.py:648` prints that wording. For `>=`, loosening means
  lowering the value.
- **Fix (L5):** negate for `>=` constraints, or print "per unit increase of the limit value".
- **Tests:** all four combinations of min/max and `<=`/`>=` against finite differences.

#### I-06 — User-stated laws, bounds and limits are labelled AI-assumed (E1, E2a, E3b, E4a)

- **Evidence:** E1 banner "2 AI-assumed governing laws (`Q_in`, `m`)" and an assumed `t_var` range, all typed verbatim.
  E2a: three laws, the thickness range, the factor 2 and the buckling limit. E3b: `sigma_h` and `m`. E4a-1: the identity
  `beta_s`.
- **Root cause:** `artifax_agent/service/provenance.py:187-204, 243-270, 303+` compares the **locked** form with the raw
  user text. By then `t` is renamed `t_var` (`schemas/engine_contract.py:20`, `service/lock_domain.py:489`), user
  intermediates such as `A_ht` are inlined, and identity definitions count as laws. This also feeds revision pinning
  and the planner.
- **Fix (L5):** match under the recorded rename map; substitute the user's own intermediate definitions before
  comparing; do not count `x = x` as a law. Only exact canonical equality may upgrade a law to user-stated.
- **Tests:** E1, E2a and E3b prompts must yield zero assumed items for typed content; a genuinely invented law or bound
  must stay flagged.

#### I-07 — Constant-only derived quantities cannot be certified, stalling a narrow-island problem (E2a)

- **Evidence:** 4 commits, then repeated attempts on `def_p_ext` (`P_ext = rho_w*g*h`): "no declared mechanism is
  available for a deterministic null intervention"; `OUTSIDE_FORM: Constant closed-form map`; circuit breaker on a
  ping-pong. $0.131 spent.
- **Root cause:** direct binding requires at least one design variable (`artifax_agent/control/fsm.py:612`) and the
  sweep-form builder returns `None` for a point law (`control/direct_definition.py:275`). The request then goes to
  Falsum, which correctly rejects a claim with nothing to sweep (`hypo_verify/research/meaningfulness.py:2780`, frozen;
  leave unchanged).
- **Fix (L4/L5):** evaluate constant-only definitions exactly at lock time and seal them as derived constants with their
  expression and source constants, or bind them as point laws outside the universal-sweep path. No LLM call and no
  weaker certificate.
- **Tests:** offline chain `a = c1*c2`, then a constraint using `a` and a design variable, must reach certification.
  Live: E2a must find m ≈ 1731 kg.

### P2

| ID | Stage | Issue and evidence | Root cause | Universal fix | Lock test |
| --- | --- | --- | --- | --- | --- |
| I-08 | E2c | Two unrelated tasks merged into one lock; `eta` has no definition, yet 4 cycles ran and $0.036 was spent | `service/lock.py:63-67` treats every constraint or objective metric name as declared, even with no defining relation | (L5) require each metric to be a variable, constant or defined quantity, else `TASK_UNDEFINED_SYMBOL`; additionally warn when the dependency graph splits into disjoint parts | E2c prompt refused at cycle 0 with an actionable message |
| I-09 | E3c | Ask answer calls `t/R >= 0.025` binding with 69% slack, then gives a garbled explanation with the inequality backwards | `web/planner.py:1481` marks `abs(margin) < 0.02` as binding regardless of units or scale | (L5) scale-relative tolerance on the limit, the same rule as the dossier; name the point the margin belongs to | limits of 0.025, 1 and 2e7 |
| I-10 | E1, E5b | Implicit power balance rejected again and again (`ORACLE_DIMENSION_MISMATCH` 39 times in E1); E1 needed $0.29 and E5b did not converge at $0.25 | the verifier requires the residual in the unknown's unit (`hypo_verify/research/default_verification.py:720`, `stochastic_equilibrium.py:1132-1139`, frozen); `control/form_projection.py:1317-1324` only hints, and the model keeps missing it | (L4) before emitting the form, multiply a dimensionally homogeneous balance by a positive constant carrying unknown-unit per residual-unit; the root is unchanged; inconsistent terms still fail | power balance in W with unknown in K certifies first time; mixed-unit sum still rejected |
| I-11 | E3c-2 | Lineage header, including `parent_verdict`, is fed to the spec writer as the "directive": both drafts rejected `VERDICT_MISMATCH`, fallback also fails that gate, $0.0102 wasted | `docs_writer/spec_context.py:734` passes raw goal text; header written at `service/lineage.py:351` | (L5) strip the lineage header before building the packet | revision whose parent verdict differs yields `grounding_ok: true` |
| I-12 | E1, E3c | "Certified" front contains dominated points: up to 3.8% excess mass (21 of 98 above 1%), 4.2% after widening; the minimum-T anchor carries 0.4% excess mass | `crates/artifax_sim_runtime/src/optimizer.rs:838-1007` polishes one objective per anchor with no tie-break on the others | (sim crate) lexicographic second pass on anchors and an epsilon-constraint polish of front points, then a tolerance non-dominance filter | toy problem where one variable affects only one objective; E1 excess below 0.1% |
| I-13 | E3b | Single-objective request with "fill in reasonable bounds" gains an undisclosed `minimize hoop stress` objective and an `L/R >= 1.5` limit (the limit was disclosed, the objective was not) | `web/planner.py:396-397` demands 2–3 objectives whenever any range is missing (`_specified_by_user`, `:2991-2997`) | (L5) require only as many objectives as the user stated when they stated one; disclose every added objective | E3b prompt keeps exactly one objective |
| I-14 | E3c | `/probe` at T_s = 478 K against a 380 K limit prints `CertifiedInDomain` and objectives only | `static/app.js:2147-2148` drops `sim.constraints` (the API returns `passed: false`) | print each violated constraint with value and limit via `textContent` | browser test with an infeasible probe |
| I-15 | E4a | Restating the sealed law in the goal binds it directly; no pack law is admitted (`shbt_law_id: null`) | direct binding in `control/fsm.py:595-624` runs before pack admission | (L4) under the SHBT profile, a definition canonically equal to a sealed pack law goes through pack admission | E4a-1 prompt offline admits the pack law |
| I-16 | E4b | `m_dot = 0 kg/s` is silently dropped from the lock | `service/lock.py:278` treats every goal value of zero as preserved | (L5) for `name = 0 unit`, require a locked constant or an explicit disclosed premise | zero-valued premise survives or is disclosed |
| I-17 | E3c-1 | Internal error text shown to the user, cut mid-sentence, run labelled "crashed" | `web/worker.py:217,235` hard-cut at 240 characters | (L5) typed, plain message with the full detail in the log; cut at a word boundary | lock failure renders a complete sentence |

### P3

| ID | Stage | Issue | Root cause | Fix |
| --- | --- | --- | --- | --- |
| I-18 | E2b | Regime cut mid-word ("maxi…") in the spec | `docs_writer/spec_context.py:238, 735` | cut at a sentence boundary |
| I-19 | E3c-2 | Constraint id `load_power_at_least_1200_w` survives a change to 800 W and shows in dossier and spec | revision keeps parent ids (`service/lifecycle.py:209-216`) | display a label built from the current comparator and limit; keep the id for lineage |
| I-20 | E2b | Sim export of an infeasible run says `SIM_NOT_AVAILABLE`, not `EXPORT_UNVERIFIED` | `web/exporter.py:318-321` precedes the verdict check | keep the behavior; document it, or name the verdict in the message |
| I-21 | E2c | "budget cap reached on axis falsum" shown as the reason | `control/fsm.py:277`, `web/worker.py:199`, `cli.py:529` | plain phrase per axis |
| I-22 | E3a | "Select all that apply" chips are single-select | `static/app.js:1807-1815` | honor a multi-select flag, or forbid that wording |
| I-23 | E3b, E3c | Internal name `t_var` and "Metric X is not a declared variable" appear in user-facing cards | reserved-name rename is not reversed for display | display the user's symbol |
| I-24 | E4a-2 | Certified box `beta_s [1, 54]` leaves the true optimum 54.0048 outside; "100% of feasible" is probe-based | proposed component domain accepted as is; `sim/coverage.py:167` samples | widen to the constraint root, or state the figure as sampled |
| I-25 | E1 | `cpp20` archive has both `README.md` and `README.txt`; runtime header draws a misleading-indentation warning | `sim/cpp20_exporter.py:81`, `web/exporter.py:358` | ship one README; brace the statement |
| I-26 | E3a | Planner text contradicts its own numbers (claims a 10–15 K lift, picks 5 K), reuses one heat-transfer coefficient for two interfaces, and leaves thicknesses with no trade-off | LLM draft quality; the AI review passed it | add deterministic checks for prose numbers and variables that move only one objective monotonically |

## 6. Prioritized fix roadmap

1. **Trust, small changes:** I-02 (state and verdict comparison first, then the front digest), I-03, I-05, I-14, I-09.
2. **Follow-up lifecycle:** I-01, I-11, I-17.
3. **Honest disclosure and prose:** I-06, I-04, I-13, I-16.
4. **Yield on unseen physics:** I-07, I-10, I-12, I-08, I-15.
5. **Polish:** I-18 to I-26.

After steps 1 and 2, rerun E3c, E4b and E5c live; after step 4, rerun E1, E2a and E5b and compare spend.

## 7. Read-only hygiene verification

- Only new file in the tree: `docs/audit/post_push_comprehensive_audit.md`. Nothing was committed or pushed.
- `git diff --stat` empty; `git status --short` lists only that file.
- All audit servers, workers, the browser driver and Chromium were stopped; 0 remain.
- The temporary staging directory was deleted.
- This report contains no API keys, bearer tokens or local host paths.
