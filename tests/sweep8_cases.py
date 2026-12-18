"""Authored prompts and Stage 2 forms for the sweep-8 replays (zero LLM calls)."""
from __future__ import annotations

from tests.test_edge_case_fixes import _formula, _given, _head, _swept

# ------------------------------------------------------------------------------------------------ Child-Langmuir diode
CL_QUOTE = (r"Does the current density satisfy $J \le 5000.0\ \text{A/m}^2$ for all anode voltages $V \in [100.0, 400.0]\ "
            r"\text{V}$ and all gap spacings $d \in [0.002, 0.010]\ \text{m}$")


def cl_prompt(limit="5000.0"):
    return (
        r"Consider a planar vacuum diode obeying the Child-Langmuir space-charge law with permittivity of free space "
        r"$\varepsilon_0 = 8.854187817 \times 10^{-12}\ \text{F/m}$, elementary charge $e = 1.602176634 \times 10^{-19}\ "
        r"\text{C}$, and electron mass $m_e = 9.1093837015 \times 10^{-31}\ \text{kg}$. For anode voltage $V \in [100.0, "
        r"400.0]\ \text{V}$ and cathode-anode gap spacing $d \in [0.002, 0.010]\ \text{m}$, the space-charge-limited "
        r"current density is $J = (4.0 / 9.0) \varepsilon_0 \sqrt{2.0 e / m_e}\, V^{3/2} / d^2$ (in $\text{A/m}^2$). "
        + CL_QUOTE.replace("5000.0", limit) + "?")


def cl_form(limit="5000.0", current="(4.0 / 9.0) * eps0 * sqrt(2.0 * e / m_e) * V**1.5 / d**2"):
    return dict(
        _head("invar.form.sweep.v1"), quantifier="forall_domain",
        parameters=[_given("eps0", "F/m", "8.854187817e-12"), _given("e", "C", "1.602176634e-19"),
                    _given("m_e", "kg", "9.1093837015e-31")],
        searched=[_swept("V", "V", "100.0", "400.0"), _swept("d", "m", "0.002", "0.010")],
        formulas=[_formula("J", "A/m^2", current)], extrema=[],
        conditions=[dict(lhs="J", op="<=", rhs=limit)], claim_unit="A/m^2", source_quote=CL_QUOTE.replace("5000.0", limit))


# ------------------------------------------------------------------------------------------- a gap named `d`, or not
def gap_prompt(name, limit):
    return (rf"Two plates are held at voltage $V = 10.0\ \text{{V}}$ with gap ${name} \in [0.002, 0.010]\ \text{{m}}$; the "
            rf"field is $E = V/{name}$ (in V/m). Does $E \le {limit}\ \text{{V/m}}$ hold for all ${name} \in [0.002, 0.010]\ "
            r"\text{m}$?")


def gap_form(name, limit):
    return dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="forall_domain",
        parameters=[_given("V", "V", "10.0")], searched=[_swept(name, "m", "0.002", "0.010")],
        formulas=[_formula("E", "V/m", f"V / {name}")], extrema=[], conditions=[dict(lhs="E", op="<=", rhs=limit)],
        claim_unit="V/m", source_quote=rf"Does $E \le {limit}\ \text{{V/m}}$ hold for all ${name} \in [0.002, 0.010]\ \text{{m}}$")


# ------------------------------------------------------------------------------------------------ projectile boundary
def projectile_prompt(low, high):
    box = rf"[{low}, {high}]"
    return (
        r"Consider an ideal projectile launched in vacuum with initial speed $v_0 = 20.0\ \text{m/s}$, gravitational "
        rf"acceleration $g = 9.81\ \text{{m/s}}^2$, and launch angle $\theta \in {box}$ (dimensionless). The horizontal range "
        r"is $R = (v_0^2 / g) \sin(2.0 \theta)$ (in $\text{m}$). Locate the critical launch angle boundary "
        rf"$\theta_{{\text{{crit}}}} \in {box}$ (dimensionless) separating long-range trajectories ($R \ge 30.0\ \text{{m}}$) "
        r"from short-range trajectories ($R < 30.0\ \text{m}$).")


def projectile_form(low, high):
    return dict(
        _head("invar.form.boundary.v1", "ENGINEERING_CTRL"), swept=_swept("theta", "1", low, high),
        parameters=[_given("v0", "m/s", "20.0"), _given("g", "m/s^2", "9.81")],
        formulas=[_formula("R", "m", "(v0**2 / g) * sin(2.0 * theta)")],
        requirement=dict(lhs="R", op=">=", rhs="30.0"), claim_unit="m",
        source_quote=r"($R \ge 30.0\ \text{m}$)", report=[])


# --------------------------------------------------------------------------------------------- autocatalytic reactor
def reactor_quote(limit="0.45"):
    return (r"Does the maximum autocatalyst concentration over $t \in [0.0, 20.0]\ \text{s}$ satisfy $\max C_B(t) \le "
            rf"{limit}\ \text{{mol/m}}^3$ for all rate constants $k_1 \in [0.4, 1.2]\ \text{{m}}^3/(\text{{mol}}\cdot\text{{s}})$ "
            r"and $k_2 \in [0.2, 0.6]\ \text{s}^{-1}$")


def reactor_prompt(limit="0.45"):
    return (
        r"Consider an autocatalytic batch chemical reactor for reactant concentration $C_A(t)$ and autocatalyst concentration "
        r"$C_B(t)$ (both in $\text{mol/m}^3$) governed over $t \in [0.0, 20.0]\ \text{s}$ by $dC_A/dt = -k_1 C_A C_B$ and "
        r"$dC_B/dt = k_1 C_A C_B - k_2 C_B$, with initial conditions $C_A(0) = 0.95\ \text{mol/m}^3$ and $C_B(0) = 0.05\ "
        r"\text{mol/m}^3$, swept bimolecular formation rate $k_1 \in [0.4, 1.2]\ \text{m}^3/(\text{mol}\cdot\text{s})$, and "
        r"swept decay rate $k_2 \in [0.2, 0.6]\ \text{s}^{-1}$. " + reactor_quote(limit) + "?")


def reactor_form(limit="0.45"):
    return dict(
        _head("invar.form.ode.v1", "BIOCHEM_SYSTEMS"), time_name="t", time_unit="s", t_start="0.0", t_end="20.0",
        parameters=[], searched=[_swept("k_1", "m^3/(mol*s)", "0.4", "1.2"), _swept("k_2", "1/s", "0.2", "0.6")],
        states=[dict(name="C_A", unit="mol/m^3", initial="0.95", sign="positive"),
                dict(name="C_B", unit="mol/m^3", initial="0.05", sign="positive")],
        rates=[dict(state="C_A", expr="-k_1 * C_A * C_B", guard=""),
               dict(state="C_B", expr="k_1 * C_A * C_B - k_2 * C_B", guard="")],
        formulas=[], functionals=[dict(name="C_B_max", op="max", of="C_B", window_low="", window_high="")],
        quantifier="forall_domain", conditions=[dict(lhs="C_B_max", op="<=", rhs=limit)], claim_unit="mol/m^3",
        source_quote=reactor_quote(limit))


# --------------------------------------------------------------------------------------------- narrow-island filter
def filter_quote(limit="0.92"):
    return (r"Does there exist a pair $(\tau, \delta)$ with $\tau \in [0.2, 4.0]$ (dimensionless) and $\delta \in [-2.0, 2.0]$ "
            rf"(dimensionless) that achieves $\eta \ge {limit}$ (dimensionless)")


def filter_prompt(limit="0.92"):
    return (
        r"Consider an optical pulse-shaping filter parameterized by normalized pulse duration $\tau \in [0.2, 4.0]$ "
        r"(dimensionless) and normalized frequency detuning $\delta \in [-2.0, 2.0]$ (dimensionless), where $e$ is Euler's "
        r"number. The normalized temporal envelope gain is $A_{\text{env}} = e \cdot \tau \exp(-\tau)$ (dimensionless), the "
        r"Lorentzian detuning transmission is $T_{\text{det}} = 1.0 / (1.0 + 4.0 (\delta - 0.8)^2)$ (dimensionless), and the "
        r"combined peak transfer efficiency is $\eta = A_{\text{env}} T_{\text{det}}$ (dimensionless). "
        + filter_quote(limit) + "?")


def filter_form(limit="0.92"):
    return dict(
        _head("invar.form.sweep.v1", "ENGINEERING_CTRL"), quantifier="exists_domain", parameters=[],
        searched=[_swept("tau", "1", "0.2", "4.0"), dict(name="delta", unit="1", low="-2.0", high="2.0", sign="unspecified")],
        formulas=[_formula("A_env", "1", "e * tau * exp(-tau)"), _formula("T_det", "1", "1.0 / (1.0 + 4.0 * (delta - 0.8)**2)"),
                  _formula("eta", "1", "A_env * T_det")],
        extrema=[], conditions=[dict(lhs="eta", op=">=", rhs=limit)], claim_unit="1", source_quote=filter_quote(limit))


# ---------------------------------------------------------------------------------------------- 4D feedback cascade
CASCADE_QUOTE = (r"Does this system admit a unique, locally asymptotically stable equilibrium within the box "
                 r"$x_1 \in [1.0, 2.0]\ \text{mol/m}^3$, $x_2 \in [1.0, 2.0]\ \text{mol/m}^3$, $x_3 \in [1.0, 2.0]\ "
                 r"\text{mol/m}^3$, and $x_4 \in [1.0, 2.0]\ \text{mol/m}^3$")
CASCADE_PROMPT = (
    r"Consider a four-species cyclic negative-feedback cascade with concentrations $x_1, x_2, x_3, x_4$ (in "
    r"$\text{mol/m}^3$) governed by $dx_1/dt = V / (1.0 + (x_4 / K)^2) - d x_1$, $dx_2/dt = a x_1 - d x_2$, "
    r"$dx_3/dt = a x_2 - d x_3$, and $dx_4/dt = a x_3 - d x_4$, where $V = 4.0\ \text{mol/(m}^3\cdot\text{s)}$, "
    r"$K = 1.0\ \text{mol/m}^3$, $d = 1.0\ \text{s}^{-1}$, and $a = 1.0\ \text{s}^{-1}$. " + CASCADE_QUOTE + "?")


def cascade_form():
    box = dict(unit="mol/m^3", low="1.0", high="2.0")
    names = ("x_1", "x_2", "x_3", "x_4")
    return dict(
        _head("invar.form.fixed_point.v1", "BIOCHEM_SYSTEMS"),
        parameters=[_given("V", "mol/(m^3*s)", "4.0"), _given("K", "mol/m^3", "1.0"), _given("d", "1/s", "1.0"),
                    _given("a", "1/s", "1.0")],
        searched=[], unknowns=[dict(name=n, **box) for n in names],
        balances=[dict(unknown="x_1", kind="zero_balance", expr="V / (1.0 + (x_4 / K)**2) - d * x_1"),
                  *[dict(unknown=n, kind="zero_balance", expr=f"a * {p} - d * {n}") for p, n in zip(names, names[1:])]],
        formulas=[], conditions=[dict(lhs=n, op=">=", rhs="1.0") for n in names],
        claim_unit="mol/m^3", source_quote=CASCADE_QUOTE)
