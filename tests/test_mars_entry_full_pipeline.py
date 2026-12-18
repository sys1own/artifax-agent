"""Hermetic end-to-end Mars entry pipeline (RK4 ballistic kinematics + Sutton-Graves stagnation heating).

Everything is offline: the sealed blueprint is a fixed 2-contract Python kernel, literature search is faked and the
kernel runs in the isolated child-process runner. No LLM calls. The flat single-stage pipeline replaces the legacy
two-stage accretion: both contracts run against one unified kernel.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Tuple

import pytest

from hypo_verify.research.pipeline import HypothesisPipeline
from hypo_verify.runtime.kernel_runner import IsolatedKernelRunner
from hypo_verify.schemas.research import ResearchBlueprint

# State layout: [h_m, v_m_s, gamma_rad, peak_decel_g, heat_load_J_m2,
#                heat_flux_W_m2, h_peak_m]
INITIAL_STATE = [150000.0, 4000.0, -0.45, 0.0, 0.0, 0.0, 150000.0]
DT = 0.05
STEPS = 2000

STAGE1_KINEMATICS = '''
import math

G0 = 3.71
R_MARS = 3396000.0
H_SCALE = 11100.0
RHO0 = 0.020
CD = 1.8
AREA = 1.54
MASS = 3000.0
R_N = 0.7


def density(h):
    return RHO0 * math.exp(-h / H_SCALE)


def drag_force(v, h):
    rho = density(h)
    return 0.5 * rho * v * v * CD * AREA


def dh_dt(h, v, gamma):
    return v * math.sin(gamma)


def dv_dt(h, v, gamma):
    drag = drag_force(v, h)
    g_local = G0 * (R_MARS / (R_MARS + h)) ** 2
    return -drag / MASS - g_local * math.sin(gamma)


def dg_dt(h, v, gamma):
    g_local = G0 * (R_MARS / (R_MARS + h)) ** 2
    return (v / (R_MARS + h)) * math.cos(gamma) - g_local * math.cos(gamma) / max(v, 1.0)


def simulation_step(buf, dt):
    state = buf.data
    h = state[0]
    v = state[1]
    gamma = state[2]
    a_max = state[3]
    h_peak = state[6]

    k1_v, k1_gamma, k1_h = dv_dt(h, v, gamma), dg_dt(h, v, gamma), dh_dt(h, v, gamma)
    k2_v, k2_gamma, k2_h = dv_dt(h + 0.5 * dt * k1_h, v + 0.5 * dt * k1_v, gamma + 0.5 * dt * k1_gamma), dg_dt(h + 0.5 * dt * k1_h, v + 0.5 * dt * k1_v, gamma + 0.5 * dt * k1_gamma), dh_dt(h + 0.5 * dt * k1_h, v + 0.5 * dt * k1_v, gamma + 0.5 * dt * k1_gamma)
    k3_v, k3_gamma, k3_h = dv_dt(h + 0.5 * dt * k2_h, v + 0.5 * dt * k2_v, gamma + 0.5 * dt * k2_gamma), dg_dt(h + 0.5 * dt * k2_h, v + 0.5 * dt * k2_v, gamma + 0.5 * dt * k2_gamma), dh_dt(h + 0.5 * dt * k2_h, v + 0.5 * dt * k2_v, gamma + 0.5 * dt * k2_gamma)
    k4_v, k4_gamma, k4_h = dv_dt(h + dt * k3_h, v + dt * k3_v, gamma + dt * k3_gamma), dg_dt(h + dt * k3_h, v + dt * k3_v, gamma + dt * k3_gamma), dh_dt(h + dt * k3_h, v + dt * k3_v, gamma + dt * k3_gamma)

    h_new = h + dt * (k1_h + 2.0 * k2_h + 2.0 * k3_h + k4_h) / 6.0
    v_new = v + dt * (k1_v + 2.0 * k2_v + 2.0 * k3_v + k4_v) / 6.0
    gamma_new = gamma + dt * (k1_gamma + 2.0 * k2_gamma + 2.0 * k3_gamma + k4_gamma) / 6.0

    g_decel = drag_force(v_new, h_new) / MASS / 9.81
    state[0] = h_new
    state[1] = v_new
    state[2] = gamma_new
    state[3] = max(a_max, g_decel)
    if h_new > h_peak:
        state[6] = h_new
'''

STAGE2_HEATING = '''
import math

K_SG = 1.83e-4


def stagnation_heat(v, h):
    rho = density(h)
    return K_SG * math.sqrt(rho / R_N) * v ** 3


def simulation_step(buf, dt):
    layer_1_step(buf, dt)
    data = buf.data
    q_s = stagnation_heat(data[1], data[0])
    data[5] = q_s
    data[4] = data[4] + q_s * dt
'''

# Stress source exercising every scientific construct the emitter must lower.
SCIENTIFIC_CONSTRUCTS = '''
import math

K = 2.5


def helper_norm(a, b):
    return math.sqrt(a ** 2 + b ** 2)


def simulation_step(buf, dt):
    state = buf.data
    x = buf[0]
    y = state[1]
    p, q = x * math.pi, y * math.e
    s = math.sin(p) + math.cos(q) + math.tan(0.1 * x)
    r = math.exp(-abs(x)) + math.log(1.0 + abs(y)) + math.fabs(s)
    t = math.atan2(y, x + 1.0)
    w = min(max(r, -10.0), 10.0) + helper_norm(x, y) / K
    acc = 0.0
    for i in range(3):
        acc = acc + w * 0.001
    state[0] = x + dt * (t + acc)
    state[1] = y - dt * x ** 2 * 0.01
    state[2] = s
    state[3] = r
'''


def _llm_blueprint_json() -> Dict[str, Any]:
    """Exact mocked LLM planner response (raw JSON dict)."""
    return {
        "blueprint_id": "mars_entry_rk4_sg",
        "title": "Mars Atmospheric Entry: RK4 Ballistic Kinematics & Sutton-Graves Heating",
        "falsifiable_hypothesis": ("A 3000 kg ballistic probe entering at 4 km/s, "
                                   "gamma=-0.45 rad stays below 40 g peak deceleration "
                                   "with finite stagnation heat load."),
        "search_queries": ["Mars entry Sutton-Graves", "Mars ballistic entry RK4"],
        "target_research_stages": 2,
        "stage_objectives": ["RK4 ballistic kinematics with exponential atmosphere",
                             "Sutton-Graves stagnation heating accretion"],
        "contracts": [
            {"contract_id": "c1_ballistic_kinematics", "target_backend": "cpp",
             "timeout_seconds": 60.0, "max_memory_mb": 1024,
             "initial_state": INITIAL_STATE, "dt": DT, "steps": STEPS,
             "invariants": [
                 # Feasible interval; impossible discovery bounds are tested separately.
                 {"variable_name": "peak_decel_g",
                  "assertion": "state[3] >= 0.0 and state[3] < 40.0",
                  "tolerance": 0.0},
                 {"variable_name": "velocity_monotone",
                  "assertion": "buf.data[1] <= initial_state[1]", "tolerance": 0.0},
                 {"variable_name": "finite_altitude",
                  "assertion": "math.isfinite(data[0]) and isfinite(state[2])",
                  "tolerance": 0.0},
                 {"variable_name": "bounded",
                  "assertion": "telemetry['final_max'] < 1e7", "tolerance": 0.0},
             ]},
            {"contract_id": "c2_heating_accretion", "target_backend": "cpp",
             "timeout_seconds": 60.0, "max_memory_mb": 1024,
             "initial_state": INITIAL_STATE, "dt": DT, "steps": STEPS,
             "invariants": [
                 # References heat slots that only exist after stage 2: would
                 # falsify Stage 1 if contract staging were broken.
                 {"variable_name": "heat_load_positive",
                  "assertion": "state[4] > 0.0 and math.isfinite(state[4])",
                  "tolerance": 0.0},
                 {"variable_name": "heat_flux_nonneg",
                  "assertion": "data[5] >= 0.0", "tolerance": 0.0},
             ]},
        ],
        "code_template": STAGE1_KINEMATICS,
        "variable_map": {"peak_decel_g": 3, "heat_load_J_m2": 4,
                         "heat_flux_W_m2": 5, "final_altitude_m": 0},
        "max_feedback_rounds": 2,
    }






class _FakeHit:
    def __init__(self, title: str) -> None:
        self.source = "arxiv"
        self.title = title
        self.year = 2024
        self.url = "https://arxiv.org/abs/2401.00001"
        self.summary = "Sutton-Graves constant k = 1.83e-4 for Mars CO2 atmosphere."


class _FakeSearch:
    def search(self, q: str, limit: int = 3) -> List[_FakeHit]:
        return [_FakeHit(f"Paper about {q}")][:limit]


def _collect_events() -> Tuple[List[Tuple[str, Dict[str, Any]]], Any]:
    events: List[Tuple[str, Dict[str, Any]]] = []

    async def cb(channel: str, payload: Dict[str, Any]) -> None:
        events.append((channel, payload))

    return events, cb


def _activity(events) -> List[Dict[str, Any]]:
    return [p for ch, p in events if ch == "activity_log" and p.get("event") == "activity"]


def _results(events) -> List[Dict[str, Any]]:
    return [p for ch, p in events if p.get("event") == "result"]












# The unified kernel: the legacy stage-1 kinematics (renamed layer_1_step) plus the stage-2 heating step.
UNIFIED_KERNEL = STAGE1_KINEMATICS.replace("def simulation_step(", "def layer_1_step(") + STAGE2_HEATING.replace("import math\n", "", 1)


def _mock_blueprint() -> ResearchBlueprint:
    raw = _llm_blueprint_json()
    # The unified state also carries the cumulative heat load (~3e7 J/m^2), so the legacy stage-1 sanity bound on the
    # largest state entry is re-calibrated; the physical invariants themselves are unchanged.
    for inv in raw["contracts"][0]["invariants"]:
        if inv["variable_name"] == "bounded":
            inv["assertion"] = "telemetry['final_max'] < 1e9"
    raw.update(code_template=UNIFIED_KERNEL, target_research_stages=1,
               stage_objectives=["RK4 kinematics with Sutton-Graves heating"], max_feedback_rounds=1)
    return ResearchBlueprint.model_validate(raw)


def _pipeline(tmp_path, cb):
    machine = HypothesisPipeline(tmp_path, progress_cb=cb, search_client=_FakeSearch())
    return machine


# -- Test 1: scientific constructs run in the isolated Python runner ---------------

def test_scientific_constructs_run_in_isolated_runner(tmp_path):
    runner = IsolatedKernelRunner(tmp_path / "scratch")
    first = runner.run_python(SCIENTIFIC_CONSTRUCTS, [0.3, 0.7, 0.0, 0.0], 0.01, 50)
    second = runner.run_python(SCIENTIFIC_CONSTRUCTS, [0.3, 0.7, 0.0, 0.0], 0.01, 50)
    assert first["finite"] and second["finite"]
    # Deterministic: two independent child processes agree bit-for-bit, and the kernel really advanced the state.
    assert first["state"] == second["state"]
    assert first["state"] != [0.3, 0.7, 0.0, 0.0]
    assert all(math.isfinite(v) for v in first["state"])


# -- Test 2: an impossible discovery bound is falsified, never reconciled -----------

@pytest.mark.asyncio
async def test_impossible_discovery_bound_is_falsified_without_reconciliation(tmp_path):
    events, cb = _collect_events()
    machine = _pipeline(tmp_path, cb)
    bp = _mock_blueprint()
    inv = bp.contracts[0].invariants[0]
    bp.contracts[0].invariants[0] = inv.model_copy(update={'assertion': 'state[3] >= 15.0 and state[3] < 40.0'})
    state = await machine.run(bp)
    assert state.status != "VERIFIED"
    assert not str(state.epistemic_verdict).startswith("VERIFIED_DISCOVERY")
    assert any(result['status'] == 'FALSIFIED' for result in _results(events))
    assert not any(activity['step'] == 'bound_reconciled' for activity in _activity(events))


# -- Test 3: full 2-contract Mars entry pipeline (offline) ---------------------------

