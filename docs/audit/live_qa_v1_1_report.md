# Live QA v1.1: Closing the v1 Architectural Gaps (DeepSeek API)

Follow-up to `docs/audit/live_qa_v1_report.md`. v1.1 implements four universal workstreams, locks each with permanent
offline tests, and re-verifies live on `L1`-`L4` (`deepseek-v4-pro` reasoning tier, `deepseek-flash` fast tier, default
`STANDARD` profile, pricing `$1.32/$3.96` and `$0.30/$1.20` per 1M input/output tokens).

## 1. Result summary

| Tier | v1 verdict (exit) | v1.1 verdict (exit) | Snapshots v1 -> v1.1 | `artifax audit` | Input / output tokens | USD |
|---|---|---|---|---|---:|---:|
| `L1` heat sink | `BUDGET_EXHAUSTED_CHECKPOINTED` (3) | `PARETO_CONVERGED_CERTIFIED` (0) | 0 -> 1 | 0 (9/9) | 53,035 / 13,230 | `$0.0503` |
| `L2` cryo wall (run + resume) | `STALLED_CIRCUIT_BREAKER` (4) | `PARETO_CONVERGED_CERTIFIED` (0) | 2 -> 1 (one two-output law) | 0 (9/9) | 30,265 / 9,703 | `$0.0351` |
| `L3` Carnot ceiling | `BUDGET_EXHAUSTED_CHECKPOINTED` (3) | `DEFINITIVE_INFEASIBILITY_CERTIFIED` (2), tag `0x17` | 0 -> 0 (none needed) | 0 (9/9) | 2,276 / 1,022 | `$0.0040` |
| `L4` ramjet subset | `STALLED_CIRCUIT_BREAKER` (4) | `PARETO_CONVERGED_CERTIFIED` (0) | 0 -> 2 | 0 (9/9) | 125,889 / 31,365 | `$0.1184` |
| Final runs subtotal | | | | | 211,465 / 55,320 | `$0.2078` |

Total session spend including every exploratory and diagnostic run (twelve workspaces, ledger-reconciled): `$0.851`
against the `$1.20` ceiling. For every workspace the JSONL billing ledger equals the SQLite `budget_reservations`
total exactly, and every cycle directory holds a non-empty natural-language `reasoning_*.md` (Call 1) while the
translation (Call 2) is strict JSON.

Run details:

- `L1`: one certified component committed through Mode B; the symbolic radiative-convective balance is carried in the
  locked TaskSpec as an `rhs_expr` constraint and evaluates through the synthetic `__rhs_` component in the Rust
  simulator (`simulate Q=50` returned a right-hand side of about 65.96). Convergence was a hypervolume plateau.
- `L2`: optimum `d_1 = 0.025 m`, `d_2 = 0.06 m`, `d_tot = 0.085 m`, `P_tot = 737.19 W`, then `artifax status --json`,
  `simulate` (`CertifiedInDomain`), `export-sim --lang rust` and `--lang python`, and `audit` (exit 0). The goal text
  used for v1.1 is a re-authored prompt (the v1 prompt file was not available), so the `~359 W` figure of v1 is not
  comparable; 737.19 W is the analytically correct minimum for the stated layer conductivities (`223 K / (0.025/0.40 +
  0.06/0.25)`).
- `L3`: zero Falsum calls, one `INIT_LOCK` Flash/Pro pair. The drafted TaskSpec used a symbolic `rhs_expr`
  (`eta <= 1 - T_C/T_H`) next to `eta >= 0.8`; Z3 `QF_NRA` proved the laws satisfiable and the task conjunction
  unsatisfiable at Cycle 0 and sealed an `InfeasibilityCertificate` (`0x17`, scope `TASKSPEC_ONLY`, partial closure) with
  the minimal unsat subset `{carnot_ceiling, efficiency_target}`.
- `L4`: the symbolic constraint `pi_d >= 1 - 0.075*(M_0 - 1)^1.35` locks natively; two certified components
  (combustor exit temperature and inlet recovery) are committed with 32-point differential parity; certified optimum
  `eta_o = 0.1584` at `M_0 = 2.5`, `phi = 0.647`, with the MIL-E-5008B constraint active (margin 0) and `T_4` at its cap.

## 2. Root causes (Q1-Q4)

**Q1, `L2` stall after closure.** Four compounding defects: (a) the optimality-bound (B5) claim was posed as a box-wide
claim on the design limit, so Falsum falsified it (a bound on the objective must be true on the whole feasible box);
(b) a failed B5 attempt was re-proposed and re-composed indefinitely, and an `upper_bound_certified` flag disabled all
objectives at once; (c) bound polarity was handled for `MAXIMIZE` (`U_cert`) only; `MINIMIZE` (`L_cert`) used the wrong
gap sign; (d) hypervolume was recorded only on `COMMITTED` cycles, so after closure the plateau window could never
fill and the five no-progress cycles tripped `STALLED_CIRCUIT_BREAKER`. A converging cycle was also counted as no-progress.

**Q2, `L1`/`L4` Mode A friction.** Mode A on a prose brief has low yield for implicit balances and fractional exponents
(about `$0.06` per rejected attempt), and the agent never produced a valid `invar.form.*.v1` payload because call 2 did
not know the micro-schema. Falsum also refuses several shapes that only the dry run reveals (`TAUTOLOGICAL_TARGET`,
`IDENTIFIABILITY_FAILED` for an unused searched input, `dimensional power requires an exact rational exponent` for a
named exponent, regime-phrased quotes), and some big rationals broke the RFC 8785 JCS safe-integer range.

**Q3, `L3` partial-closure infeasibility.** `prove_infeasibility()` required full objective closure and certified
non-algebraic laws only; the Cycle-0 contradiction between two locked constraints was never checked, and the FSM only
allowed `TEST_GLOBAL_INFEASIBILITY` at full closure.

**Q4, symbolic RHS.** `SystemConstraintSpec.threshold` (a float) was baked into `task_spec.py`, `system_ir.py`
(slack), the Rust runtime and emitter, the Python oracle, the C++20 exporter, gates L1-L3, `infeasibility.py` and the
dossier writer.

## 3. Changes

- **A, Mode B two-stage projection.** `control/form_projection.py` (schema, guidance, worked domain-neutral examples and
  a zero-token `preflight_form`, with an optional deep dry run through `run_structured_fastpath` in a scratch dir);
  `control/llm_agent.py` projects Call 1's derivation into the target micro-schema on the fast tier inside a bounded
  retry loop (previous attempt plus exact compiler diagnostics), falling back to Mode A only after repeated failure;
  `schemas/llm_io.py` makes Mode B the default and constrains `metric_port` to a port name (a metric expression such as
  `d_1+d_2` can never match a component output). Feedback hints exist for identifiability, tautology, falsification and
  named-exponent failures.
- **B, `rhs_expr`.** `SystemConstraintSpec` accepts exactly one of `threshold` or `rhs_expr` (legacy digests unchanged);
  `composition/rhs_expr.py` parses with the `invar.expr.v1` grammar and enforces the Q^7 SI dimension of
  `metric_port` (`L1_UNIT_DIMENSION_MISMATCH`). Lowering runs through a synthetic `__rhs_<id>` algebraic component to the
  Rust runtime and emitter, Python oracle, C++20 exporter, gates and Z3, with uniform slack `lhs - rhs` or `rhs - lhs`.
- **C, early infeasibility.** `consistency/infeasibility.py` runs at Cycle 0, after every commit and after every
  refutation, with consistency-before-UNSAT (laws and domain satisfiable first), a deletion-minimal unsat subset that
  must contain a locked TaskSpec constraint, seal `0x17`, exit `2`. A feasible Carnot goal (`eta >= 0.30`) is not flagged.
- **D, convergence and the thousands separator.** Feasible-set B5 bound claims (`control/bound_claim.py`, dimensionless,
  oversize rationals externalised as parameters, bound attempts tracked), symmetric `MAXIMIZE`/`MINIMIZE` polarity in
  `termination.py` and `bottleneck.py`, hypervolume recorded on every closed cycle, and converging cycles no longer
  counted as no-progress; genuine zero-progress stalls still trip the breaker. Thousands separator: layer 1 normalises
  `10,000` in the Mode A brief (`falsum_seam/client.py`); layer 2 is the authorised single-file fix in
  `hypo_verify/nl/fidelity.py`. Falsum input errors now end a cycle as `FALSUM_INPUT_REJECTED` instead of crashing with exit 5.
- **CI.** The failed workflow run was a macOS runner that was never acquired (capacity), not a code failure; it passed on
  re-run. `ci.yml` gained `workflow_dispatch` and a concurrency group.

## 4. Offline verification (final tree)

| Gate | Result |
|---|---|
| `cargo test --workspace --release` | 94 passed (75 + 19) |
| `ruff check hypo_verify artifax_agent tests --select F821,PLW1514` | clean |
| `pytest -m "not live and not serial" -n 4` | 1872 passed, 1 skipped |
| `pytest -m "serial and not live"` | 144 passed |
| `tests/test_import_dag.py` + `tests/test_frozen_core.py` | 87 passed |
| `tests/artifax/` | 182 passed (new: projection 18, rhs 11, partial-closure 6, minimize/bounds 7, thousands separator) |

`tests/frozen_core_manifest.json`: exactly one checksum changed, `hypo_verify/nl/fidelity.py`, plus its audit note in
`local_patches`. The anti-gaming test shows `10,000` in the prompt against `1000` in the blueprint still fails closed
with `E_NUMERIC_LITERAL_LOST`.

## 5. Honest caveats

- `L1` is certified through a symbolic `rhs_expr` constraint plus one Mode B component; the implicit quartic balance was
  not admitted as a certified fixed-point component. Fixed-point projections by the fast model succeeded once and were
  otherwise refused for tautology or unit reasons. Its convergence is a hypervolume plateau, not an optimality-gap closure.
- `L4` converged on a plateau after a `UPPER_BOUND_NOT_COMPOSABLE` bound attempt; the optimality gap was not closed. The
  inlet component's id was drafted with a mismatched output list (it declares `T_4`), while `pi_d` is produced by the
  combustor component; both are Falsum-certified, and the symbolic constraint is enforced against the produced `pi_d`.
- The first `L4` run (before the identifiability and exponent hints) stalled with zero snapshots; the fixes were made
  offline with regression tests and the run repeated. `L1` took six attempts for the same class of reason. All attempts
  are included in the `$0.851` total.
- The planned `use_domain` refinement of the infeasibility prover was not implemented: proofs hold inside the certified
  law domains, which is the legacy semantics.
- Terminal states do not resume; a stalled run needs a fresh workspace.
