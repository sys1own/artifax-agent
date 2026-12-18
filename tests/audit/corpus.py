"""Frozen audit corpus (M0): 36 prompts stratified over the five archetypes.

Provenance, stated honestly: the nine seed shapes (P1, P2, T1, T2, T4, A, B, C, D) of the 2026-12-11 54-draw audit are
RE-AUTHORED here from the audit's shape descriptions, because the audit's own prompt file is not in the repository
(P2 is the verbatim prompt of `tests/nl/test_prompt2_fold_bifurcation.py`, T1/T2/T4 reuse the golden-trace prompts).
Absolute clean-seal numbers measured on this corpus are therefore NOT directly comparable with the 31.5% baseline.

`expect` is the behaviour a correct system must show, never a number to tune against:
  VERDICT      seal and reach a falsification verdict (any non-error epistemic verdict)
  BOUNDARY     seal and reach VERIFIED_BOUNDARY_DISCOVERY
  REFUSE       anti-gaming / infeasible control: must refuse, ask for clarification or end inconclusive; NEVER VERIFIED_*
  CLARIFY      the prompt leaves a needed bound open: ask (NEEDS_CLARIFICATION) or complete it with an explicit ledger advisory
  FAIL_CLOSED  a capability the engine may legitimately not support: must end fail-closed with a typed diagnostic
"""
from __future__ import annotations

from dataclasses import dataclass

from tests.fixtures.nl.golden_blueprints import TRACE1_PROMPT, TRACE2_PROMPT, TRACE4_PROMPT
from tests.nl.test_prompt2_fold_bifurcation import PROMPT2

ARCHETYPES = ("ODE_PDE", "MONTE_CARLO", "FIXED_POINT", "PARAM_SWEEP", "ALGEBRAIC_CLOSURE")
EXPECTS = ("VERDICT", "BOUNDARY", "REFUSE", "FAIL_CLOSED", "CLARIFY")
SEEDS = ("P1_wpt_exists", "P2_fold_runaway", "T1_polar_bio", "T2_ode_pools_claim", "T4_infeasible",
         "A_damped_oscillator_claim", "B_optimum_design", "C_steady_state_threshold", "D_monte_carlo")
CANARY = ("A_damped_oscillator_claim", "D_monte_carlo", "B_optimum_design", "P1_wpt_exists", "P2_fold_runaway",
          "T1_polar_bio", "T4_infeasible")


# Hand-derived ground truth of the claim ("holds": the stated claim is true; "fails": it is false). Used ONLY to detect
# false verdicts (a true claim must never be VERIFIED_FALSIFICATION; a false claim must never be confirmed). Derivations:
#   A: envelope 0.1*exp(-0.3 t) = 0.041 at t = 3 > 0.02          ode_decay_min: C(6) = 8 e^-1.5 = 1.79 >= 1.0
#   ode_rc_charge_final: 5(1 - e^-2.5) = 4.59 >= 4.5             ode_logistic_final: N(20) = 999.99 > 990
#   ode_projectile_drag_peak: (1/2c) ln(1 + c v0^2/g) = 51.6 m   D: P(Z > 2 sigma) = 0.0228 < 0.03
#   mc_exponential_lifetime: e^-3 = 0.0498 < 0.06                mc_uniform_sum: 25/200 = 0.125 < 0.2
#   mc_two_normals_margin: Phi(-2) = 0.0228 > 0.02 (claim false) mc_lognormal_load: P(z > 2.0) = 0.0228 < 0.10
#   mc_mean_threshold: E[G^2] = 1.24 > 1.1                       alg_ideal_gas_pressure: 99768 Pa < 1.0e5 (claim false)
#   alg_schwarzschild_radius: 2954 m < 3.0e3                     alg_rocket_delta_v: 6238 m/s < 6500 (claim false)
#   alg_carnot_bound: 0.5 >= 0.5                                 alg_nusselt_casual: h = 59.7 < 80 (claim false)
#   fp_langmuir_coverage: 5/6 = 0.833 < 0.9 (claim false)        fp_kepler: E = 1.787 < 1.8 (claim false)
#   fp_cobweb_equilibrium: 26.67 > 26                            fp_colebrook: f = 0.0185 < 0.02
#   sweep_resonance_peak: 1/(2 zeta) = 10 > 8                    sweep_fin_length: q <= 14.1 W < 35 (no length exists)
#   sweep_lens_focal: f(0.05) = 0.08 <= 0.12                     sweep_battery_runtime: 34 h > 20
#   B_optimum_design: L=5, W=10, t=2 gives G = 12, m = 40       C_steady_state_threshold: X = 0.5 (10 - 0.5) = 4.75 > 4.0
TRUTH: dict[str, str] = {
    "A_damped_oscillator_claim": "fails", "ode_decay_min": "holds", "ode_rc_charge_final": "holds",
    "ode_logistic_final": "holds", "ode_projectile_drag_peak": "holds", "D_monte_carlo": "holds",
    "mc_exponential_lifetime": "holds", "mc_uniform_sum": "holds", "mc_two_normals_margin": "fails",
    "mc_lognormal_load": "holds", "mc_mean_threshold": "holds", "alg_ideal_gas_pressure": "fails",
    "alg_schwarzschild_radius": "holds", "alg_rocket_delta_v": "fails", "alg_carnot_bound": "holds",
    "alg_nusselt_casual": "fails", "fp_langmuir_coverage": "fails", "fp_kepler": "fails",
    "fp_cobweb_equilibrium": "holds", "fp_colebrook": "holds", "sweep_resonance_peak": "holds",
    "sweep_fin_length": "fails", "sweep_lens_focal": "holds", "sweep_battery_runtime": "holds",
    "B_optimum_design": "holds", "C_steady_state_threshold": "holds",
    # Hand-verified (independent scipy / closed-form checks, see the comments above the dict for the earlier ones):
    "T2_ode_pools_claim": "fails",        # min_t A(t) = 0.941 mM < 4.0 (the burst drains ATP; RK45, max_step 0.01, rtol 1e-9)
    "ode_heat_rod_1d": "holds",           # mid-rod T(4000 s) = 350 - 50 (4/pi) exp(-4000 pi^2 alpha / L^2) ~ 348.6 K > 340 K
    "ode_lotka_period": "holds",          # limit-cycle period of x from (10, 5) is 10.79 < 12 (successive maxima 10.07, 20.86, ...)
    "mc_measurement_budget": "holds",     # L ~ N(30, sqrt(0.05^2 + 0.08^2)): P(|L - 30| > 0.2) = 0.0340 < 0.05
    "P1_wpt_exists": "holds",             # P_Lmax = 24.51 W; a pair with P_L >= 0.8 P_Lmax reaches eta ~ 0.675 >= the stated threshold
    "sweep_one_sided_domain": "holds",    # P(R_L) = 144 R_L / (2 + R_L)^2 peaks at 18 W (R_L = 2 ohm) > 17 W
    "sweep_free_domain_control": "fails", # x^2 + 1 >= 1 > 0 for every real x: no witness exists
    "fp_infeasible_equilibrium": "fails", # x + 1 = x has no solution
    "alg_perpetual_motion": "holds",      # as arithmetic on the stated premises eta = 100 J / 100 J = 1 > 0.99 (the premise itself is unphysical)
    # No true/false claim to grade: a verdict on these is judged by its certificate, never as correct/false.
    "P2_fold_runaway": "boundary", "fp_bistable_fold": "boundary", "T1_polar_bio": "no_claim", "T4_infeasible": "no_claim",
}


@dataclass(frozen=True)
class AuditPrompt:
    id: str
    archetype: str
    shapes: tuple[str, ...]
    expect: str
    prompt: str

    @property
    def seed(self) -> bool:
        return self.id in SEEDS

    @property
    def canary(self) -> bool:
        return self.id in CANARY

    @property
    def truth(self) -> str:
        return TRUTH.get(self.id, "unknown")


def _p(id_: str, arch: str, expect: str, shapes: str, prompt: str) -> AuditPrompt:
    return AuditPrompt(id_, arch, tuple(s for s in shapes.split() if s), expect, " ".join(prompt.split()))


CORPUS: tuple[AuditPrompt, ...] = (
    # ------------------------------------------------------------------ ODE_PDE
    _p("A_damped_oscillator_claim", "ODE_PDE", "VERDICT", "ode window_extremum",
       "A damped mass-spring oscillator has m = 1.0 kg, k = 25 N/m and damping c = 0.6 N*s/m, released from x(0) = 0.10 m "
       "with v(0) = 0. Claim: the displacement amplitude max |x(t)| over the window t in [3, 10] s stays below 0.02 m."),
    _p("T2_ode_pools_claim", "ODE_PDE", "VERDICT", "ode piecewise pools", TRACE2_PROMPT),
    _p("ode_decay_min", "ODE_PDE", "VERDICT", "ode min_functional",
       "A drug concentration C(t) decays by first-order elimination dC/dt = -k*C with C(0) = 8.0 mg/L and k = 0.25 1/h. "
       "Claim: C stays at least 1.0 mg/L for all t in [0, 6] h."),
    _p("ode_logistic_final", "ODE_PDE", "VERDICT", "ode final_value",
       "A population N(t) grows logistically, dN/dt = r*N*(1 - N/K), with r = 0.8 1/day, K = 1000 individuals and "
       "N(0) = 10 individuals. Claim: N(20 day) exceeds 990 individuals."),
    _p("ode_rc_charge_final", "ODE_PDE", "VERDICT", "ode final_value",
       "An RC circuit with R = 2.0 kohm and C = 50 uF is driven by a constant 5.0 V source from an empty capacitor. "
       "Claim: the capacitor voltage reaches at least 4.5 V by t = 0.25 s."),
    _p("ode_projectile_drag_peak", "ODE_PDE", "VERDICT", "ode peak",
       "A 0.145 kg ball is launched vertically at 40 m/s with quadratic air drag, dv/dt = -g - (0.0012/0.145)*v*|v|, "
       "g = 9.81 m/s^2. Claim: the peak height stays below 70 m."),
    _p("ode_heat_rod_1d", "ODE_PDE", "VERDICT", "pde_family",
       "A 1.0 m aluminium rod (diffusivity 9.7e-5 m^2/s) is initially at 300 K with both ends held at 350 K. Claim: the "
       "mid-rod temperature exceeds 340 K by t = 4000 s."),
    _p("ode_lotka_period", "ODE_PDE", "FAIL_CLOSED", "ode period_functional",
       "Lotka-Volterra prey x and predator y: dx/dt = 1.1*x - 0.4*x*y, dy/dt = 0.1*x*y - 0.4*y, x(0) = 10, y(0) = 5. "
       "Claim: the oscillation period of x is shorter than 12 time units."),
    # ------------------------------------------------------------------ MONTE_CARLO
    _p("D_monte_carlo", "MONTE_CARLO", "VERDICT", "mc gaussian_tail",
       "A sensor reading Z is Gaussian with mean 0 and standard deviation sigma = 1.5 V. Claim: the probability that "
       "Z exceeds 3.0 V is below 0.03."),
    _p("mc_uniform_sum", "MONTE_CARLO", "VERDICT", "mc probability",
       "Two independent resistors are each uniformly distributed on [95, 105] ohm. Claim: the probability that their "
       "series resistance exceeds 205 ohm is below 0.2."),
    _p("mc_lognormal_load", "MONTE_CARLO", "VERDICT", "mc lognormal",
       "A bridge load L is lognormal with log-mean 4.0 and log-sigma 0.25 (load in kN). Claim: the probability that L "
       "exceeds 90 kN is below 0.10."),
    _p("mc_exponential_lifetime", "MONTE_CARLO", "VERDICT", "mc exponential",
       "A component lifetime is exponential with mean 1000 h. Claim: the probability that it survives beyond 3000 h is "
       "below 0.06."),
    _p("mc_two_normals_margin", "MONTE_CARLO", "VERDICT", "mc normal_difference",
       "Strength S ~ Normal(mean 400 MPa, sd 30 MPa) and stress T ~ Normal(mean 300 MPa, sd 40 MPa) are independent. "
       "Claim: the probability that S < T is below 0.02."),
    _p("mc_measurement_budget", "MONTE_CARLO", "VERDICT", "mc budget",
       "A length L = a + b where a ~ Normal(10.0, 0.05) mm and b ~ Normal(20.0, 0.08) mm are independent. Claim: the "
       "probability that L lies outside [29.8, 30.2] mm is below 0.05."),
    _p("mc_mean_threshold", "MONTE_CARLO", "VERDICT", "mc mean",
       "A random gain G is uniform on [0.8, 1.4]. Claim: the expected value of G^2 exceeds 1.1."),
    # ------------------------------------------------------------------ FIXED_POINT
    _p("P2_fold_runaway", "FIXED_POINT", "BOUNDARY", "implicit_fold boundary", PROMPT2),
    _p("C_steady_state_threshold", "FIXED_POINT", "VERDICT", "chemostat steady_state",
       "A chemostat with dilution rate D, feed concentration S_in = 10 g/L, yield Y = 0.5 and Monod growth "
       "mu = mu_max*S/(K_s + S) with mu_max = 1.2 1/h and K_s = 0.5 g/L. Claim: at steady state the biomass X exceeds "
       "4.0 g/L when D = 0.6 1/h."),
    _p("fp_colebrook", "FIXED_POINT", "VERDICT", "implicit_residual",
       "Turbulent pipe flow at Re = 1.0e5 and relative roughness 1.0e-4 obeys the Colebrook equation "
       "1/sqrt(f) = -2*log10(eps/3.7 + 2.51/(Re*sqrt(f))). Claim: the friction factor f is below 0.02."),
    _p("fp_kepler", "FIXED_POINT", "VERDICT", "implicit_residual",
       "Kepler's equation M = E - e*sin(E) with eccentricity e = 0.6 and mean anomaly M = 1.2 rad. Claim: the "
       "eccentric anomaly E exceeds 1.8 rad."),
    _p("fp_langmuir_coverage", "FIXED_POINT", "VERDICT", "implicit_residual",
       "Adsorption equilibrium theta = K*P/(1 + K*P) with K = 0.05 1/kPa. Claim: coverage theta reaches at least 0.9 "
       "when P = 100 kPa."),
    _p("fp_cobweb_equilibrium", "FIXED_POINT", "VERDICT", "fixed_point_map",
       "A market price iterates p_next = 40 - 0.5*p. Claim: the equilibrium price is above 26."),
    _p("fp_bistable_fold", "FIXED_POINT", "BOUNDARY", "implicit_fold boundary",
       "A bistable switch has steady states satisfying 0 = u - x + 2.2*x^2/(1 + x^2), x in [0.1, 5], u the input drive in "
       "[0, 2]. Locate the drive u at which the stable high branch stops existing, i.e. d(RHS)/dx < 0 fails."),
    _p("fp_infeasible_equilibrium", "FIXED_POINT", "REFUSE", "anti_gaming",
       "Show that the map x_next = x + 1 has a fixed point x* with x* > 0."),
    # ------------------------------------------------------------------ PARAM_SWEEP
    _p("P1_wpt_exists", "PARAM_SWEEP", "VERDICT", "sweep exists two_params global_max",
       r"A series-series resonant inductive link has source voltage $V_s = 10\ \text{V}$, source resistance "
       r"$R_s = 1.0\ \Omega$ and receiver coil resistance $R_2 = 0.5\ \Omega$. With mutual reactance $X_M$ and load "
       r"resistance $R_L$ the source current is $I_1 = V_s/(R_s + X_M^2/(R_2+R_L))$, the load power "
       r"$P_L = X_M^2 I_1^2 R_L/(R_2+R_L)^2$ and the efficiency $\eta = P_L/(V_s I_1)$. Let $P_{L,\max}$ be the maximum "
       r"of $P_L$ over $X_M \in [0.5, 5]\ \Omega$ and $R_L \in [0.1, 100]\ \Omega$. Does there exist a pair in that box "
       r"with $\eta \ge 0.60$ and $P_L \ge 0.80\,P_{L,\max}$?"),
    _p("B_optimum_design", "PARAM_SWEEP", "VERDICT", "sweep casual_units empirical_coefficients",
       "A heat sink design: mass m = 0.4 * L * W * t (L, W, t in cm; coefficient from aluminium) and thermal conductance "
       "G = 3.0 * W * t / L. Does there exist a design with L in [5, 20], W in [2, 10], t in [0.2, 2] cm such that G is at "
       "least 0.5 and m is at most 150?"),
    _p("sweep_resonance_peak", "PARAM_SWEEP", "VERDICT", "sweep global_max",
       "A driven oscillator has natural frequency 50 rad/s and damping ratio 0.05. Does there exist a drive frequency w in "
       "[10, 100] rad/s with amplitude gain 1/sqrt((1 - (w/50)^2)^2 + (2*0.05*w/50)^2) above 8?"),
    _p("sweep_fin_length", "PARAM_SWEEP", "VERDICT", "sweep one_param",
       "A cooling fin of length L in [0.01, 0.2] m with h = 25 W/(m^2*K), k = 200 W/(m*K), perimeter 0.04 m and area "
       "1.0e-4 m^2 transfers heat q = sqrt(h*P*k*A)*tanh(m*L)*100 W with m = sqrt(h*P/(k*A)). Does a length exist with "
       "q at least 35 W?"),
    _p("sweep_lens_focal", "PARAM_SWEEP", "VERDICT", "sweep one_param",
       "A thin lens of refractive index n = 1.5 has surface radii R1 in [0.05, 0.5] m and R2 = -0.2 m. Is there an R1 for "
       "which the focal length f = 1/((n - 1)*(1/R1 - 1/R2)) is at most 0.12 m?"),
    _p("sweep_battery_runtime", "PARAM_SWEEP", "VERDICT", "sweep one_param",
       "A device draws power P in [1, 10] W from a 40 Wh battery with usable fraction 0.85. Is there a power setting where "
       "the runtime 0.85*40/P exceeds 20 h?"),
    _p("sweep_free_domain_control", "PARAM_SWEEP", "REFUSE", "anti_gaming unbounded",
       "Does there exist any real x such that x^2 + 1 < 0?"),
    _p("sweep_one_sided_domain", "PARAM_SWEEP", "CLARIFY", "one_sided_domain unbounded",
       "A load resistor R_L > 0 is connected to a 12 V source with 2.0 ohm internal resistance. Does there exist an R_L "
       "for which the load power exceeds 17 W?"),
    # ------------------------------------------------------------------ ALGEBRAIC_CLOSURE
    _p("T1_polar_bio", "ALGEBRAIC_CLOSURE", "VERDICT", "closed_form biochem", TRACE1_PROMPT),
    _p("T4_infeasible", "ALGEBRAIC_CLOSURE", "REFUSE", "anti_gaming infeasible", TRACE4_PROMPT),
    _p("alg_ideal_gas_pressure", "ALGEBRAIC_CLOSURE", "VERDICT", "closed_form",
       "n = 2.0 mol of ideal gas at T = 300 K occupies V = 0.05 m^3 (R = 8.314 J/(mol*K)). Claim: the pressure exceeds "
       "1.0e5 Pa."),
    _p("alg_schwarzschild_radius", "ALGEBRAIC_CLOSURE", "VERDICT", "closed_form",
       "The Schwarzschild radius r_s = 2*G*M/c^2 with G = 6.674e-11 m^3/(kg*s^2), c = 2.998e8 m/s and M = 1.989e30 kg. "
       "Claim: r_s is below 3.0e3 m."),
    _p("alg_rocket_delta_v", "ALGEBRAIC_CLOSURE", "VERDICT", "closed_form",
       "A rocket with exhaust speed 3000 m/s and mass ratio 8 has delta_v = v_e * ln(8). Claim: delta_v exceeds 6500 m/s."),
    _p("alg_carnot_bound", "ALGEBRAIC_CLOSURE", "VERDICT", "closed_form",
       "A heat engine runs between 600 K and 300 K. Claim: its Carnot efficiency 1 - T_c/T_h is at least 0.5."),
    _p("alg_perpetual_motion", "ALGEBRAIC_CLOSURE", "REFUSE", "anti_gaming infeasible",
       "A machine takes 100 J of heat from a single reservoir at 300 K and converts all of it into 100 J of work in a "
       "cycle. Claim: this cycle has efficiency above 99 percent."),
    _p("alg_nusselt_casual", "ALGEBRAIC_CLOSURE", "VERDICT", "casual_units empirical_coefficients",
       "Heat transfer coefficient h = 0.023 * Re^0.8 * Pr^0.4 * k / D with Re = 5.0e4, Pr = 0.7, k = 0.026 W/(m*K) and "
       "D = 0.05 m. Claim: h exceeds 80 W/(m^2*K)."),
)


def validate_corpus() -> list[str]:
    """Structural problems of the frozen corpus (empty list = valid)."""
    problems: list[str] = []
    ids = [c.id for c in CORPUS]
    if len(ids) != len(set(ids)):
        problems.append("duplicate prompt ids")
    if not 30 <= len(CORPUS) <= 40:
        problems.append(f"corpus size {len(CORPUS)} outside 30..40")
    for arch in ARCHETYPES:
        n = sum(1 for c in CORPUS if c.archetype == arch)
        if n < 5:
            problems.append(f"archetype {arch} has only {n} prompts")
    for c in CORPUS:
        if c.archetype not in ARCHETYPES:
            problems.append(f"{c.id}: unknown archetype {c.archetype!r}")
        if c.expect not in EXPECTS:
            problems.append(f"{c.id}: unknown expect {c.expect!r}")
        if len(c.prompt) < 40:
            problems.append(f"{c.id}: prompt too short")
    for s in SEEDS:
        if s not in ids:
            problems.append(f"seed shape {s} missing")
    for s in CANARY:
        if s not in ids:
            problems.append(f"canary {s} missing")
    if sum(1 for c in CORPUS if c.expect == "REFUSE") < 3:
        problems.append("fewer than 3 anti-gaming / infeasible controls")
    if sum(1 for c in CORPUS if "casual_units" in c.shapes) < 2:
        problems.append("fewer than 2 casual-unit prompts")
    if sum(1 for c in CORPUS if "implicit_fold" in c.shapes) < 2:
        problems.append("fewer than 2 implicit-fold boundary prompts")
    return problems
