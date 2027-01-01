# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The exported report of a Quick estimate, in the format of the time-domain report.

:func:`compose` writes the same parts, in the same order, as :func:`shipcfd.report_pdf.compose`
does for a time-domain analysis: the main results with a picture; the case and its model; the
results; the checks; the method, definitions and scope; and the appendices. The PDF and the web
page are both made from it.

The results are the ones the analysis saved, and the curves are its ``history.csv``. Three
statements are written from saved numbers rather than copied, so that a report of an earlier
analysis carries no earlier wording: what the hull y+ says of the wall shear, what an immersed
transom means, and whether the speed lies among those compared with measurements.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path

import numpy as np

from shipcfd.quick_estimate.estimate import (
    speed_conditions,
    transom_condition,
    wall_conditions,
)
from shipcfd.quick_estimate.reading import SETTLED_CHANGE, SETTLED_HALFWIDTH, WINDOW

LEAD = {"correction": "Correction:", "caution": "Caution:"}
#: Conditions written from the saved numbers, in place of the sentences saved with them.
REWRITTEN = {"wall_yplus_outside_band", "wall_yplus_unavailable", "speed_below_compared", "speed_above_judged", "immersed_transom"}


def _four(value, unit=""):
    """A result to four significant digits, as the Results page shows it (3.490, not 3.49)."""
    if value is None or not math.isfinite(value):
        return "not available"
    from shipcfd.report_pdf import _powers, _signed

    text = "0" if value == 0 else _powers(_signed(f"{value:#.4g}".rstrip(".")))
    return f"{text} {unit}" if unit else text


def _thousand(value):
    """A coefficient on the ×10³ scale."""
    return _four(None if value is None else 1000 * value)


def conditions(result: dict) -> list[dict]:
    """What limits this estimate, in the words of this version."""
    wall = result.get("wall") or {}
    mean = wall.get("area_mean", wall.get("face_mean"))
    return (
        speed_conditions(result["identity"]["Fn"], result["empirical"]["C_W"] / result["total"]["C_T"])
        + [c for c in result["conditions"] if c["code"] not in REWRITTEN]
        + ([transom_condition(result["hull_form"]["A_T"], result["empirical"]["C_TR"])] if result["hull_form"]["A_T"] > 0 else [])
        + wall_conditions(mean, wall.get("basis"), wall.get("area_share_below_band"), wall.get("area_share_above_band"),
                          wall.get("min"), wall.get("max"))
    )


def _history(path):
    """Iteration and the three viscous coefficients of the saved full history."""
    with Path(path).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    column = lambda name: np.array([float(row[name]) for row in rows])
    return column("iteration"), column("C_V"), column("C_viscous_pressure"), column("C_shear")


def _hull_flow(record, summary):
    """The hull surface that the solve saved last, with its iteration; None for the surface where the file
    could not be read, and None alone where the solve saved none."""
    from shipcfd import report_scene as scene

    where = scene.saved_surface(record, summary.get("execution_id"), "hullSurface", "hullSurface.vtp")
    if where is None:
        return None
    try:
        surface = scene.read_surface(where[0], ("p", "yPlus"))
    except (ValueError, IndexError, MemoryError):  # a surface that is not whole is not drawn
        return None, where[1]
    return surface, where[1]


def _pressure_view(report, hull, triangles, quantity, iteration, *, keep):
    """The pressure on the hull from ahead and from astern: the picture of the first page."""
    from shipcfd import report_pdf as pages
    from shipcfd import report_scene as scene

    _, values, chart, low, high, title = quantity
    panels = []
    for note, azimuth in (("Bow, from below", 52), ("Stern, from below", 128)):
        view = scene.Scene.turned(azimuth, -18)
        view.add(hull.above, scene.GREY, light=0.4)
        for sign in (1, -1):
            view.add(triangles * [1, sign, 1], (values, scene.colour(chart, low, high)), light=0.22)
        panels.append((note, view))
    return pages.views(report, panels, f"Pressure coefficient C_p on the hull below the still waterline at iteration {iteration:.0f}. The part above it is not calculated and is grey.",
                       f"Two oblique pictures of the hull from below with the bow on the left, coloured by the local pressure coefficient at iteration {iteration:.0f}: one seen from ahead of the bow, one from astern.",
                       bar=(chart, low, high, title), keep=keep)


def compose(root, record, summary, analysis, *, case_name=None, hull_name=None, hull_path=None):
    """The report, before it is written to a file."""
    from shipcfd import report_pdf as pages
    from shipcfd.report_layout import DASHES, SERIES
    from shipcfd.report_pdf import _num

    q = summary["quick_estimate"]
    if q["status"] != "estimate" or not q.get("total"):
        raise ValueError("This solve states no estimate, so there is no report of one.")
    ident, viscous, empirical, total = q["identity"], q["viscous"], q["empirical"], q["total"]
    solve, form, bulb, wall = q["solve"], q["hull_form"], q["bulb"], q.get("wall") or {}
    average, settled = solve["averaging"], solve["settlement"]
    first, last = average["first_iteration"], average["last_iteration"]
    case = case_name or f"{ident['case_id']} Fn {ident['Fn']:g}"
    newtons = lambda force, symbol, value: f"{_four(force, 'N')}  ({symbol} × 10³ = {_thousand(value)})"
    hull = pages.read_hull(hull_path, float(ident["T"]))
    flow = _hull_flow(record, summary)
    quantities = []
    if flow is not None and flow[0] is not None:
        surface, iteration = flow
        triangles = surface.points[surface.faces]
        quantities = pages.flow_quantities(triangles, surface, None, "p", 2 / ident["U"] ** 2)

    # ---- the first page
    report = pages.start(case, "Quick estimate", summary, analysis, "Saved result")
    settled_at = settled.get("settled_at_iteration")
    force_settled = ("yes" + (f", first from iteration {settled_at:.0f}" if settled_at is not None else "; first settled iteration not recorded")
                     if settled.get("settled_at_end") else "no")
    mean = wall.get("area_mean", wall.get("face_mean"))
    if mean is None:
        yplus = "not available in the saved output"
    else:
        # The shares of the area outside the band, where there are any, are in the caution below.
        below, above = wall.get("area_share_below_band"), wall.get("area_share_above_band")
        yplus = (f"{'area' if 'area_mean' in wall else 'face'} mean {_num(mean)}, range {_num(wall['min'])} to {_num(wall['max'])}"
                 + ("; the share of the area outside 30 to 300 is not known" if below is None else
                    "; all of it within 30 to 300" if below == above == 0 else ""))
    speed_row = ("Speed, Froude and Reynolds numbers", f"{_num(ident['U'], unit='m/s')}, Fn {_num(ident['Fn'])}, Re {_num(ident['Re'])}")
    report.table(("Quantity", "Result"), [
        ("Total resistance R_T (full hull)", _four(total["R_T_N"], "N")),
        ("Total coefficient C_T × 10³", _thousand(total["C_T"])),
        ("Viscous resistance, calculated", newtons(viscous["R_V_N"], "C_V", viscous["C_V"])),
        ("Wave resistance, empirical", newtons(empirical["R_W_N"], "C_W", empirical["C_W"])),
        ("Bulb resistance, empirical", newtons(empirical["R_B_N"], "C_bulb", empirical["C_B"])),
        ("Immersed-transom resistance, empirical", newtons(empirical["R_TR_N"], "C_TR", empirical["C_TR"])),
        speed_row,
        ("Force settled (total, pressure, shear)", force_settled),
        ("Hull y+ measured in the flow", yplus),
    ], widths=(4, 6))
    report.cautions([(LEAD.get(item["level"], "Note:"), item["text"]) for item in conditions(q)]
                    + ([("Caution:", pages.BOW_SENTENCE)] if pages.bow_unchecked(record) else []))
    if hull is not None:
        if quantities and quantities[0][0].startswith("Pressure"):
            _pressure_view(report, hull, triangles, quantities[0], iteration, keep=70)
        else:
            pages.hull_shape(report, hull, keep=70)

    # ---- 1: the case
    report.section("Case and model")
    stations = pages.hull_section(report, hull, "Half the hull is drawn in (a) and (b) (y ≤ 0). Only the part below z = 0 is calculated.")
    report.heading("Inputs")
    report.table(("Quantity", "Value"), [
        ("Hull file", hull_name or "not recorded"),
        ("Reference length", f"{_num(ident['L_pp'], unit='m')} ({ident['length_basis']})"),
        ("Wetted area S", f"{_num(ident['S'], unit='m²')} ({ident['S_source']})"),
        ("Draught, waterline beam, displaced volume", f"{_num(ident['T'], unit='m')}, {_num(form['B_WL'], unit='m')}, {_num(form['volume'], unit='m³')}"),
        speed_row,
        ("Water density, kinematic viscosity", f"{_num(ident['rho_water'], unit='kg/m³')}, {_num(ident['nu_water'], 4, 'm²/s')}"),
        ("Sinkage and trim", "fixed at 0 m and 0°"),
    ], "Inputs of the case", widths=(4, 6))
    lcb = form["LCB_pct_fwd_mid_WL"]
    centre = "at the middle of the waterline" if abs(lcb) < 5e-4 else (
        f"{_num(abs(lcb), 3)}% of L_WL {'forward' if lcb > 0 else 'aft'} of the middle of the waterline")
    report.heading("Hull form for the empirical terms")
    report.table(("Quantity below the waterline", "Value"), [
        ("Waterline length L_WL, beam B_WL", f"{_num(form['L_WL'], unit='m')}, {_num(form['B_WL'], unit='m')}"),
        ("Midship and waterplane area coefficients", f"{_num(form['C_M'])}, {_num(form['C_WP'])}"),
        ("Prismatic and block coefficients on L_WL", f"{_num(empirical['C_P_form'])}, {_num(empirical['C_B_form'])}"),
        ("Centre of buoyancy", centre),
        ("Bulb: transverse area, height of its centre",
         f"{_num(bulb['A_BT'], unit='m²')}, {_num(bulb['h_B'], unit='m')}" + (" (capped)" if bulb["h_B_capped"] else "") if bulb["present"] else "no bulb"),
        ("Immersed transom area", _num(form["A_T"], unit="m²") if form["A_T"] > 0 else "none"),
        ("Half angle of entrance, Froude number on L_WL", f"{_num(empirical['entrance_half_angle_deg'])}° ({empirical['entrance_half_angle_source']}), {_num(empirical['Fn_WL'])}"),
    ], "Hull form as the empirical terms take it", widths=(5, 5))
    check, gate = q["mesh"].get("check") or {}, q["mesh"].get("gate") or {}
    cells = check.get("cells")
    interval = f"iterations {first:.0f} to {last:.0f} of {solve['declared_iterations']}"
    report.heading("Mesh and averaging")
    report.table(("Quantity", "Value"), [
        ("Mesh, prescribed by the method", f"{cells:,} cells" if type(cells) is int else "number of cells not recorded"),
        ("Prism-layer coverage", f"{_num(gate['coverage_pct'])}%" if gate.get("coverage_pct") is not None else "not recorded"),
        ("Largest non-orthogonality, largest skewness",
         ", ".join("not recorded" if check.get(key) is None else f"{_num(check[key], 3)}{unit}" for key, unit in (("max_non_orthogonality", "°"), ("max_skewness", "")))),
        ("Hull y+ estimated before meshing", _num(summary.get("mesh_yplus_estimate"))),
        ("Averaged interval", interval),
    ], "Mesh and averaged interval", widths=(5, 5))

    # ---- 2: the results
    report.section("Results")
    report.heading("Resistance")
    report.intro("The viscous resistance is calculated. The wave, bulb and transom resistance are empirical estimates added to it; no waves are calculated.")
    newton = total["R_T_N"] / total["C_T"]
    line = lambda name, source, value, force=None: (name, source, _thousand(value), _four(value * newton if force is None else force), f"{100 * value / total['C_T']:.1f}")
    report.table(("Part", "Source", "Coefficient × 10³", "Resistance (N)", "Share (%)"), [
        line("Wall-shear part of C_V", "calculated", viscous["C_shear"]),
        line("Pressure part of C_V", "calculated", viscous["C_viscous_pressure"]),
        line("Viscous C_V, sum of the two", "calculated", viscous["C_V"], viscous["R_V_N"]),
        line("Wave C_W", "empirical", empirical["C_W"], empirical["R_W_N"]),
        line("Bulb C_bulb", "empirical", empirical["C_B"], empirical["R_B_N"]),
        line("Immersed transom C_TR", "empirical", empirical["C_TR"], empirical["R_TR_N"]),
        line("Total C_T", "sum", total["C_T"], total["R_T_N"]),
    ], "Resistance of the full hull", widths=(3.4, 1.7, 2.1, 1.9, 1.3), numeric=(2, 3, 4))
    pages.composition(report, [(name, value / total["C_T"]) for name, value in (
        ("Wall shear", viscous["C_shear"]), ("Viscous pressure", viscous["C_viscous_pressure"]), ("Wave", empirical["C_W"]),
        ("Bulb", empirical["C_B"]), ("Immersed transom", empirical["C_TR"]))])
    report.table(("Quantity", "Value"), [
        ("Friction line C_F × 10³ (ITTC-57)", _thousand(viscous["C_F_ITTC57"])),
        ("Form factor 1 + k = C_V / C_F", _four(viscous["one_plus_k"])),
    ], "Form factor", widths=(6, 4))
    viscous_table = report.tables - 1
    report.heading("Force history")
    iteration_, c_v, c_p, c_s = _history(Path(root) / "history.csv")
    pages.history_plots(
        report, iteration_, ("C_V × 10³", "Viscous total", c_v), (("Coefficient × 10³", "Pressure part", c_p), ("Coefficient × 10³", "Wall-shear part", c_s)),
        (first, last), (viscous["C_V"], viscous["C_viscous_pressure"], viscous["C_shear"]), "Iteration", (
            f"Calculated coefficients by iteration. The upright axis of (a) is fitted to the history after its first tenth, so start-up values can lie outside it. (b) to (d) show the averaged interval; the averages are the values of Table {viscous_table}. "
            "The empirical terms are not in these curves.",
            f"Four line plots against the iteration, from {len(iteration_)} saved force samples between iterations {iteration_.min():.0f} and {iteration_.max():.0f}: the viscous coefficient over the whole history, and the viscous "
            f"coefficient, its pressure part and its wall-shear part over the averaged interval, iterations {first:.0f} to {last:.0f}, with their averages {_thousand(viscous['C_V'])}, {_thousand(viscous['C_viscous_pressure'])} and {_thousand(viscous['C_shear'])}."))
    report.heading("Flow on the hull")
    if quantities:
        shown = pages.flow_names(quantities)
        report.intro(pages.instant("Values saved at iteration", iteration, float(iteration_.max())) + "."
                     + (" The local pressure coefficient is C_p = 2 p / U², with the kinematic pressure p, which is the pressure divided by the density, in m²/s². It is relative to the undisturbed flow and holds no hydrostatic part." if "pressure" in shown else "")
                     + pages.left_out(flow[0]))
        pages.hull_maps(report, hull, triangles, quantities, f"{pages.opening(shown)} on the hull below the still waterline at iteration {iteration:.0f}, as saved for each cell face. The bow is on the left. Values beyond the ends of a colour bar have its end colour.",
                        f"Maps of the {shown} on the hull below the still waterline at iteration {iteration:.0f}, {'each ' if len(quantities) > 1 else ''}from the side and from below, with the bow on the left.")
    else:
        report.paragraph(("The saved output has no flow on the hull" if flow is None else "The flow saved on the hull could not be read" if flow[0] is None else "The saved output has no pressure and no y+ on the hull") + ", so it is not drawn. The results are not affected.")
    report.heading("Force along the hull")
    along = q.get("distribution") or {}
    parts = [(name, words, along.get(f"C_{name}_by_station")) for name, words in (("pressure", "Pressure part"), ("shear", "Wall-shear part"))]
    parts = [part for part in parts if part[2] is not None]
    annexes = []
    if not parts:
        report.paragraph("The force along the hull is not available in the saved output. The results are not affected.")
    else:
        x = np.asarray(along["x_over_L"], float)

        def curves(axes):
            for name, _, values in parts:
                index = 0 if name == "pressure" else 1
                axes.plot(x, 1000 * np.asarray(values, float), color=SERIES[index], linewidth=1.05, linestyle=DASHES[index], marker=("o", "s")[index], markersize=2.8)
            axes.axhline(0, color="#8d99a6", linewidth=0.45, zorder=0)
            axes.set_xlim(float(x.max()) + 0.02, float(x.min()) - 0.02)

        report.plots([{"draw": curves, "x": "x / L from midship, the bow on the left", "y": "Coefficient × 10³"}],
                     f"Force on {len(x)} equal lengths of the hull below the waterline at iteration {along['iteration']:.0f}. The values of a part add up to its coefficient at that iteration; a negative value is a forward force.",
                     f"Line plot of the {' and the '.join(words.lower() for _, words, _ in parts)} of C_V × 10³ on {len(x)} equal lengths of the hull, from x / L = {_num(float(x.max()), 3)} at the bow, on the left, "
                     f"to {_num(float(x.min()), 3)} at the stern. The values are in a table of this report.",
                     height=175, key=[(words, SERIES[0 if name == "pressure" else 1], DASHES[0 if name == "pressure" else 1], 1.05) for name, words, _ in parts])

        def force_table():
            report.appendix("Force along the hull")
            report.table(("x / L from midship", *(f"{words} × 10³" for _, words, _ in parts)),
                         list(zip(pages.column(x), *(pages.column([1000 * float(v) for v in values]) for _, _, values in parts)))[::-1],
                         "Force along the hull, from the bow to the stern", numeric=tuple(range(len(parts) + 1)))
        annexes.append(force_table)

    # ---- 3: the checks
    comparison = q.get("comparison") or {}
    difference = comparison.get("difference")
    report.section("Numerical checks")
    report.table(("Check", "Result"), [
        ("Solve", summary["execution_outcome"]),
        ("Force settled (total, pressure, shear)", force_settled),
        ("Hull y+ measured in the flow", yplus),
        ("Hull y+ estimated before meshing", _num(summary.get("mesh_yplus_estimate"))),
        ("Numerical uncertainty", "not evaluated: no study of mesh sensitivity"),
        ("Comparison with a measurement",
         "not part of this result" if comparison.get("C_T_measured") is None else
         f"measured C_T × 10³ = {_thousand(comparison['C_T_measured'])}" + ("" if difference is None else f"; the estimate differs by {100 * difference:+.1f}%")),
    ], "Checks before the numbers are used", widths=(4, 6))
    report.paragraph(f"Settled: the means of the last two windows of {WINDOW} iterations differ by less than {100 * SETTLED_CHANGE:g}%, and the 95% half-width of the last mean is below {100 * SETTLED_HALFWIDTH:g}%, "
                     "for the total; the pressure and shear parts are tested against the same shares of the total.")
    report.paragraph("A completed solve, an accepted mesh and a settled force are separate facts. None of them establishes the accuracy of the resistance: mesh sensitivity and comparison with measurements remain necessary.")

    # ---- 4 and the appendices
    if stations:
        annexes.append(lambda: pages.stations_appendix(report, hull, stations))
    pages.closing(report, (
        "Fixed hull, steady flow. The water below the still waterline is calculated for half the hull with simpleFoam and the k-omega SST model with wall functions (OpenFOAM), under a flat plane of symmetry at z = 0 "
        "(a double body). The water flows along −x, so the viscous resistance is −2 times the mean x-force on the half hull over the averaged interval.",
        f"C_W, C_bulb (column “C_B” of results.csv) and C_TR are the wave, bulb and immersed-transom terms of {empirical['method']}, for the hull form of Section 1. The 1982 paper limits the method to hull forms "
        "resembling the average ship and gives no numeric range, so its application to this hull is not assessed.",
    ), (
        "C_T = R_T / (½ ρ S U²), with the density, wetted area and speed of Inputs; every coefficient is on this area. C_T = C_V + C_W + C_bulb + C_TR.",
        "C_F is the ITTC-57 friction line at the Reynolds number of Inputs. It is used only for the form factor 1 + k = C_V / C_F.",
    ), summary, analysis, annexes, recipe=str(q["recipe_id"]))
    return report
