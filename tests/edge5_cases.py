"""Authored prompts and Stage 2 forms for the edge-case-5 replays (zero LLM calls)."""
from __future__ import annotations

from tests.test_edge_case_fixes import _formula, _given, _head, _swept

# ---------------------------------------------------------------------------------------------------------------- Test 1
NOZZLE_PROMPT = (
    r"Consider steady isentropic flow of air (specific heat ratio $\gamma = 1.4$, dimensionless) through a "
    r"converging-diverging nozzle with stagnation pressure $p_0 = 100000.0\ \text{Pa}$ and Mach number "
    r"$M \in [0.4, 3.0]$ (dimensionless). The local dynamic pressure is "
    r"$q = 0.5 \gamma p_0 M^2 (1.0 + 0.5 (\gamma - 1.0) M^2)^{-3.5}$. Does the dynamic pressure satisfy "
    r"$q \le 45000.0\ \text{Pa}$ for all Mach numbers $M \in [0.4, 3.0]$?")


def nozzle_form(q_expr="0.5 * gamma * p_0 * M**2 * (1.0 + 0.5 * (gamma - 1.0) * M**2)**(-3.5)", m=("0.4", "3.0")):
    return dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="forall_domain",
        parameters=[_given("gamma", "1", "1.4"), _given("p_0", "Pa", "100000.0")],
        searched=[_swept("M", "1", *m)], formulas=[_formula("q", "Pa", q_expr)],
        extrema=[], conditions=[dict(lhs="q", op="<=", rhs="45000.0")], claim_unit="Pa",
        source_quote=r"Does the dynamic pressure satisfy $q \le 45000.0\ \text{Pa}$ for all Mach numbers "
                     r"$M \in [0.4, 3.0]$")


# ---------------------------------------------------------------------------------------------------------------- Test 2
RECEIVER_CLAUSES = (r"separating acceptable error rate ($P_e \le 0.01$, dimensionless) from unacceptable error rate "
                    r"($P_e > 0.01$, dimensionless)")
RECEIVER_PROMPT = (
    r"Consider a binary optical receiver with thermal noise RMS voltage $\sigma_{\text{th}} = 0.04\ \text{V}$, "
    r"shot-noise voltage coefficient $k_s = 0.01\ \text{V}$, and variable received signal voltage "
    r"$V_s \in [0.10, 0.40]\ \text{V}$. The zero-bit noise RMS is $\sigma_0 = \sigma_{\text{th}}$, the one-bit noise "
    r"RMS is $\sigma_1 = \sqrt{\sigma_{\text{th}}^2 + k_s V_s}$, the dimensionless receiver Q-factor is "
    r"$Q = V_s / (\sigma_0 + \sigma_1)$, and the bit-error probability is $P_e = 1.0 - \operatorname{normal\_cdf}(Q)$ "
    r"(dimensionless). Locate the critical signal voltage boundary $V_{\text{crit}} \in [0.10, 0.40]\ \text{V}$ "
    + RECEIVER_CLAUSES + ".")


def receiver_form(quote=RECEIVER_CLAUSES, rhs="0.01"):
    return dict(
        _head("invar.form.boundary.v1", "ENGINEERING_CTRL"),
        swept=_swept("V_s", "V", "0.10", "0.40"),
        parameters=[_given("sigma_th", "V", "0.04"), _given("k_s", "V", "0.01")],
        formulas=[_formula("sigma_0", "V", "sigma_th"), _formula("sigma_1", "V", "sqrt(sigma_th**2 + k_s * V_s)"),
                  _formula("Q", "1", "V_s / (sigma_0 + sigma_1)"), _formula("P_e", "1", "1.0 - normal_cdf(Q)")],
        requirement=dict(lhs="P_e", op="<=", rhs=rhs), claim_unit="1", source_quote=quote,
        report=[dict(quantity="V_s", source_quote="Locate the critical signal voltage boundary")])


# ---------------------------------------------------------------------------------------------------------------- Test 4
ABSORBER_QUOTE = (r"Does the maximum absolute relative stroke over $t \in [0.0, 10.0]\ \text{s}$ satisfy "
                  r"$\max |\Delta x(t)| \le 0.65\ \text{m}$ for every initial velocity $v_0 \in [0.5, 3.0]\ \text{m/s}$")
ABSORBER_PROMPT = (
    r"Consider a 2-DOF autonomous coupled mechanical vibration system consisting of a primary mass "
    r"$m_1 = 2.0\ \text{kg}$ (linear stiffness $k_1 = 8.0\ \text{N/m}$, damping $c_1 = 0.2\ \text{N}\cdot\text{s/m}$) "
    r"coupled to a nonlinear absorber mass $m_2 = 0.5\ \text{kg}$ (coupling stiffness $k_2 = 1.0\ \text{N/m}$, cubic "
    r"coupling stiffness $k_{\text{nl}} = 2.0\ \text{N/m}^3$, coupling damping $c_2 = 0.2\ \text{N}\cdot\text{s/m}$) "
    r"governed over $t \in [0.0, 10.0]\ \text{s}$ by $m_1 \ddot{x}_1 + c_1 \dot{x}_1 + k_1 x_1 + c_2 (\dot{x}_1 - "
    r"\dot{x}_2) + k_2 (x_1 - x_2) + k_{\text{nl}} (x_1 - x_2)^3 = 0$ and $m_2 \ddot{x}_2 + c_2 (\dot{x}_2 - "
    r"\dot{x}_1) + k_2 (x_2 - x_1) + k_{\text{nl}} (x_2 - x_1)^3 = 0$, with initial conditions $x_1(0) = 0.0\ "
    r"\text{m}$, $x_2(0) = 0.0\ \text{m}$, $\dot{x}_2(0) = 0.0\ \text{m/s}$, and swept primary initial velocity "
    r"$\dot{x}_1(0) = v_0 \in [0.5, 3.0]\ \text{m/s}$. The relative absorber stroke is $\Delta x(t) = x_2(t) - x_1(t)$ "
    r"(in $\text{m}$). " + ABSORBER_QUOTE + "?")


def absorber_form(v1_initial="v0", drop_v1_initial=False):
    states = [dict(name="x1", unit="m", initial="0.0", sign="unspecified"),
              dict(name="x2", unit="m", initial="0.0", sign="unspecified"),
              dict(name="v1", unit="m/s", initial=v1_initial, sign="unspecified"),
              dict(name="v2", unit="m/s", initial="0.0", sign="unspecified")]
    if drop_v1_initial:
        states[2]["initial"] = ""
    return dict(
        _head("invar.form.ode.v1", "ENGINEERING_CTRL"), time_name="t", time_unit="s", t_start="0.0", t_end="10.0",
        parameters=[_given("m1", "kg", "2.0"), _given("m2", "kg", "0.5"), _given("k1", "N/m", "8.0"),
                    _given("k2", "N/m", "1.0"), _given("k_nl", "N/m^3", "2.0"), _given("c1", "N*s/m", "0.2"),
                    _given("c2", "N*s/m", "0.2")],
        searched=[_swept("v0", "m/s", "0.5", "3.0")], states=states,
        rates=[dict(state="x1", expr="v1", guard=""), dict(state="x2", expr="v2", guard=""),
               dict(state="v1", guard="", expr="(-c1*v1 - k1*x1 - c2*(v1 - v2) - k2*(x1 - x2) - k_nl*(x1 - x2)**3)/m1"),
               dict(state="v2", guard="", expr="(-c2*(v2 - v1) - k2*(x2 - x1) - k_nl*(x2 - x1)**3)/m2")],
        formulas=[_formula("Delta_x", "m", "x2 - x1")],
        functionals=[dict(name="stroke_max", op="abs_max", of="Delta_x", window_low="", window_high="")],
        quantifier="forall_domain", conditions=[dict(lhs="stroke_max", op="<=", rhs="0.65")], claim_unit="m",
        source_quote=ABSORBER_QUOTE)


def absorber_core(v1_initial="v0"):
    """The shape a live draw produced: an intermediate `abs_Delta_x = abs(Delta_x)` peaked with a plain `max` functional."""
    from tests.audit.authored import claim, core, eq, fn, q
    p = lambda name, unit, value: q(name, unit, "parameter", value=value, origin="user_explicit")
    states = [q("x1", "m", "state", "0.0", origin="derived"), q("x2", "m", "state", "0.0", origin="derived"),
              q("v1", "m/s", "state", v1_initial, origin="derived"), q("v2", "m/s", "state", "0.0", origin="derived")]
    return core(
        scientific_domain="ENGINEERING_CTRL", independent_var="t", horizon_low="0.0", horizon_high="10.0",
        archetype_hint="ODE_PDE",
        quantities=[q("t", "s", "independent_var", "0.0", "0.0", "10.0"), p("m1", "kg", "2.0"), p("m2", "kg", "0.5"),
                    p("k1", "N/m", "8.0"), p("k2", "N/m", "1.0"), p("knl", "N/m^3", "2.0"), p("c1", "N*s/m", "0.2"),
                    p("c2", "N*s/m", "0.2"), q("v0", "m/s", "sweep_param", low="0.5", high="3.0"), *states,
                    q("Delta_x", "m", "observable", origin="derived"), q("abs_Delta_x", "m", "observable", origin="derived")],
        equations=[eq("d1", "ode", "d(x1)/dt", "v1"), eq("d2", "ode", "d(x2)/dt", "v2"),
                   eq("ode_v1", "ode", "d(v1)/dt", "-(c1 * v1 + k1 * x1 + c2 * (v1 - v2) + k2 * (x1 - x2) + knl * (x1 - x2)^3) / m1"),
                   eq("ode_v2", "ode", "d(v2)/dt", "-(c2 * (v2 - v1) + k2 * (x2 - x1) + knl * (x2 - x1)^3) / m2"),
                   eq("rel_stroke", "algebraic_explicit", "Delta_x", "x2 - x1"),
                   eq("abs_stroke", "algebraic_explicit", "abs_Delta_x", "abs(Delta_x)")],
        functionals=[fn("max_abs_Delta_x", "max", "abs_Delta_x", "0.0", "10.0")],
        claims=[claim("max_abs_Delta_x", "<=", "0.65", ABSORBER_QUOTE, "m")])
