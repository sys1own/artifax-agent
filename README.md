# Artifax — Autonomous Engineering Design & Verified Simulation Workspace

Artifax takes an engineering design goal written in plain language, formally verifies every physical law before it is
allowed into the design, compiles a fast standalone simulator from the verified laws, and optimizes the design under hard
budget limits. You receive a readable technology specification and tamper-evident audit records, or a proof that the goal
is physically impossible as stated.

You describe what you want ("a light beam that carries this load without exceeding this stress"). Artifax does the rest,
and you can inspect, test, and export everything it produced from a local web workspace in your browser.

## At a Glance: Why Use Artifax?

- **Verified physics, not guesswork.** Every law Artifax proposes is checked by an embedded formal verification engine
  (called Falsum) before it enters the design. A law that fails the check is discarded and remembered as a dead end; it is
  never used in the simulator.
- **Honest infeasibility proofs.** If your constraints cannot all be satisfied, Artifax proves it and tells you which
  requirements conflict, instead of inventing numbers that look plausible.
- **Strict spending caps.** You set a dollar cap before a run starts. The worst-case cost of every AI call is reserved
  against that cap before the call is made, so a run cannot overspend.
- **Interactive local web workspace.** Planning, running, inspecting, probing, and exporting are all done from the browser.
  You do not need to write code.
- **Crash-resumable and auditable.** Every step is saved to disk before the next one begins, so a run can be paused or
  resumed after a crash. Records are sealed with cryptographic hashes, and an audit command re-checks every one of them.
  Everything runs on your machine; your files stay local.

## How It Works: A Plain-English Example

Suppose you type this directive into the workspace:

```
Design a hollow rectangular beam spar of length L = 2.0 m carrying a tip load F = 800 N,
with width b in [0.03, 0.10] m and height h in [0.04, 0.14] m,
material density ρ = 1600 kg/m³ and yield strength σ_y = 350 MPa.
Minimize the mass m_spar [kg] subject to peak bending stress σ_max ≤ 175 MPa.
```

Artifax first locks this into a fixed, sealed task description: one objective (minimum mass), the design variables with
their exact bounds, the constants, and the stress limit. It will not silently change numbers you gave it. For quantities
you did not bound (here, how thick the walls are), it picks a sensible range that keeps the geometry valid.

Then it repeats a loop that the workspace shows as seven stages:

| Stage | What happens |
|---|---|
| 1 Understand | Your goal is turned into the locked task description. |
| 2 Diagnose | Artifax finds the biggest gap: for example, "no verified law yet for the bending stress". |
| 3 Propose | The AI proposes a physical law to fill that gap, such as the bending-stress formula for a hollow section. |
| 4 Verify | The verification engine tries to prove the law over the whole allowed range of the variables. A false or untestable law is rejected. |
| 5 Integrate | Verified laws are connected into one system model and checked against each other for contradictions. |
| 6 Simulate | The model is compiled into a fast simulator, which is checked against an independent reference calculation, then optimized. |
| 7 Evaluate | Artifax decides whether to stop (goal reached, proved impossible, budget used up) or start another cycle. |

For this kind of problem the answer is checkable by hand. The stress in the hollow section is

```
σ_max = (F · L · h / 2) / I,    I = (b · h³ − b_in · h_in³) / 12
```

and the mass is `m = ρ · L · (b · h − b_in · h_in)`. In one verified run, Artifax converged on b = 0.030 m (the lower bound),
h ≈ 0.0729 m, thin walls, and a mass of about 1.330 kg with the stress limit exactly binding at 175 MPa. Your own runs will
differ in detail because the AI proposes laws in its own words, but the certified result must always satisfy your limits.

At the end you receive:

- `TECH_SPEC.md`: a readable specification of the design and why it landed where it did.
- `DESIGN_DOSSIER.md`: the sealed, deterministic record of what was verified.
- An interactive Pareto chart and a point probe, to try your own design values on the simulator at zero cost.
- A standalone simulator you can download and run without Artifax.

## Quick Start (Web Workspace — Recommended for Most Users)

### Prerequisites

- Python 3.11 or newer.
- A stable Rust toolchain, installed with [rustup](https://rustup.rs/). Artifax compiles each simulator it designs.
- An API key from a supported AI provider: DeepSeek, Gemini, OpenAI, or OpenRouter.

### Install

```bash
pip install "artifax-agent[web]"
```

If you are working from a source checkout instead, build and install it in a virtual environment:

```bash
python -m venv .venv && . .venv/bin/activate
pip install maturin && maturin develop --release --extras web
```

Run `cargo fetch` once before your first run, because simulators are built offline from the cached Rust packages:

```bash
cargo fetch
```

### Set your provider API key

The key is read from the environment of the process that launches Artifax. It is never typed into the browser.

| Provider (`--provider`) | Environment variable |
|---|---|
| `deepseek` | `DEEPSEEK_API_KEY` |
| `gemini` | `GEMINI_API_KEY` |
| `openai` | `OPENAI_API_KEY` |
| `openrouter` | `OPENROUTER_API_KEY` |

macOS and Linux:

```bash
export DEEPSEEK_API_KEY="paste-your-key-here"
```

Windows PowerShell:

```powershell
Set-Item -Path Env:DEEPSEEK_API_KEY -Value "paste-your-key-here"
```

### Create a pricing file

Artifax needs to know what each model costs so that it can enforce a dollar cap exactly. A model with no listed price is
refused up front rather than run without a cap. Prices are in US dollars per one million tokens (a token is roughly three
quarters of a word). Save this as `pricing.json` and use the current prices from your provider:

```json
{
  "deepseek-v4-pro": { "input_usd_per_1m": 1.32, "output_usd_per_1m": 3.96 },
  "deepseek-flash":  { "input_usd_per_1m": 0.30, "output_usd_per_1m": 1.20 }
}
```

Artifax uses two model tiers: a stronger reasoning model that thinks the problem through, and a cheaper fast model
(called Flash in the workspace) that structures that thinking into exact data. Both need an entry. Choose them with
`--reasoning-model` and `--fast-model`, or with the environment variables listed in the CLI section.

### Launch

```bash
artifax serve --projects-dir ./projects --provider deepseek --pricing ./pricing.json --open
```

`--open` opens your default browser at `http://127.0.0.1:8000`. Each project you create is stored as a folder inside
`./projects`. The workspace shows a banner at the top if something is missing, such as the API key or a model price,
and tells you how to fix it.

## Using the Web Workspace

### Writing a design directive

The large text box at the bottom is the Research / Design Directive composer (up to 8,000 characters). Describe:

- what to design and the objective to minimize or maximize,
- the design variables with their bounds and units,
- the fixed constants (materials, loads, dimensions),
- the constraints (limits that must hold).

Use SI units. Give every number you care about explicitly; Artifax copies the numbers you state into the lock exactly and
refuses a lock that dropped or changed one. Do not paste API keys into the directive.

### Planning first with Flash

Switch on **Plan with Flash** under the text box to have the fast model help you structure the goal before any budget is
spent on a full run. It asks short clarifying questions as clickable chips and proposes a structured task description that
is test-validated against the same checks the real lock uses. You can then choose **Apply to Directive Input** to edit
the text yourself, or **Run Directive** to start straight away. The planner has its own small daily cap (0.50 USD per UTC
day by default, shown in the top bar), separate from any run's budget.

The planner and the engine share one contract (the supported functions, units, reserved symbols, limits and unsupported
problem classes) and one preflight. A directive is marked ready only after the same checks that `INIT_LOCK` runs have passed,
and a ready directive carries a structured hand-off that the engine re-validates on start. If something cannot be repaired
without changing what you asked for, the planner asks a targeted question instead of returning a draft that would be rejected.

When a clarification card appears—whether for a new project or a tagged `@project:<id>` follow-up—**Auto-fill & Run** delegates every remaining unanswered detail to the AI, shows the chosen values under **Assumed defaults**, and starts execution immediately (launching a Linked Revision when a project is tagged) after preflight passes. If auto-completion cannot produce a validated draft, it fails closed in the card and no run is started.

When the AI has to write governing laws that you did not state, the planner derives them on the reasoning model, has a second reasoning-model pass review them for physical validity, and then stops for you: the card lists every assumed law and the run starts only after **Approve Assumptions & Run**. The dossier and the verdict card of such a run state that certification is conditional on those laws. The review is a model's judgement, not a proof, so read the laws before approving them.

During a run the engine keeps a problem-space map: refuted regions, formulation friction (a notation problem, not a physics
verdict) and proven physical limits. A limit stays closed unless a later fidelity upgrade supersedes a law it was proved from.

### Budget presets and live controls

Click the **Budget** button beside the text box to choose how much a run may spend:

| Preset | Spending cap | Cycles | Time limit |
|---|---|---|---|
| Quick | 0.50 USD | 8 | 15 minutes |
| Standard (default) | 2.00 USD | 40 | 60 minutes |
| Deep | 10.00 USD | 80 | 4 hours |
| Custom | 0.05 to 25 USD | 1 to 200 | 60 to 86,400 seconds |

The server-side ceiling for any web run is 25 USD unless the server operator sets `ARTIFAX_WEB_MAX_RUN_USD`. The caps are
hard: they are checked before every model request.

While a run is active, the run card shows the seven stages, a live meter of money spent against the cap (`spent / cap`),
and a cycle counter. **Pause** finishes the current step and checkpoints, so you can resume later. **Stop** ends the run
at a checkpoint on your request. The progress log keeps only readable status lines; raw model output, compiler logs and
solver internals stay in the background. If you reload the page mid-run, the log reconnects and continues without
duplicates.

### Managing projects and `@project:<id>` tagging

The **Projects** rail on the left starts collapsed. Open it with the menu button or Ctrl+B. Each project card shows its
status (Not started, Running, Paused, Goal certified, Pareto certified, Infeasible (certified), Budget reached, Stalled,
Run failed) and has **Tag**, **Inspect**, export, and **Delete** actions. Delete moves a project to Trash, from where you can
undo it. A filter box and a status filter help in a long list.

Clicking a project (or typing `@project:<id>`) tags it, and the next thing you type applies to that project. The intent
buttons next to the tag are **Auto**, **Resume**, **Iterate**, and **Ask**; Auto picks the right one from the project's state
and your text:

- **Resume** continues the same project in place, optionally with a new budget.
- **Iterate** creates a new linked child project that applies your change (for example "also require a temperature limit
  of 355 K") and leaves the original project sealed and untouched. With **Plan with Flash** enabled, tagged follow-ups
  support multi-round guided revision planning—preserving parent context and linked revision lineage, keeping follow-up
  replies sticky to the active revision session, and offering one-click **Auto-fill & Run** or **Cancel plan** on every
  clarification card. Verified laws that are still valid are re-certified at zero AI cost.
- **Ask** answers questions about the project from its own sealed records, read-only.

Typed into the composer while a project is tagged, these zero-cost slash commands are available:

| Command | What it does |
|---|---|
| `/status` | Show status, cycle, and money spent |
| `/audit` | Re-check every seal and hash chain |
| `/dossier` | Open the Design Dossier tab |
| `/spec` | Open the Tech Spec tab (`/spec refresh` writes a new one) |
| `/log` | Open the Progress Log tab |
| `/pareto` | Open the Pareto & Simulate tab |
| `/probe NAME=VALUE ...` | Evaluate the simulator at a design point |
| `/export bundle` or `/export sim rust\|python\|cpp20` | Download an export |

### Inspecting and testing results

Click **Inspect** on a project to open the Inspector, which has five tabs:

| Tab | What you see |
|---|---|
| Design Dossier | The sealed, deterministic record: what was locked, which laws were certified, the current best design, and the certified coverage of the design space. Equations are typeset locally. |
| Tech Spec | The readable specification written from the sealed results: how the design works, recommended values with units, which constraints are binding, the governing equations, limits of validity, and suggestions for next steps. A badge says whether it is freshly generated, a fallback summary, or out of date, and **Generate / Refresh Spec** rewrites it for a small metered cost. |
| Progress Log | The append-only log of every cycle: what was tried, what was verified or refuted, and what it cost. |
| Pareto & Simulate | A scatter chart of the best trade-offs found, and a probe where you enter your own design values and read the simulator's answer instantly, at zero token cost. |
| Audit & Export | A badge showing whether every cryptographic seal still verifies, and the export buttons. |

### Exporting your work

On the Audit & Export tab (or from a project card, or with `/export`):

- **Project bundle (`bundle.zip`)** is a portable archive of the whole project, including its state snapshot. Restored
  elsewhere, it passes `artifax audit`. You can optionally include the chat history and redacted reasoning logs.
- **Simulator (`sim.zip`)** is a standalone simulator in Rust, Python, or C++20. It is only offered when the run ended in
  a certified verdict and the audit passes; a checkbox allows exporting an unverified model for exploratory use only.

Both exports are scanned for leaked secrets and local file paths, and are refused if anything is found.

## Understanding Outputs and Final Verdicts

Every project folder contains:

| File | Purpose |
|---|---|
| `TECH_SPEC.md` | Human-readable technology specification written once a run finishes. Optional and never part of the seal. |
| `DESIGN_DOSSIER.md` | Deterministic record of verified laws and results; rewritten after every cycle. The authoritative record. |
| `PROGRESS_LOG.md` | Append-only cycle-by-cycle log. |
| `.artifax/` | Internal state: database, spending ledger, event journal, the verification vault, and the generated simulator code. |
| Exported simulators | `sim.zip` in Rust, Python, or C++20, created on demand. |

How a run can end:

| Verdict | Plain-English meaning | CLI exit code |
|---|---|---|
| `GOAL_ACHIEVED_CERTIFIED` | A design meeting every requirement was found and certified. | 0 |
| `PARETO_CONVERGED_CERTIFIED` | The best trade-offs are certified and further search no longer improves them. | 0 |
| `FRONTIER_EXHAUSTED_CERTIFIED` | At least one locked target is proven physically unattainable under the certified laws (a certified limit, listed in section 8 of the dossier with its proof mode and vault run), and every other bottleneck is resolved. | 0 |
| `DEFINITIVE_INFEASIBILITY_CERTIFIED` | Proved that no design can meet all the requirements; the conflicting core is reported. | 2 |
| `BUDGET_EXHAUSTED_CHECKPOINTED` | The spending, cycle, or time cap was reached. Everything is saved and you can resume with more budget. | 3 |
| `STALLED_CIRCUIT_BREAKER` | Several cycles in a row made no progress, so the run stopped instead of burning money. | 4 |
| `FATAL_INTEGRITY_HALT` | A seal or record failed to verify; the run refuses to continue. | 6 |
| `FATAL_TOOLCHAIN_HALT` | The Rust toolchain or sandbox was unusable. | 7 |

Exit code 5 means a command-line or configuration error, for example a model with no price in the pricing file. A run you
stop yourself is saved at a checkpoint and can be resumed.

## Physics Profiles

Choose the profile with the **Physics** button next to the text box (or `--physics-profile` on the command line).

| Profile | What it does |
|---|---|
| Standard (default) | Conventional, established physics only. Nothing from any extension is loaded. |
| SHBT (conditional) | Opt-in. Adds a sealed pack of laws from an extended theory (Static Holographic Boundary Theory). Results are labeled as conditional on that pack and are never presented as experimentally validated. |
| Auto-frontier | Runs as Standard first. Only if Standard physics is proved infeasible, it saves that proof and continues as a clearly labeled conditional SHBT run. |

SHBT runs are labeled everywhere they appear (in the workspace, the dossier, and the logs) and are never mixed silently into
a standard engineering run. The SHBT pack is integrity-checked on every use; a modified pack stops the run.

## Command-Line Interface (CLI) Reference

The command-line tool is `artifax`. Every command except `serve` takes `-w DIR` / `--workspace DIR` (default: the current
directory). Commands print one JSON document to standard output and write progress to standard error.

| Command | Purpose |
|---|---|
| `artifax serve --projects-dir DIR` | Launch the local web workspace. Options: `--host`, `--port` (default 8000), `--open`, `--runner process\|thread`, `--max-concurrent-runs` (default 2), `--planner-max-cost-usd` (default 0.50), `--allow-host`. |
| `artifax run` | Lock a goal and run to a final verdict. Give exactly one of `--goal TEXT`, `--goal-file FILE`, or `--task-spec FILE`. Also `--physics-profile`, `--no-tech-spec`, and the budget flags below. |
| `artifax resume` | Re-verify the saved state, settle any interrupted spending, and continue the run. |
| `artifax status` | Read-only status as JSON; safe to run while a run is active. |
| `artifax simulate` | Evaluate the certified simulator at a point (`--point NAME=VALUE`, repeatable) or optimize it (`--optimize`). |
| `artifax spec` | Generate or refresh `TECH_SPEC.md` for an existing workspace (`--force`, `--max-cost-usd`, default 0.05). |
| `artifax export-sim --lang rust\|python\|cpp20 --out DIR` | Write a standalone simulator into an empty directory. |
| `artifax audit` | Recompute every seal, hash chain, and verification bundle digest. Exit 0 means everything verifies; 6 means tampering was detected. |

Model selection options, shared by `run`, `resume`, `spec`, and `serve`:

| Setting | Flag | Environment variable |
|---|---|---|
| Provider | `--provider` | `ARTIFAX_LLM_PROVIDER` |
| Reasoning model | `--reasoning-model` | `ARTIFAX_LLM_TIER_REASONING` |
| Fast model | `--fast-model` | `ARTIFAX_LLM_TIER_FAST` |
| Pricing file | `--pricing FILE` | `ARTIFAX_PRICING_FILE` |
| Shared Rust build cache | `--cargo-target-dir DIR` | `ARTIFAX_CARGO_TARGET_DIR` |

Budget flags for `run` and `resume`: `--max-cost-usd`, `--max-cycles`, `--max-wall-clock-s`, `--max-input-tokens`,
`--max-output-tokens`, `--max-tokens-per-cycle`.

Examples:

```bash
artifax run -w ./spar --provider deepseek --pricing ./pricing.json --max-cost-usd 0.50 --max-cycles 8 \
  --goal "Design a hollow rectangular beam spar of length 2.0 m under an 800 N tip load. Minimize mass subject to peak bending stress at most 175 MPa."
```

```bash
# NAME is a design variable of your project, as listed in its DESIGN_DOSSIER.md
artifax status -w ./spar
artifax simulate -w ./spar --point b=0.03 --point h=0.07
```

```bash
artifax audit -w ./spar
artifax export-sim -w ./spar --lang python --out ./spar-sim
```

The CLI and the web workspace share the same workspace format. Any folder inside `--projects-dir` is a normal workspace for
the commands above, a workspace you created with the CLI is picked up by the web workspace when copied into the projects
directory, and the web-only files never affect `artifax audit`.

## Security and Privacy Model

- **API keys stay in the environment.** They are read from the environment of the process that starts Artifax. No web
  route accepts or stores a key, and keys are never written to project files, logs, or exports.
- **Local by default.** The server binds to `127.0.0.1`. Binding to any other address requires `ARTIFAX_API_TOKEN` to be set
  in the environment; the server refuses to start otherwise. With the token set, every API call except the health check
  must carry it as a bearer token.
- **Hardened browser surface.** A strict Content Security Policy (no inline scripts, no `eval`), no external CDN or font
  requests (the math renderer and Markdown library are bundled), host and origin checks, JSON-only writes, and protection
  against path traversal and symbolic links.
- **Leak-scanned exports.** Bundles and simulators are scanned for secrets and local file paths and are blocked, not
  silently sanitized, if anything is found.
- **Data leaves your machine only through your chosen AI provider**, to the extent your directive and the proposed laws
  are sent to it as prompts.

## Architecture, Repository Layout, and Development (For Developers)

### Architecture in brief

- **Two-stage AI calls.** A reasoning-tier model first writes free-form prose; a fast-tier model then translates that prose
  into one schema-validated JSON object. The reasoning model never writes simulator code or edits the records.
- **Frozen verification core.** The embedded Falsum engine (`hypo_verify/`) certifies or refutes each claim through eight
  epistemic gates and seals results in a manifest. It is checksum-locked by `tests/test_frozen_core.py` and is not edited by
  Artifax development.
- **Compositional system model.** Certified components are wired into a typed `SystemModelIR` with exact unit algebra,
  strongly-connected-component detection and ordering, and feedback tearing for coupled loops.
- **Four-level consistency gate.** Level 1 checks ports, units, and constants; Level 2 checks reachable ranges, including
  with an SMT solver; Level 3 compares models against each other and against conservation laws; Level 4 checks that a
  replacement model is safe.
- **Rust simulator runtime.** The model compiles to Rust on a precompiled runtime (Newton and Anderson solvers for coupled
  blocks, Runge-Kutta integrators, NSGA-II optimization) and is checked against an independent Python oracle at 32 points.
- **Budget governor and sealing.** Each model call reserves its worst-case cost before it opens a connection and reconciles
  afterwards. State changes are written to SQLite before the next step, and sealed artifacts use BLAKE3 domain-separated
  hashes (tags `0x10` to `0x18`).
- **Layer 5 service.** The CLI and the FastAPI web server share a headless service package. The import graph is a six-layer
  acyclic DAG enforced by `tests/test_import_dag.py`, with no in-process `exec`, `eval`, or `sympify`.

### Repository layout

```
hypo_verify/                     embedded Falsum verification core (frozen epistemic core plus safe seams)
artifax_agent/
  schemas/      layer 0          Pydantic contracts, error taxonomy, exit codes
  storage/      layer 0          SQLite state, hash-chained billing ledger, BLAKE3 sealing, run manifest
  sandbox/      layer 1          OS sandbox for builds (resource limits, scrubbed environment)
  extensions/   layers 1-3       opt-in SHBT loader, router, and gates
  data/                          sealed SHBT pack
  falsum_seam/  layer 2          typed invocation of the verification engine
  composition/  layer 2          vault admission, SystemModelIR, graph solver
  sim/          layer 2          lowering, Rust emitter, Cargo driver, Python oracle, C++20 exporter
  governance/   layer 3          BudgetGovernor, refutation ledger
  consistency/  layer 3          Level 1-4 gates, infeasibility prover
  control/      layer 4          bottleneck diagnosis, cycle brief, two-stage agent, termination, state machine
  docs_writer/  layer 5          PROGRESS_LOG.md, DESIGN_DOSSIER.md, TECH_SPEC.md
  service/      layer 5          lifecycle, locking, pricing, read-only queries (shared by CLI and web)
  web/          layer 5          FastAPI server, project store, run manager, SSE bridge, Flash planner, exports
  static/                        browser workspace (index.html, app.js, styles.css, bundled libraries)
  cli.py        layer 5          the artifax command
crates/artifax_sim_runtime/      precompiled simulator runtime
scripts/                         SHBT pack verification harness
tests/                           Falsum suite, frozen-core and DAG gates, tests/artifax
docs/specs/                      web workspace specification
docs/audit/                      release and operational audit reports
```

The web workspace specification is in [docs/specs/ARTIFAX_WEB_UI_SPEC.md](docs/specs/ARTIFAX_WEB_UI_SPEC.md). Release
certification results are in [docs/audit/final_operational_audit_v1_6.md](docs/audit/final_operational_audit_v1_6.md).

### Running the offline test suite

No test below calls an AI provider. From a source checkout with the `dev` extra installed
(`maturin develop --release --extras dev`):

```bash
cargo test --workspace --release
```

```bash
python -m ruff check hypo_verify artifax_agent tests --select F821,PLW1514
```

```bash
python -m pytest -m "not live and not serial" -n 4 -q
python -m pytest -m "serial and not live" -n 0 -q
```

```bash
python -m pytest tests/test_import_dag.py tests/test_frozen_core.py -q
```

Browser tests under `tests/artifax/web/` need Playwright for Python and a Chromium build; point `ARTIFAX_CHROMIUM` at an
existing Chromium executable if Playwright has none downloaded. Continuous integration (`.github/workflows/ci.yml`) runs
these gates on Linux, macOS, and Windows.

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

## Layout

See [Architecture, Repository Layout, and Development](#architecture-repository-layout-and-development-for-developers) above.

## License

MIT. See [LICENSE](LICENSE).
