# Live Functional Verification & Architectural Gap Audit (v1, DeepSeek API)

## 1. Executive Summary

This audit records the first live LLM verification campaign (`L0` -> `L4`) executed against the live DeepSeek API (`deepseek-v4-pro` reasoning tier, `deepseek-flash` fast translation tier; conservative peak pricing `$1.32/$3.96` and `$0.30/$1.20` per 1M input/output tokens) in default `STANDARD` physics mode.

- **Hard session spend ceiling:** `$1.50` USD.
- **Total cumulative live spend (all final `L1`–`L4` runs + diagnostic fix iterations):** `$0.842` USD (`$0.4926` across the four final `L1`–`L4` runs).
- **Cryptographic & billing integrity:** `artifax audit` passed 9/9 checks (exit `0`) on every live workspace (`L1`, `L2`, `L3`, `L4`), with exact parity between `.artifax/billing_ledger.jsonl` and SQLite `budget_reservations`, valid BLAKE3 chains, valid TaskSpec `0x10` / SystemModelIR `0x11` / ConsistencyAudit `0x14` / RunManifest `0x16` seals, and valid Vault Manifest v2 digests.
- **End-to-end Rust compilation & polyglot export:** Verified live in `L2` (two Falsum-certified components `wall_p_tot_v1` and `wall_d_tot_v1` committed through Levels 1–4 + 32-point differential parity, native `artifax simulate` returning `CertifiedInDomain`, `artifax resume` continuing from SQLite WAL checkpoint, and standalone `rust` + `python` exports verified).
- **Infeasibility soundness:** Verified live in `L3` with zero false certification (never emitted `GOAL_ACHIEVED_CERTIFIED` or `PARETO_CONVERGED_CERTIFIED` for the Carnot-violating `eta >= 0.80` vs `0.50` goal).

---

## 2. Live Verification Results (`L1`–`L4`)

All runs used `--provider deepseek` resolving `deepseek-v4-pro` (Call 1 reasoning + Falsum NL stages) and `deepseek-flash` (Call 2 JSON translation), with `--cargo-target-dir` outside the git tree and temporary workspaces deleted before commit.

| Tier | Models (Reasoning / Fast) | Exit Code | Terminal Verdict | Cycles | Vault Runs / Snapshots / Diff Parity | `artifax audit` | Input Tokens | Output Tokens | Reconciled USD |
|---|---|---:|---|---:|---|---:|---:|---:|---:|
| `L1` Heat Sink Smoke | `deepseek-v4-pro` / `deepseek-flash` | `3` | `BUDGET_EXHAUSTED_CHECKPOINTED` (cycles cap) | 2 | 1 Vault v2 receipt / 0 snapshots (Mode A caught dimensional mismatch fail-closed) | `0` (9/9 pass) | 24,903 | 9,147 | `$0.056510` |
| `L2` Cryo Wall (Run 1 + Resume) | `deepseek-v4-pro` / `deepseek-flash` | `4` | `STALLED_CIRCUIT_BREAKER` (after 2 committed components) | 5 (2 + 3 resumed) | 3 Vault v2 receipts / 2 snapshots (`wall_p_tot_v1`, `wall_d_tot_v1`) / 32-pt parity PASS | `0` (9/9 pass) | 45,024 | 16,795 | `$0.092251` |
| `L3` Carnot Infeasibility | `deepseek-v4-pro` / `deepseek-flash` | `3` | `BUDGET_EXHAUSTED_CHECKPOINTED` (zero false cert) | 1 | 1 Vault v2 receipt / 0 snapshots (fail-closed) | `0` (9/9 pass) | 43,638 | 8,286 | `$0.084512` |
| `L4` Supersonic Ramjet Probe | `deepseek-v4-pro` / `deepseek-flash` | `4` | `STALLED_CIRCUIT_BREAKER` (5 no-progress cycles) | 5 | 5 Vault v2 receipts / 0 snapshots (zero duplicate loops) | `0` (9/9 pass) | 114,310 | 34,562 | `$0.259326` |
| **Final `L1`–`L4` Subtotal** | | | | **13** | **10 Vault v2 / 2 Rust snapshots** | **4/4 exit `0`** | **227,875** | **68,790** | **`$0.492599`** |

*Session total including intermediate diagnostic `L1`/`L3` runs during bug isolation: `$0.842` USD (within the `$1.50` ceiling).*

### Additional Live CLI Checks Verified (`L2`)
- `artifax status --workspace <DIR> --json`: returned clean structured JSON telemetry before and after resume.
- `artifax resume --max-cost-usd 0.25 --max-cycles 5`: cleanly reopened `BUDGET_EXHAUSTED_CHECKPOINTED` from SQLite WAL at Cycle 2, preserved billing history, and committed Cycles 3 and 4.
- `artifax simulate --params d1=0.045,d2=0.04`: executed compiled Rust simulator natively with `status: "CertifiedInDomain"`.
- `artifax export-sim --lang rust` and `--lang python`: emitted standalone vendored Rust crate and standalone Python oracle; `python run_oracle.py` executed probe cleanly (`rc=0`, `CertifiedInDomain`).

---

## 3. Universal Bugs Found, Fixed & Locked by Offline Regression Tests

All fixes preserve `tests/test_frozen_core.py` (64/64 unchanged), `tests/test_import_dag.py` (23/23), and the Two-Stage Outer LLM architecture. Permanent zero-token regression tests live in `tests/artifax/test_live_qa_regressions.py`.

1. **DeepSeek outer-client routing & `TypeError` on Call 2 (`L0`)**
   - **Root cause:** `OuterLLMAgent._client()` always instantiated `ChatLLMClient` instead of `DeepSeekChatClient`, causing `call_structured_llm()` to pass DeepSeek-only kwargs (`thinking=`, `json_object=`) to `ChatLLMClient.generate()` (`TypeError`) and bypassing streaming SSE / idle timeout / `thinking=False` handling. Additionally, `deepseek-v4-pro` defaulted to `thinking=auto` on Call 1, burning 4,096–5,412 hidden reasoning tokens per call.
   - **Fix:** Routed live DeepSeek calls in `artifax_agent/control/llm_agent.py` through `DeepSeekChatClient` with `thinking=False` on Call 1 and explicit `llm_call_context` phases; guarded DeepSeek kwargs in `hypo_verify/llm/structured.py` via `_supports_deepseek_kwargs()` and flattened `extra_body` for plain `ChatLLMClient`.
   - **Tests:** `test_outer_agent_routes_live_deepseek_to_deepseek_client_with_thinking_disabled`, `test_call_structured_llm_deepseek_with_chat_client_does_not_raise_typeerror`.

2. **Embedded Falsum Mode A missing env API-key fallback (`L1`)**
   - **Root cause:** `resolve_tier_config()` left `tiers.api_key = None` when credentials came from environment variables, and `hypo_verify/api/embedded.py:run_discovery_nl()` raised `ValueError("Mode A needs an nl_caller or a provider and api_key")` instead of falling back to `PROVIDER_KEY_ENVS` / `API_KEY`.
   - **Fix:** Added standard env-key resolution in `hypo_verify/api/embedded.py:run_discovery_nl()`.
   - **Test:** `test_embedded_run_discovery_nl_resolves_api_key_from_env`.

3. **`artifax resume` budget overrides & checkpoint reopening + CLI ergonomics (`L0`/`L2`)**
   - **Root cause:** `artifax resume` did not accept budget override flags (`--max-cost-usd`, `--max-cycles`, etc.) and immediately returned `BUDGET_EXHAUSTED_CHECKPOINTED` because `ArtifaxFSM.run()` short-circuits on `TERMINAL_STATES`. `artifax status` rejected `--json`, `artifax simulate` did not accept `--params` or comma-separated pairs, and `INIT_LOCK` did not validate `draft_to_task_spec` inside Call 2's retry loop.
   - **Fix:** Updated `artifax_agent/cli.py` (`_merge_resume_limits`, `cmd_resume`, `_budget_flags`, `--json`, `--params`, `_validate_draft`, and clean `TranslationFailed` handling) and `artifax_agent/control/llm_agent.py` (`init_lock(..., validate=...)`).
   - **Test:** `test_cli_resume_parser_and_status_json_and_simulate_params`.

4. **Over-tight prose `max_length` & schema mismatch between draft and locked `TaskSpec` (`L1`)**
   - **Root cause:** 400-character caps on `engineering_rationale` / `physical_regime` caused avoidable Call-2 translation failures on valid prose summaries.
   - **Fix:** Synced prose limits to 1,200 chars (`description` to 400 chars) across `artifax_agent/schemas/llm_io.py` and `artifax_agent/schemas/task_spec.py`.
   - **Test:** `test_task_spec_and_proposal_accept_long_prose_rationale_and_regime`.

5. **Unvalidated `MODE_B_STRUCTURED` payloads & premature `CERTIFY_PHYSICAL_UPPER_BOUND` intent (`L1`)**
   - **Root cause:** `ArtifaxFSM._validate_proposal()` allowed `MODE_B_STRUCTURED` with arbitrary dicts lacking `schema_version: "invar.form.*.v1"` (crashing `run_structured_fastpath`) and allowed `CERTIFY_PHYSICAL_UPPER_BOUND` when no `B5` bottleneck existed (wasting Cycle 1 as `UPPER_BOUND_NOT_COMPOSABLE`).
   - **Fix:** Enforced both invariants in `artifax_agent/control/fsm.py:_validate_proposal()`.
   - **Test:** `test_validate_proposal_rejects_bad_mode_b_and_premature_upper_bound`.

6. **Inflated non-thinking NL stage `max_tokens` reservations & tight `max_tokens_per_falsum_run` (`L1`/`L3`)**
   - **Root cause:** Non-thinking Falsum stages (`nl_stage1`, `nl_stage2_core*`) reserved `8,192` output tokens per call despite actual outputs of 600–2,100 tokens, causing pre-flight budget denials with half the USD budget still unused; default `max_tokens_per_falsum_run=25,000` aborted full `IntentCore` fallback + Best-of-N draws.
   - **Fix:** Right-sized non-thinking defaults in `hypo_verify/llm/nl_routing.py` (`3072` / `4096`) and raised `BudgetLimits` defaults in `artifax_agent/schemas/budget.py` (`max_tokens_per_falsum_run=45_000`, `max_tokens_per_cycle=60_000`).
   - **Test:** `test_nl_routing_non_thinking_max_tokens_and_budget_defaults`.

7. **Direct `$DESIGN_VAR` -> `$OBJECTIVE` / `$CONSTRAINT` wiring & physics-first bottleneck ordering (`L1`)**
   - **Root cause:** `_metric_sources()` only searched component outputs, never `$DESIGN_VAR`. Objectives directly on a design variable (e.g., `Minimize A`) forced the agent to propose a tautology `surface_area = surface_area_raw`, which Falsum's frozen Gate 8 rightly rejected as `TRIVIAL_DEDUCIBLE_WITHOUT_MODEL`.
   - **Fix:** Enabled `$DESIGN_VAR` metric wiring across `artifax_agent/composition/system_ir.py`, `artifax_agent/control/bottleneck.py` (prioritizing physics metrics at 100.0 over bare DV metrics at 99.0), `artifax_agent/consistency/gate_l2_domain.py`, `crates/artifax_sim_runtime/src/system.rs`, and `artifax_agent/sim/oracle_runtime.py`.
   - **Test:** `test_direct_design_var_objective_wires_and_evaluates_in_oracle_and_ir`.

8. **Canonical port-name matching (`d_2 <-> d2`), unique-`Q^7` `B1` metric binding & inconclusive feedback loop (`L2`)**
   - **Root cause:** `extend_wiring()` required exact port names so `d_2` fell through to LLM wiring (which misbound `$DESIGN_VAR.d1 -> d_2`); `wall_d_tot_v1.d_sum` stayed unwired to `$CONSTRAINT.total_thickness_limit` (`d_tot`); and `INCONCLUSIVE_UNVERIFIED` reasons were not fed into the next cycle's brief (causing immediate duplicate proposals).
   - **Fix:** Added secondary deterministic canonical-name + exact-`Q^7` matching in `artifax_agent/composition/system_ir.py`, unique-`Q^7` `B1` metric binding and rolling `recent_inconclusive` context (`env.reason_code`) in `artifax_agent/control/fsm.py`.
   - **Tests:** `test_canonical_name_wiring_binds_d_2_to_d2_without_ambiguity`, `test_fsm_records_inconclusive_reason_code_into_next_cycle_context`.

---

## 4. Architectural Design Gaps (Not Hacked Around; Deferred to Next Milestone)

1. **Frozen `fidelity.py` comma-formatted numeric literal parsing (`hypo_verify/nl/fidelity.py`, checksum-locked)**
   - **Live evidence (`L3`):** When the outer LLM wrote `"1,000 to 10,000 watts"` in prose, Falsum's frozen numeric-literal extractor split `10,000` into `10` and `000` and failed compilation with `E_NUMERIC_LITERAL_LOST@root:10` even though `10000` was present in the blueprint.
   - **Recommendation:** In a future trust-core version bump (with regenerated frozen manifest), teach `fidelity.py` to normalize thousands-separated integers (`10,000` -> `10000`) before literal matching.

2. **Pre-closure global infeasibility certification (`artifax_agent/control/fsm.py:660-664`, `artifax_agent/consistency/infeasibility.py`)**
   - **Live evidence (`L3`):** The Carnot impossibility (`eta >= 0.80` vs `eta <= 1 - T_C / T_H = 0.50`) is algebraically unsatisfiable at Cycle 0, yet `ArtifaxFSM._evaluate()` only invokes Z3 `prove_infeasibility(ir, task)` after full `TaskSpec` closure (`closure == True` and `not front`). Until every objective/constraint is wired to a certified component, `L3` halts fail-closed on budget/stall rather than emitting `DEFINITIVE_INFEASIBILITY_CERTIFIED` (exit `2`, tag `0x17`).
   - **Recommendation:** Add an early partial-closure / TaskSpec-level Z3 feasibility check (plus a dedicated `TEST_GLOBAL_INFEASIBILITY` Mode B path that does not require full objective closure first).

3. **Scalar-only `SystemConstraintSpec.threshold` & Mode A friction on implicit/fractional-exponent physics (`artifax_agent/schemas/task_spec.py:31-40`, `L1`/`L4`)**
   - **Live evidence (`L1`, `L4`):** `SystemConstraintSpec` only permits a constant scalar `threshold: float` (cannot natively express design-variable-dependent inequalities like `pi_d(M_0) >= 1 - 0.075*(M_0 - 1)^1.35` without manual residual reformulation). Likewise, Mode A's NL compiler had low first-pass yield on implicit quartic balances (`L1`) and fractional-exponent shock-recovery laws (`L4`), spending most cycles on `PLANNING_VALIDATION_FAILED` / `COMPUTED_NO_CLAIM`.
   - **Recommendation:** Support symbolic RHS constraint expressions in `SystemConstraintSpec` v2, and add a structured Mode B `TargetForm` synthesis helper (with explicit `invar.form.*.v1` schema projection) so the outer agent can invoke zero-token Mode B directly for well-posed algebraic and implicit-balance laws.
