# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Wigley parabolic hull: analytic test geometry.

Below the design waterline the half-breadth is the classical Wigley form

    y = (B/2) * (1 - (2x/L)^2) * (1 - (z/T)^2)

with ``x`` measured from midship and ``z`` measured downward from the
waterline. Above the waterline the hull is wall-sided (the waterline
section is extruded vertically up to the deck) so the body pierces the
free surface, and the deck is closed with a lid. The result is a
watertight full-body STL.

Output frame matches the tool's default STL input convention
(``stl_orientation: bow_at_x0_aft``): bow at ``x = 0``, ``x`` growing
aft to ``x = L``, ``y`` symmetric about 0, keel at ``z = 0``, waterline
at ``z = T``. Units are whatever the caller passes (metres in practice).

The Wigley form is fore-aft symmetric, so the validation-mode
orientation auto-check (which relies on fine-entry vs full-run
asymmetry) cannot discriminate bow from stern on it. Tests that push a
Wigley hull through validation-mode ingestion bypass that check; the
check itself has dedicated tests with an asymmetric synthetic hull.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import trimesh
from scipy.integrate import trapezoid

# Default full-scale principal dimensions (metres). L/B = 10, B/T = 1.6,
# the proportions of the common Wigley benchmark.
WIGLEY_L = 100.0
WIGLEY_B = 10.0
WIGLEY_T = 6.25
WIGLEY_D = 10.0  # depth keel → deck


def wigley_half_breadth(
    x: np.ndarray, z: np.ndarray, L: float, B: float, T: float
) -> np.ndarray:
    """Half-breadth at (x, z) in the bow-at-x0, keel-at-z0 frame.

    Parameters
    ----------
    x, z
        Longitudinal position from the bow and height above the keel.
    L, B, T
        Length, full beam and draft.

    Returns
    -------
    np.ndarray
        Half-breadth ``y >= 0``; wall-sided above ``z = T``.
    """
    xi = 2.0 * (np.asarray(x) - L / 2.0) / L
    zeta = np.clip((T - np.asarray(z)) / T, 0.0, 1.0)
    return (B / 2.0) * (1.0 - xi**2) * (1.0 - zeta**2)


def wigley_mesh(
    L: float = WIGLEY_L,
    B: float = WIGLEY_B,
    T: float = WIGLEY_T,
    D: float = WIGLEY_D,
    nx: int = 81,
    nz_below: int = 24,
    nz_above: int = 6,
) -> trimesh.Trimesh:
    """Build a watertight full-body Wigley hull.

    Parameters
    ----------
    L, B, T, D
        Length, full beam, draft and depth (keel to deck), ``D > T``.
    nx
        Number of longitudinal stations (including both ends).
    nz_below, nz_above
        Number of vertical intervals below and above the waterline.

    Returns
    -------
    trimesh.Trimesh
        Watertight, outward-oriented mesh with positive volume.
    """
    if D <= T:
        raise ValueError(f"D must exceed T, got D={D}, T={T}")
    xs = np.linspace(0.0, L, nx)
    # Cosine spacing below the WL clusters points near keel and WL.
    zb = T * (1.0 - np.cos(np.linspace(0.0, np.pi / 2.0, nz_below + 1)))
    za = np.linspace(T, D, nz_above + 1)[1:]
    zs = np.concatenate([zb, za])
    X, Z = np.meshgrid(xs, zs, indexing="ij")
    Y = wigley_half_breadth(X, Z, L, B, T)

    nzp = len(zs)

    def side(sign: float) -> tuple[np.ndarray, np.ndarray]:
        # Keep exact +0.0 on the centreplane so port and starboard
        # vertices there merge (a signed -0.0 would not).
        y = np.where(Y == 0.0, 0.0, sign * Y)
        verts = np.column_stack([X.ravel(), y.ravel(), Z.ravel()])
        faces = []
        for i in range(nx - 1):
            for k in range(nzp - 1):
                a = i * nzp + k
                b = (i + 1) * nzp + k
                c = (i + 1) * nzp + k + 1
                d = i * nzp + k + 1
                # Mirror the quad diagonal about midship so neither
                # keel/end corner gets a triangle lying wholly on y = 0.
                if 2 * i < nx - 1:
                    faces.append([a, b, c])
                    faces.append([a, c, d])
                else:
                    faces.append([a, b, d])
                    faces.append([b, c, d])
        return verts, np.array(faces)

    v_stbd, f_stbd = side(+1.0)
    v_port, f_port = side(-1.0)
    f_port = f_port[:, ::-1] + len(v_stbd)

    # Deck lid: strip between the starboard and port top rows.
    top = np.arange(nx) * nzp + (nzp - 1)
    lid = []
    off = len(v_stbd)
    for i in range(nx - 1):
        s0, s1 = top[i], top[i + 1]
        p0, p1 = top[i] + off, top[i + 1] + off
        lid.append([s0, s1, p1])
        lid.append([s0, p1, p0])

    verts = np.vstack([v_stbd, v_port])
    faces = np.vstack([f_stbd, f_port, np.array(lid)])
    mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=True)
    mesh.merge_vertices()
    mesh.update_faces(mesh.nondegenerate_faces())
    mesh.remove_unreferenced_vertices()
    if mesh.volume < 0:
        mesh.invert()
    return mesh


def write_wigley_stl(path: str | Path, **kwargs) -> Path:
    """Write :func:`wigley_mesh` to ``path`` as binary STL and return it."""
    path = Path(path)
    wigley_mesh(**kwargs).export(path)
    return path


def wigley_displacement(L: float, B: float, T: float) -> float:
    """Exact displaced volume below the waterline: ``(4/9) L B T``."""
    return 4.0 / 9.0 * L * B * T


def wigley_vcb_below_wl(T: float) -> float:
    """Exact vertical centre of buoyancy, metres below the waterline.

    The section area is proportional to ``1 - zeta^2`` (``zeta`` = depth
    / T), so the centroid depth is
    ``T * (1/2 - 1/4) / (2/3) = 0.375 T``.
    """
    return 0.375 * T


def wigley_wetted_surface(
    L: float, B: float, T: float, n: int = 2001
) -> float:
    """Wetted surface below the waterline (both sides), by quadrature.

    Integrates ``sqrt(1 + y_x^2 + y_z^2)`` over the centreplane
    projection with the trapezoidal rule on an ``n x n`` grid,
    independently of any triangulated mesh.
    """
    x = np.linspace(-L / 2.0, L / 2.0, n)
    d = np.linspace(0.0, T, n)  # depth below WL
    Xg, Dg = np.meshgrid(x, d, indexing="ij")
    fx = 1.0 - (2.0 * Xg / L) ** 2
    fz = 1.0 - (Dg / T) ** 2
    y_x = (B / 2.0) * (-8.0 * Xg / L**2) * fz
    y_z = (B / 2.0) * fx * (-2.0 * Dg / T**2)
    integrand = np.sqrt(1.0 + y_x**2 + y_z**2)
    one_side = trapezoid(trapezoid(integrand, d, axis=1), x)
    return 2.0 * float(one_side)


def wigley_particulars(stl_path: str | Path, scale_factor: float):
    """Particulars self-consistent with a Wigley STL at ``scale_factor``.

    Measured by running the STL through ingestion and hydrostatics
    without declared particulars, so a validation-mode build on the
    same STL passes the 3% hydrostatics gate by construction. Returns a
    :class:`shipcfd.hydrostatics.ParticularsDeclared` at model scale.
    """
    from shipcfd.hydrostatics import ParticularsDeclared, compute_hydrostatics
    from shipcfd.stl_io import ingest_stl

    T_model = WIGLEY_T * scale_factor
    ing = ingest_stl(
        stl_path,
        scale_factor=scale_factor,
        T=T_model,
        L_pp_declared=None,
        mode="no_particulars",
    )
    hydro = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T_model, mode="no_particulars"
    )
    return ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=hydro.B_computed,
        T=hydro.T_computed,
        nabla=hydro.nabla,
        S=hydro.S,
    )


def bypass_orientation_check(monkeypatch) -> None:
    """Disable the validation-mode orientation auto-check.

    The Wigley hull is fore-aft symmetric, so the fine-entry vs
    full-run signature cannot tell bow from stern on it. The check has
    tests of its own.
    """
    monkeypatch.setattr(
        "shipcfd.stl_io._check_orientation_geometry",
        lambda *args, **kwargs: None,
    )
