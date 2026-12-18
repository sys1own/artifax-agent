"""Authored prompts and Stage 2 forms for the four edge-case replays (zero LLM calls)."""
from __future__ import annotations

from tests.test_edge_case_fixes import _formula, _given, _head, _swept

# ---------------------------------------------------------------------------------------------------------------- Test 1
PARALLEL_PROMPT = (
    r"Consider a DC voltage source with open-circuit voltage $V_s = 10.0\ \text{V}$ and series internal resistance "
    r"$R_s = 4.0\ \Omega$ driving two parallel variable load resistors $R_a \in [2.0, 10.0]\ \Omega$ and "
    r"$R_b \in [2.0, 10.0]\ \Omega$. The combined parallel load resistance is $R_p = (R_a R_b) / (R_a + R_b)$, the "
    r"total circuit current is $I_{\text{tot}} = V_s / (R_s + R_p)$, the load terminal voltage is "
    r"$V_{\text{load}} = I_{\text{tot}} R_p$, and the total power delivered to the parallel load is "
    r"$P_{\text{load}} = V_{\text{load}} I_{\text{tot}}$. Does the load power satisfy $P_{\text{load}} \le 6.50\ "
    r"\text{W}$ for all resistances $R_a \in [2.0, 10.0]\ \Omega$ and $R_b \in [2.0, 10.0]\ \Omega$?")


def parallel_form(**overrides):
    form = dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="forall_domain",
        parameters=[_given("V_s", "V", "10.0"), _given("R_s", "ohm", "4.0")],
        searched=[_swept("R_a", "ohm", "2.0", "10.0"), _swept("R_b", "ohm", "2.0", "10.0")],
        formulas=[_formula("R_p", "ohm", "(R_a * R_b) / (R_a + R_b)"), _formula("I_tot", "A", "V_s / (R_s + R_p)"),
                  _formula("V_load", "V", "I_tot * R_p"), _formula("P_load", "W", "V_load * I_tot")],
        extrema=[], conditions=[dict(lhs="P_load", op="<=", rhs="6.50")], claim_unit="W",
        source_quote=r"Does the load power satisfy $P_{\text{load}} \le 6.50\ \text{W}$ for all resistances "
                     r"$R_a \in [2.0, 10.0]\ \Omega$ and $R_b \in [2.0, 10.0]\ \Omega$")
    form.update(overrides)
    return form


# ---------------------------------------------------------------------------------------------------------------- Test 2
TOGGLE_QUOTE = (r"Does this system admit a unique, locally asymptotically stable equilibrium $(x_1^*, x_2^*)$ within "
                r"the box $x_1 \in [0.1, 4.0]\ \text{mol/m}^3$ and $x_2 \in [0.2, 4.2]\ \text{mol/m}^3$?")
TOGGLE_PROMPT = (
    r"Consider a two-species mutual-repression biochemical toggle switch with concentrations $x_1, x_2$ (in "
    r"$\text{mol/m}^3$) governed by $dx_1/dt = V / (1.0 + (x_2 / K)^2) - d x_1$ and "
    r"$dx_2/dt = V / (1.0 + (x_1 / K)^2) - d x_2$, where synthesis rate $V = 4.0\ \text{mol/(m}^3\cdot\text{s)}$, "
    r"repression threshold $K = 1.0\ \text{mol/m}^3$, and decay rate $d = 1.0\ \text{s}^{-1}$. " + TOGGLE_QUOTE)


def toggle_form(*, x1=("0.1", "4.0"), x2=("0.2", "4.2"), quote=TOGGLE_QUOTE):
    c = "mol/m^3"
    return dict(
        _head("invar.form.fixed_point.v1", "BIOCHEM_SYSTEMS"),
        parameters=[_given("V", "mol/(m^3*s)", "4.0"), _given("K", c, "1.0"), _given("d", "1/s", "1.0")], searched=[],
        unknowns=[dict(name="x1", unit=c, low=x1[0], high=x1[1]), dict(name="x2", unit=c, low=x2[0], high=x2[1])],
        balances=[dict(unknown="x1", kind="zero_balance", expr="V / (1.0 + (x2 / K)**2) - d * x1"),
                  dict(unknown="x2", kind="zero_balance", expr="V / (1.0 + (x1 / K)**2) - d * x2")],
        formulas=[],
        conditions=[dict(lhs=n, op=o, rhs=v) for n, (lo, hi) in (("x1", x1), ("x2", x2)) for o, v in ((">=", lo), ("<=", hi))],
        claim_unit=c, source_quote=quote)


# ---------------------------------------------------------------------------------------------------------------- Test 3
WAVEGUIDE_PROMPT = (
    r"Consider a planar dielectric slab optical waveguide with core half-thickness $a = 5.0 \times 10^{-7}\ \text{m}$, "
    r"core refractive index $n_1 = 1.50$ (dimensionless), cladding refractive index $n_2 = 1.45$ (dimensionless), and "
    r"free-space wavelength $\lambda_0 = 1.55 \times 10^{-6}\ \text{m}$. The normalized waveguide frequency is "
    r"$V = (2.0 \pi a / \lambda_0) \sqrt{n_1^2 - n_2^2}$ (dimensionless). For transverse phase parameter "
    r"$u \in [0.20, 0.75]$ (dimensionless), the fundamental even TE-mode dispersion residual is "
    r"$M = u \tan(u) - \sqrt{V^2 - u^2}$ (dimensionless). Locate the critical transverse phase boundary "
    r"$u_{\text{crit}} \in [0.20, 0.75]$ (dimensionless) separating the negative-residual regime "
    r"($M \le 0.0$, dimensionless) from the positive-residual regime ($M > 0.0$, dimensionless).")


def waveguide_form(low="0.20", high="0.75"):
    return dict(
        _head("invar.form.boundary.v1", "PHYSICS_OPTICS" if False else "ENGINEERING_CTRL"),
        swept=_swept("u", "1", low, high),
        parameters=[_given("a", "m", "5.0e-7"), _given("n1", "1", "1.50"), _given("n2", "1", "1.45"),
                    _given("lambda0", "m", "1.55e-6")],
        formulas=[_formula("V", "1", "(2.0 * pi * a / lambda0) * sqrt(n1**2 - n2**2)"),
                  _formula("M", "1", "u * tan(u) - sqrt(V**2 - u**2)")],
        requirement=dict(lhs="M", op="<=", rhs="0.0"), claim_unit="1",
        source_quote=r"separating the negative-residual regime ($M \le 0.0$, dimensionless) from the positive-residual "
                     r"regime ($M > 0.0$, dimensionless)",
        report=[dict(quantity="u", source_quote="Locate the critical transverse phase boundary")])


# ---------------------------------------------------------------------------------------------------------------- Test 4
ACTUATOR_PROMPT = (
    r"Consider a nonlinear thermal-feedback actuator with dimensionless activation state $u(t)$ and temperature rise "
    r"$T_{\text{rise}}(t)$ (in $\text{K}$) governed over $t \in [0.0, 10.0]\ \text{s}$ by "
    r"$du/dt = (\operatorname{logistic\_sigmoid}(\beta (T_{\text{rise}} - T_0)) - u) / \tau_u$ and "
    r"$dT_{\text{rise}}/dt = \kappa P_0 u - T_{\text{rise}} / \tau_T$, with activation time constant "
    r"$\tau_u = 0.5\ \text{s}$, thermal time constant $\tau_T = 2.0\ \text{s}$, switching slope "
    r"$\beta = 0.25\ \text{K}^{-1}$, threshold temperature rise $T_0 = 15.0\ \text{K}$, thermal gain "
    r"$\kappa = 0.5\ \text{K/J}$, initial conditions $u(0) = 0.0$ (dimensionless) and $T_{\text{rise}}(0) = 18.0\ "
    r"\text{K}$, and swept heater power $P_0 \in [10.0, 50.0]\ \text{W}$. Does the maximum temperature rise over "
    r"$t \in [0.0, 10.0]\ \text{s}$ satisfy $\max T_{\text{rise}}(t) \le 30.0\ \text{K}$ for every heater power "
    r"$P_0 \in [10.0, 50.0]\ \text{W}$?")


def actuator_form():
    return dict(
        _head("invar.form.ode.v1", "ENGINEERING_CTRL"), time_name="t", time_unit="s", t_start="0.0", t_end="10.0",
        parameters=[_given("tau_u", "s", "0.5"), _given("tau_T", "s", "2.0"), _given("beta", "1/K", "0.25"),
                    _given("T_0", "K", "15.0"), _given("kappa", "K/J", "0.5")],
        searched=[_swept("P_0", "W", "10.0", "50.0")],
        states=[dict(name="u", unit="1", initial="0.0", sign="nonnegative"),
                dict(name="T_rise", unit="K", initial="18.0", sign="nonnegative")],
        rates=[dict(state="u", expr="(logistic_sigmoid(beta * (T_rise - T_0)) - u) / tau_u", guard=""),
               dict(state="T_rise", expr="kappa * P_0 * u - T_rise / tau_T", guard="")],
        formulas=[], functionals=[dict(name="T_max", op="max", of="T_rise", window_low="", window_high="")],
        quantifier="forall_domain", conditions=[dict(lhs="T_max", op="<=", rhs="30.0")], claim_unit="K",
        source_quote=r"Does the maximum temperature rise over $t \in [0.0, 10.0]\ \text{s}$ satisfy "
                     r"$\max T_{\text{rise}}(t) \le 30.0\ \text{K}$ for every heater power $P_0 \in [10.0, 50.0]\ \text{W}$")
