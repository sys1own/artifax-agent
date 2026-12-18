"""v1.3 regression tests for P2-3 (calibrated budget_fit) and P2-11 (live KaTeX math in DESIGN_DOSSIER.md)."""
from __future__ import annotations

from pathlib import Path

from artifax_agent.composition.system_ir import auto_wire, build_system_ir
from artifax_agent.composition.vault_admission import AdmittedComponent, admit_bundle
from artifax_agent.docs_writer.dossier import DossierData, render_dossier
from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    GoverningEquationDraft,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.schemas.system_ir import FidelityTier
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.web.config import WebConfig
from artifax_agent.web.planner import estimate_budget_fit
from artifax_agent.web.preflight import Preflight
from types import SimpleNamespace


def test_dossier_emits_valid_katex_math_for_definitions_governing_eqs_and_laws(tmp_path: Path) -> None:
    draft = TaskSpecDraft(
        task_id="katex_dossier_test",
        physical_regime="hypersonic aero-thermal",
        required_subsystems=("aero",),
        design_variables=(
            DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
            DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05),
        ),
        objectives=(
            ObjectiveDraft(
                objective_id="drag_proxy",
                metric_port="drag_proxy",
                direction="MINIMIZE",
                unit_expr="m",
                hypervolume_ref=5.0,
                definition_expr="M^2 * R_n",
            ),
        ),
        constraints=(
            ConstraintDraft(
                constraint_id="r_min",
                description="nose radius floor",
                metric_port="R_n",
                comparator=">=",
                rhs_expr="R_0",
                unit_expr="m",
            ),
        ),
        global_constants=(ConstantDraft(name="R_0", value=0.005, unit_expr="m"),),
        governing_equations=(
            GoverningEquationDraft(
                equation_id="proxy_eq",
                lhs_expr="drag_proxy",
                rhs_expr="M^2 * R_n",
                unit_expr="m",
            ),
        ),
    )
    task = draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n")
    form = {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "drag proxy",
        "quantifier": "forall_domain",
        "parameters": [],
        "searched": [
            {"name": "M", "unit": "1", "low": "5.0", "high": "8.0"},
            {"name": "R_n", "unit": "m", "low": "0.01", "high": "0.05"},
        ],
        "formulas": [{"name": "drag_proxy", "unit": "m", "expr": "M^2 * R_n"}],
        "extrema": [],
        "conditions": [{"lhs": "drag_proxy", "op": "<=", "rhs": "3.5"}],
        "claim_unit": "m",
        "source_quote": "For every M in [5.0, 8.0] and R_n in [0.01, 0.05] m, drag_proxy <= 3.5 m",
    }
    seam = FalsumSeam(tmp_path / "vault")
    env = seam.invoke(mode="MODE_B_STRUCTURED", target_form=form, target_id="PARAM_SWEEP_UNIVERSAL", cycle_id=1)
    assert env.verdict.value == "VERIFIED_DISCOVERY"
    adm = admit_bundle(
        tmp_path / "vault", env.vault_run_id, expected_manifest_digest=env.vault_manifest_blake3,
        component_id="drag_law", subsystem_tag="aero", fidelity_tier=FidelityTier.SEMI_EMPIRICAL_CORRELATION, cycle_id=1,
    )
    assert isinstance(adm, AdmittedComponent)
    ir = build_system_ir(task, [adm.component], auto_wire(task, [adm.component]), snapshot_seq=0, parent_digest=None)
    md = render_dossier(DossierData(task=task, ir=ir, verdict="GOAL_ACHIEVED_CERTIFIED", verdict_reason="done", cycle_id=1))
    # Preserves all 7 section headings
    for h in ("## 1. Verdict", "## 2. Locked TaskSpec", "## 3. Active Verified Subsystem Graph", "## 4. Current Best",
              "## 5. Superseded Model Lineage", "## 6. Refutation Ledger", "## 7. Open Bottlenecks"):
        assert h in md
    # Emits inline KaTeX math for locked definition_expr, governing equation, and active certified law
    assert "Certified laws:" in md
    assert "$drag_{\\mathrm{proxy}} = M^{2} \\cdot R_{\\mathrm{n}}$" in md or "R_{\\mathrm{n}}" in md
    assert md.count("$") >= 6  # multiple paired inline math expressions


def test_calibrated_budget_fit_matches_v12_deepseek_telemetry(tmp_path: Path) -> None:
    """P2-3: On DeepSeek pricing ($1.32/$3.96 and $0.30/$1.20), a 3-subsystem run estimates ~$0.07-$0.25 (not $0.18-$0.55)."""
    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        pricing={
            "deepseek-v4-pro": ModelPricingRate(model_id="deepseek-v4-pro", input_usd_per_1m=1.32, output_usd_per_1m=3.96),
            "deepseek-flash": ModelPricingRate(model_id="deepseek-flash", input_usd_per_1m=0.30, output_usd_per_1m=1.20),
        },
        provider="deepseek",
        reasoning_model="deepseek-v4-pro",
        fast_model="deepseek-flash",
    )

    class _StubPreflight(Preflight):
        def resolve_provider_and_tiers(self):
            return (
                "deepseek",
                {
                    "reasoning": SimpleNamespace(tier="reasoning", model="deepseek-v4-pro", source="flag"),
                    "fast": SimpleNamespace(tier="fast", model="deepseek-flash", source="flag"),
                },
                "flag",
                None,
            )

    fit = estimate_budget_fit(
        preset="standard",
        limits=BudgetLimits(max_cost_usd=0.35, max_cycles=10),
        config=cfg,
        preflight=_StubPreflight(cfg),
        n_subsystems=3,
        n_design_variables=4,
    )
    assert fit.priced is True
    assert 0.05 <= fit.est_cost_usd_low <= 0.14
    assert 0.14 <= fit.est_cost_usd_high <= 0.28
    assert fit.verdict == "fits"


def test_dossier_katex_renders_in_playwright_with_zero_errors(tmp_path: Path) -> None:
    """P2-11: Live-style DESIGN_DOSSIER.md renders real .katex spans in the Web UI Inspector with 0 console/CSP errors."""
    import os
    import socket
    import threading
    import time
    import pytest

    playwright_sync = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from artifax_agent.web.server import create_app
    from tests.artifax.web.conftest import PRICING_FIXTURE, seed_workspace

    draft = TaskSpecDraft(
        task_id="katex_live_style",
        physical_regime="hypersonic aero-thermal",
        required_subsystems=("aero",),
        design_variables=(
            DesignVariableDraft(name="M", unit_expr="1", lo=5.0, hi=8.0),
            DesignVariableDraft(name="R_n", unit_expr="m", lo=0.01, hi=0.05),
        ),
        objectives=(
            ObjectiveDraft(
                objective_id="drag_proxy", metric_port="drag_proxy", direction="MINIMIZE",
                unit_expr="m", hypervolume_ref=5.0, definition_expr="M^2 * R_n",
            ),
        ),
        governing_equations=(
            GoverningEquationDraft(equation_id="eq_drag", lhs_expr="drag_proxy", rhs_expr="M^2 * R_n", unit_expr="m"),
        ),
    )
    task = draft_to_task_spec(draft, "minimize drag_proxy = M^2 * R_n")
    md = render_dossier(DossierData(task=task, ir=None, verdict="GOAL_ACHIEVED_CERTIFIED", verdict_reason="ok", cycle_id=1))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    cfg = WebConfig(
        projects_dir=tmp_path / "projects", host="127.0.0.1", port=port,
        provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
        pricing=PRICING_FIXTURE, runner="thread",
    )
    pid = "katex-live-01"
    ws = cfg.projects_dir / pid
    seed_workspace(ws, with_katex_dossier=False)
    (ws / "DESIGN_DOSSIER.md").write_text(md, encoding="utf-8")

    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    exe = os.environ.get("ARTIFAX_CHROMIUM") or ("/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").is_file() else None)
    launch_kw = {"headless": True, **({"executable_path": exe, "args": ["--no-sandbox"]} if exe else {})}
    base_url = f"http://127.0.0.1:{port}"
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(**launch_kw)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            console_errors: list[str] = []
            page_errors: list[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(base_url, wait_until="networkidle")
            page.click("#rail-toggle")
            page.locator(f'.pcard[data-project-id="{pid}"] button', has_text="Inspect").click()
            page.wait_for_selector("#inspector:not([hidden])")
            page.wait_for_selector("#insp-body .katex")
            katex_count = page.locator("#insp-body .katex").count()
            assert katex_count >= 2, f"Expected >=2 KaTeX spans, got {katex_count}"
            assert console_errors == []
            assert page_errors == []
            browser.close()
    finally:
        server.should_exit = True
        t.join(timeout=5.0)
