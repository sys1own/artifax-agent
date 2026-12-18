"""Hand-authored `IntentCore` answers for corpus prompts (see `authored.py`). Domain-general: one per capability."""
from __future__ import annotations

from tests.audit.authored import claim, core, eq, fn, q

RESPONSES: dict[str, dict] = {}

# D: Gaussian tail exceedance, closed form over the exact normal CDF (desugared to erf at lowering).
RESPONSES["D_monte_carlo"] = core(
    scientific_domain="ENGINEERING_CTRL", problem_summary="Gaussian tail exceedance probability", archetype_hint="ALGEBRAIC_CLOSURE",
    quantities=[q("sigma", "V", "parameter", "1.5", sign="positive"), q("z_thr", "V", "parameter", "3.0"),
                q("p_exceed", "1", "observable")],
    equations=[eq("tail", "algebraic_explicit", "p_exceed", "1 - normal_cdf(z_thr / sigma)")],
    claims=[claim("p_exceed", "<", "0.03", "the probability that Z exceeds 3.0 V is below 0.03", "1",
                  quantifier="point_eval", time_scope="none")])

# A: damped oscillator, peak displacement magnitude over the closed window t in [3, 10] s (envelope ~0.04 m: claim is false).
RESPONSES["A_damped_oscillator_claim"] = core(
    scientific_domain="PHYSICS_THERMO", problem_summary="Damped oscillator window amplitude", independent_var="t", horizon_low="0",
    horizon_high="10", archetype_hint="ODE_PDE",
    quantities=[q("t", "s", "independent_var", "0"), q("x", "m", "state", "0.10"), q("v", "m/s", "state", "0"),
                q("m", "kg", "parameter", "1.0", sign="positive"), q("k", "N/m", "parameter", "25", sign="positive"),
                q("c", "N*s/m", "parameter", "0.6", sign="positive")],
    equations=[eq("kin", "ode", "d(x)/dt", "v"), eq("dyn", "ode", "d(v)/dt", "-(k * x + c * v) / m")],
    functionals=[fn("A_win", "abs_max", "x", "3", "10")],
    claims=[claim("A_win", "<", "0.02", "the displacement amplitude max |x(t)| over the window t in [3, 10] s stays below 0.02 m", "m")])


# P1: certified global maximum of P_L over the box, then an existence claim that reads it.
_P1_QUANTITIES = [q("V_s", "V", "parameter", "10"), q("R_s", "ohm", "parameter", "1.0"), q("R_2", "ohm", "parameter", "0.5"),
                  q("X_M", "ohm", "sweep_param", "", low="0.5", high="5"), q("R_L", "ohm", "sweep_param", "", low="0.1", high="100"),
                  q("I_1", "A", "observable"), q("P_L", "W", "observable"), q("eta", "1", "observable")]
_P1_EQUATIONS = [eq("source_current", "algebraic_explicit", "I_1", "V_s / (R_s + X_M^2 / (R_2 + R_L))"),
                 eq("load_power", "algebraic_explicit", "P_L", "X_M^2 * I_1^2 * R_L / (R_2 + R_L)^2"),
                 eq("efficiency", "algebraic_explicit", "eta", "P_L / (V_s * I_1)")]
_P1_BOX = [dict(symbol="X_M", low="0.5", high="5"), dict(symbol="R_L", low="0.1", high="100")]


def p1_core(eta_threshold: str = "0.60", quote_eta: str | None = None) -> dict:
    quote = ("Does there exist a pair in that box with $\\eta \\ge " + (quote_eta or eta_threshold) + "$ and $P_L \\ge 0.80\\,P_{L,\\max}$?")
    functional = dict(fn("P_Lmax", "global_max", "P_L"), box=_P1_BOX)
    return core(
        scientific_domain="ENGINEERING_CTRL", problem_summary="Inductive link efficiency versus power", archetype_hint="PARAM_SWEEP",
        quantities=_P1_QUANTITIES, equations=_P1_EQUATIONS, functionals=[functional],
        claims=[claim(f"eta >= {eta_threshold} and P_L >= 0.80 * P_Lmax", "", "", quote, "1", quantifier="exists_domain")])


RESPONSES["P1_wpt_exists"] = p1_core()


# B: empirical coefficients whose units the prompt does not state ("coefficient from aluminium"): the compiler infers them.
RESPONSES["B_optimum_design"] = core(
    scientific_domain="ENGINEERING_CTRL", problem_summary="Heat sink mass and conductance over a design box", archetype_hint="PARAM_SWEEP",
    quantities=[q("L", "cm", "sweep_param", "", low="5", high="20"), q("W", "cm", "sweep_param", "", low="2", high="10"),
                q("t", "cm", "sweep_param", "", low="0.2", high="2"),
                q("c_m", "unknown", "parameter", "0.4", sign="positive"), q("c_G", "unknown", "parameter", "3.0", sign="positive"),
                q("m", "g", "observable"), q("G", "W/K", "observable"),
                q("G_min", "W/K", "parameter", "0.5"), q("m_max", "g", "parameter", "150")],
    equations=[eq("mass", "algebraic_explicit", "m", "c_m * L * W * t"), eq("conductance", "algebraic_explicit", "G", "c_G * W * t / L")],
    claims=[claim("G >= G_min and m <= m_max", "", "", "G is at least 0.5 and m is at most 150", "1", quantifier="exists_domain")])
