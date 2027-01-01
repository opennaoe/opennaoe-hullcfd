# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The Quick estimate of one speed: every term, the total and what limits it.

``C_T = C_V + C_W + C_B + C_TR`` on the reference area of the case. C_V and its parts come
from the double-body solve (:mod:`shipcfd.quick_estimate.reading`); C_W, C_B and C_TR from
Holtrop and Mennen (1982) with Holtrop (1984), on the hull form measured below the still
waterplane (:mod:`shipcfd.quick_estimate.hull_form`), with Holtrop's (1984) estimate of the
half angle of entrance.

Every condition that limits the result is listed in ``conditions``, each with a code, a
level and a sentence:

- ``blocking``: no total is stated. The force history is incomplete or did not settle, or
  the empirical method refuses the hull form.
- ``correction``: the result rests on a correction the method makes, stated with its values
  (a bulb centroid capped at 0.6 T_F).
- ``caution``: the result is computed, outside what the comparisons with measurements cover
  (wall resolution, speed, an immersed transom).
"""

from __future__ import annotations

import math
from pathlib import Path

import trimesh

from shipcfd.quick_estimate import holtrop
from shipcfd.quick_estimate.hull_form import (
    BULB_HEIGHT_LIMIT,
    G,
    bulb_rule,
    hull_form,
)
from shipcfd.quick_estimate.reading import SPLIT_TOLERANCE, YPLUS_BAND

EDITION = "H1984"
ENTRANCE = "estimate"
METHOD_CITATION = "Holtrop and Mennen (1982) with the revisions of Holtrop (1984)"
# Speeds of the comparisons with measurements: KCS, DTC, Series 60 and Wigley from Fn 0.108 to
# 0.316. The assessed range ends at Fn 0.26.
FN_COMPARED = (0.108, 0.316)
FN_JUDGED_MAX = 0.26
# A share of the hull area outside the y+ band above which the wall condition is stated even
# where the mean lies inside it.
WALL_SHARE_LIMIT = 0.10


def comparison_fn(fn: float) -> float:
    """Nominal Fn for comparison warnings only, to the published 0.001 resolution."""
    return math.floor(fn * 1000 + 0.5) / 1000


def _condition(code: str, level: str, text: str, **values) -> dict:
    return {"code": code, "level": level, "text": text, **({"values": values} if values else {})}


def empirical_terms(form: dict, bulb: dict, *, U: float, rho: float, nu: float,
                    S: float) -> dict:
    """Wave, bulb and transom coefficients on the reference area ``S`` of the CFD result.
    The bulb's area and centroid height are those of ``bulb_rule``."""
    a_bt, h_b = (bulb["A_BT"], bulb["h_B"]) if bulb["present"] else (0.0, 0.0)
    h = holtrop.Hull(
        length_waterline_m=form["L_WL"], breadth_m=form["B_WL"],
        draught_forward_m=form["T"], draught_aft_m=form["T"], displacement_m3=form["volume"],
        midship_coefficient=form["C_M"], waterplane_coefficient=form["C_WP"],
        lcb_percent_forward_mid_lwl=form["LCB_pct_fwd_mid_WL"],
        bulb_area_m2=a_bt, bulb_height_m=h_b,
        transom_area_m2=form["A_T"], stern_coefficient=0.0,   # not used by these terms
        wetted_area_m2="estimate", entrance_angle_deg=ENTRANCE, appendages=())
    r = holtrop.resistance(h, speed_mps=U, rho=rho, nu=nu, g=G, edition=EDITION,
                           correlation_area_basis="hull", calculation_mode="model_scale")
    q = 0.5 * rho * U * U * S
    c = r["coefficients"]
    return {
        "method": METHOD_CITATION,
        "edition": EDITION,
        "implementation": f"OpenNAOE Resistance and Propulsion reference, version {holtrop.VERSION}",
        "entrance_half_angle_deg": c["iE"],
        "entrance_half_angle_source": "Holtrop (1984) estimate",
        "Fn_WL": c["Fn"],
        "wave_branch": r["wave_branch"],
        "applicability": r["applicability"],
        "C_W": r["RW_N"] / q, "C_B": r["RB_N"] / q, "C_TR": r["RTR_N"] / q,
        "R_W_N": r["RW_N"], "R_B_N": r["RB_N"], "R_TR_N": r["RTR_N"],
        "C_B_form": c["CB"], "C_P_form": c["CP"],
    }


def share(value: float) -> str:
    """A share of the area as a percentage of three digits; one short of the whole is never all of it."""
    text = f"{100 * value:.3g}"
    return "over 99.9%" if text == "100" and value < 1 else f"{text}%"


def transom_condition(area: float, coefficient: float | None) -> dict:
    """What an immersed transom means for the estimate; ``coefficient`` is its term C_TR, None
    where the empirical method gives no terms for the hull."""
    term = ("the transom term of Holtrop (1984) is not available for this hull form." if coefficient is None else
            "the transom term of Holtrop (1984) is zero at this speed." if coefficient == 0 else
            "the transom term of Holtrop (1984) is included. It may overlap with the pressure part "
            "of the calculated viscous resistance.")
    return _condition(
        "immersed_transom", "caution",
        f"The transom is immersed at rest (A_T = {area:.4g} m², found on the hull surface); {term} "
        "None of the hulls the Quick estimate was compared with had an immersed transom.",
        A_T_m2=area)


def wall_conditions(mean, basis, below, above, low=None, high=None) -> list[dict]:
    """What the hull y+ says of the wall shear: its mean, the shares of the area outside the band
    or, where they are not known, its least and greatest value ``low`` and ``high``."""
    lo, hi = YPLUS_BAND
    if mean is None:
        return [_condition(
            "wall_yplus_unavailable", "caution",
            "No y+ of the solve is available, so the wall resolution of this result is not "
            "stated.")]
    known = below is not None and above is not None
    outside = (below + above > WALL_SHARE_LIMIT if known else
               (low is not None and low < lo) or (high is not None and high > hi))
    if lo <= mean <= hi and not outside:
        return []
    fractions = (f"{share(below)} of the area below {lo:g} and {share(above)} above {hi:g}" if known else
                 ("" if low is None or high is None else f"range {low:.4g} to {high:.4g}; ")
                 + "the share of the area outside the band is not known")
    return [_condition(
        "wall_yplus_outside_band", "caution",
        f"Part of the hull has y+ outside {lo:g} to {hi:g}, the band for wall functions "
        f"({basis}: {mean:.4g}; {fractions}). The shear part is less certain there. The mesh of "
        "the Quick estimate is prescribed. In its comparisons with towing tests, 97–99% of the "
        "area was below 30 on DTC and on KCS up to Fn 0.195.",
        mean=mean, basis=basis, area_share_below_band=below, area_share_above_band=above)]


def speed_conditions(Fn: float, wave_share: float | None = None) -> list[dict]:
    """Whether the speed lies outside those compared with measurements, or above those judged.

    ``wave_share`` is the part of the total that the wave term gives, where a total is stated.
    """
    nominal_fn = comparison_fn(Fn)
    if nominal_fn < FN_COMPARED[0]:
        return [_condition(
            "speed_below_compared", "caution",
            f"Fn {nominal_fn:.3f} is below {FN_COMPARED[0]:.3f}, the lowest speed at which the Quick "
            "estimate was compared with measurements.")]
    if nominal_fn > FN_JUDGED_MAX:
        return [_condition(
            "speed_above_judged", "caution",
            f"Fn {nominal_fn:.3f} is above {FN_JUDGED_MAX:.3f}, the upper limit of the accuracy comparison reported for "
            "Quick estimate."
            + (f" No comparison with measurements was made above Fn {FN_COMPARED[1]:.3f}." if nominal_fn > FN_COMPARED[1] else "")
            + (f" The empirical wave term is {100 * wave_share:.3g}% of the total here." if wave_share is not None else ""))]
    return []


def estimate(reading: dict, hull_path: Path, *, Fn: float, U: float, rho: float, nu: float,
             S: float, L_pp: float, T: float, measured: float | None = None,
             surface: dict | None = None, yplus: dict | None = None) -> dict:
    """The result of one speed from the reading of its solve and its prepared half hull."""
    conditions: list[dict] = []
    comp = reading["completeness"]
    if not (comp["complete"] and comp["final_two_windows_contiguous"]):
        conditions.append(_condition(
            "force_history_incomplete", "blocking",
            "The force history does not end at the declared iteration with every iteration "
            "of its last two windows, so no estimate is stated: "
            + (comp.get("note") or "incomplete") + "."))
    elif reading["settlement"].get("settled_at_end") is not True:
        conditions.append(_condition(
            "force_not_settled", "blocking",
            "The total force or one of its parts (pressure, shear) had not settled at the "
            "end of the solve, so no estimate is stated."))
    if not reading["is_a_drag"]:
        conditions.append(_condition(
            "force_not_a_drag", "blocking",
            "The mean viscous force is not a resistance (its sign is that of a thrust)."))

    mesh = trimesh.load(Path(hull_path), force="mesh")
    form = hull_form(mesh, L_pp, T)
    bulb = bulb_rule(form, L_pp)
    if bulb["h_B_capped"]:
        conditions.append(_condition(
            "bulb_height_capped", "correction",
            f"The bulb centroid is {form['h_B'] / form['T']:.3f} T above the keel, higher than "
            f"the {BULB_HEIGHT_LIMIT:g} T that Holtrop (1984) gives for the bulb term; its "
            "height is capped at that limit for the bulb term.",
            h_B_measured_m=form["h_B"], h_B_used_m=bulb["h_B"], T_m=form["T"]))

    try:
        terms = empirical_terms(form, bulb, U=U, rho=rho, nu=nu, S=S)
    except ValueError as exc:
        terms = None
        conditions.append(_condition(
            "empirical_method_refused", "blocking",
            f"The empirical method does not apply to this hull form: {exc}."))
    if form["A_T"] > 0:
        conditions.append(transom_condition(form["A_T"], terms["C_TR"] if terms else None))
    if terms is not None and terms["Fn_WL"] > 0.5:
        conditions.append(_condition(
            "wave_term_high_speed", "caution",
            f"Fn on the waterline length is {terms['Fn_WL']:.3f}, above 0.5, where Holtrop "
            "(1984) reports that the 1982 method's predictions were often wrong."))

    lo, hi = YPLUS_BAND
    wall = {"band": [lo, hi]}
    below = above = None
    if surface is not None and surface["y_plus"] is not None:
        y = surface["y_plus"]
        basis, mean = "area mean over the hull faces", y["area_mean"]
        below, above = y["area_share_below_band"], y["area_share_above_band"]
        wall.update(source="hull surface at the end of the solve", basis=basis, **y)
    elif yplus is not None:
        basis, mean = "face mean of the yPlus function object, not area-weighted", yplus["face_mean"]
        wall.update(source="yPlus function object", basis=basis, **yplus)
    else:
        basis = mean = None
        wall.update(source="not available", basis=None)
    conditions += wall_conditions(mean, basis, below, above, wall.get("min"), wall.get("max"))
    scales = (surface or {}).get("scale_over_density") or {}
    missing = [part for part, scale in scales.items() if scale is None]
    if missing:
        conditions.append(_condition(
            "hull_distribution_unavailable", "caution",
            f"The {' and '.join(missing)} summed over the written hull surface is zero or not a "
            "number, so its distribution along the hull is not given."))
    differing = [part for part, scale in scales.items()
                 if scale is not None and abs(abs(scale) - 1.0) > SPLIT_TOLERANCE]
    if differing:
        conditions.append(_condition(
            "hull_surface_mismatch", "caution",
            f"The {' and '.join(differing)} force summed over the written hull surface differs from "
            f"that of the forces function object by more than {100 * SPLIT_TOLERANCE:g}%; its "
            "distribution along the hull is approximate."))

    conditions += speed_conditions(Fn)

    blocked = any(c["level"] == "blocking" for c in conditions)
    total = None
    if not blocked and terms is not None:
        c_t = reading["C_V"] + terms["C_W"] + terms["C_B"] + terms["C_TR"]
        total = {"C_T": c_t, "R_T_N": 0.5 * rho * U * U * S * c_t}
    result = {
        "status": "estimate" if total is not None else "no_estimate",
        "viscous": {k: reading[k] for k in ("C_V", "C_shear", "C_viscous_pressure",
                                            "C_F_ITTC57", "one_plus_k", "R_V_N")},
        "empirical": terms,
        "total": total,
        "hull_form": form,
        "bulb": bulb,
        "transom": {"A_T_m2": form["A_T"], "faces": form["transom_faces"],
                    "source": "the wetted transom faces of the hull surface, projected"},
        "wall": wall,
        "conditions": conditions,
    }
    if measured:
        result["comparison"] = {
            "C_T_measured": measured,
            "difference": (total["C_T"] / measured - 1.0) if total else None,
        }
    return result


def finite(value):
    """Strict JSON: a value that is not finite becomes null."""
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
