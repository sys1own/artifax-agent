"""Authored prompts and Stage 2 forms for the edge-case-6 replays (zero LLM calls)."""
from __future__ import annotations

from tests.test_edge_case_fixes import _formula, _given, _head, _swept

# ---------------------------------------------------------------------------------------------------------------- Prompt 1
DETECTOR_QUOTE = (r"Does there exist a pair $(w_x, w_y)$ with $w_x \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$ and "
                  r"$w_y \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$ that simultaneously achieves "
                  r"$P_{\text{net}} \ge 0.90\,P_{\text{net},\max}$ and $A \le 5.5 \times 10^{-6}\ \text{m}^2$")
DETECTOR_PROMPT = (
    r"Consider a centered rectangular optical detector with half-width $w_x \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ "
    r"\text{m}$ and half-height $w_y \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$ illuminated by a Gaussian laser "
    r"beam of total power $P_0 = 10.0\ \text{W}$ and beam scale $\sigma_b = 1.0 \times 10^{-3}\ \text{m}$, with detector "
    r"thermal power penalty per unit area $c_A = 2.5 \times 10^{5}\ \text{W/m}^2$. The detector area is $A = 4.0 w_x w_y$, "
    r"the captured optical power is $P_{\text{cap}} = P_0 \operatorname{erf}(w_x / \sigma_b) \operatorname{erf}(w_y / "
    r"\sigma_b)$, and the net effective power is $P_{\text{net}} = P_{\text{cap}} - c_A A$. Let $P_{\text{net},\max}$ be "
    r"the global maximum of $P_{\text{net}}$ over $w_x \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$ and "
    r"$w_y \in [5.0 \times 10^{-4}, 2.5 \times 10^{-3}]\ \text{m}$. " + DETECTOR_QUOTE + "?")


def detector_form(area="5.5e-6", fraction="0.90"):
    return dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="exists_domain",
        parameters=[_given("P_0", "W", "10.0"), _given("sigma_b", "m", "1.0e-3"), _given("c_A", "W/m^2", "2.5e5")],
        searched=[_swept("w_x", "m", "5.0e-4", "2.5e-3"), _swept("w_y", "m", "5.0e-4", "2.5e-3")],
        formulas=[_formula("A", "m^2", "4.0 * w_x * w_y"),
                  _formula("P_cap", "W", "P_0 * erf(w_x / sigma_b) * erf(w_y / sigma_b)"),
                  _formula("P_net", "W", "P_cap - c_A * A")],
        extrema=[dict(name="P_net_max", mode="global_max", of="P_net")],
        conditions=[dict(lhs="P_net", op=">=", rhs=f"{fraction} * P_net_max"), dict(lhs="A", op="<=", rhs=area)],
        claim_unit="m^2", source_quote=DETECTOR_QUOTE)


# ---------------------------------------------------------------------------------------------------------------- Prompt 2
BRIDGE_QUOTE = (r"Does the absolute bridge imbalance voltage satisfy $V_{\text{imb}} \le 0.50\ \text{V}$ for all resistances "
                r"$R_1 \in [950.0, 1050.0]\ \Omega$, $R_2 \in [950.0, 1050.0]\ \Omega$, and $R_3 \in [950.0, 1050.0]\ \Omega$")
BRIDGE_PROMPT = (
    r"Consider a DC Wheatstone bridge excited by source voltage $V_{\text{ex}} = 12.0\ \text{V}$ with fixed reference resistor "
    r"$R_4 = 1000.0\ \Omega$ and three variable bridge resistors $R_1 \in [950.0, 1050.0]\ \Omega$, $R_2 \in [950.0, "
    r"1050.0]\ \Omega$, and $R_3 \in [950.0, 1050.0]\ \Omega$. The left branch node voltage is $V_L = V_{\text{ex}} R_2 / "
    r"(R_1 + R_2)$, the right branch node voltage is $V_R = V_{\text{ex}} R_4 / (R_3 + R_4)$, and the absolute bridge "
    r"imbalance voltage is $V_{\text{imb}} = |V_L - V_R|$. " + BRIDGE_QUOTE + "?")


def bridge_form(limit="0.50"):
    return dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="forall_domain",
        parameters=[_given("V_ex", "V", "12.0"), _given("R_4", "ohm", "1000.0")],
        searched=[_swept("R_1", "ohm", "950.0", "1050.0"), _swept("R_2", "ohm", "950.0", "1050.0"),
                  _swept("R_3", "ohm", "950.0", "1050.0")],
        formulas=[_formula("V_L", "V", "V_ex * R_2 / (R_1 + R_2)"), _formula("V_R", "V", "V_ex * R_4 / (R_3 + R_4)"),
                  _formula("V_imb", "V", "abs(V_L - V_R)")],
        extrema=[], conditions=[dict(lhs="V_imb", op="<=", rhs=limit)], claim_unit="V", source_quote=BRIDGE_QUOTE)


# ---------------------------------------------------------------------------------------------------------------- Prompt 3
GOODWIN_QUOTE = (r"Does this system admit a unique, locally asymptotically stable equilibrium $(x_1^*, x_2^*, x_3^*)$ within "
                 r"the box $x_1 \in [1.5, 2.4]\ \text{mol/m}^3$, $x_2 \in [1.5, 2.4]\ \text{mol/m}^3$, and $x_3 \in "
                 r"[1.5, 2.4]\ \text{mol/m}^3$")
GOODWIN_PROMPT = (
    r"Consider a three-species cyclic negative-feedback Goodwin biochemical oscillator with concentrations $x_1, x_2, x_3$ "
    r"(in $\text{mol/m}^3$) governed by $dx_1/dt = V_1 / (1.0 + (x_3 / K)^{10}) - d_1 x_1$, $dx_2/dt = \alpha_2 x_1 - d_2 "
    r"x_2$, and $dx_3/dt = \alpha_3 x_2 - d_3 x_3$, where $V_1 = 2050.0\ \text{mol/(m}^3\cdot\text{s)}$, $K = 1.0\ "
    r"\text{mol/m}^3$, $d_1 = 1.0\ \text{s}^{-1}$, $d_2 = 1.0\ \text{s}^{-1}$, $d_3 = 1.0\ \text{s}^{-1}$, $\alpha_2 = 1.0\ "
    r"\text{s}^{-1}$, and $\alpha_3 = 1.0\ \text{s}^{-1}$. " + GOODWIN_QUOTE + "?")


def goodwin_form(v1="2050.0", box=("1.5", "2.4")):
    box = dict(unit="mol/m^3", low=box[0], high=box[1])
    return dict(
        _head("invar.form.fixed_point.v1", "BIOCHEM_SYSTEMS"),
        parameters=[_given("V_1", "mol/(m^3*s)", v1), _given("K", "mol/m^3", "1.0"), _given("d_1", "1/s", "1.0"),
                    _given("d_2", "1/s", "1.0"), _given("d_3", "1/s", "1.0"), _given("alpha_2", "1/s", "1.0"),
                    _given("alpha_3", "1/s", "1.0")],
        searched=[], unknowns=[dict(name=n, **box) for n in ("x_1", "x_2", "x_3")],
        balances=[dict(unknown="x_1", kind="zero_balance", expr="V_1 / (1.0 + (x_3 / K)**10) - d_1 * x_1"),
                  dict(unknown="x_2", kind="zero_balance", expr="alpha_2 * x_1 - d_2 * x_2"),
                  dict(unknown="x_3", kind="zero_balance", expr="alpha_3 * x_2 - d_3 * x_3")],
        formulas=[], conditions=[dict(lhs=n, op=">=", rhs=box["low"]) for n in ("x_1", "x_2", "x_3")],
        claim_unit="mol/m^3", source_quote=GOODWIN_QUOTE)


# ---------------------------------------------------------------------------------------------------------------- Prompt 4
OSCILLATOR_QUOTE = (r"Does the maximum absolute displacement over the post-transient window $t \in [5.0, 10.0]\ \text{s}$ "
                    r"satisfy $\max |x(t)| \le 0.50\ \text{m}$")
OSCILLATOR_PROMPT = (
    r"Consider a damped linear mechanical oscillator with mass $m = 1.0\ \text{kg}$, viscous damping $c = 0.8\ "
    r"\text{N}\cdot\text{s/m}$, and spring stiffness $k = 4.0\ \text{N/m}$ governed by $m \ddot{x} + c \dot{x} + k x = 0$ "
    r"over $t \in [0.0, 10.0]\ \text{s}$, with initial conditions $x(0) = 2.0\ \text{m}$ and $\dot{x}(0) = 0.0\ "
    r"\text{m/s}$. " + OSCILLATOR_QUOTE + "?")


def oscillator_form(limit="0.50", window=("5.0", "10.0")):
    quote = OSCILLATOR_QUOTE.replace("0.50", limit)
    return dict(
        _head("invar.form.ode.v1", "PHYSICS_THERMO"), time_name="t", time_unit="s", t_start="0.0", t_end="10.0",
        parameters=[_given("m", "kg", "1.0"), _given("c", "N*s/m", "0.8"), _given("k", "N/m", "4.0")], searched=[],
        states=[dict(name="x", unit="m", initial="2.0", sign="unspecified"),
                dict(name="v", unit="m/s", initial="0.0", sign="unspecified")],
        rates=[dict(state="x", expr="v", guard=""), dict(state="v", expr="(-c * v - k * x) / m", guard="")],
        formulas=[], functionals=[dict(name="x_peak", op="abs_max", of="x", window_low=window[0], window_high=window[1])],
        quantifier="forall_domain", conditions=[dict(lhs="x_peak", op="<=", rhs=limit)], claim_unit="m", source_quote=quote)


def oscillator_core(shape="A", limit="0.50"):
    """The shape a live draw produced: an intermediate `x_abs = abs(x)` observable peaked over the window by a plain `max` (A)
    or by `abs_max` (B), instead of the peak magnitude of the state itself."""
    from tests.audit.authored import claim, core, eq, fn, q
    quote = OSCILLATOR_QUOTE.replace("0.50", limit)
    return core(
        scientific_domain="PHYSICS_THERMO", independent_var="t", horizon_low="0.0", horizon_high="10.0", archetype_hint="ODE_PDE",
        quantities=[q("t", "s", "independent_var", "0.0", "0.0", "10.0"), q("m", "kg", "parameter", "1.0"),
                    q("c", "N*s/m", "parameter", "0.8"), q("k", "N/m", "parameter", "4.0"), q("x", "m", "state", "2.0"),
                    q("v", "m/s", "state", "0.0"), q("x_abs", "m", "observable")],
        equations=[eq("d1", "ode", "d(x)/dt", "v"), eq("d2", "ode", "d(v)/dt", "(-c * v - k * x) / m"),
                   eq("abs_x", "algebraic_explicit", "x_abs", "abs(x)")],
        functionals=[fn("x_abs_max_window", "max" if shape == "A" else "abs_max", "x_abs", "5.0", "10.0")],
        claims=[claim("x_abs_max_window", "<=", limit, quote, "m")])
