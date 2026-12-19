# Universal hardening audit: 8 historical failure classes (artifax-agent)

Scope: `artifax_agent/` Layers 2-5 only. `hypo_verify/**` and `tests/frozen_core_manifest.json` are untouched
(`tests/test_frozen_core.py` passes). Every change is additive: public signatures, wire schemas, the `0x10`-`0x18` seals,
`artifax audit` and all pre-existing tests are unchanged.

## 1. Phase 1 audit matrix

Status: `ALREADY_HARDENED` (left alone), `FIXED` (new, additive), `FROZEN_CORE_DEFERRED` (documented, not edited).

| # | Failure class | Findings (file:line at audit time) | Status |
|---|---|---|---|
| 1 | Out-of-domain probe buffers | No `[0.0]*N` / `[1.0]*N` probe seed anywhere. `sim/differential.py:45` (SplitMix64 uniform), `consistency/gate_l3_physics.py:52` (Latin hypercube, one point per stratum) are strictly interior. `service/lock_domain.py:299-318` probes the closed corner/midpoint grid on purpose, because a pole at a corner of the sealed box is real. Gap: `sim/differential.py:87` compared with an absolute floor `max(1.0, ...)`, so any two values below 1e-11 were "equal" (masks every micro-scale mismatch). | `FIXED` (`sim/domain_sampler.py`, scale-aware `_err`); samplers `ALREADY_HARDENED` |
| 2 | Non-monotonic repair; empty-`content` Call 1 | `control/llm_agent.py` `translate()` fed the latest rejection forward even when it was worse than an earlier one and reported the last (not the best) error. `two_stage()` raised a plain "reasoning call returned no text" with no retry and no distinct code. `web/planner.py` repair loop (2 rounds) kept the last draft even if it regressed. Live Test 4 showed the planner regressing between rounds (infeasible draft -> undefined-symbol draft). | `FIXED` (`control/repair_guard.py`, wired into `translate`, `two_stage`, planner) |
| 3 | Tokenizer / formatting / markup | `falsum_seam/client.py:26` and `docs_writer/tech_spec.py:131` normalise `10,000` for Falsum prose and the spec. Gap: `service/lock.py` (`check_numeric_fidelity`, `placeholder_constants`, `check_variable_bound_fidelity`) and `service/lock_domain.py:82,116` scanned the raw goal, so `1,200 N*m` read as `200` and `2,700` as `700` and a faithful lock was refused (Live Test 1, `INIT_LOCK_TRANSLATION_FAILED`). `web/log_projector.py:91` did not strip LaTeX/HTML and clipped mid-word. `web/planner.py:859` printed `eps_surf = 0.9 1.` (unit `1` leaked). | `FIXED` |
| 4 | Binary64 Z3 drift; extreme scales | Z3 encoders (`consistency/gate_l2_domain.py:264-291`, `consistency/infeasibility.py:133-281`) encode `z3.RealVal(repr(x))`, the shortest decimal, never a binary64 expansion; `consistency/pinned_params.py` uses relative tolerances; `gate_l3_physics.py:137,170` keep a `1e-12` floor on the *relative* denominator only (values below it are not compared absolutely). `control/termination.py` and `service/lock.py` contain no Z3. | `ALREADY_HARDENED` (+ `exact_z3_real` helper for new callers) |
| 5 | Slot-role / static-vs-dynamic metadata | `service/lock_domain.py:43` (`RESERVED_SYMBOLS = {t, pi}`) plus `rename_reserved_symbols` already keep the ODE time axis out of parameter/design slots; the `T_CONST_PARAM_WRITE` guard itself lives in the frozen core (`hypo_verify/research/stochastic_equilibrium.py:122,906,1246`). No `state[i]` leak found in `docs_writer/*` or the emitters. | `ALREADY_HARDENED`; `preflight_slot_roles` added as a zero-token check |
| 6 | Zero-token capability preflight | Operator support was only discovered after a Falsum cycle. `service/lifecycle.py` `_validate_draft` had no operator check. | `FIXED` (`control/capability_preflight.py`, wired into the lock validator) |
| 7 | Diagnostic masking, truncation, telemetry | `control/fsm.py:913` `[:300]` clipped mid-word and could double the code prefix; `web/log_projector.py:91` clipped mid-word; the NATIVE_HEALING / L3 unit failures reached the repair prompt as a bare code. | `FIXED` (`control/diagnostics.py`, hints below) |
| 8 | Non-editable wheel resources; UTF-8 | `sim/rust_emitter.py:32` resolves env -> checkout -> wheel; `pyproject.toml` `[tool.maturin].include` ships `schema.sql`, `data/shbt_pack/**`, `static/**`, the runtime crate. `ruff --select PLW1514` is clean over `hypo_verify artifax_agent tests`. A wheel test for the runtime crate already existed. | `ALREADY_HARDENED`; new test covers `static/`, `shbt_pack`, `schema.sql` and the new modules from an installed wheel |

`FROZEN_CORE_DEFERRED` (not edited, documented): `hypo_verify/research/meaningfulness.py:2586` hard-codes an absolute
`1e-12` floor on any swept divisor (`d.lo < 1e-12 and d.hi > -1e-12` -> `NATIVE_HEALING_DOMAIN_MISMATCH`). A micro-scale SI
model such as `sigma = 6*F*L/(b*h^2)` with `b = 2e-5`, `h in [1e-6, 5e-6]` has `b*h^2 in [2e-17, 5e-16]` and is refused
although the physics is sound. A scale-relative floor needs a frozen-core change. Layers 2-5 mitigate (see `form_projection`
hint below) but cannot remove it; Live Test 2 is blocked by it.

## 2. New modules (all additive)

| Module | Layer | What it does |
|---|---|---|
| `sim/domain_sampler.py` | 2 | `interior_points` (stratified, strictly interior, never exactly 0.0, tie-free `x_i != x_j`), `scaled_error` / `scale_invariant_close` / `port_scale` (port-relative floor, no absolute `1`). `sim/differential.py` now uses a per-port floor `min(1, port scale)`: O(1)+ ports compare exactly as before, micro-scale ports are no longer trivially equal. |
| `control/input_normalizer.py` | 4 | `normalize_thousands`, `strip_lhs` (only a lone identifier LHS, optionally equal to the target), `strip_markup` (LaTeX/HTML for logs and queries, never for verifier input), `exact_decimal` / `exact_z3_real`. No `exec`/`eval`/`compile`/`sympify`. |
| `control/repair_guard.py` | 4 | `RepairGuard`: deterministic severity score per rejection, rollback of the *feedback* to the best attempt when a retry regresses; `CALL1_EMPTY_REASONING` classification and one bounded compact retry; `CALL2_PARSE_FAILED` kept distinct. |
| `control/capability_preflight.py` | 4 | Reads the live capability manifest (`hypo_verify.ir.capabilities`, `FUNCTION_REGISTRY`, `rhs_expr.RHS_FUNCTIONS`) read-only; flags unsupported functions, indexed sums/products/factorials, dimensional base with non-constant exponent, unbound symbols, slot-role clashes, and (new, from Live Test 2) swept divisors below the verifier's `1e-12` floor. Ranked, max 3 hints. |
| `control/diagnostics.py` | 4 | Ranks up to 3 distinct root errors (syntax/operator -> unit -> unbound -> domain -> cascade); word-boundary truncation that never leaves an open code span; inline-code expressions; enum `.value`; one code prefix; escaped `*`/`_`; `state[i]` scrubbing. |

Wiring (each guarded by the existing tests): `llm_agent.translate` (rollback), `llm_agent.two_stage` (empty reasoning),
`service/lifecycle._validate_draft` (zero-token operator refusal `LOCK_UNSUPPORTED_OPERATOR`), `web/planner.py` (monotonic
repair, 3 rounds, `INFEASIBLE_AS_DRAFTED` now carries the evaluated numbers via `lock_domain.constraint_evidence`, unit `1`
no longer printed), `service/lock*.py` (thousands in every goal scan), `web/log_projector.py`, `control/fsm.py`,
`control/form_projection.py` (NATIVE_HEALING repair hint naming the divisor and the scaled-unit rewrite),
`consistency/gate_l3_physics.py` (`unit_prefix_hint`: an exact power-of-ten mismatch is reported as a unit-prefix error).

## 3. Offline gates

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 95 passed, 0 failed |
| `maturin develop --release` | built and installed (editable, in a venv outside the tree) |
| `node --check artifax_agent/static/app.js` | ok |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | all checks passed |
| `tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/` | passed |
| `pytest -m "not live and not serial" -n 4` (`PYTHONUTF8` unset) | see section 3a |
| `pytest -m "serial and not live" -n 0` (`PYTHONUTF8` unset) | see section 3a |
| Non-editable wheel (`maturin build`, extracted outside the tree, `python -I`) | `pkg`, runtime crate (`origin == "wheel"`), `static/app.js`, `shbt_pack`, `schema.sql` and the five new modules all resolve from the wheel |

### 3a. Final counts

Post-rebase (`origin/main` had no new commits, the tree is the final commit's content):

* `pytest -m "not live and not serial" -n 4`: 2318 passed, 6 skipped, 0 failed (includes the non-editable wheel test).
* `pytest -m "serial and not live" -n 0`: 144 passed, 5 skipped, 0 failed.
* `tests/test_import_dag.py tests/test_frozen_core.py tests/artifax/web/`: 158 passed, 4 skipped.
* `cargo test --workspace --release`: 95 passed, 0 failed. `ruff` (F821, PLW1514) and `node --check`: clean.
* New regression file `tests/artifax/test_universal_hardening.py`: 17 tests (16 offline + the wheel test).

## 4. Live verification (DeepSeek, spend from `billing_ledger.jsonl`, prices from the README example file)

Workspaces, pricing file, wheel venv and cargo target dir were staged outside the git tree and deleted. `reserved_usd`
(dangling reservations after the run) was 0.0 for every run. Independent ground truth was recomputed with numpy.

| Test | Result | Cycles | Ground truth | `artifax audit` | Spend (ledger) |
|---|---|---|---|---|---|
| 1 (drive tube, thousands-grouped goal) | First attempt: `INIT_LOCK_TRANSLATION_FAILED` ("200 N*m; 700 kg/m^3 missing"): defect found and fixed (class 3). After the fix: `PARETO_CONVERGED_CERTIFIED`, best mass 1.31240 kg, certified lower bound 1.2993 kg, gap 1.01 % | 3 | grid optimum 1.3133 kg at r_o = 0.03516 m, t = 0.0015 m (certified best is not worse than the grid) | 0 (the aborted lock workspace is not a run) | $0.0164 + $0.0288 |
| 2 (MEMS micro-cantilever) | `STALLED_CIRCUIT_BREAKER` in all 4 attempts. Not certified. | 6 each | not reached | 0 (t2d) | $0.0830 + $0.1165 + $0.0440 + $0.0458 |
| 3 (`k_1/(k_1-k_2)` reactor) | `PARETO_CONVERGED_CERTIFIED`, best tau = 1.0059 s, 100 % of 108 feasible probes covered, no false `0x17` | 4 | grid optimum tau = 1.006 s at s = 2.0 | 0 | $0.0419 |
| 4 (web planner -> live run -> SSE reconnect) | Planner closed a draft (0 draft errors on the patched code); run ended `DEFINITIVE_INFEASIBILITY_CERTIFIED` (sound `0x17` Z3 MUS certificate, `G_total >= 0.5` vs a drafted fin-area law `2*H*t*N`); `TECH_SPEC.md` grounding ok | 8 | n/a (the model's own law, not the physics, makes the draft infeasible) | 0 | $0.1038 + planner calls |

Total ledger spend $0.4803; planner calls (tracked in the planner usage file) about $0.06; total well under the $0.75 cap.

Live findings and what was done:

* Test 1: grouped thousands read as fragments -> fixed in every goal-number scan, regression test added.
* Test 2: root cause is the frozen-core divisor floor above. The Layer-4 hint made the verifier-side rewrite work (cycle 3 of
  attempt b reached `VERIFIED_DISCOVERY` on the scaled-unit stress law) but the scaled-unit components then failed the L3
  gate with an exact power-of-ten mismatch (0.00123908 vs 1.23908e6; 1.35877 vs 1.35877e6), which is a genuine unit
  conversion error by the model and was correctly rejected. `unit_prefix_hint` now says so. Not resolved in this change;
  needs the frozen-core floor to become scale-relative.
* Test 4, first planner draft: `R_th = (T_base - T_amb)/Q = 3 K/W` against `R_th <= 0.45` (a constant on the whole box); the
  second draft left `T_base` undefined. Both were rejected correctly; the repair loop regressed between rounds. Fixed:
  monotonic best-draft repair (3 rounds), evaluated numbers in `INFEASIBLE_AS_DRAFTED`, and the stray `0.9 1.`.
* Test 4 stream: 141 frames on full replay, 0 duplicate `(cycle, text)` log lines, 0 raw enum/HTML/prefix glitches; a resume
  with `Last-Event-ID` returned the exact remaining tail with 0 duplicates.
* The planner draft that finally ran was self-consistent in form but physically wrong (fin conductance law omits fin
  length), so the certified verdict is infeasibility, not an optimum. That is a model-quality limit, not a soundness issue.
