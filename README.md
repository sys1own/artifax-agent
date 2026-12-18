# artifax-agent

A closed-loop, crash-resumable, budget-governed autonomous engineering-design and simulator-synthesis agent. It
proposes physical laws, has every law certified (or refuted) by an embedded, frozen copy of the Falsum epistemic core,
composes certified components into a typed system model, compiles that model into a precompiled Rust simulator,
optimizes it, and stops only on a sealed, auditable verdict.

Status: functional prototype v1.1. All offline verification gates pass and live end-to-end DeepSeek verification (`L1`-`L4`, `deepseek-v4-pro` / `deepseek-flash`) has been executed; see `docs/audit/live_qa_v1_1_report.md` (and the earlier `docs/audit/live_qa_v1_report.md`) for measured spend and caveats.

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

The pricing file maps model ids to `{"input_usd_per_1m": ..., "output_usd_per_1m": ...}`. A tier model without a
price fails closed (exit 5). The provider API key is read from the provider's usual environment variable and is never
logged or written to the workspace.

Workspace layout written by a run:

```
PROGRESS_LOG.md               append-only, fsync per cycle
DESIGN_DOSSIER.md             7 sections, atomically replaced each cycle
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
| `cargo test --workspace --release` | 94 passed (75 Falsum native, 19 `artifax_sim_runtime`) |
| `maturin develop --release` | built and installed |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | clean |
| `pytest -m "not live and not serial" -n 4` / `pytest -m "serial and not live"` | 1872 passed, 1 skipped / 144 passed |
| `tests/test_import_dag.py` + `tests/test_frozen_core.py` (six-layer DAG, zero `exec`/`eval`, frozen core checksums) | 87 passed |
| `tests/artifax/test_two_stage_llm_separation.py` | 4 passed |
| `tests/artifax/test_e2e_ramjet.py` (6-cycle offline ramjet campaign) | 1 passed, `PARETO_CONVERGED_CERTIFIED`, exit 0 |
| `tests/artifax/` (all artifax tests) | 182 passed |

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
  docs_writer/  layer 5          PROGRESS_LOG.md, DESIGN_DOSSIER.md, reporter
  cli.py        layer 5          artifax command line
crates/artifax_sim_runtime/      precompiled simulator runtime (#![forbid(unsafe_code)])
scripts/                         5-stage SHBT verification harness (verify_shbt_pack.py)
tests/                           Falsum suite, frozen-core and DAG gates, tests/artifax (M1-M5, ADV-01..08, shbt/)
```

## License

MIT. See `LICENSE`.
