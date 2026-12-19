# artifax-agent

A closed-loop, crash-resumable, budget-governed autonomous engineering-design and simulator-synthesis agent. It
proposes physical laws, has every law certified (or refuted) by an embedded, frozen copy of the Falsum epistemic core,
composes certified components into a typed system model, compiles that model into a precompiled Rust simulator,
optimizes it, and stops only on a sealed, auditable verdict.

Status: `OPERATIONAL` (v1.6). The v1.6 release certification ran on a fresh non-editable release wheel installed outside the source tree, on DeepSeek (`deepseek-v4-pro` / `deepseek-flash`), through the CLI and the Web Workspace (`artifax serve --runner process` + Playwright), for a total of 0.7028 USD against a 1.20 USD cap. Every certified run matched independent ground truth (0 false certifications), the aggregate `PROPOSAL_UNTRANSLATABLE` rate was 6.6 %, and `hypo_verify/` was not edited in v1.6 (the diff against `origin/main` is limited to the three files the repository owner authorized in v1.5). See `docs/audit/final_operational_audit_v1_6.md` for the verdict, the live results and the remaining issues (earlier: `final_operational_audit_v1_5.md`, `operational_status_audit_v3.md`, `operational_status_audit_v2.md`, `operational_status_audit_v1.md`, `live_qa_v1_1_report.md`, `live_qa_v1_report.md`).

## Design principles

- The language model never writes simulator code, never edits `PROGRESS_LOG.md` or `DESIGN_DOSSIER.md`, and never
  bypasses the budget governor. It only proposes hypotheses, reconciles contradictions, assesses feasibility, and
  (when deterministic wiring is ambiguous) maps ports.
- Every physical law enters the system model only through a Falsum Vault bundle whose BLAKE3 manifest verifies.
  Falsified claims become negative evidence in a sealed refutation ledger, never components.
- Every state transition is persisted to SQLite (WAL, `synchronous=FULL`) before the next begins, so `artifax resume`
  continues from the exact committed state after a crash.
- Every outbound LLM call reserves its worst-case cost before a socket opens and reconciles afterwards; a reservation
  orphaned by a crash is charged in full on resume.
- The embedded Falsum core (`hypo_verify/_native/src`, `runtime/`, `verification/`, `compiler/`, the eight epistemic
  gates, Claim Lock 0x07 and Vault Manifest v2) is frozen and checksum-locked by `tests/test_frozen_core.py`.

## Closed loop

```
                 goal prose
                     |
                     v
   INIT_LOCK  [Pro: NL reasoning] -> [Flash: JSON translation] -> TaskSpec sealed 0x10
                     |
                     v
 +--> DIAGNOSE_SIM_BOTTLENECK  (5 priority tiers: missing law, domain escape, empty feasible set,
 |          |                   fidelity upgrade, physical ceiling)
 |          v
 |   PROPOSE_HYPOTHESIS   StatelessCycleBrief (<= 6,000 tokens, Block A pinned verbatim)
 |          |             Call 1  reasoning tier: free-form Markdown prose, no JSON mode, no schema
 |          |             Call 2  fast tier: ReasoningArtifact + ID inventory + one Pydantic v2 schema
 |          v                     -> Falsum 4-tier JSON decoding ladder
 |   DEDUP_AND_REFUTATION_FILTER  (structural fingerprints, certified counterexample boxes)
 |          |
 |          v
 |   RUN_FALSUM  embedded Falsum, 8 epistemic gates, Mode A (NL) / Mode B (structured fast path)
 |          |
 |    +-----+---------------------------+
 |    | falsified                       | verified
 |    v                                 v
 |  REFUTATION LEDGER 0x15        VAULT ADMISSION (BLAKE3 Manifest v2) -> CertifiedComponent 0x12/0x13
 |    |                                 |
 |    |                                 v
 |    |                     PROPOSE_WIRING  exact port name + Q^7 SI match, LLM only if ambiguous
 |    |                                 |
 |    |                                 v
 |    |                     SystemModelIR 0x11: Tarjan SCC + Kahn BLT layering + feedback tearing
 |    |                                 |
 |    |                                 v
 |    |                     4-LEVEL CONSISTENCY GATE 0x14
 |    |                       L1 static ports / exact unit algebra / constant drift / single driver
 |    |                       L2 interval reachable sets + Z3 QF_NRA overlap
 |    |                       L3 64-probe cross-model discrepancy, monotonicity, conservation laws
 |    |                          (contradiction -> RECONCILE_CONTRADICTION, two-stage LLM)
 |    |                       L4 strong replaceability: fidelity, port subsumption, SCC receptiveness,
 |    |                          bias shifts
 |    |                                 |
 |    |                                 v
 |    |                     COMPILE_AND_OPTIMIZE_SIM  emitted Rust on the precompiled runtime
 |    |                       (Deuflhard Newton + Anderson SCC solver, RK4 / DOPRI5 / ROS2, NSGA-II,
 |    |                        32-point differential check against an independent Python oracle)
 |    v                                 v
 +-- EVALUATE_TERMINATION <-------------+        all calls metered by the atomic BudgetGovernor
            |
            v
   absorbing verdict -> DESIGN_DOSSIER.md, PROGRESS_LOG.md, run_manifest.json 0x16
```

Absorbing verdicts: `GOAL_ACHIEVED_CERTIFIED`, `PARETO_CONVERGED_CERTIFIED` (certified bound closes the optimality gap
or the hypervolume plateaus), `DEFINITIVE_INFEASIBILITY_CERTIFIED` (Z3 MUS or interval branch-and-bound certificate,
tag 0x17), `BUDGET_EXHAUSTED_CHECKPOINTED`, `STALLED_CIRCUIT_BREAKER`, `FATAL_INTEGRITY_HALT`, `FATAL_TOOLCHAIN_HALT`.

### SCC block strategies

| Block topology | Strategy | Failure (fail closed) |
|---|---|---|
| Acyclic, single algebraic component | `SEQUENTIAL_EVAL` | `NonFiniteNumeric` |
| Coupled algebraic cycle or implicit residual | `DEUFLHARD_NEWTON_ANDERSON` (40 Newton iterations, residual 1e-12, damping floor 2^-10, condition cap 1e10; Anderson depth 5, 80 iterations, beta 0.5) | `SccSolverDiverged` |
| ODE inside an SCC | `COUPLED_ODE_DAE` (semi-explicit index-1 DAE, algebraic closure at every stage) | `UNSUPPORTED_HIGH_INDEX_DAE` |

### Sealing domain tags

| Tag | Artifact |
|---|---|
| 0x07 | Falsum Claim Lock (frozen core) |
| 0x10 | TaskSpec lock |
| 0x11 | SystemModelIR snapshot |
| 0x12 / 0x13 | Component interface / body |
| 0x14 | Consistency audit report |
| 0x15 | Refutation ledger entry |
| 0x16 | Run checkpoint manifest |
| 0x17 | Infeasibility certificate |

## Command line

| Command | Purpose |
|---|---|
| `artifax run --goal TEXT` (or `--goal-file`, `--task-spec`) | Lock the goal and run the loop to an absorbing verdict |
| `artifax resume` | Verify the ledger chain, manifest and dossier, charge orphaned reservations, continue |
| `artifax status` | Read-only JSON status; safe while a run is active |
| `artifax simulate [--point NAME=VALUE ...] [--optimize]` | Probe or optimize the active certified simulator |
| `artifax export-sim --lang rust\|python\|cpp20 --out DIR` | Standalone simulator source (Rust crate with vendored runtime, Python oracle, C++20) |
| `artifax audit` | Recompute every seal, hash chain and Vault bundle digest |
| `artifax spec [--force] [--max-cost-usd 0.05]` | Generate or refresh the grounded Flash-synthesized `TECH_SPEC.md` on any existing workspace (JSON summary on stdout) |
| `artifax serve --projects-dir DIR` | Launch the local zero-bundler Artifax Web Workspace (requires `[web]` extra) |

All commands take `--workspace DIR` (default: current directory). Standard output carries one JSON document; progress
goes to standard error.

| Exit code | Meaning |
|---|---|
| 0 | Certified success (`GOAL_ACHIEVED_CERTIFIED`, `PARETO_CONVERGED_CERTIFIED`), or a read-only command succeeded |
| 2 | Definitive infeasibility certified |
| 3 | Budget exhausted, state checkpointed |
| 4 | Stalled circuit breaker |
| 5 | CLI or configuration error (including unknown model pricing, fail closed) |
| 6 | Integrity or tamper error |
| 7 | Sandbox or toolchain error |

### Technology Specification (`TECH_SPEC.md`)

`DESIGN_DOSSIER.md` and `PROGRESS_LOG.md` remain deterministic, zero-LLM records sealed under `0x16`. Alongside them,
`artifax run` and `artifax resume` write an optional, human-readable **Technology Specification** (`TECH_SPEC.md`) once a
run reaches a terminal verdict. It explains the technology that was designed: operating principle, recommended baseline
parameters with SI units and bound status, binding constraints and margins, the governing equations (KaTeX-safe
`$...$` / `$$...$$`), why the optimum landed where it did, the certified operating envelope and modeling
limitations, verification provenance, and non-certified next-iteration suggestions. The framing adapts to the verdict:
certified design, certified infeasibility (0x17 core and the relaxations needed), or a clearly bannered
Preliminary / Unverified Partial Specification for checkpointed runs.

- **Zero-token evidence packet.** A bounded (about 2,000 to 4,500 tokens) packet is built deterministically from sealed
  state: locked `TaskSpec`, certified components and their domain boxes, Pareto representatives, the recommended baseline
  (single optimum or knee point), active-bound classification (`AT_LOWER_BOUND` / `AT_UPPER_BOUND` / `INTERIOR`),
  constraint margins with a `BINDING` flag, second-order finite-difference elasticities and constraint gradients from the
  already-compiled simulator (Python-oracle fallback), optimality bounds, infeasibility cores, supersession lineage,
  refuted dead ends, and length-capped reasoning excerpts tagged `NON_AUTHORITATIVE_DESIGN_RATIONALE`.
- **One metered FAST-tier (Flash) call.** The prose is authored from that packet only and metered through
  `BudgetGovernor` (reserve and reconcile). A deterministic gate then checks verdict and scope fidelity (an infeasible or
  partial run may not claim success; an SHBT run must carry `CONDITIONAL_SHBT_MODEL` framing), sealed numeric anchors and
  contradicted objective rows, raw HTML and external URLs, and leaks (keys, `.env` fragments, host paths). A failed gate
  triggers at most one repair call, then a deterministic structured summary (`source: deterministic_fallback`).
- **Provenance, never authority.** The file starts with a machine-written header naming the `0x10` / `0x11` / `0x16`
  prefixes and stating that `DESIGN_DOSSIER.md` is the authoritative cryptographic record. A sidecar
  `.artifax/tech_spec_meta.json` (`artifax.tech_spec_meta.v1`) records the model, source, grounding result, anchor coverage,
  tokens, cost and the file hash. Adding, regenerating, editing or deleting either file never affects `0x16` or
  `artifax audit`; a spec written for an earlier manifest (for example after a resume) is reported as `stale`.
- **Non-blocking.** Auto-generation never changes the run verdict or exit code. It is skipped, with a one-line note, when
  the remaining run budget cannot cover the worst-case reservation, when no provider or pricing is configured, or on a
  provider error. `--no-tech-spec` on `artifax run` / `artifax resume` disables it entirely. `artifax spec` charges its
  own incremental allowance (`--max-cost-usd`, default 0.05) to the run ledger and writes the deterministic summary when
  no provider is configured.

Budget flags for `run`: `--max-cost-usd`, `--max-cycles`, `--max-wall-clock-s`, `--max-input-tokens`,
`--max-output-tokens`, `--max-tokens-per-cycle`.

## Configuration

Model slugs are never hard-coded. Tiers resolve as CLI flag, then the artifax variable, then Falsum's own resolution.

| Setting | CLI flag | Environment |
|---|---|---|
| Provider | `--provider` | `ARTIFAX_LLM_PROVIDER`, then `HYPO_LLM_PROVIDER` |
| Reasoning tier (Call 1) | `--reasoning-model` | `ARTIFAX_LLM_TIER_REASONING`, then `HYPO_LLM_TIER_REASONING` |
| Fast tier (Call 2, wiring) | `--fast-model` | `ARTIFAX_LLM_TIER_FAST`, then `HYPO_LLM_TIER_FAST` |
| Pricing table | `--pricing FILE` | `ARTIFAX_PRICING_FILE` |
| Shared Cargo target | `--cargo-target-dir` | `ARTIFAX_CARGO_TARGET_DIR` |
| Simulator runtime crate | none | `ARTIFAX_SIM_RUNTIME_DIR` (else `<repo>/crates/artifax_sim_runtime`, else the copy bundled in the wheel) |

A wheel install bundles the simulator runtime crate (`<site-packages>/crates/artifax_sim_runtime`); it is staged once under
the shared Cargo target directory before building, so Cargo never writes into a read-only site-packages.

The pricing file maps model ids to `{"input_usd_per_1m": ..., "output_usd_per_1m": ...}`. A tier model without a
price fails closed (exit 5). The provider API key is read from the provider's usual environment variable and is never
logged or written to the workspace.

Workspace layout written by a run:

```
PROGRESS_LOG.md               append-only, fsync per cycle
DESIGN_DOSSIER.md             7 sections, atomically replaced each cycle
TECH_SPEC.md                  optional Flash-synthesized specification (not part of the seal)
.artifax/tech_spec_meta.json  provenance sidecar for TECH_SPEC.md
.artifax/workspace_state.sqlite
.artifax/billing_ledger.jsonl hash-chained, fsync per record
.artifax/run_manifest.json    tag 0x16
.artifax/events.jsonl
.artifax/cycles/NNNN/reasoning_*.md   Call-1 reasoning artifacts
.artifax/falsum/              embedded Falsum Vault
.artifax/sim_workspace/       emitted simulator crates
```

## Build and test

Requirements: Python 3.11 or newer, a stable Rust toolchain, `maturin`.

```bash
python -m venv .venv && . .venv/bin/activate
```

```bash
pip install maturin && maturin develop --release --extras dev
```

```bash
cargo fetch && cargo test --workspace --release
```

```bash
python -m ruff check hypo_verify artifax_agent tests --select F821,PLW1514
```

```bash
python -m pytest -m "not live" -n 4 -q
```

Synthesized simulators build with `cargo build --offline`, so run `cargo fetch` once before the first campaign.
CI (`.github/workflows/ci.yml`) runs the same gates on Linux, macOS and Windows with `PYTHONUTF8` unset.

## Verification results (measured in the build session)

Linux x86_64, Python 3.13, Rust 1.97, `PYTHONUTF8` unset.

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 95 passed (75 Falsum native, 20 `artifax_sim_runtime`) |
| `maturin develop --release` | built and installed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | clean |
| `pytest -m "not live and not serial" -n 4` / `pytest -m "serial and not live"` | 2214 passed, 1 skipped / 144 passed (v1.6 tree) |
| `tests/test_import_dag.py` + `tests/test_frozen_core.py` (six-layer DAG, zero `exec`/`eval`, frozen core checksums) | 87 passed |
| `tests/artifax/test_two_stage_llm_separation.py` | 4 passed |
| `tests/artifax/test_e2e_ramjet.py` (6-cycle offline ramjet campaign) | 1 passed, `PARETO_CONVERGED_CERTIFIED`, exit 0 |
| `tests/artifax/` (all artifax tests, incl. SHBT, web, v1.2, v1.3) | 384 passed |

Adversarial gates:

| Gate | Test | Result |
|---|---|---|
| ADV-01 budget runaway kill | `adversarial/test_budget_runaway_kill.py`, `test_m5_fsm_budget_runaway.py` | 2 + 2 passed (exit 3, spend at or under the cap) |
| ADV-02 crash billing conservation | `adversarial/test_crash_billing_conservation.py` | 3 passed |
| ADV-03 L3 physics contradiction | `adversarial/test_l3_physics_contradiction.py` | 2 passed |
| ADV-04 domain escape guard | `adversarial/test_domain_escape_guard.py` | 2 passed |
| ADV-05 Vault tamper rejection | `adversarial/test_vault_tamper_rejection.py` | 23 passed (`artifax audit` exit 6) |
| ADV-06 definitive infeasibility | `adversarial/test_definitive_infeasibility.py` | 1 passed (Z3 MUS certificate 0x17, exit 2) |
| ADV-07 differential parity | `adversarial/test_differential_parity.py` | 5 passed |
| ADV-08 feedback replaceability deadlock | `adversarial/test_feedback_replaceability_deadlock.py` | 2 passed |

The offline ramjet campaign (Mach 2.5 to 4.0, JP-7, maximize overall efficiency, T4 <= 2600 K, inlet recovery >= 0.6)
uses a scripted two-tier mock provider, the real embedded Falsum (Mode B) and the real Rust simulator. It certifies an
inlet law, refutes a compact Rayleigh combustor claim (witness phi = 0.675, T4 = 2693.8 K), commits a constant-cp
combustor and the efficiency law, detects a cross-model contradiction above the 2 % tolerance with a variable-cp
combustor, supersedes the constant-cp model through Level 4 (optimistic bias removed: best efficiency 0.6365 to 0.6303), certifies the physical
ceiling eta_o <= 0.63658, and stops with a 0.99 % optimality gap at M0 = 2.5, phi = 0.8. It then checks `resume`,
concurrent `status`, `simulate`, `export-sim` in all three languages, `audit`, and tamper detection (exit 6).

### Live DeepSeek verification (`L1`-`L4`, v1.1, `deepseek-v4-pro` / `deepseek-flash`)

Executed against the live DeepSeek API in default `STANDARD` mode (pricing `$1.32/$3.96` per 1M input/output tokens for `deepseek-v4-pro`, `$0.30/$1.20` for `deepseek-flash`). Every final workspace passed `artifax audit` 9/9 checks (exit `0`) with exact SQLite/JSONL billing ledger parity. Side-by-side v1 and v1.1 results, root causes and caveats: `docs/audit/live_qa_v1_1_report.md` (v1: `docs/audit/live_qa_v1_report.md`).

| Tier | v1 | v1.1 verdict (exit) | Snapshots | Input / Output Tokens | USD |
|---|---|---|---:|---:|---:|
| `L1` Heat Sink | exit 3 | `PARETO_CONVERGED_CERTIFIED` (0) | 1 | 53,035 / 13,230 | `$0.0503` |
| `L2` Cryo Wall (run + resume) | exit 4 | `PARETO_CONVERGED_CERTIFIED` (0) | 1 | 30,265 / 9,703 | `$0.0351` |
| `L3` Carnot Infeasibility | exit 3 | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2), tag `0x17` | 0 | 2,276 / 1,022 | `$0.0040` |
| `L4` Supersonic Ramjet Subset | exit 4 | `PARETO_CONVERGED_CERTIFIED` (0) | 2 | 125,889 / 31,365 | `$0.1184` |

- Final runs subtotal `$0.2078`; total session spend including all exploratory runs `$0.851` (ceiling `$1.20`).
- `L2` also verified `artifax status --json`, `resume`, `simulate` (`CertifiedInDomain`), and `export-sim --lang rust|python` (`P_tot = 737.19 W` at `d_1 = 0.025 m`, `d_2 = 0.06 m`).
- New in v1.1: symbolic right-hand-side constraints (`SystemConstraintSpec.rhs_expr`, Q^7 unit-checked, lowered through Rust, Python oracle, C++20, gates and Z3); two-stage Mode B target-form projection with a zero-token dry-compile preflight; Cycle-0 and partial-closure infeasibility certification (`0x17`, exit `2`); symmetric `MINIMIZE`/`MAXIMIZE` optimality bounds with post-closure convergence; thousands-separated numeric literals (authorised single-file `fidelity.py` fix, anti-gaming test included).
- Offline gates on the v1.1 tree: `cargo test --workspace --release` 94 passed; `pytest -m "not live and not serial"` 1872 passed, 1 skipped; serial lane 144 passed; DAG plus frozen-core 87 passed (only the `fidelity.py` checksum changed).
- Caveats: `L1` closes through an `rhs_expr` constraint and a hypervolume plateau rather than a certified fixed-point component; `L4` converges on a plateau without closing the optimality gap. See the v1.1 report.

### Operational hardening and live verification (v1.2)

v1.2 closes the findings of the first operational audit with universal fixes (no prompt-specific logic) and 65 new offline
regression tests. Measured on the live DeepSeek API (pricing `$1.32/$3.96` and `$0.30/$1.20` per 1M input/output tokens), every
workspace passing `artifax audit` (9/9, or 10/10 with `shbt_pack_0x18`):

| Scenario | Surface | Exit | Result | USD |
|---|---|---:|---|---:|
| `L-A1` microchannel cold plate (planner, `TaskSpecDraft`, run) | Web | [3] | 4 components committed, certified Pareto frontier, 0 alias collisions; `bundle.zip` `200` and restore + `artifax audit` exit `0`; `sim.zip` python and rust agree | `$0.1444` |
| `L-A2` linked revision, pause, resume | Web | [3] | parent constants preserved byte for byte, only the two requested constraints added; 0 pending reservations on pause; parent hash unchanged | `$0.1903` |
| `L-A3d` coupled leading-edge control (integer-dimension form) | CLI | 0 | `GOAL_ACHIEVED_CERTIFIED`, 0 false `0x17` | `$0.0367` |
| `L-A4a` radiator infeasibility | CLI | 2 | `DEFINITIVE_INFEASIBILITY_CERTIFIED` from a certified law | `$0.0110` |
| `L-A5a` SHBT, `S_shunt = 100/1089` | CLI | 0 | locked exactly; component admitted under `CONDITIONAL_SHBT_MODEL`, audit 10/10 | `$0.0348` |
| SHBT law by id (`shbt_kdv_warp_stability_power`) | CLI | 0 | deterministic template instantiation, optimum `6857.5004 W`, audit 10/10 | `$0.0390` |
| `L-A5b` `AUTO_FRONTIER`, lock-only contradiction | CLI | 2 | `TASKSPEC_LOCK_CONTRADICTION`, no vacuous escalation | `$0.0040` |

- Total live spend including every diagnostic run: `$1.003` against the `$1.50` ceiling. Across 60 live cycles, 30% ended
  `PROPOSAL_UNTRANSLATABLE` (v1 audit: 71%) and 38% committed a component (v1 audit: 14%).
- Offline gates on the v1.2 tree: `cargo test --workspace --release` 94 passed; `pytest -m "not live and not serial" -n 4`
  1977 passed, 1 skipped; serial lane 144 passed; DAG plus frozen-core 87 passed; web suite 40 passed; `hypo_verify/` and
  `tests/frozen_core_manifest.json` unchanged.
- New in v1.2: licensed pinned parameters and a feasibility-witness backstop before any `0x17`; workspace-relative paths in all
  durable state; a deterministic `TaskSpecDelta` merge for linked revisions; exact numeric-literal and case-collision gates at
  lock time; rejection memory in the cycle brief; truncation detection with one continuation; a working Mode A fallback; a
  separate budget for untranslatable cycles; per-cycle token caps fail the cycle, not the run; first-class instantiation of sealed
  SHBT pack laws by id; structured JSON errors and exit `5` on lock failure.
- Open gaps (see the v2 audit, section 5): objective and constraint definitions are not machine-locked, so a certified component
  is proved true as stated but not proved to be the formula the goal named; fractional SI exponents fail with a guided error; the
  implicit-balance (Newton) path is proven offline only.

### Operational graduation and live verification (v1.3)

v1.3 closes all remaining Section 5 architectural gaps from `operational_status_audit_v2.md` with universal fixes, zero edits to
the frozen epistemic core (`hypo_verify/**` and `tests/frozen_core_manifest.json` unchanged), and 12 new offline regression tests.
Verified live on the DeepSeek API (`deepseek-v4-pro` / `deepseek-flash`; pricing `$1.32/$3.96` and `$0.30/$1.20` per 1M input/output
tokens), with every final workspace passing `artifax audit` 9/9 checks (exit `0`):

| Scenario | Surface | Exit | Verdict | Key proof | USD |
|---|---|---:|---|---|---:|
| `V1` (`L-A3d` `M^2 * R_n`) | CLI | 0 | `GOAL_ACHIEVED_CERTIFIED` | `definition_expr="M^2 * R_n"` locked in `0x10`; zero-LLM `DIRECT_DEFINITION_BINDING`; exact optimum `0.25 m` | `$0.0163` |
| `V2` (radiative-conductive wall) | CLI | 0 | `GOAL_ACHIEVED_CERTIFIED` | `governing_equations` locked; `IMPLICIT_RESIDUAL` -> Rust `DEUFLHARD_NEWTON_ANDERSON`; 32/32 parity (`0.00e+00`); exact `T_wall = 524.091 K` | `$0.0287` |
| `V3` (`L-A3d` raw Sutton-Graves) | CLI | 0 | `GOAL_ACHIEVED_CERTIFIED` | Raw `k_sg = 1.7415e-4 kg^(1/2)/m` locked as rational `Q^7` `[[1,2],-1,0,0,0,0,0]`; exact `741,405.62 W/m^2` | `$0.0074` |
| `V4a` (`L-A1` cold plate) | Web (`--runner process`) | 0 | `PARETO_CONVERGED_CERTIFIED` | Both `definition_expr`s locked; Mode A cap fired cleanly (`FALSUM_CYCLE_TOKEN_CAP`); Playwright 13 live `.katex` spans (0 console/CSP/external errors); `bundle.zip` `200` + 9/9 restore audit; certified `sim.zip` `200` + standalone probe | `$0.1767` |
| `V4b` (`L-A2` `@project:L-A1` `Iterate`) | Web (`--runner process`) | 0 | `PARETO_CONVERGED_CERTIFIED` | Exact 2-constraint delta (`355 K`, `25000 Pa`); 4/4 zero-LLM `PARENT_COMPONENT_RECERTIFICATION`; 0% `PROPOSAL_UNTRANSLATABLE`; parent hash unchanged | `$0.0491` |

- Total live campaign spend including 3 Flash Planner calls (`$0.0089`) and pre-fix diagnostic runs (`$0.0409`): **`$0.3281`**
  against the `$1.25` cap. Across 21 final live cycles, `67%` (14/21) committed a component and only `9.5%` (2/21) ended
  `PROPOSAL_UNTRANSLATABLE` (down from 71% in v1 and 30-39% in v1.2). All 5 final scenarios reached `*_CERTIFIED` (exit `0`).
- Offline gates on the v1.3 tree (`PYTHONUTF8` unset): `cargo test --workspace --release` 94 passed; `ruff check --select F821,PLW1514`
  clean; `pytest -m "not live and not serial" -n 4` 1989 passed, 1 skipped; `pytest -m "serial and not live" -n 0` 144 passed;
  `tests/test_import_dag.py` + `tests/test_frozen_core.py` + `tests/artifax/web/` 127 passed; `hypo_verify/` and
  `tests/frozen_core_manifest.json` unchanged.
- New in v1.3: machine-locked `ObjectiveSpec.definition_expr`, `SystemConstraintSpec.definition_expr`, and `TaskSpec.governing_equations`
  (omitted from canonical JCS when unset for 100% historical `0x10`/`0x11` digest compatibility) with fail-closed Level 3 enforcement
  (`L3_METRIC_DEFINITION_MISMATCH`, `L3_GOVERNING_EQUATION_MISMATCH`) and zero-LLM `DIRECT_DEFINITION_BINDING`; exact rational `Q^7`
  SI exponents end-to-end (Case A, zero frozen-core edits); zero-LLM `PARENT_COMPONENT_RECERTIFICATION` on Linked Revisions (preserving
  Invariant I6 and parent immutability); per-invocation Mode A fallback token cap (`MODE_A_FALLBACK_MAX_TOKENS = 22_000`); calibrated
  planner `budget_fit` estimates (`P2-3`); and inline KaTeX math rendering in `DESIGN_DOSSIER.md` (`P2-11`). See
  `docs/audit/operational_status_audit_v3.md`.

### Release certification (v1.5 and v1.6)

v1.5 added the certified-coverage gate (`artifax_agent/sim/coverage.py`, `L2_CERTIFIED_COVERAGE_CONTRACTION`: a run cannot converge while
the certified region covers less of the constraint-feasible designs than the box allows), scale-invariant identifiability (a relative
sensitivity floor, so laws at `1e-13 m` or `1e-26 J` certify), a boundary-seeded multi-objective optimizer (Pareto hypervolume at or above
99 % of brute force), and a deterministic zero-LLM implicit-balance binding (`control/implicit_binding.py`). v1.6 closes the remaining items:

- **Lock completeness (`TASK_UNDEFINED_SYMBOL`, `TASK_SYMBOL_TOO_LONG`).** `INIT_LOCK` rejects a lock that leaves a symbol undefined in a
  governing equation or a `definition_expr`, and a constant or variable name longer than the verifier envelope accepts (32 characters), so
  the second LLM call repairs it before the lock is sealed.
- **Binding-aware bound fidelity.** A goal that states `L in [1.0, 3.0] m` (also `\in`, `between ... and ...`, `1.0 <= L <= 3.0`, unit
  suffixes, SI conversion) cannot be locked as `[0.6, 2.8]` just because 1.0 and 3.0 appear elsewhere.
- **Deterministic definition and implicit-balance binding.** Chained definitions (`R = E_batt / P_tot * v` over three locked equations) and
  the builtin `pi` are inlined to design variables and constants and certified through the Mode B fast path at zero LLM tokens; the implicit
  balance route derives a unit-consistent anchor, handles arbitrary definition depth, fails closed on cycles and falls back on multi-root brackets.
- **Widened revision recertification.** A Linked Revision that widens a design-variable bound first re-certifies the parent's own Mode B form
  over the child's wider box at zero tokens (the envelope bound is re-derived deterministically and dry-compiled); a claim the verifier would
  refuse falls back to the parent box and the old `B2` extension.
- **Sound pinned-constant infeasibility.** A pinned constant is never mutated: the locked `E_reset = P_vis / f_bit` is composed with the
  certified law `P_vis(f_bit)` in the Z3 `QF_NRA` proof, giving a `CERTIFIED_LAWS` `0x17` certificate with a non-empty `law_vault_runs`
  and the `AUTO_FRONTIER_ESCALATION` into `CONDITIONAL_SHBT_MODEL`.
- **Termination and log hygiene.** No scalar `B5` on models with two or more objectives; the Web log shows each verdict line once, orders
  `Cycle N done` before the next diagnosis and drops `; retrying` on the last rejected attempt.

Measured on the release wheel (see the audit for every run): the implicit busbar certified 4 of 4 runs at 0.0115 - 0.0192 USD each with
`T_b(0.04 m, 450 A)` equal to an independent bisection to the last digit; an unseen implicit PTC heater certified after one lock defect
was fixed; the widened V-T2 reached 100 % of the feasible region (394/394) in cycle 1 at 0.0159 USD (was 0.146 USD); the pinned `T_b = 0.010 K`
Landauer goal certified `0x17` with law receipts and escalated in 4 of 5 samples; `sim.zip` in Python, Rust and C++20 matched
`artifax simulate` with maximum relative error 0.0 on both a closed-form and an implicit-Newton model; tampering one byte gives exit `6`
and `409 PARENT_AUDIT_FAILED`. `sealed_plan.py:117` (`>= 1e12`) in the frozen core is left unchanged and documented as a known offline boundary.

## Supported targets

The embedded Falsum core certifies these claim targets (rendered from `hypo_verify/ir/capabilities.py`):

| Target id | Archetype | Quantifier | Functional ops | Certified outcome |
|---|---|---|---|---|
| `PARAM_SWEEP_EXISTENCE` | PARAM_SWEEP | EXISTS | none | VERIFIED_DISCOVERY, VERIFIED_FALSIFICATION |
| `PARAM_SWEEP_UNIVERSAL` | PARAM_SWEEP | FORALL | none | VERIFIED_DISCOVERY, VERIFIED_FALSIFICATION |
| `PARAM_SWEEP_GLOBAL_EXTREMUM` | PARAM_SWEEP | EXISTS | global_max, global_min | VERIFIED_DISCOVERY, VERIFIED_FALSIFICATION |
| `ODE_TRAJECTORY_CLAIM` | ODE_PDE | FORALL | max, min, final, abs_max | VERIFIED_FALSIFICATION |
| `ODE_PARAM_THRESHOLD` | ODE_PDE | FORALL | max, min, final, abs_max | VERIFIED_FALSIFICATION |
| `FIXED_POINT_STABILITY` | FIXED_POINT | EXISTS | none | VERIFIED_DISCOVERY, VERIFIED_FALSIFICATION |
| `FIXED_POINT_BOUNDARY` | PARAM_SWEEP | BOUNDARY | none | VERIFIED_BOUNDARY_DISCOVERY |
| `COMPUTE_ONLY` | ALGEBRAIC_CLOSURE | COMPUTE_ONLY | none | COMPUTED_NO_CLAIM |

Unsupported classes (refused up front, never advertised): `SPATIAL_PDE_FEM`, `DISCRETE_RECURRENCE_MAP`, `EXTERNAL_DATASET_REQUIRED`, `UNSPECIFIED_EMPIRICAL_MODEL`, `UNSUPPORTED_SPECIAL_FUNCTIONS`, `UNSUPPORTED_FUNCTIONALS`, `STATISTICAL_MONTE_CARLO_CLAIM`, `INDEXED_SUMS_OR_COMBINATORICS`, `EQUILIBRIUM_VALUE_CLAIM`, `NON_QUANTITATIVE_OR_UNFALSIFIABLE`.

## Opt-in SHBT Physics Extension (`shbt_pack.v1`, tag `0x18`)

`artifax-agent` includes a strictly opt-in, BLAKE3-sealed Static Holographic Boundary Theory (SHBT) extension pack (`artifax_agent/data/shbt_pack/`, manifest sealed under domain tag `0x18`).

- **Physics profiles (`artifax run --physics-profile`):**
  - `standard` (default): Zero SHBT contamination. `artifax_agent/extensions/shbt/` is never imported or loaded, no SHBT constants or text enter `StatelessCycleBrief` or `GroundingContext`, and `epistemic_scope` remains `STANDARD_PHYSICS`.
  - `shbt`: Fail-closed verifies `shbt_pack_manifest.json` (`0x18`, exit code `6` on any 1-byte tamper), routes only the minimal domain slice (`<= 900` tokens within the `6,000`-token brief cap), enforces Level 1 regime compatibility (`L1_SHBT_REGIME_CONFLICT`) and Level 3 No-Go invariants (`L3_SHBT_NO_GO_VIOLATED`), and admits all SHBT laws through Falsum Mode B (`run_structured_fastpath`) with valid Vault Manifest v2 receipts.
  - `auto-frontier`: Runs strictly in `STANDARD` first. If and only if `DEFINITIVE_INFEASIBILITY_CERTIFIED` (`0x17`) is proved under standard physics, the `0x17` certificate is archived and the run forks into a clearly labeled `CONDITIONAL_SHBT_MODEL` frontier continuation.
- **Sealed pack structure (`artifax_agent/data/shbt_pack/`):**
  - `constants.json`: Exact rational and 512-bit MPFR-verified constants with Q^7 SI dimensions and upstream commit provenance.
  - `laws/*.json`: 7 modular domain shards (`foundations_uiipm`, `quantum_photonic_cryo`, `energy_fusion_thermal`, `propulsion_metric_warp`, `optics_metrology_transducers`, `matter_folding_translocation`, `control_barriers_multiregime`) expressed strictly in Falsum `invar.expr.v1` ASTs with Mode B templates and reference probes.
  - `no_go_invariants.json`, `regime_compatibility.json`, `shbt_index.json`, `verification_report.json`, and `shbt_pack_manifest.json` (BLAKE3 tag `0x18`).
- **Conditional epistemic labeling & audit:** Every `TaskSpec`, `CertifiedComponent`, `SystemModelIR`, `RunCheckpointManifest`, `PROGRESS_LOG.md`, and `DESIGN_DOSSIER.md` using SHBT logic is tagged `epistemic_scope = "CONDITIONAL_SHBT_MODEL"` with an explicit deterministic disclaimer stating that certification proves formal, mathematical, and dimensional consistency conditional on the declared sealed SHBT pack (`0x18`) and does not constitute experimental validation of SHBT. `artifax audit` verifies `shbt_pack_0x18` whenever a run used SHBT.

## Artifax Web Workspace

`artifax-agent` includes a zero-bundler, offline-KaTeX local web console (`artifax_agent/web/`, `artifax_agent/static/`) backed by a headless Layer-5 service package (`artifax_agent/service/`) shared with the CLI. Specification: `docs/specs/ARTIFAX_WEB_UI_SPEC.md`.

### Install and launch

```bash
pip install "artifax-agent[web]"
```

```bash
artifax serve --projects-dir ./projects --host 127.0.0.1 --port 8000 \
  --provider deepseek --pricing ./pricing.json
```

Optional flags: `--reasoning-model`, `--fast-model`, `--cargo-target-dir`, `--runner process|thread` (default `process`), `--max-concurrent-runs` (default `2`), `--planner-max-cost-usd` (default `0.50` per UTC day), `--allow-host`, `--open`.

### Key capabilities

- **Research / Design Directive composer:** Replaces legacy hypothesis framing with structured SI design directives, budget presets (`quick` / `standard` / `deep` / `custom`, capped by `ARTIFAX_WEB_MAX_RUN_USD`, default `$25.00`), physics profile selector (`Standard` / `SHBT` / `Auto-frontier`), and IME-safe submission.
- **Background subprocess execution and live SSE progress log:** Each run executes in an isolated subprocess (`--runner process`) with cooperative `Pause`, `Stop` (`USER_STOP` checkpoint), and `Force stop` controls. The browser streams durable journal events via `fetch` SSE (`Last-Event-ID` reconnect, 7-step phase stepper, live `$spent / $cap` meter) while keeping raw briefs, JSON payloads, Cargo compiler logs, Z3 internals, and reasoning prose strictly in the background.
- **Artifax Flash prompt planner (`POST /api/v1/planner/plan`):** FAST-tier-only authoring assistant governed by its own daily UTC `BudgetGovernor` ledger under `<projects_dir>/.artifax-web/planner/`. Produces clarifying question chips and `TaskSpecDraft` proposals dry-run validated against `draft_to_task_spec` before handing off to **Apply to Directive Input** or **Run Directive**.
- **Collapsible Projects rail and `@project:<id>` tagging:** Starts collapsed at 48 px (`Ctrl+B` or menu toggle expands to 300 px; overlay drawer below 900 px). Clicking a project card tags `@project:<id>` with client-visible `Auto` intent resolution (`Resume` continues in place with budget-only overrides; `Iterate` creates an audit-gated Linked Revision child project leaving the parent sealed and untouched; `Ask` supports zero-token slash commands `/status`, `/audit`, `/dossier`, `/spec`, `/log`, `/pareto`, `/probe`, `/export` and read-only grounded Q&A).
- **On-demand Project Inspector:** Five tabs — `Design Dossier` (sanitized Markdown + offline KaTeX rendered via CSSOM `katex.render()` under strict CSP), `Tech Spec` (the same sanitized renderer for `TECH_SPEC.md`, a provenance pill `Flash · Grounded` / `Fallback` / `Stale`, and a `Generate / Refresh Spec` button backed by `GET` / `POST /api/v1/projects/{id}/spec`; generation is metered on the daily Flash governor and `/spec refresh` does the same from chat; a finished run offers a `Tech Spec` quick action), `Progress Log`, `Pareto & Simulate` (inline `<canvas>` scatter + zero-token native point probe), and `Audit & Export` (BLAKE3 integrity badge + lineage verification).
- **Fail-closed exports:** Project bundle (`bundle.zip`, SQLite online backup snapshot, round-trippable with `artifax audit`; includes `TECH_SPEC.md` and `.artifax/tech_spec_meta.json` when present) and standalone polyglot simulator (`sim.zip?lang=rust|python|cpp20`, refused unless `*_CERTIFIED` and `audit` passes, with `allow_unverified=true` overriding verdict only). Both stream through `hypo_verify.research.zip_export.write_scanned_zip` and fail closed with `409 EXPORT_BLOCKED` on any secret or host-path leak.

### Security model and CLI interoperability

- **Env-only credentials:** Provider API keys are read strictly from the launching server environment (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`). No route accepts or persists API keys over HTTP.
- **Access control and browser hardening:** Localhost bind by default (`127.0.0.1`); binding to a non-loopback host without `ARTIFAX_API_TOKEN` exits `5`. When `ARTIFAX_API_TOKEN` is set, all `/api/v1/*` routes (including SSE and ZIP downloads, excluding `/api/v1/health`) require `Authorization: Bearer <token>`. Enforces Host allow-list (`421`), Origin CSRF check (`403`), JSON-only mutations (`415`), strict CSP (`default-src 'none'; script-src 'self'; style-src 'self'; ...`, zero `unsafe-inline` / `unsafe-eval`, zero external CDN URLs), and symlink/path-traversal containment.
- **CLI and Web interoperability:** Every project directory under `--projects-dir` is a standard `artifax -w <dir>` workspace. CLI workspaces copied into `--projects-dir` are adopted automatically; web-created projects run with `artifax status`, `resume`, `simulate`, `export-sim`, and `audit` unchanged. Adding or removing `.artifax/web/**` never affects `0x16` seals or `artifax audit`.

### Web Workspace verification results (measured in this session)

- **Offline unit, security, legacy-purge, and Playwright browser suite (`tests/artifax/web/`):** 40 passed (0 console errors, 0 CSP violations, 0 external network requests, 0 legacy UI terms across static assets and Python string literals, exact 32-route inventory, `node --check` + `node --test` pure JS suite green, wheel packaging verified with all 30 files under `artifax_agent/static/**`).
- **Full repository offline gates (`PYTHONUTF8` unset):** `cargo test --workspace --release` 94 passed; `ruff check --select F821,PLW1514` clean; parallel lane `pytest -m "not live and not serial" -n 4` 1911 passed, 1 skipped; serial lane `pytest -m "serial and not live" -n 0` 144 passed; `tests/test_import_dag.py` + `tests/test_frozen_core.py` 87 passed with empty diff on `hypo_verify/` and `tests/frozen_core_manifest.json`.
- **Technology Specification (`TECH_SPEC.md`) verification:** offline gates with `PYTHONUTF8` unset: `cargo test --workspace --release` 94 passed; `ruff check --select F821,PLW1514` clean; parallel lane 2062 passed, 2 skipped; serial lane 144 passed; `tests/test_import_dag.py` + `tests/test_frozen_core.py` 87 passed with an empty diff on `hypo_verify/` and `tests/frozen_core_manifest.json`; `tests/artifax/web/` 55 passed (including the offline-KaTeX Tech Spec tab test). Live on DeepSeek with a hollow-spar-style cantilever bending benchmark (`F_tip = 800 N`, `L_beam = 2 m`, `b` in `[0.03, 0.10] m`, `h` in `[0.04, 0.14] m`): `PARETO_CONVERGED_CERTIFIED` at `b = 0.03 m` (lower bound), `h = 0.0427618 m`, `m = 4.10513 kg` with the 175 MPa stress constraint binding; the post-run Flash `TECH_SPEC.md` cost `$0.0040` (1 call, grounding gate passed, sealed-number coverage 100 percent), `artifax audit` 9/9 (exit `0`) with exact SQLite/JSONL parity; the Web Inspector `Tech Spec` tab rendered 81 `.katex` spans with 0 console, CSP and external-request errors, `POST /spec` and `/spec` worked on the daily Flash governor, and the `bundle.zip` restore audited 9/9. All live runs together cost under `$0.05`.
- **Live end-to-end DeepSeek Web UI verification (`artifax serve --runner process`, `deepseek-v4-pro` / `deepseek-flash`, Playwright):**

| Check | Measured result |
|---|---|
| Flash Prompt Planner (`POST /api/v1/planner/plan`) | Produced validated `TaskSpecDraft` proposal for 2-stage cryogenic wall; 2 Flash calls (`draft` + tagged `ask`), `$0.004268` |
| Live subprocess run via browser SSE | `PARETO_CONVERGED_CERTIFIED` in 4 cycles (`32,369` in / `9,028` out tokens, `$0.033185`); 43 projected log lines; mid-run page reload reconnected cleanly with 0 duplicates |
| Inspector, Audit, Simulate & Exports | Dossier rendered (3,267 chars, 0 console/CSP errors); Inspector audit + CLI `artifax audit` exit `0`; zero-token simulator probe passed; downloaded valid `bundle.zip` (9 files) and `sim.zip` (`python`, 6 files) |
| `@project:<id>` tagging & total spend | Tagged project in collapsible rail, ran `/status`, `/audit` (0 tokens) and grounded Flash `Ask`; parent audit stayed green; total live spend **`$0.037453`** USD |

## Layout

```
hypo_verify/                     embedded Falsum core (frozen epistemic core plus safe seams:
                                 api/embedded.py, llm budget_hook, research/verification_positive.py)
artifax_agent/
  schemas/      layer 0          Pydantic v2 contracts, error taxonomy, exit codes, shbt_pack.v1 schemas
  storage/      layer 0          SQLite state, hash-chained billing ledger, BLAKE3 sealing (0x10-0x18), run manifest
  sandbox/      layer 1          OS sandbox (rlimits, RSS watchdog, Windows Job Objects, scrubbed env)
  extensions/   layers 1-3       strictly opt-in SHBT loader (L1), router (L2), regime & No-Go gates (L3)
  data/         sealed data      BLAKE3-sealed shbt_pack.v1 constants, 7 law shards, no-go & regime rules
  falsum_seam/  layer 2          typed Falsum Mode A / Mode B invocation and envelopes
  composition/  layer 2          Vault admission, SystemModelIR, Tarjan/Kahn graph solver, transactional store
  sim/          layer 2          AST lowering, Rust emitter, Cargo driver, Python oracle, C++20 exporter
  governance/   layer 3          BudgetGovernor, refutation ledger
  consistency/  layer 3          Level 1-4 gates, pipeline, infeasibility prover
  control/      layer 4          bottlenecks, cycle brief, two-stage LLM agent, termination, FSM
  docs_writer/  layer 5          PROGRESS_LOG.md, DESIGN_DOSSIER.md, reporter, TECH_SPEC.md evidence packet and gate
  service/      layer 5          headless lifecycle, locking, pricing, readonly queries, lineage (shared by CLI & Web)
  web/          layer 5          FastAPI server, project store, subprocess run manager, SSE bridge, Flash planner, exports
  static/       packaged data    zero-bundler offline SPA (index.html, app.js, styles.css, logo, vendored marked + KaTeX)
  cli.py        layer 5          artifax command line (incl. artifax serve)
crates/artifax_sim_runtime/      precompiled simulator runtime (#![forbid(unsafe_code)])
scripts/                         5-stage SHBT verification harness (verify_shbt_pack.py)
tests/                           Falsum suite, frozen-core and DAG gates, tests/artifax (M1-M5, ADV-01..08, shbt/, web/)
```

## License

MIT. See `LICENSE`.
