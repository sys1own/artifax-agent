"""Zero-leakage isolation test for default STANDARD physics_profile mode.

Proves that running artifax-agent in default STANDARD mode (including a full subprocess E2E run
and StatelessCycleBrief / GroundingContext construction):
1. NEVER imports `artifax_agent.extensions.shbt.*`.
2. Injects zero SHBT strings into `StatelessCycleBrief` or `GroundingContext`.
3. Keeps `epistemic_scope == "STANDARD_PHYSICS"` and `shbt_pack_blake3 is None`.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from artifax_agent.composition.system_ir import lock_task_spec
from artifax_agent.control.cycle_brief import build_brief
from artifax_agent.falsum_seam.grounding import build_grounding
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_standard_mode_never_imports_shbt_extension_in_fresh_interpreter() -> None:
    code = (
        "import sys; "
        "from artifax_agent.composition.system_ir import lock_task_spec; "
        "from artifax_agent.control.cycle_brief import build_brief; "
        "from artifax_agent.falsum_seam.grounding import build_grounding; "
        "from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec; "
        "task = lock_task_spec(task_id='std_iso', raw_goal_text='conventional ramjet thrust', "
        "physical_regime='supersonic_airbreathing', required_subsystems=('inlet',), global_constants={}, "
        "design_variables=(DesignVariableSpec(name='M0', unit_expr='1', si_dim_q7=(0,0,0,0,0,0,0), lo=2.0, hi=4.0),), "
        "objectives=(ObjectiveSpec(objective_id='max_f', metric_port='inlet.pid', direction='MAXIMIZE', "
        "unit_expr='1', target_value=0.8, hypervolume_ref=0.0),)); "
        "assert task.physics_profile == 'STANDARD'; "
        "assert task.epistemic_scope == 'STANDARD_PHYSICS'; "
        "assert task.shbt_pack_blake3 is None; "
        "brief = build_brief(task, None, front=(), bottlenecks=(), refutations=(), phase='BUILD', directive='propose'); "
        "ground = build_grounding(task, None); "
        "assert 'SHBT' not in brief.text and 'CONDITIONAL_SHBT' not in brief.text; "
        "assert 'SHBT' not in ground.model_dump_json(); "
        "leaked = [m for m in sys.modules if 'extensions.shbt' in m]; "
        "assert not leaked, f'SHBT modules imported in STANDARD mode: {leaked}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STANDARD isolation failed:\n{proc.stderr}\n{proc.stdout}"


def test_standard_mode_brief_and_grounding_ignore_shbt_strings() -> None:
    task = lock_task_spec(
        task_id="std_ramjet_check",
        raw_goal_text="Design a conventional Mach 3 JP-7 ramjet",
        physical_regime="supersonic_airbreathing",
        required_subsystems=("inlet", "combustor"),
        global_constants={"gamma": (1.4, "1", (0, 0, 0, 0, 0, 0, 0))},
        design_variables=(
            DesignVariableSpec(name="M0", unit_expr="1", si_dim_q7=(0, 0, 0, 0, 0, 0, 0), lo=2.5, hi=4.0),
        ),
        objectives=(
            ObjectiveSpec(objective_id="max_pid", metric_port="inlet.pid", direction="MAXIMIZE",
                          unit_expr="1", target_value=0.75, hypervolume_ref=0.0),
        ),
    )
    # Even if a caller passes shbt_context, STANDARD mode refuses to inject it
    brief = build_brief(task, None, front=(), bottlenecks=(), refutations=(), phase="BUILD",
                        directive="propose inlet law", shbt_context="SHBT_INJECTION_ATTEMPT")
    assert "SHBT_INJECTION_ATTEMPT" not in brief.text
    assert "CONDITIONAL_SHBT_MODEL" not in brief.text
    ground = build_grounding(task, None, shbt_slice=None)
    assert "SHBT" not in ground.model_dump_json()
