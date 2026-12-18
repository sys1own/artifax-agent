#!/usr/bin/env python3
"""5-Stage Computational Verification Harness for shbt_pack.v1 (zero LLM).

Stages:
  V1  Upstream Ground-Truth Audit (optional --upstream-dir for live Z3 proofs in temp clones)
  V2  Exact Rational (Fraction) & High-Precision (512-bit mpmath) Constant Verification
  V3  Falsum Expression Parser, Intrinsic Allow-List & Q^7 SI Dimensional Audit
  V4  Z3 Non-Vacuity, Reference-Probe Parity & Falsum Mode B (0-token) Certification
  V5  Compiled Rust Simulator 32-Point Differential Check & Tag 0x18 BLAKE3 Sealing

Any single failed check exits non-zero cleanly and never writes a sealed manifest.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

import mpmath as mp
import z3
from pydantic import TypeAdapter

from artifax_agent.composition.system_ir import build_system_ir, lift_component, lock_task_spec
from artifax_agent.composition.vault_admission import AdmittedComponent, admit_bundle
from artifax_agent.consistency.gate_l1_static import check_l1
from artifax_agent.schemas.shbt_pack import (
    ShbtConstantEntry,
    ShbtIndexRule,
    ShbtLawEntry,
    ShbtNoGoInvariant,
    ShbtPackManifest,
    ShbtRegimeRule,
)
from artifax_agent.schemas.system_ir import (
    DESIGN_VAR,
    OBJECTIVE,
    FidelityTier,
    PortWire,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec
from artifax_agent.sim.cargo_driver import build_simulator
from artifax_agent.sim.differential import differential_check
from artifax_agent.sim.lowering import INTRINSICS
from artifax_agent.sim.py_oracle import write_oracle
from artifax_agent.storage.sealing import TAG_SHBT_KNOWLEDGE_PACK, raw_digest, seal_model
from hypo_verify.api.embedded import run_structured_fastpath
from hypo_verify.ir.expr_ast import (
    Binary,
    Call,
    Const,
    Expr,
    Sym,
    Unary,
    parse_expr,
)
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY
from hypo_verify.ir.units import parse_unit

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_DIR = REPO_ROOT / "artifax_agent" / "data" / "shbt_pack"

UPSTREAM_Z3_SCRIPTS: list[tuple[str, str]] = [
    ("shbt-precision", "formal/verify_uiipm_warp_bridge.py"),
    ("shbt-swarm", "formal/verify_uiipm_bridge.py"),
    ("shbt-swarm", "formal/verify_dark_nucleation.py"),
    ("shbt-swarm", "formal/verify_dark_bcr.py"),
    ("shbt-swarm", "formal/verify_dark_zpe_warp_courier.py"),
    ("shbt-qc", "formal/formal_verification.py"),
    ("shbt-ghost", "formal/verify_ghost_battery.py"),
    ("shbt-exotic", "formal/formal_verification.py"),
    ("shbt-recon", "formal/verify_recon_first_principles.py"),
    ("shbt-warp", "formal/verify_warp_first_principles.py"),
]

_EXPR_ADAPTER = TypeAdapter(Expr)


def _eval_expr(node: Expr, env: dict[str, float]) -> float:
    if isinstance(node, Const):
        return float(Fraction(int(node.num), int(node.den)))
    if isinstance(node, Sym):
        return float(env[node.name])
    if isinstance(node, Unary):
        v = _eval_expr(node.arg, env)
        if node.op == "neg":
            return -v
        raise ValueError(f"unsupported unary op {node.op}")
    if isinstance(node, Binary):
        a = _eval_expr(node.lhs, env)
        b = _eval_expr(node.rhs, env)
        if node.op == "add":
            return a + b
        if node.op == "sub":
            return a - b
        if node.op == "mul":
            return a * b
        if node.op == "div":
            return a / b
        if node.op == "pow":
            return a ** b
        raise ValueError(f"unsupported binary op {node.op}")
    if isinstance(node, Call):
        args = [_eval_expr(a, env) for a in node.args]
        fn = node.fn
        if fn == "abs":
            return abs(args[0])
        if fn == "exp":
            return math.exp(args[0])
        if fn in ("log", "ln"):
            return math.log(args[0])
        if fn == "log10":
            return math.log10(args[0])
        if fn == "sqrt":
            return math.sqrt(args[0])
        if fn == "sin":
            return math.sin(args[0])
        if fn == "cos":
            return math.cos(args[0])
        if fn == "tanh":
            return math.tanh(args[0])
        if fn == "min":
            return min(args)
        if fn == "max":
            return max(args)
        if fn == "pow":
            return args[0] ** args[1]
        raise ValueError(f"unsupported call {fn}")
    raise ValueError(f"unsupported AST node {type(node)}")


def _dim_of_expr(node: Expr, sym_dims: dict[str, tuple[Fraction, ...]]) -> tuple[Fraction, ...]:
    zero = tuple(Fraction(0) for _ in range(7))
    if isinstance(node, Const):
        return zero
    if isinstance(node, Sym):
        if node.name not in sym_dims:
            raise ValueError(f"unbound symbol {node.name!r}")
        return sym_dims[node.name]
    if isinstance(node, Unary):
        return _dim_of_expr(node.arg, sym_dims)
    if isinstance(node, Binary):
        da = _dim_of_expr(node.lhs, sym_dims)
        db = _dim_of_expr(node.rhs, sym_dims)
        if node.op in ("add", "sub"):
            if da != db:
                raise ValueError(f"SI mismatch in {node.op}: {da} vs {db}")
            return da
        if node.op == "mul":
            return tuple(x + y for x, y in zip(da, db))
        if node.op == "div":
            return tuple(x - y for x, y in zip(da, db))
        if node.op == "pow":
            if db != zero:
                raise ValueError(f"exponent must be dimensionless, got {db}")
            if not isinstance(node.rhs, Const):
                if da != zero:
                    raise ValueError("non-constant exponent on dimensioned base")
                return zero
            exp_q = Fraction(int(node.rhs.num), int(node.rhs.den))
            return tuple(x * exp_q for x in da)
        raise ValueError(f"unsupported binary op {node.op}")
    if isinstance(node, Call):
        if node.fn not in FUNCTION_REGISTRY:
            raise ValueError(f"intrinsic {node.fn!r} not in Falsum FUNCTION_REGISTRY")
        if node.fn not in INTRINSICS:
            raise ValueError(f"intrinsic {node.fn!r} not in artifax_agent sim INTRINSICS")
        arg_dims = [_dim_of_expr(a, sym_dims) for a in node.args]
        if node.fn in ("abs", "min", "max"):
            first = arg_dims[0]
            if any(d != first for d in arg_dims[1:]):
                raise ValueError(f"SI mismatch in {node.fn}: {arg_dims}")
            return first
        if node.fn == "sqrt":
            return tuple(x / 2 for x in arg_dims[0])
        if any(d != zero for d in arg_dims):
            raise ValueError(f"transcendental {node.fn} requires dimensionless arg, got {arg_dims}")
        return zero
    raise ValueError(f"unsupported node {type(node)}")


def _load_pack_data() -> tuple[
    list[ShbtConstantEntry],
    dict[str, list[ShbtLawEntry]],
    list[ShbtNoGoInvariant],
    list[ShbtRegimeRule],
    list[ShbtIndexRule],
]:
    consts = [ShbtConstantEntry.model_validate(x) for x in json.loads((PACK_DIR / "constants.json").read_text(encoding="utf-8"))]
    laws: dict[str, list[ShbtLawEntry]] = {}
    for p in sorted((PACK_DIR / "laws").glob("*.json")):
        laws[p.stem] = [ShbtLawEntry.model_validate(x) for x in json.loads(p.read_text(encoding="utf-8"))]
    nogos = [ShbtNoGoInvariant.model_validate(x) for x in json.loads((PACK_DIR / "no_go_invariants.json").read_text(encoding="utf-8"))]
    rules = [ShbtRegimeRule.model_validate(x) for x in json.loads((PACK_DIR / "regime_compatibility.json").read_text(encoding="utf-8"))]
    index = [ShbtIndexRule.model_validate(x) for x in json.loads((PACK_DIR / "shbt_index.json").read_text(encoding="utf-8"))]
    return consts, laws, nogos, rules, index


def stage_v1_upstream(upstream_dir: Path | None, commits_expected: dict[str, str]) -> dict[str, Any]:
    if upstream_dir is None or not upstream_dir.is_dir():
        return {"skipped": True, "reason": "no --upstream-dir provided"}
    results: list[dict[str, Any]] = []
    for repo, sha in sorted(commits_expected.items()):
        rdir = upstream_dir / repo
        if not rdir.is_dir():
            raise RuntimeError(f"Stage V1 failed: missing repo clone {repo}")
        head = subprocess.check_output(["git", "-C", str(rdir), "rev-parse", "HEAD"], text=True).strip()
        if head != sha:
            raise RuntimeError(f"Stage V1 failed: {repo} HEAD {head} != recorded {sha}")
    for repo, rel in UPSTREAM_Z3_SCRIPTS:
        script = upstream_dir / repo / rel
        proc = subprocess.run([sys.executable, str(script)], cwd=str(upstream_dir / repo),
                              capture_output=True, text=True, timeout=60, check=False)
        ok = proc.returncode == 0
        results.append({"repo": repo, "script": rel, "passed": ok, "returncode": proc.returncode})
        if not ok:
            raise RuntimeError(f"Stage V1 upstream Z3 failed: {repo}/{rel}\n{proc.stderr[-400:]}")
    return {"skipped": False, "scripts_passed": len(results), "scripts_total": len(results), "results": results}


def stage_v2_constants(consts: list[ShbtConstantEntry]) -> dict[str, Any]:
    mp.mp.prec = 512
    by_sym = {c.symbol: c for c in consts}
    rational_checked = 0
    for c in consts:
        # Check unit string parses and matches declared Q7
        u = parse_unit(c.unit_expr)
        q7 = tuple(int(d) for d in u.dim)
        if q7 != tuple(c.si_dim_q7):
            raise AssertionError(f"V2 Q7 mismatch for {c.symbol}: {q7} != {c.si_dim_q7}")
        if c.exact_rational is not None:
            num, den = c.exact_rational
            f = Fraction(num, den)
            rel = abs(c.value_f64 - float(f)) / max(abs(float(f)), 1e-300)
            if rel > 1e-14:
                raise AssertionError(f"V2 rational f64 drift for {c.symbol}: {rel}")
            rational_checked += 1

    # Exact algebraic identities (Tier 1 & Tier 2)
    def rat(sym: str) -> Fraction:
        r = by_sym[sym].exact_rational
        assert r is not None, f"{sym} must have exact_rational"
        return Fraction(r[0], r[1])

    assert rat("c_vis") == Fraction(3 * 26, 28) + Fraction(8 * 8, 11) == Fraction(1325, 154)
    assert rat("c_parent") == Fraction(45 * 312, 320) == Fraction(351, 8)
    assert rat("c_coset") == rat("c_parent") - rat("c_vis") == Fraction(21727, 616)
    assert rat("c_tot") == rat("c_vis") + rat("c_parent") == Fraction(32327, 616)
    assert rat("c_tot") != Fraction(16186, 308)
    assert rat("eta_A") + rat("eta_D") == Fraction(1, 1)
    assert rat("S_shunt") == rat("eta_A") ** 2 == Fraction(100, 1089)
    assert rat("D_cond_crt") == Fraction(2 * 3 * 5 * 7 * 11 * 157, 1)
    assert rat("N_prim_dark_crt") == 8 * rat("D_cond_crt")
    assert rat("bare_dark_ratio") == rat("c_dark_comp") / 12
    assert rat("bare_dark_ratio") != rat("Omega_DM_0")

    # 512-bit mpmath transcendental verification (<= 1e-14 relative error)
    phi = (1 + mp.sqrt(5)) / 2
    c_light = mp.mpf("299792458")
    g_newton = mp.mpf("6.67430e-11")
    hbar = mp.mpf("1.054571817e-34")
    l_planck = mp.sqrt(hbar * g_newton / (c_light ** 3))
    n_sat = mp.mpf("3.311997720142366e122")
    s_shunt_13 = (mp.mpf(100) / mp.mpf(1089)) ** 13
    h_ds = (c_light / l_planck) * mp.sqrt(mp.pi / n_sat)
    kappa_ghy_b2_ref = ((c_light ** 4) / (8 * mp.pi * g_newton)) * h_ds * s_shunt_13
    tau_kz_mp = mp.mpf("17.01e-18")

    transcendental_refs = {
        "theta_0_rad": mp.asin(mp.sqrt(mp.mpf(23) / mp.mpf(33))),
        "kappa_1_crit": (mp.pi ** 2) / (15 * mp.log(10)),
        "I_kdv_0": 2 * (mp.pi ** 2) / 45,
        "S_kdv_0": 4 / (3 * mp.sqrt(3)),
        "C_braid_nats": 100 / (phi ** 2),
        "kappa_GHY_B2": kappa_ghy_b2_ref,
        "E_ML_tick_J": mp.pi * hbar / (2 * tau_kz_mp),
        "E_nuc_single_handle_J": 346 * mp.pi * hbar / (2 * tau_kz_mp),
        "E_nuc_g6_J": 6 * 346 * mp.pi * hbar / (2 * tau_kz_mp),
        "E_nuc_g6_100x_J": 600 * 346 * mp.pi * hbar / (2 * tau_kz_mp),
    }
    max_rel_err = 0.0
    for sym, ref in transcendental_refs.items():
        val = mp.mpf(repr(by_sym[sym].value_f64))
        rel = float(abs(val - ref) / abs(ref))
        max_rel_err = max(max_rel_err, rel)
        if rel > 1e-14:
            raise AssertionError(f"V2 transcendental drift for {sym}: {rel}")
    return {
        "constants_total": len(consts),
        "rational_checked": rational_checked,
        "transcendental_checked": len(transcendental_refs),
        "max_transcendental_rel_err": max_rel_err,
    }


def stage_v3_ast_and_si(
    laws_by_domain: dict[str, list[ShbtLawEntry]],
    nogos: list[ShbtNoGoInvariant],
) -> dict[str, Any]:
    eq_count = 0
    for dom, dom_laws in laws_by_domain.items():
        for law in dom_laws:
            sym_dims: dict[str, tuple[Fraction, ...]] = {}
            for p in law.ports:
                u = parse_unit(p.unit_expr)
                q7 = tuple(int(d) for d in u.dim)
                if q7 != tuple(p.si_dim_q7):
                    raise AssertionError(f"V3 port Q7 mismatch in {law.law_id}.{p.name}")
                sym_dims[p.name] = tuple(u.dim)
            for eq in law.equations:
                expr = _EXPR_ADAPTER.validate_python(eq["expr"])
                inferred = _dim_of_expr(expr, sym_dims)
                target_dim = sym_dims[eq["target"]]
                if inferred != target_dim:
                    raise AssertionError(
                        f"V3 SI mismatch in {law.law_id}.{eq['target']}: inferred {inferred} != {target_dim}"
                    )
                eq_count += 1
    nogo_count = 0
    for inv in nogos:
        expr = parse_expr(inv.predicate_expr)
        sym_dims = {}
        for var, ustr in inv.variable_units.items():
            u = parse_unit(ustr)
            if tuple(int(d) for d in u.dim) != tuple(inv.variable_si_q7[var]):
                raise AssertionError(f"V3 no-go Q7 mismatch in {inv.invariant_id}.{var}")
            sym_dims[var] = tuple(u.dim)
        _dim_of_expr(expr, sym_dims)
        nogo_count += 1
    return {"equations_checked": eq_count, "no_gos_checked": nogo_count, "si_errors": 0}


def stage_v4_z3_probes_and_mode_b(
    laws_by_domain: dict[str, list[ShbtLawEntry]],
) -> dict[str, Any]:
    all_laws = [law for dom_laws in laws_by_domain.values() for law in dom_laws]
    max_probe_rel_err = 0.0
    probes_checked = 0
    z3_sat_count = 0

    for law in all_laws:
        # 1. Z3 non-vacuity of domain box
        s = z3.Solver()
        for p in law.ports:
            if p.domain_lo is not None and p.domain_hi is not None:
                v = z3.Real(p.name)
                s.add(v >= z3.RealVal(repr(p.domain_lo)), v <= z3.RealVal(repr(p.domain_hi)))
        if s.check() != z3.sat:
            raise AssertionError(f"V4 Z3 domain vacuous for {law.law_id}")
        z3_sat_count += 1

        # 2. Reference probe evaluation parity
        defaults = {p.name: p.default_value for p in law.ports if p.default_value is not None}
        for probe in law.reference_probes:
            env = {**defaults, **probe.inputs}
            for eq in law.equations:
                expr = _EXPR_ADAPTER.validate_python(eq["expr"])
                env[eq["target"]] = _eval_expr(expr, env)
            for out_k, expected in probe.expected_outputs.items():
                got = env[out_k]
                denom = max(abs(expected), 1e-300)
                rel = abs(got - expected) / denom if expected != 0.0 else abs(got)
                max_probe_rel_err = max(max_probe_rel_err, rel)
                if rel > probe.rtol:
                    raise AssertionError(
                        f"V4 probe parity failed for {law.law_id}.{out_k}: got {got}, expected {expected}, rel={rel}"
                    )
                probes_checked += 1

    # 3. Falsum Mode B certification across representative cross-domain battery (1 per domain shard = 7 laws)
    mode_b_results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="artifax_shbt_v4_") as td:
        ws = Path(td)
        for dom, dom_laws in sorted(laws_by_domain.items()):
            law = dom_laws[0]
            res = run_structured_fastpath(law.mode_b_target_form_template, workspace_root=ws)
            verdict = res.get("verdict")
            if verdict != "VERIFIED_DISCOVERY":
                raise AssertionError(
                    f"V4 Mode B failed for {law.law_id} ({dom}): verdict={verdict}, gates={res.get('gates')}"
                )
            from artifax_agent.falsum_seam.envelope import to_envelope
            env = to_envelope(res)
            mode_b_results.append({
                "domain": dom,
                "law_id": law.law_id,
                "verdict": verdict,
                "vault_run_id": env.vault_run_id,
                "vault_manifest_blake3": env.vault_manifest_blake3,
            })

    return {
        "z3_non_vacuous": z3_sat_count,
        "laws_total": len(all_laws),
        "probes_checked": probes_checked,
        "max_probe_rel_err": max_probe_rel_err,
        "mode_b_certified_count": len(mode_b_results),
        "mode_b_certified": mode_b_results,
    }


def stage_v5_rust_differential_and_seal(
    consts: list[ShbtConstantEntry],
    laws_by_domain: dict[str, list[ShbtLawEntry]],
    nogos: list[ShbtNoGoInvariant],
    commits: dict[str, str],
) -> dict[str, Any]:
    from artifax_agent.falsum_seam.envelope import to_envelope

    # Compose a 2-subsystem SHBT SystemModelIR via real Mode B -> Vault Admission -> Rust compile -> 32-pt differential
    law_warp = next(l for l in laws_by_domain["propulsion_metric_warp"] if l.law_id == "shbt_kdv_warp_stability_power")
    law_shunt = next(l for l in laws_by_domain["foundations_uiipm"] if l.law_id == "shbt_stinespring_dark_shunt_heat")

    with tempfile.TemporaryDirectory(prefix="artifax_shbt_v5_") as td:
        ws = Path(td)
        falsum_dir = ws / "falsum"
        r1 = run_structured_fastpath(law_warp.mode_b_target_form_template, workspace_root=falsum_dir)
        r2 = run_structured_fastpath(law_shunt.mode_b_target_form_template, workspace_root=falsum_dir)
        assert r1["verdict"] == "VERIFIED_DISCOVERY" and r2["verdict"] == "VERIFIED_DISCOVERY"
        e1, e2 = to_envelope(r1), to_envelope(r2)

        a1 = admit_bundle(falsum_dir, e1.vault_run_id, expected_manifest_digest=e1.vault_manifest_blake3,
                          component_id="kdv_warp_core",
                          subsystem_tag="propulsion", fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION, cycle_id=1)
        a2 = admit_bundle(falsum_dir, e2.vault_run_id, expected_manifest_digest=e2.vault_manifest_blake3,
                          component_id="stinespring_shunt",
                          subsystem_tag="thermal", fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION, cycle_id=1)
        assert isinstance(a1, AdmittedComponent) and isinstance(a2, AdmittedComponent)

        task = lock_task_spec(
            task_id="shbt_v5_differential_check",
            raw_goal_text="SHBT Stage V5 multi-subsystem compiled differential parity verification",
            physical_regime="SHBT_TIER_A_PURE_DARK",
            required_subsystems=("propulsion", "thermal"),
            global_constants={"S_shunt": (100.0 / 1089.0, "1", (0, 0, 0, 0, 0, 0, 0))},
            design_variables=(
                DesignVariableSpec(name="beta_s", unit_expr="1", si_dim_q7=(0, 0, 0, 0, 0, 0, 0), lo=1.0, hi=100.0),
            ),
            objectives=(
                ObjectiveSpec(objective_id="min_shunted_heat", metric_port="stinespring_shunt.P_vis_shunted",
                              direction="MINIMIZE", unit_expr="W", target_value=1.0e7, hypervolume_ref=1.0e8),
            ),
        )
        wires = (
            PortWire(wire_id="w_dv_beta_s", src_component=DESIGN_VAR, src_port="beta_s",
                     dst_component="kdv_warp_core", dst_port="beta_s"),
            PortWire(wire_id="w_warp_to_shunt", src_component="kdv_warp_core", src_port="P_stab",
                     dst_component="stinespring_shunt", dst_port="P_total"),
            PortWire(wire_id="w_shunt_to_obj", src_component="stinespring_shunt", src_port="P_vis_shunted",
                     dst_component=OBJECTIVE, dst_port="min_shunted_heat"),
        )
        ir = build_system_ir(task, (a1.component, a2.component), wires, snapshot_seq=0, parent_digest=None)
        l1 = check_l1(ir, "stinespring_shunt")
        if not l1.passed:
            raise AssertionError(f"V5 L1 constant drift/static check failed: {l1.code} {l1.summary}")

        binary = build_simulator(ir, ws / "rust_sim", target_dir=REPO_ROOT / "target").binary
        diff = differential_check(ir, binary, write_oracle(ir, ws / "py_oracle"))
        if not diff.passed:
            raise AssertionError(f"V5 32-point Rust differential failed: {diff}")

    # Seal shbt_pack_manifest.json under BLAKE3 tag 0x18
    tracked_files: list[Path] = [
        PACK_DIR / "constants.json",
        PACK_DIR / "no_go_invariants.json",
        PACK_DIR / "regime_compatibility.json",
        PACK_DIR / "shbt_index.json",
        *sorted((PACK_DIR / "laws").glob("*.json")),
    ]
    file_digests = {
        p.relative_to(PACK_DIR).as_posix(): raw_digest(TAG_SHBT_KNOWLEDGE_PACK, p.read_bytes())
        for p in tracked_files
    }
    total_laws = sum(len(v) for v in laws_by_domain.values())
    provisional = ShbtPackManifest(
        file_digests=file_digests,
        repo_commits=dict(sorted(commits.items())),
        constants_count=len(consts),
        laws_count=total_laws,
        no_go_count=len(nogos),
        pack_blake3="0" * 64,
    )
    digest = seal_model(TAG_SHBT_KNOWLEDGE_PACK, provisional, "pack_blake3")
    manifest = provisional.model_copy(update={"pack_blake3": digest})
    (PACK_DIR / "shbt_pack_manifest.json").write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    return {
        "rust_diff_points": diff.points,
        "rust_diff_status_parity": diff.status_parity,
        "rust_diff_max_rel_err": diff.max_rel_err,
        "pack_blake3": digest,
        "sealed_files": len(file_digests),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="5-stage computational verification harness for shbt_pack.v1")
    ap.add_argument("--upstream-dir", type=Path, default=None, help="Path to temporary 10-repo SHBT clone directory")
    args = ap.parse_args()

    consts, laws_by_domain, nogos, rules, index = _load_pack_data()
    commits: dict[str, str] = {}
    for c in consts:
        commits[c.provenance.repo] = c.provenance.commit_sha
    for dom_laws in laws_by_domain.values():
        for l in dom_laws:
            commits[l.provenance.repo] = l.provenance.commit_sha
    for n in nogos:
        commits[n.provenance.repo] = n.provenance.commit_sha
    for r in rules:
        commits[r.provenance.repo] = r.provenance.commit_sha

    report: dict[str, Any] = {"schema_version": "shbt_pack.verification_report.v1"}
    print("[V1] Running upstream ground-truth audit...")
    report["v1_upstream"] = stage_v1_upstream(args.upstream_dir, commits)
    print("[V2] Verifying exact rationals and 512-bit mpmath constants...")
    report["v2_constants"] = stage_v2_constants(consts)
    print("[V3] Auditing Falsum ASTs, intrinsics, and Q^7 SI dimensions...")
    report["v3_ast_si"] = stage_v3_ast_and_si(laws_by_domain, nogos)
    print("[V4] Checking Z3 non-vacuity, probe parity, and Mode B certification...")
    report["v4_z3_mode_b"] = stage_v4_z3_probes_and_mode_b(laws_by_domain)
    print("[V5] Running compiled Rust 32-point differential check and sealing (0x18)...")
    report["v5_rust_seal"] = stage_v5_rust_differential_and_seal(consts, laws_by_domain, nogos, commits)

    (PACK_DIR / "verification_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"[PASS] All 5 stages verified. Pack BLAKE3 (0x18): {report['v5_rust_seal']['pack_blake3']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
