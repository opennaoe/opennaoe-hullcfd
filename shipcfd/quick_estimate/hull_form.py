# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The hull form below the still waterplane, for the empirical terms of the Quick estimate.

Measured on the half hull of the case (``constant/triSurface/hull.stl``: x forward, the half
hull at y <= 0, still waterplane z = 0). Sections are integrated by the divergence theorem on
the cut segments of the surface: the half area below z = 0 is the sum over segments of
y n_y ds, with (n_y, n_z) the in-plane outward normal, exact for straight segments. The
forward perpendicular is where the waterline meets the stem (the forward end of the z = 0
cut); A_BT and h_B are the section there and its centroid above the keel; the midship
section is L_pp/2 aft of it. A_T is the transverse projection of the wetted transom faces
(``transom_area``), so that a raked transom keeps its area. The half angle of entrance is
also reported as the slope of the waterline over three ranges near the bow, since it has no
unique measure; the estimate uses Holtrop's (1984) formula for it.

The bulb term applies only where the hull has a bulb, decided from the surface
(``bulb_rule``): some part of the hull below the waterplane lies forward of the forward
perpendicular by more than BULB_PROTRUSION_MIN of L_pp (a plain stem has nothing there). A
bulb whose centroid lies higher than Holtrop's (1984, p. 273) limit of 0.6 T_F is kept, with
its centroid height capped at that limit and the cap stated with the result. The test cannot
tell a bulb from a forefoot that reaches forward of the waterline, as on an axe or inverted
bow, for which Holtrop's method is not meant.
"""

from __future__ import annotations

import math

import numpy as np
import trimesh

G = 9.81
STATIONS = 3001
ENTRANCE_RANGES = ((0.005, 0.03), (0.01, 0.05), (0.02, 0.08))   # fractions of L_WL from the bow
BULB_PROTRUSION_MIN = 0.005   # of L_pp: KCS's bulb reaches 0.030, DTC's 0.014
BULB_HEIGHT_LIMIT = 0.6       # of T_F, Holtrop (1984, p. 273)
TRANSOM_FACING = 0.7          # -n_x above which a face counts as facing aft (within 45.6 deg)
TRANSOM_REACH = 0.01          # of L_WL: how near the aft end of the waterline a transom starts
WATERLINE_TOLERANCE = 1e-6    # of L_WL: a vertex this close to z = 0 is on the waterplane


def _cut(mesh, origin, normal):
    lines, faces = trimesh.intersections.mesh_plane(
        mesh, plane_normal=normal, plane_origin=origin, return_faces=True)
    return lines, mesh.face_normals[faces]


def _below(p, q, axis):
    a, b = p[axis], q[axis]
    if a <= 0 and b <= 0:
        return p, q
    if a > 0 and b > 0:
        return None
    r = p + (a / (a - b)) * (q - p)
    return (p, r) if a <= 0 else (r, q)


def section(mesh, x: float) -> tuple[float, float]:
    """Half area below z = 0 of the section at x, and its first moment about z = 0."""
    lines, normals = _cut(mesh, [x, 0.0, 0.0], [1.0, 0.0, 0.0])
    area = moment = 0.0
    for (p, q), n in zip(lines, normals):
        seg = _below(p, q, 2)
        h = math.hypot(n[1], n[2])
        if seg is None or h < 1e-12:
            continue
        p, q = seg
        ny = n[1] / h
        ds = math.hypot(q[1] - p[1], q[2] - p[2])
        y1, z1, y2, z2 = p[1], p[2], q[1], q[2]
        area += 0.5 * (y1 + y2) * ny * ds
        moment += ds * (y1 * z1 / 3 + y2 * z2 / 3 + (y1 * z2 + y2 * z1) / 6) * ny
    return abs(area), (moment if area >= 0 else -moment)


def waterline(mesh) -> tuple[float, np.ndarray]:
    """Half waterplane area at z = 0 and the segments of the waterline."""
    lines, normals = _cut(mesh, [0.0, 0.0, 0.0], [0.0, 0.0, 1.0])
    area = 0.0
    for (p, q), n in zip(lines, normals):
        h = math.hypot(n[0], n[1])
        if h < 1e-12:
            continue
        area += 0.5 * (p[1] + q[1]) * (n[1] / h) * math.hypot(q[0] - p[0], q[1] - p[1])
    return abs(area), lines


def half_breadth(lines: np.ndarray, x: float) -> float:
    """The largest |y| of the waterline at x, interpolated along its segments."""
    best = 0.0
    for p, q in lines:
        lo, hi = sorted((p[0], q[0]))
        if not lo <= x <= hi or hi - lo < 1e-15:
            continue
        y = p[1] + (x - p[0]) / (q[0] - p[0]) * (q[1] - p[1])
        best = max(best, abs(y))
    return best


def submerged_forward_end(mesh, x_forward_perpendicular: float) -> float:
    """The largest x of the hull below the waterplane: of the vertices below z = 0, and of
    the waterline, whose forward end is the forward perpendicular."""
    v = mesh.vertices
    below = v[v[:, 2] < 0.0]
    return max(float(below[:, 0].max()) if len(below) else -math.inf, x_forward_perpendicular)


def bulb_rule(form: dict, L_pp: float) -> dict:
    """Whether the bulb term applies, and the area and centroid height it takes."""
    protrusion = form["x_submerged_forward_end"] - form["x_forward_perpendicular"]
    present = protrusion > BULB_PROTRUSION_MIN * L_pp
    out = {"present": bool(present), "protrusion_m": protrusion,
           "protrusion_over_L_pp": protrusion / L_pp,
           "threshold_over_L_pp": BULB_PROTRUSION_MIN,
           "A_BT": form["A_BT"] if present else 0.0,
           "h_B_measured": form["h_B"], "h_B": form["h_B"] if present else 0.0,
           "h_B_capped": False}
    if not present:
        out["note"] = (f"the hull below the waterplane reaches {1e3 * max(protrusion, 0.0):.1f} mm "
                       f"({100 * max(protrusion, 0.0) / L_pp:.2f} % of L_pp) forward of the "
                       f"forward perpendicular, not more than the {100 * BULB_PROTRUSION_MIN:g} % "
                       "that marks a bulb: no bulb term")
        return out
    limit = BULB_HEIGHT_LIMIT * form["T"]
    if form["h_B"] > limit:
        out.update(h_B=limit, h_B_capped=True,
                   note=(f"the bulb centroid is {form['h_B'] / form['T']:.3f} T_F above the keel, "
                         f"higher than Holtrop's limit of {BULB_HEIGHT_LIMIT:g} T_F; "
                         "its height is capped at that limit for the bulb term"))
    return out


def _below_polygon(tri: np.ndarray) -> list:
    """The part of a triangle at or below z = 0, as a polygon."""
    out = []
    for i in range(3):
        p, q = tri[i], tri[(i + 1) % 3]
        if p[2] <= 0.0:
            out.append(p)
        if (p[2] < 0.0 < q[2]) or (q[2] < 0.0 < p[2]):
            out.append(p + (p[2] / (p[2] - q[2])) * (q - p))
    return out


def _projected_yz(poly: list) -> float:
    if len(poly) < 3:
        return 0.0
    y = np.array([v[1] for v in poly])
    z = np.array([v[2] for v in poly])
    return 0.5 * abs(float(np.dot(y, np.roll(z, -1)) - np.dot(np.roll(y, -1), z)))


def transom_area(mesh, x_aft: float, L_WL: float) -> tuple[float, int]:
    """Half the immersed transverse area of the transom at rest: the transverse projection
    of the wetted part of the transom, found as the connected faces that face aft (-n_x
    above TRANSOM_FACING), reach below the waterplane and include a face that reaches it
    (across it, or with a vertex or an edge on it) within TRANSOM_REACH of L_WL of the
    waterline's aft end. A raked transom is projected,
    not cut; a transom whose edge lies above the waterplane has no such face and gives 0."""
    mesh = mesh.copy()
    mesh.merge_vertices()                 # faces that touch share their vertices
    tris, normals = mesh.triangles, mesh.face_normals
    zmin, zmax = tris[:, :, 2].min(axis=1), tris[:, :, 2].max(axis=1)
    facing = (-normals[:, 0] > TRANSOM_FACING) & (zmin < 0.0)
    # a seed reaches the waterplane: it crosses it, or meets it with a vertex or an edge
    # (a surface split at the waterline), within a tolerance on the coordinates
    seeds = np.flatnonzero(facing & (zmax >= -WATERLINE_TOLERANCE * L_WL)
                           & (tris[:, :, 0].min(axis=1) <= x_aft + TRANSOM_REACH * L_WL))
    if not len(seeds):
        return 0.0, 0
    neighbours: dict[int, list[int]] = {}
    for a, b in mesh.face_adjacency:
        if facing[a] and facing[b]:
            neighbours.setdefault(int(a), []).append(int(b))
            neighbours.setdefault(int(b), []).append(int(a))
    found, stack = set(), [int(i) for i in seeds]
    while stack:
        i = stack.pop()
        if i in found:
            continue
        found.add(i)
        stack.extend(j for j in neighbours.get(i, ()) if j not in found)
    area = sum(_projected_yz(_below_polygon(tris[i])) for i in found)
    return area, len(found)


def hull_form(mesh, L_pp: float, T: float) -> dict:
    """The parameters Holtrop's wave, bulb and transom terms take, from the surface."""
    half_wp, lines = waterline(mesh)
    pts = lines.reshape(-1, 3)
    xa, xf = float(pts[:, 0].min()), float(pts[:, 0].max())
    L = xf - xa
    B = 2.0 * float(np.abs(pts[:, 1]).max())
    xs = np.linspace(mesh.bounds[0][0] + 1e-6, mesh.bounds[1][0] - 1e-6, STATIONS)
    A = np.array([section(mesh, x)[0] for x in xs])
    half_vol = float(np.trapezoid(A, xs))
    xb = float(np.trapezoid(A * xs, xs)) / half_vol
    a_mid = section(mesh, xf - 0.5 * L_pp)[0]
    a_bt, m_bt = section(mesh, xf - 1e-4)
    a_tr, transom_faces = transom_area(mesh, xa, L)
    slopes = {}
    for lo, hi in ENTRANCE_RANGES:
        x = np.linspace(xf - hi * L, xf - lo * L, 41)
        k = np.polyfit(x, [half_breadth(lines, xi) for xi in x], 1)[0]
        slopes[f"{lo:g}-{hi:g} L_WL"] = math.degrees(math.atan(abs(k)))
    return {
        "L_WL": L, "B_WL": B, "T": T, "volume": 2.0 * half_vol,
        "C_M": 2.0 * a_mid / (B * T), "C_WP": 2.0 * half_wp / (L * B),
        "LCB_pct_fwd_mid_WL": 100.0 * (xb - 0.5 * (xa + xf)) / L,
        "A_BT": 2.0 * a_bt, "h_B": (m_bt / a_bt + T) if a_bt > 0 else 0.0,
        "A_T": 2.0 * a_tr if a_tr > 1e-6 * B * T else 0.0, "transom_faces": transom_faces,
        "entrance_half_angle_measured_deg": slopes,
        "x_forward_perpendicular": xf, "x_aft_waterline": xa,
        "x_submerged_forward_end": submerged_forward_end(mesh, xf),
    }
