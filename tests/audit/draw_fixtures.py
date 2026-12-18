"""Authors the hand-written draw fixtures: one per manifest target, each a correct form answer plus failure signatures
seen live (status report 4.3 and B2). Recorded live fixtures are files of their own and are never regenerated here.

    python -m tests.audit.draw_fixtures
"""
from __future__ import annotations

import copy
import json
from typing import Any

from hypo_verify.nl.target_schemas import EXAMPLES
from tests.audit.draw_replay import DRAWS_DIR, SCHEMA


def edit(operation: str, target: str, **over: str) -> dict[str, Any]:
    base = dict(operation=operation, target_id=target, unit="", role="", value_expr="", domain_low="", domain_high="",
                new_lhs="", new_rhs="", new_guard="", functional_op="", functional_target="", window_low="",
                window_high="", form="", rationale="replay")
    base.update(over)
    return base


def script(*edits: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "invar.edit_script.v1", "edits": list(edits), "residual_clarification": []}


def draw(label: str, payload: dict[str, Any] | None, **follow: Any) -> dict[str, Any]:
    return {"label": label, "payload": payload, **follow}


def changed(answer: dict[str, Any], **over: Any) -> dict[str, Any]:
    out = copy.deepcopy(answer)
    out.update(over)
    return out


def broken_formula(answer: dict[str, Any], index: int, expr: str, key: str = "formulas") -> dict[str, Any]:
    out = copy.deepcopy(answer)
    out[key][index]["expr"] = expr
    return out


def signatures(target: str, answer: dict[str, Any]) -> list[dict[str, Any]]:
    """Failure draws for one target, with the follow-up responses that a working repair or re-ask would give."""
    out: list[dict[str, Any]] = []
    # A quote that is not in the prompt: the fidelity gate must keep refusing it (no repair can edit a claim).
    if "source_quote" in answer:
        out.append(draw("quote-not-verbatim", changed(answer, source_quote="a paraphrase that is not in the prompt 123")))
    # An invalid comparator (`-`): rejected by the closed enum, recovered by one re-ask.
    for key in ("conditions", "claim", "requirement", "contrast_claim"):
        if key in answer:
            bad = copy.deepcopy(answer)
            row = bad[key][0] if isinstance(bad[key], list) else bad[key]
            row["op"] = "-"
            out.append(draw("comparator-dash", bad, reask=answer))
            break
    return out


def b2(label: str, broken: dict[str, Any], *repairs: dict[str, Any]) -> dict[str, Any]:
    return draw(label, broken, repairs=list(repairs))


def build() -> dict[str, dict[str, Any]]:
    fixtures: dict[str, dict[str, Any]] = {}
    for target, (prompt, answer) in EXAMPLES.items():
        draws = [draw("correct", answer), *signatures(target, answer)]
        if target == "PARAM_SWEEP_EXISTENCE":
            broken = broken_formula(answer, 0, "a + b + h_undeclared")
            draws.append(b2("repair-guesses-lhs-id", broken, script(edit("RewriteEquation", "L", new_rhs="a + b + h"))))
        if target == "PARAM_SWEEP_UNIVERSAL":
            broken = broken_formula(answer, 0, "u / (u + two)")
            draws.append(b2("repair-guesses-eq_y", broken, script(edit("RewriteEquation", "eq_y", new_rhs="u / (u + 2)")),
                            script(edit("RewriteEquation", "eq_w", new_rhs="u / (u + 2)"))))
        if target == "ODE_TRAJECTORY_CLAIM":
            broken = broken_formula(answer, 0, "-h_coef * (T_b - T_env)", key="rates")
            draws.append(b2("repair-guesses-state-id", broken,
                            script(edit("RewriteEquation", "eq_T_b", new_rhs="-h_c * (T_b - T_env)"))))
        if target == "FIXED_VALUE_CLAIM_CHECK":
            broken = broken_formula(answer, 0, "V_supply * R2 / (R1 + R2)")
            draws.append(b2("repair-guesses-eq_z_score", broken,
                            script(edit("RewriteEquation", "eq_z_score", new_rhs="V_in * R2 / (R1 + R2)")),
                            script(edit("RewriteEquation", "eq_v", new_rhs="V_in * R2 / (R1 + R2)"))))
        if target == "MONTE_CARLO_PROBABILITY_CONTRAST":
            hand = copy.deepcopy(answer)
            hand["estimands"][0]["target"] = "sum_{k=10}^{24} (binom_pmf(k, 24, 0.3))"
            draws.append(draw("pmf-sum-by-hand", hand, reask=answer))
            none = copy.deepcopy(answer)
            none["contrast_claim"]["positive"] = ""
            draws.append(draw("contrast-no-claim", none, reask=answer))
            unknown = copy.deepcopy(answer)
            unknown["estimands"][1]["target"] = "count_gain"
            draws.append(draw("contrast-undeclared-target", unknown, reask=answer))
        fixtures[f"authored_{target.lower()}"] = {
            "schema": SCHEMA, "name": f"authored_{target.lower()}", "target_id": target, "origin": "authored",
            "prompt": prompt, "draws": draws}
    return fixtures


def main() -> None:
    DRAWS_DIR.mkdir(parents=True, exist_ok=True)
    for name, fx in build().items():
        (DRAWS_DIR / f"{name}.json").write_text(json.dumps(fx, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(build())} authored fixtures")


if __name__ == "__main__":
    main()
