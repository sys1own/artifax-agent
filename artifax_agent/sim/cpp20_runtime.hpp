// artifax C++20 export runtime: a header-only port of artifax_sim_runtime's system evaluator (probe only).
// Opt-in deliverable: <cmath> results may differ from the libm-backed native simulator in the last bits.
#pragma once
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <functional>
#include <limits>
#include <map>
#include <optional>
#include <string>
#include <vector>

namespace am {
inline constexpr double NaN = std::numeric_limits<double>::quiet_NaN();
inline bool isn(double x) { return x != x; }
inline double min(double a, double b) { return (isn(a) || isn(b)) ? NaN : (a <= b ? a : b); }
inline double max(double a, double b) { return (isn(a) || isn(b)) ? NaN : (a >= b ? a : b); }
inline double clamp(double x, double lo, double hi) { return min(hi, max(lo, x)); }
inline double step(double x) { return isn(x) ? NaN : (x >= 0.0 ? 1.0 : 0.0); }
inline double abs(double x) { return std::fabs(x); }
inline double pow(double a, double b) { return std::pow(a, b); }
inline double exp(double x) { return std::exp(x); }
inline double ln(double x) { return std::log(x); }
inline double log(double x) { return std::log(x); }
inline double log10(double x) { return std::log10(x); }
inline double sqrt(double x) { return std::sqrt(x); }
inline double sin(double x) { return std::sin(x); }
inline double cos(double x) { return std::cos(x); }
inline double tan(double x) { return std::tan(x); }
inline double sinh(double x) { return std::sinh(x); }
inline double cosh(double x) { return std::cosh(x); }
inline double tanh(double x) { return std::tanh(x); }
inline double erf(double x) { return std::erf(x); }
inline double erfc(double x) { return 1.0 - std::erf(x); }
inline double normal_cdf(double x) { return 0.5 * (1.0 + std::erf(x / std::sqrt(2.0))); }
inline double norm_cdf(double x) { return normal_cdf(x); }
inline double logistic_sigmoid(double x) { return 1.0 / (1.0 + std::exp(-x)); }
inline double kl_term(double p, double q) { return p * std::log(p / q); }
inline double hill_eq(double x, double k, double n) { double xn = std::pow(x, n); return xn / (std::pow(k, n) + xn); }
inline double michaelis_menten(double s, double vmax, double km) { return vmax * s / (km + s); }
inline double tri(bool c, double a, double b) { return (isn(a) || isn(b)) ? NaN : (c ? 1.0 : 0.0); }
inline double cmp_lt(double a, double b) { return tri(a < b, a, b); }
inline double cmp_le(double a, double b) { return tri(a <= b, a, b); }
inline double cmp_gt(double a, double b) { return tri(a > b, a, b); }
inline double cmp_ge(double a, double b) { return tri(a >= b, a, b); }
inline double cmp_eq(double a, double b) { return tri(a == b, a, b); }
inline double cmp_ne(double a, double b) { return tri(a != b, a, b); }
inline double p_and(double a, double b) { return (isn(a) || isn(b)) ? NaN : ((a != 0.0 && b != 0.0) ? 1.0 : 0.0); }
inline double p_or(double a, double b) { return (isn(a) || isn(b)) ? NaN : ((a != 0.0 || b != 0.0) ? 1.0 : 0.0); }
inline double p_not(double a) { return isn(a) ? NaN : (a != 0.0 ? 0.0 : 1.0); }
inline double implies(double a, double b) { return p_or(p_not(a), b); }
inline double select(double p, double a, double b) { return isn(p) ? NaN : (p != 0.0 ? a : b); }

using Vec = std::vector<double>;
enum class Kind { Algebraic, Implicit, Ode };
struct Input { const char* name; int var; double lo, hi, def; };
struct Unknown { const char* name; int var; double lo, hi; };
struct State { const char* name; int var; double initial; };
struct Component {
    std::string id; Kind kind; std::vector<std::string> vars; std::vector<Input> inputs; std::vector<Unknown> unknowns;
    std::vector<State> states; int time_var; double t_start, t_end; int steps;
    void (*residual)(const double*, double*); void (*rates)(const double*, double*); void (*assign)(double*);
    int var(const std::string& n) const { for (size_t i = 0; i < vars.size(); ++i) if (vars[i] == n) return int(i); return -1; }
};
struct Wire { std::string src_c, src_p, dst_c, dst_p; double scale, offset; bool torn; };
struct Block { std::vector<std::string> ids; std::string strategy; };
struct Metric { std::string id, src_c, src_p, comparator, rhs_c, rhs_p; double threshold; };
struct Violation { std::string component_id, port_name; double observed, certified_lo, certified_hi, signed_margin; };

struct Fail { std::string kind; };

inline std::string jescape(const std::string& s) {
    std::string out;
    for (unsigned char ch : s) {
        switch (ch) {
        case '"': out += '\\'; out += '"'; break;
        case '\\': out += "\\\\"; break;
        case '\b': out += "\\b"; break;
        case '\f': out += "\\f"; break;
        case '\n': out += "\\n"; break;
        case '\r': out += "\\r"; break;
        case '\t': out += "\\t"; break;
        default:
            if (ch < 0x20) { char buf[8]; std::snprintf(buf, sizeof buf, "\\u%04x", ch); out += buf; }
            else out += char(ch);
        }
    }
    return out;
}
inline std::string jstr(const std::string& s) { return std::string(1, '"') + jescape(s) + std::string(1, '"'); }
inline std::string jnum(double v) {
    if (!std::isfinite(v)) return "null";
    char buf[64]; std::snprintf(buf, sizeof buf, "%.17g", v); return buf;
}
inline double signed_margin(double v, double lo, double hi) {
    const double w = hi > lo ? hi - lo : 1.0;
    return std::min(v - lo, hi - v) / w;
}

inline double norm_inf(const Vec& v) { double m = 0; for (double x : v) { if (isn(x)) return NaN; m = std::max(m, std::fabs(x)); } return m; }

inline bool lu_solve(Vec a, int n, Vec b, Vec& x, double* cond = nullptr) {
    std::vector<int> piv(n); for (int i = 0; i < n; ++i) piv[i] = i;
    Vec orig = a; double scale = 0; for (double v : a) { if (isn(v)) return false; scale = std::max(scale, std::fabs(v)); }
    if (!std::isfinite(scale) || scale == 0) return false;
    for (int k = 0; k < n; ++k) {
        int p = k; double best = std::fabs(a[k * n + k]);
        for (int i = k + 1; i < n; ++i) if (std::fabs(a[i * n + k]) > best) { best = std::fabs(a[i * n + k]); p = i; }
        if (best <= scale * 1e-10) return false;
        if (p != k) { for (int j = 0; j < n; ++j) std::swap(a[k * n + j], a[p * n + j]); std::swap(piv[k], piv[p]); std::swap(b[k], b[p]); }
        for (int i = k + 1; i < n; ++i) { double f = a[i * n + k] / a[k * n + k]; a[i * n + k] = f;
            for (int j = k + 1; j < n; ++j) a[i * n + j] -= f * a[k * n + j];
            b[i] -= f * b[k]; }
    }
    x.assign(n, 0.0);
    for (int i = n - 1; i >= 0; --i) { double s = b[i]; for (int j = i + 1; j < n; ++j) s -= a[i * n + j] * x[j]; x[i] = s / a[i * n + i]; }
    (void)cond; (void)orig;
    return true;
}

// Damped Newton with central-difference Jacobian, then Anderson(5, 0.5) fallback; throws Fail on failure.
inline Vec solve(const std::function<Vec(const Vec&)>& f, Vec x) {
    const int n = int(x.size());
    Vec fx = f(x); double lam = 1.0; bool ok = false;
    for (int it = 0; it < 40 && !ok; ++it) {
        double r = norm_inf(fx);
        if (!std::isfinite(r)) break;
        if (r <= 1e-12) { ok = true; break; }
        Vec jac(n * n);
        for (int j = 0; j < n; ++j) { double h = 6.055454452393343e-6 * std::max(std::fabs(x[j]), 1.0);
            Vec xp = x, xm = x; xp[j] += h; xm[j] -= h; Vec fp = f(xp), fm = f(xm);
            for (int i = 0; i < n; ++i) jac[i * n + j] = (fp[i] - fm[i]) / (2 * h); }
        Vec neg(n), dx; for (int i = 0; i < n; ++i) neg[i] = -fx[i];
        if (!lu_solve(jac, n, neg, dx)) break;
        lam = std::min(1.0, lam * 4);
        bool acc = false;
        while (lam >= 1.0 / 1024.0) {
            Vec xt(n); for (int i = 0; i < n; ++i) xt[i] = x[i] + lam * dx[i];
            Vec ft = f(xt);
            if (std::isfinite(norm_inf(ft)) && norm_inf(ft) < norm_inf(fx)) { x = xt; fx = ft; acc = true; break; }
            lam *= 0.5;
        }
        if (!acc) break;
    }
    if (ok || norm_inf(fx) <= 1e-12) return x;
    std::vector<Vec> xs, gs;
    for (int it = 0; it < 80; ++it) {
        Vec res = f(x); double rn = norm_inf(res);
        if (!std::isfinite(rn)) throw Fail{"NonFinite"};
        if (rn <= 1e-12) return x;
        xs.push_back(x); gs.push_back(res); if (xs.size() > 6) { xs.erase(xs.begin()); gs.erase(gs.begin()); }
        int mk = int(xs.size()) - 1; Vec next(n); for (int i = 0; i < n; ++i) next[i] = x[i] + 0.5 * res[i];
        if (mk > 0) {
            Vec ata(mk * mk), atb(mk), gamma;
            for (int a = 0; a < mk; ++a) { for (int b = 0; b < mk; ++b) { double s = 0;
                for (int i = 0; i < n; ++i) s += (gs[a + 1][i] - gs[a][i]) * (gs[b + 1][i] - gs[b][i]);
                ata[a * mk + b] = s; }
                ata[a * mk + a] *= 1 + 1e-10; double s = 0; for (int i = 0; i < n; ++i) s += (gs[a + 1][i] - gs[a][i]) * res[i]; atb[a] = s; }
            if (lu_solve(ata, mk, atb, gamma)) for (int i = 0; i < n; ++i) { double xa = x[i], fa = res[i];
                for (int j = 0; j < mk; ++j) { xa -= gamma[j] * (xs[j + 1][i] - xs[j][i]); fa -= gamma[j] * (gs[j + 1][i] - gs[j][i]); }
                next[i] = xa + 0.5 * fa; }
        }
        x = next;
    }
    throw Fail{"Diverged"};
}

inline Vec rk4(const std::function<Vec(double, const Vec&)>& f, double t0, double t1, Vec y, int steps) {
    steps = std::max(steps, 1); const double h = (t1 - t0) / steps; const size_t n = y.size();
    for (int k = 0; k < steps; ++k) { double t = t0 + h * k; Vec k1 = f(t, y), tmp(n);
        for (size_t i = 0; i < n; ++i) tmp[i] = y[i] + 0.5 * h * k1[i];
        Vec k2 = f(t + 0.5 * h, tmp);
        for (size_t i = 0; i < n; ++i) tmp[i] = y[i] + 0.5 * h * k2[i];
        Vec k3 = f(t + 0.5 * h, tmp);
        for (size_t i = 0; i < n; ++i) tmp[i] = y[i] + h * k3[i];
        Vec k4 = f(t + h, tmp);
        for (size_t i = 0; i < n; ++i) y[i] += h / 6 * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]);
        for (double v : y) if (!std::isfinite(v)) throw Fail{"NonFinite"}; }
    return y;
}

struct System {
    std::vector<std::string> dv_names; std::vector<double> dv_lo, dv_hi; std::map<std::string, double> constants; std::vector<Component> comps;
    std::vector<Wire> wires; std::vector<Block> blocks; std::vector<Metric> objectives, constraints;
    using Vars = std::map<std::string, Vec>;
    const Component& c(const std::string& id) const { for (auto& x : comps) if (x.id == id) return x; throw Fail{"Unknown"}; }
    double src(const Wire& w, const std::map<std::string, double>& x, const Vars& v) const {
        double raw = w.src_c == "$DESIGN_VAR" ? x.at(w.src_p) : w.src_c == "$GLOBAL_CONST" ? constants.at(w.src_p)
                   : v.at(w.src_c)[c(w.src_c).var(w.src_p)];
        return w.scale * raw + w.offset; }
    void bind(const std::string& id, const std::map<std::string, double>& x, Vars& v, bool skip) const {
        for (auto& w : wires) if (w.dst_c == id && !(skip && w.torn)) v[id][c(id).var(w.dst_p)] = src(w, x, v); }
    void eval(const std::string& id, Vars& vars, bool dae) const {
        const Component& d = c(id); Vec& v = vars[id];
        if (d.kind == Kind::Implicit) { Vec base = v, x0;
            for (auto& u : d.unknowns) x0.push_back(0.5 * (u.lo + u.hi));
            Vec sol = solve([&](const Vec& u) { Vec w = base, r(d.unknowns.size());
                for (size_t k = 0; k < u.size(); ++k) w[d.unknowns[k].var] = u[k];
                d.residual(w.data(), r.data()); return r; }, x0);
            for (size_t k = 0; k < sol.size(); ++k) v[d.unknowns[k].var] = sol[k]; }
        if (d.kind == Kind::Ode && !dae) { Vec base = v, y0; for (auto& s : d.states) y0.push_back(s.initial);
            Vec y = rk4([&](double t, const Vec& yy) { Vec w = base, r(d.states.size());
                for (size_t k = 0; k < yy.size(); ++k) w[d.states[k].var] = yy[k];
                if (d.time_var >= 0) w[d.time_var] = t;
                d.rates(w.data(), r.data()); return r; }, d.t_start, d.t_end, y0, d.steps);
            for (size_t k = 0; k < y.size(); ++k) v[d.states[k].var] = y[k];
            if (d.time_var >= 0) v[d.time_var] = d.t_end; }
        d.assign(v.data()); }
    void close(const Block& b, const std::map<std::string, double>& x, Vars& vars, bool dae) const {
        std::vector<const Wire*> torn;
        for (auto& w : wires) if (w.torn && std::find(b.ids.begin(), b.ids.end(), w.dst_c) != b.ids.end()) torn.push_back(&w);
        if (torn.empty()) { for (auto& id : b.ids) { bind(id, x, vars, false); eval(id, vars, dae); } return; }
        Vec y0; for (auto* w : torn) { double g = 1.0; for (auto& i : c(w->dst_c).inputs)
            if (w->dst_p == i.name && std::isfinite(i.lo) && std::isfinite(i.hi)) g = 0.5 * (i.lo + i.hi);
        y0.push_back(g); }
        auto pass = [&](const Vec& y, Vars& vv) { for (size_t k = 0; k < torn.size(); ++k) vv[torn[k]->dst_c][c(torn[k]->dst_c).var(torn[k]->dst_p)] = y[k];
            for (auto& id : b.ids) { bind(id, x, vv, true); eval(id, vv, dae); }
            Vec g; for (auto* w : torn) g.push_back(src(*w, x, vv)); return g; };
        Vars scratch = vars;
        Vec sol = solve([&](const Vec& y) { try { Vec g = pass(y, scratch); for (size_t i = 0; i < g.size(); ++i) g[i] -= y[i]; return g; }
                                            catch (const Fail&) { return Vec(y.size(), NaN); } }, y0);
        pass(sol, vars); }
    std::string evaluate(const Vec& design) const {
        std::map<std::string, double> x; std::vector<std::string> out_of_bounds;
        for (size_t i = 0; i < dv_names.size(); ++i) { x[dv_names[i]] = design[i];
            if (i < dv_lo.size() && i < dv_hi.size() && (design[i] < dv_lo[i] || design[i] > dv_hi[i])) out_of_bounds.push_back(dv_names[i]); }
        Vars vars; for (auto& d : comps) { Vec v(d.vars.size(), NaN); for (auto& i : d.inputs) if (std::isfinite(i.def)) v[i.var] = i.def; vars[d.id] = v; }
        std::string status = "CertifiedInDomain";
        try {
            for (auto& b : blocks) {
                if (b.strategy == "COUPLED_ODE_DAE") {
                    std::vector<const Component*> odes; for (auto& id : b.ids) if (c(id).kind == Kind::Ode) odes.push_back(&c(id));
                    Vec y0; for (auto* d : odes) for (auto& s : d->states) y0.push_back(s.initial);
                    Vars stage = vars;
                    auto set = [&](Vars& vs, double t, const Vec& y) { size_t k = 0; for (auto* d : odes) { for (auto& s : d->states) vs[d->id][s.var] = y[k++];
                        if (d->time_var >= 0) vs[d->id][d->time_var] = t; } };
                    Vec y = rk4([&](double t, const Vec& yy) { set(stage, t, yy); close(b, x, stage, true); Vec out;
                        for (auto* d : odes) { Vec r(d->states.size()); d->rates(stage[d->id].data(), r.data()); out.insert(out.end(), r.begin(), r.end()); }
                        return out; }, odes[0]->t_start, odes[0]->t_end, y0, odes[0]->steps);
                    set(vars, odes[0]->t_end, y); close(b, x, vars, true);
                } else if (b.strategy == "SEQUENTIAL_EVAL") { for (auto& id : b.ids) { bind(id, x, vars, false); eval(id, vars, false); } }
                else close(b, x, vars, false);
            }
        } catch (const Fail& f) { status = f.kind == "Diverged" ? "SccSolverDiverged" : "NonFiniteNumeric"; }
        std::map<std::string, double> ports;
        std::vector<Violation> violations;
        double min_margin = std::numeric_limits<double>::infinity();
        bool nonfinite = false;
        for (auto& d : comps) { const Vec& v = vars[d.id];
            for (size_t k = 0; k < d.vars.size(); ++k) { if (int(k) == d.time_var) continue;
                ports[d.id + "." + d.vars[k]] = v[k];
                if (!std::isfinite(v[k])) nonfinite = true; }
            for (auto& i : d.inputs) if (std::isfinite(i.lo) && std::isfinite(i.hi)) {
                const double m = signed_margin(v[i.var], i.lo, i.hi);
                if (!isn(m)) { min_margin = std::min(min_margin, m);
                    if (m < 0.0) violations.push_back({d.id, i.name, v[i.var], i.lo, i.hi, m}); } }
            for (auto& u : d.unknowns) {
                const double m = signed_margin(v[u.var], u.lo, u.hi);
                if (!isn(m)) { min_margin = std::min(min_margin, m);
                    if (m < 0.0) violations.push_back({d.id, u.name, v[u.var], u.lo, u.hi, m}); } } }
        auto metric_value = [&](const std::string& comp, const std::string& port) {
            if (comp == "$DESIGN_VAR") { auto it = x.find(port); return it == x.end() ? NaN : it->second; }
            auto it = ports.find(comp + "." + port); return it == ports.end() ? NaN : it->second; };
        std::map<std::string, double> objectives, constraints, slacks, thresholds;
        for (auto& o : this->objectives) objectives[o.id] = metric_value(o.src_c, o.src_p);
        for (auto& k : this->constraints) {
            const double val = metric_value(k.src_c, k.src_p);
            const double rhs = k.rhs_c.empty() ? k.threshold : metric_value(k.rhs_c, k.rhs_p);
            constraints[k.id] = val; thresholds[k.id] = rhs;
            slacks[k.id] = !k.comparator.empty() && k.comparator[0] == '<' ? rhs - val : val - rhs; }
        for (auto& kv : objectives) if (!std::isfinite(kv.second)) nonfinite = true;
        for (auto& kv : constraints) if (!std::isfinite(kv.second)) nonfinite = true;
        for (auto& kv : thresholds) if (!std::isfinite(kv.second)) nonfinite = true;
        if (status == "CertifiedInDomain") status = nonfinite ? "NonFiniteNumeric" : !violations.empty() ? "UnverifiedExtrapolation" : status;

        auto map_json = [](const std::map<std::string, double>& m) {
            std::string out = "{"; bool first = true;
            for (auto& kv : m) { if (!first) out += ","; first = false; out += jstr(kv.first) + ":" + jnum(kv.second); }
            return out + "}"; };
        auto violations_json = [](const std::vector<Violation>& vv) {
            std::string out = "["; bool first = true;
            for (auto& v : vv) { if (!first) out += ","; first = false;
                out += "{\"component_id\":" + jstr(v.component_id) + ",\"port_name\":" + jstr(v.port_name)
                     + ",\"observed\":" + jnum(v.observed) + ",\"certified_lo\":" + jnum(v.certified_lo)
                     + ",\"certified_hi\":" + jnum(v.certified_hi) + ",\"signed_margin\":" + jnum(v.signed_margin) + "}"; }
            return out + "]"; };
        const std::string vjson = violations_json(violations);
        std::string ob_json = "["; for (size_t i = 0; i < out_of_bounds.size(); ++i) { if (i) ob_json += ","; ob_json += jstr(out_of_bounds[i]); }
        ob_json += "]";
        std::string out = "{\"status\":" + jstr(status)
            + ",\"design\":" + map_json(x)
            + ",\"objectives\":" + map_json(objectives)
            + ",\"constraints\":" + map_json(constraints)
            + ",\"slacks\":" + map_json(slacks)
            + ",\"thresholds\":" + map_json(thresholds)
            + ",\"ports\":" + map_json(ports)
            + ",\"violations\":" + vjson;
        if (!out_of_bounds.empty()) out += ",\"out_of_bounds\":" + ob_json;
        out += ",\"min_margin\":" + jnum(std::isfinite(min_margin) ? min_margin : 1.0) + "}";
        return out; }
};
}  // namespace am
