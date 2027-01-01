# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""One-page HTML report of a Quick estimate.

A single self-contained file: no JavaScript and no external resources, figures embedded as
PNG. Every number is a field of the result (:mod:`shipcfd.quick_estimate.result`); the
force history drawn is the one the result was read from. Contents: the case; the estimate
with every term; the conditions that limit it; the force history with the averaging window;
the shear and pressure force along the hull; the hull form the empirical terms take.
"""

from __future__ import annotations

import html
from datetime import datetime, timezone

import numpy as np
from matplotlib.figure import Figure

from shipcfd.post import FORCE_COL_PRESSURE_X, FORCE_COL_TIME, FORCE_COL_TOTAL_X, \
    FORCE_COL_VISCOUS_X
from shipcfd.report import _CSS, FIG_SIZE_IN, _png_data_uri, tool_version
from shipcfd.scope import FULL_NAME, SCOPE, run_scope_lines

#: The axis of a force history reaches at least this share of the value to either side of it.
LEAST_AXIS_SHARE = 0.005
LEVEL_LABEL = {"blocking": "No estimate", "correction": "Correction", "caution": "Caution"}


def _e3(value) -> str:
    return "—" if value is None else f"{1e3 * value:.4f}"


def _row(label: str, value: str, unit: str = "") -> str:
    """One table row. ``value`` is text; ``label`` and ``unit`` are markup of this module."""
    return (f"<tr><th scope='row'>{label}</th><td class='num'>{html.escape(value)}"
            f"{(' ' + unit) if unit else ''}</td></tr>")


def _bulb(bulb: dict) -> str:
    """The rows of the bulb: its transverse area and the height of the centre of that area."""
    if not bulb["present"]:
        return _row("Bulb", "none")
    return (_row("Bulb: transverse area A<sub>BT</sub>", f"{bulb['A_BT']:.4g}", "m²")
            + _row("Bulb: height of its centre h<sub>B</sub>", f"{bulb['h_B']:.4g}",
                   "m" + (" (capped)" if bulb["h_B_capped"] else "")))


def _fig_history(forces: np.ndarray, result: dict) -> str:
    k = result["identity"]
    per_newton = -2.0 / (0.5 * k["rho_water"] * k["S"] * k["U"] ** 2)
    it = forces[:, FORCE_COL_TIME]
    a = result["solve"]["averaging"]
    w0, w1 = a["first_iteration"], a["last_iteration"]
    fig = Figure(figsize=(FIG_SIZE_IN[0], 2 * FIG_SIZE_IN[1] - 0.6), layout="constrained")
    ax_t, ax_c = fig.subplots(2, 1, sharex=True)
    series = (("$C_V$", FORCE_COL_TOTAL_X, "C0", ax_t),
              ("$C_{shear}$", FORCE_COL_VISCOUS_X, "C2", ax_c),
              ("$C_{pressure}$", FORCE_COL_PRESSURE_X, "C1", ax_c))
    for ax in (ax_t, ax_c):
        if w0 is not None:
            ax.axvspan(w0, w1, color="0.9", label="averaging window" if ax is ax_t else None)
    for label, col, colour, ax in series:
        y = per_newton * forces[:, col]
        ax.plot(it, 1e3 * y, lw=0.7, color=colour, label=label)
    for ax in (ax_t, ax_c):
        mask = it >= it.max() / 4 if len(it) else []
        if len(it) and mask.any():
            vals = np.concatenate([1e3 * per_newton * forces[mask, col]
                                   for _l, col, _c, a2 in series if a2 is ax])
            lo, hi = float(vals.min()), float(vals.max())
            # A settled force is drawn as a level line, not as its last digits.
            pad = max(0.25 * (hi - lo), LEAST_AXIS_SHARE * max(abs(lo), abs(hi))) or 1.0
            ax.set_ylim(lo - pad, hi + pad)
        ax.ticklabel_format(axis="y", useOffset=False)
        ax.set_ylabel("coefficient × 10³")
        ax.legend(loc="upper right", fontsize="small")
    ax_c.set_xlabel("iteration")
    return _png_data_uri(fig)


def _fig_distribution(distribution: dict) -> str:
    x = np.asarray(distribution["x_over_L"])
    fig = Figure(figsize=FIG_SIZE_IN, layout="constrained")
    ax = fig.add_subplot()
    for name, colour in (("shear", "C2"), ("pressure", "C1")):
        if distribution[f"C_{name}_by_station"] is not None:
            ax.plot(x, 1e3 * np.asarray(distribution[f"C_{name}_by_station"]), "o-", color=colour,
                    ms=3, label=name)
    ax.axhline(0.0, color="0.5", lw=0.6)
    ax.set_xlabel("x / L from midship (bow to the right)")
    ax.set_ylabel("coefficient × 10³ per station")
    ax.legend(loc="upper left", fontsize="small")
    return _png_data_uri(fig)


def render_html(result: dict, forces: np.ndarray, *, run_record: dict | None = None,
                hull_name: str | None = None) -> str:
    """The report page of ``result``; ``forces`` is the force history it was read from."""
    k, v, e, t = result["identity"], result["viscous"], result["empirical"], result["total"]
    mesh, solve, bulb = result["mesh"], result["solve"], result["bulb"]
    cells = (mesh.get("check") or {}).get("cells")
    gate = mesh.get("gate") or {}
    title = f"{FULL_NAME}: Quick estimate, {html.escape(str(k['case_id']))}, Fn {k['Fn']:g}"
    case_rows = "".join([
        _row("Method", "Quick estimate (double-body RANS with empirical wave terms)"),
        _row("Hull", hull_name or "as prepared"),
        _row("Fn", f"{k['Fn']:g}"),
        _row("U", f"{k['U']:.4f}", "m/s"),
        _row(f"Length ({k['length_basis']})", f"{k['L_pp']:.4f}", "m"),
        _row("Draught", f"{k['T']:.4f}", "m"),
        _row("Reference area S", f"{k['S']:.4f}", f"m² ({k['S_source']})"),
        _row("Water", f"ρ = {k['rho_water']:g} kg/m³, ν = {k['nu_water']:.5g} m²/s"),
        _row("Re", f"{k['Re']:.4g}"),
        _row("Mesh", f"{k['mesh_preset']}, Quick estimate recipe {result['recipe_id']}"),
        _row("Cells", "not available" if cells is None else f"{cells:,}".replace(",", " ")),
        _row("Mesh check: layer coverage",
             "not available" if gate.get("coverage_pct") is None
             else f"{gate['coverage_pct']:.1f} %"),
        _row("Iterations averaged",
             "—" if solve["averaging"]["first_iteration"] is None
             else f"{solve['averaging']['first_iteration']:g} to "
                  f"{solve['averaging']['last_iteration']:g} of {solve['declared_iterations']}"),
        _row("Settled at the end (total, pressure, shear)",
             ("yes" + (f", first from iteration {solve['settlement']['settled_at_iteration']:g}"
                       if solve["settlement"].get("settled_at_iteration") is not None else
                       ", first settled iteration unknown"))
             if solve["settlement"].get("settled_at_end") else "no"),
    ])
    terms = "".join([
        _row("C<sub>V</sub> (viscous, double body)", _e3(v["C_V"])),
        _row("&nbsp;&nbsp;C<sub>shear</sub>", _e3(v["C_shear"])),
        _row("&nbsp;&nbsp;C<sub>viscous pressure</sub>", _e3(v["C_viscous_pressure"])),
        _row("C<sub>W</sub> (wave)", _e3(e["C_W"] if e else None)),
        _row("C<sub>bulb</sub>", _e3(e["C_B"] if e else None)),
        _row("C<sub>TR</sub> (immersed transom)", _e3(e["C_TR"] if e else None)),
        _row("<strong>C<sub>T</sub></strong>", _e3(t["C_T"] if t else None)),
        _row("R<sub>T</sub>", "—" if not t else f"{t['R_T_N']:.4g}", "N" if t else ""),
        _row("C<sub>F</sub> by ITTC-57", _e3(v["C_F_ITTC57"])),
        _row("1 + k = C<sub>V</sub> / C<sub>F</sub>", f"{v['one_plus_k']:.4f}"),
    ])
    comparison = ""
    if result.get("comparison"):
        c = result["comparison"]
        diff = "—" if c["difference"] is None else f"{100 * c['difference']:+.1f} %"
        comparison = (f"<p>Measured C<sub>T</sub> × 10³: {_e3(c['C_T_measured'])}; "
                      f"difference of the estimate: {diff}.</p>")
    conditions = "".join(
        f"<li><strong>{LEVEL_LABEL.get(c['level'], c['level'])}.</strong> "
        f"{html.escape(c['text'])}</li>" for c in result["conditions"])
    conditions = (f"<ul>{conditions}</ul>" if conditions
                  else "<p>No condition limits this result.</p>")
    method = ("<p>C<sub>T</sub> = C<sub>V</sub> + C<sub>W</sub> + C<sub>B</sub> + "
              "C<sub>TR</sub>. C<sub>V</sub> is the viscous resistance of the hull below the still "
              "waterplane, from a steady RANS solve of its double body (k-ω SST with wall "
              "functions), averaged over the last 1000 iterations. C<sub>W</sub>, C<sub>B</sub> "
              "and C<sub>TR</sub> are the wave, bulb and immersed-transom terms of "
              + (html.escape(e["method"]) if e else "the empirical method")
              + ", with the half angle of entrance estimated by Holtrop's (1984) formula, on the "
              "hull form measured below the waterplane. The empirical terms are estimates by the "
              "cited method; the method does not resolve the waves.</p>")
    form = result["hull_form"]
    form_rows = "".join([
        _row("L<sub>WL</sub>", f"{form['L_WL']:.4f}", "m"),
        _row("B<sub>WL</sub>", f"{form['B_WL']:.4f}", "m"),
        _row("Volume", f"{form['volume']:.5g}", "m³"),
        _row("C<sub>M</sub>, C<sub>WP</sub>", f"{form['C_M']:.4f}, {form['C_WP']:.4f}"),
        _row("LCB", f"{form['LCB_pct_fwd_mid_WL']:+.3f}", "% of L<sub>WL</sub> forward of mid"),
        _bulb(bulb),
        _row("Immersed transom A<sub>T</sub>", f"{form['A_T']:.4g}", "m²"),
        _row("Half angle of entrance",
             "—" if not e else f"{e['entrance_half_angle_deg']:.2f}", "° (Holtrop 1984)"),
        _row("Fn on L<sub>WL</sub>", "—" if not e else f"{e['Fn_WL']:.4f}"),
    ])
    figures = f"<h2>Force history</h2><img alt='Force history' src='{_fig_history(forces, result)}'>"
    if any((result.get("distribution") or {}).get(f"C_{part}_by_station") for part in ("shear", "pressure")):
        figures += ("<h2>Along the hull</h2><img alt='Shear and pressure force along the hull' "
                    f"src='{_fig_distribution(result['distribution'])}'>")
    lines = run_scope_lines(run_record) if run_record is not None else [f"Scope: {SCOPE}"]
    scope = "".join(f"<p class='scope'>{html.escape(line)}</p>" for line in lines)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status = ("Estimate" if t else "No estimate: see the conditions below")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<style>{_CSS}</style></head><body>
<h1>{title}</h1>
{scope}
<h2>Case</h2><table>{case_rows}</table>
<h2>Result: {status}</h2><table>{terms}</table>{comparison}
<p>Coefficients × 10³ on the reference area S; R<sub>T</sub> is the resistance of the whole hull.</p>
<h2>Conditions</h2>{conditions}
<h2>Method</h2>{method}
{figures}
<h2>Hull form below the waterplane</h2><table>{form_rows}</table>
<p class="provenance">{FULL_NAME} {html.escape(tool_version())}; written {stamp}.</p>
</body></html>
"""
