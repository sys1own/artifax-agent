"""Offline integrity tests for the sealed shbt_pack.v1 extension pack (tag 0x18).

Verifies:
1. shbt_pack_manifest.json (0x18) BLAKE3 seal and every shard file digest.
2. Exact rational identities (WZW levels, c_vis, c_parent, c_coset, c_tot, eta_A, eta_D, S_shunt, CRT rings).
3. Falsum AST parsing, intrinsic allow-list, and Q^7 SI dimensional homogeneity of 100% of extracted laws & no-go predicates.
4. Fail-closed rejection (ShbtPackTamperError, exit code 6) on a 1-byte tamper in constants.json or laws/*.json.
"""
from __future__ import annotations

import shutil
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from artifax_agent.extensions.shbt.loader import default_pack_dir, load_shbt_pack, verify_shbt_pack_seal
from artifax_agent.schemas.errors import ExitCode, ShbtPackTamperError
from artifax_agent.sim.lowering import INTRINSICS
from hypo_verify.ir.expr_ast import Binary, Call, Const, Expr, Sym, Unary, parse_expr
from hypo_verify.ir.function_registry import FUNCTION_REGISTRY
from hypo_verify.ir.units import parse_unit

_EXPR = TypeAdapter(Expr)


def _check_expr_dims(node: Expr, sym_dims: dict[str, tuple[Fraction, ...]]) -> tuple[Fraction, ...]:
    zero = tuple(Fraction(0) for _ in range(7))
    if isinstance(node, Const):
        return zero
    if isinstance(node, Sym):
        return sym_dims[node.name]
    if isinstance(node, Unary):
        return _check_expr_dims(node.arg, sym_dims)
    if isinstance(node, Binary):
        da, db = _check_expr_dims(node.lhs, sym_dims), _check_expr_dims(node.rhs, sym_dims)
        if node.op in ("add", "sub"):
            assert da == db, f"SI mismatch {da} vs {db}"
            return da
        if node.op == "mul":
            return tuple(x + y for x, y in zip(da, db))
        if node.op == "div":
            return tuple(x - y for x, y in zip(da, db))
        if node.op == "pow":
            assert db == zero
            if isinstance(node.rhs, Const):
                q = Fraction(int(node.rhs.num), int(node.rhs.den))
                return tuple(x * q for x in da)
            assert da == zero
            return zero
    if isinstance(node, Call):
        assert node.fn in FUNCTION_REGISTRY and node.fn in INTRINSICS
        ad = [_check_expr_dims(a, sym_dims) for a in node.args]
        if node.fn in ("abs", "min", "max"):
            assert all(d == ad[0] for d in ad[1:])
            return ad[0]
        if node.fn == "sqrt":
            return tuple(x / 2 for x in ad[0])
        assert all(d == zero for d in ad)
        return zero
    raise AssertionError(f"unsupported node {type(node)}")


def test_shbt_pack_manifest_0x18_and_exact_rationals() -> None:
    manifest = verify_shbt_pack_seal()
    assert manifest.schema_version == "shbt_pack.v1"
    assert len(manifest.pack_blake3) == 64
    pack = load_shbt_pack()
    assert pack.pack_blake3 == manifest.pack_blake3
    assert len(pack.laws_by_domain) == 7

    def rat(sym: str) -> Fraction:
        r = pack.constants[sym].exact_rational
        assert r is not None
        return Fraction(r[0], r[1])

    assert rat("c_vis") == Fraction(1325, 154)
    assert rat("c_parent") == Fraction(351, 8)
    assert rat("c_coset") == Fraction(21727, 616)
    assert rat("c_tot") == Fraction(32327, 616)
    assert rat("eta_A") == Fraction(10, 33)
    assert rat("eta_D") == Fraction(23, 33)
    assert rat("S_shunt") == Fraction(100, 1089)
    assert rat("h_max_tot") == Fraction(1225, 6)
    assert rat("D_cond_crt") == Fraction(362670, 1)
    assert rat("N_prim_dark_crt") == Fraction(2901360, 1)
    assert rat("bare_dark_ratio") == Fraction(1197103, 4352040)
    assert rat("Omega_DM_0") == Fraction(26, 100)


def test_all_extracted_laws_and_no_gos_parse_and_typecheck_in_q7_si() -> None:
    pack = load_shbt_pack()
    for law in pack.laws.values():
        sym_dims = {p.name: tuple(parse_unit(p.unit_expr).dim) for p in law.ports}
        for p in law.ports:
            assert tuple(int(d) for d in sym_dims[p.name]) == tuple(p.si_dim_q7)
        for eq in law.equations:
            expr = _EXPR.validate_python(eq["expr"])
            assert _check_expr_dims(expr, sym_dims) == sym_dims[eq["target"]]
    for inv in pack.no_go_invariants:
        expr = parse_expr(inv.predicate_expr)
        sym_dims = {v: tuple(parse_unit(u).dim) for v, u in inv.variable_units.items()}
        _check_expr_dims(expr, sym_dims)


@pytest.mark.parametrize("target_rel", ["constants.json", "laws/foundations_uiipm.json"])
def test_one_byte_tamper_rejected_fail_closed(tmp_path: Path, target_rel: str) -> None:
    dst = tmp_path / "shbt_pack"
    shutil.copytree(default_pack_dir(), dst)
    # Sanity: clean copy verifies
    assert verify_shbt_pack_seal(dst).pack_blake3 == verify_shbt_pack_seal().pack_blake3

    # Flip 1 byte in target file
    target = dst / target_rel
    raw = bytearray(target.read_bytes())
    raw[-2] ^= 0x01
    target.write_bytes(bytes(raw))

    with pytest.raises(ShbtPackTamperError) as exc_info:
        load_shbt_pack(dst)
    assert exc_info.value.code == "SHBT_PACK_TAMPER_ERROR"
    assert exc_info.value.exit_code == ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR
