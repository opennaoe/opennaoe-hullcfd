# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Hull surface (STL or OBJ) ingestion for the ship-resistance CFD pipeline.

Loads a hull surface (STL or OBJ; it must be closed, except that a
port half-body may be open at y = 0), detects whether it is full-body
or half-body, clips to the port side if needed, finds the forward and
aft perpendiculars (FP/AP) at the design waterline, applies the configured
scale factor, and applies the OpenFOAM case-coordinate transform.

Coordinate frames:

- **Input frame (default ``bow_at_x0_aft`` convention).** ``x = 0``
  at bow stem; ``x`` grows aft to ``LOA``. ``y`` symmetric about 0;
  ``z = 0`` at the keel. STLs may instead declare
  ``stl_orientation: bow_at_xLpp_fwd`` (bow at max-x, stern at
  ``x = 0``); those are x-reversed in memory at ingestion so the
  rest of the pipeline sees the default convention. In validation
  mode a geometric orientation auto-check (waterline fineness +
  forefoot presence, :func:`_check_orientation_geometry`) runs after
  any declared flip and aborts if the geometry contradicts the
  resulting orientation.

- **Scaled frame.** Same as input frame but multiplied by
  ``scale_factor`` uniformly. The mesh in this frame is at the
  *working* (model) scale.

- **Case frame (OpenFOAM convention).** Output of :func:`ingest_stl`:
  bow at ``x = +L_pp_used / 2``, AP near ``x = -L_pp_used / 2``;
  ``y`` unchanged from scaled frame (``y <= 0``, half-body); ``z = 0``
  at the calm-water free surface, keel at ``z = -T``.

Scale conventions for the inputs:

- ``scale_factor`` is multiplied uniformly into the mesh once, here.
- ``T`` is at the **same scale as the scaled mesh** (i.e. model
  scale). In validation mode the user supplies particulars at
  experiment scale, which is already model scale; pass that ``T``
  directly. In ``mode="no_particulars"`` (ingestion without declared
  particulars; not reachable from the CLI, which is validation-only)
  the caller computes the model-scale ``T`` before calling.
- ``L_pp_declared`` (validation only) follows the same convention as
  ``T`` (model scale).

The hull STL written downstream to ``constant/triSurface/hull.stl`` is
the ``mesh`` field of the returned :class:`STLIngestionResult`. It is
deliberately **not** closed at the ``y = 0`` plane: that plane is the
OpenFOAM domain symmetry boundary, handled by the patch BC, and any
face there would be picked up by snappyHexMesh as hull surface. As a
result :attr:`STLIngestionResult.is_watertight` is normally ``False``
post-clip — that is by design and not a gate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np
import trimesh
from trimesh.intersections import slice_mesh_plane

logger = logging.getLogger(__name__)


# ---------------------- Constants -----------------------------------

CENTERLINE_BAND_PCT = 0.05
WATERLINE_BAND_PCT = 0.05
HALF_BODY_THRESHOLD = 0.05
TRANSOM_DENSITY_FACTOR = 2.0
TRANSOM_AFT_FRACTION = 0.6
TRANSOM_NUM_BINS = 200
LPP_OVER_LOA_MIN = 0.93
LPP_OVER_LOA_MAX = 1.00
# The L_pp cross-check catches wrong units (mm gives x1000, feet x3.28).
# The measured length runs from the stem at the design waterline to the
# transom and exceeds L_pp by a few per cent on hulls with a stern
# overhang, so the tolerance sits well above that.
LPP_VALIDATION_TOLERANCE_PCT = 10.0

# Epsilon (metres) for stripping pre-existing cap triangles on the
# symmetry plane y=0. Microscopic vs any plausible hull feature width
# at any supported scale_factor (model scale at λ≤1).
SYMMETRY_PLANE_STRIP_EPSILON = 1e-6

# Surface formats accepted under ``stl_path``. OBJ is read into the same
# triangle mesh as an STL; the case always gets an STL written by the
# tool (constant/triSurface/hull.stl).
SUPPORTED_SURFACE_SUFFIXES = (".stl", ".obj")

# Closed-surface check: a surface may be open only on the centreplane
# (a port half-body left open at y = 0). Boundary edges with both ends
# within this fraction of the largest |y| of y = 0 count as centreplane.
CENTREPLANE_OPEN_TOL_FRAC = 1e-6
# Before the check, vertices closer than this fraction of the hull's
# x-extent (about L_pp) are welded, so CAD exports whose adjacent
# patches miss each other by rounding do not fail. trimesh's own merge
# on loading is absolute (1e-8 in file units) and misses such gaps.
CLOSED_CHECK_WELD_FRAC = 1e-6

# Supported stl_orientation declarations. "bow_at_x0_aft" is the
# default convention (bow stem at x=0, x grows aft); "bow_at_xLpp_fwd"
# is the reverse (stern at x=0, bow at max-x) and is x-reflected at
# ingestion.
SUPPORTED_ORIENTATIONS = ("bow_at_x0_aft", "bow_at_xLpp_fwd")

# Orientation auto-check parameters (see _check_orientation_geometry).
# End bands are 10% of the x-extent: ships with parallel midbody reach
# full beam well inside the forward third, so wider bands would not tell
# the bow from the stern.
ORIENT_END_BAND_FRAC = 0.10
# Forefoot check: a bow must carry geometry well below half-draft
# within the forward 5% of the x-extent (forefoot or bulb). A stern
# counter overhang dips at most just below the WL there.
ORIENT_FWD_SUBMERGED_FRAC = 0.05
ORIENT_FWD_SUBMERGED_Z_FRAC = 0.5


# ---------------------- Errors --------------------------------------


class STLDetectionError(ValueError):
    """Raised when FP/AP detection fails or an L_pp sanity check fails."""


# ---------------------- Result --------------------------------------


@dataclass
class STLIngestionResult:
    """Output of :func:`ingest_stl`.

    Scale conventions (see module docstring for the full picture):

    - ``mesh`` is in the **case frame** (model scale, OpenFOAM coords).
    - ``fp_stl``, ``ap_stl``, ``L_pp_stl`` are in the **input frame**
      (input scale, bow-at-x0 orientation).
    - ``L_pp_used`` is at **model scale** — ``L_pp_declared`` in
      validation mode, ``L_pp_stl * scale_factor`` in no_particulars mode.
    - ``L_pp_relerr_pct`` is the validation cross-check
      ``|scale_factor * L_pp_stl - L_pp_declared| / L_pp_declared * 100``.
      ``None`` in no_particulars mode.
    - ``half_body_input`` is ``True`` if the input STL was already
      half-body (no clip applied).
    - ``is_watertight`` is a diagnostic; it is normally ``False``
      post-clip because the ``y = 0`` cut is left open on purpose.
    - ``notes`` is a human-readable log of decisions made during
      ingestion (loaded faces, half-body detection, FP/AP method,
      transform parameters).
    """

    mesh: trimesh.Trimesh
    fp_stl: float
    ap_stl: float
    L_pp_stl: float
    L_pp_used: float
    L_pp_relerr_pct: float | None
    half_body_input: bool
    is_watertight: bool
    notes: list[str] = field(default_factory=list)


# ---------------------- Public API ----------------------------------


def ingest_stl(
    stl_path: str | Path,
    scale_factor: float,
    T: float,
    L_pp_declared: float | None,
    mode: Literal["validation", "no_particulars", "prediction"],
    stl_orientation: str = "bow_at_x0_aft",
    *,
    orientation_check: bool = True,
    detect_perpendiculars: bool = True,
    x_ref_fwd: float = 0.0,
    keel_to_z0: bool = False,
) -> STLIngestionResult:
    """Load a hull surface (STL or OBJ), clean / detect / scale / transform it.

    Parameters
    ----------
    stl_path
        Path to the source surface, an STL or OBJ file.
    scale_factor
        Uniform scale applied to the mesh. ``0 < scale_factor <= 1``.
    T
        Design draft, **at model scale** (same scale as the scaled
        mesh). Caller's responsibility — see module docstring.
    L_pp_declared
        Validation mode: user-provided ``L_pp`` at model scale.
        no_particulars mode: ignored, pass ``None``.
    mode
        ``"validation"`` or ``"no_particulars"``.
    stl_orientation
        ``"bow_at_x0_aft"`` (default) or
        ``"bow_at_xLpp_fwd"`` (bow at max-x; the mesh is x-reversed
        in memory at ingestion). A geometric auto-check runs after
        any declared flip and raises :class:`STLDetectionError` if
        the geometry contradicts the resulting orientation.

    orientation_check
        Prediction mode only: ``False`` skips the geometric orientation
        auto-check and records a warning in ``notes``.
    detect_perpendiculars
        Prediction mode only: ``False`` skips FP/AP detection (used when
        the reference length is the computed waterline length, which
        FP/AP detection cannot cross-check); ``fp_stl``/``ap_stl``/
        ``L_pp_stl`` are then NaN.
    x_ref_fwd
        Prediction mode only: model-scale input-frame x of the forward
        end of the reference length. The case transform maps it to
        ``x_case = +L/2``. ``0`` (validation) keeps the FP at ``x_stl = 0``.

    keel_to_z0
        Prediction mode only: ``True`` moves the surface vertically, in
        memory, so that its lowest point is at ``z = 0`` (see
        :func:`move_keel_to_z0`); the draught is then measured from that
        point. The file is not changed.

    Returns
    -------
    STLIngestionResult
        See class docstring.

    Raises
    ------
    NotImplementedError
        For unsupported ``stl_orientation``.
    STLDetectionError
        When FP or AP detection fails, or the no_particulars-mode
        ``L_pp / LOA`` sanity check fails.
    ValueError
        For invalid ``mode``, missing ``L_pp_declared`` in validation,
        or out-of-range ``scale_factor`` / ``T``.
    """
    stl_path = Path(stl_path)
    notes: list[str] = []

    _check_orientation(stl_orientation)

    if mode not in ("validation", "no_particulars", "prediction"):
        raise ValueError(
            "mode must be 'validation', 'no_particulars' or 'prediction', "
            f"got {mode!r}"
        )
    if mode in ("validation", "prediction") and L_pp_declared is None:
        raise ValueError(f"L_pp_declared is required in {mode} mode")
    if not (0 < scale_factor <= 1):
        raise ValueError(f"scale_factor must be in (0, 1], got {scale_factor}")
    if T <= 0:
        raise ValueError(f"T must be positive, got {T}")

    # 1. Load (STL or OBJ) and require a closed surface.
    mesh = _load_hull_surface(stl_path)
    notes.append(
        f"loaded {stl_path.name}: {len(mesh.faces)} faces; "
        f"input bounds {tuple(np.round(mesh.bounds[0], 4).tolist())} → "
        f"{tuple(np.round(mesh.bounds[1], 4).tolist())}"
    )

    # 1.4. Declared vertical datum (in memory only).
    if keel_to_z0:
        mesh, moved = move_keel_to_z0(mesh)
        notes.append(
            f"keel_to_z0: surface moved by dz={moved:.9g} (input scale) so "
            "that its lowest point is z=0; the file is unchanged"
        )

    # 1.5. Declared-orientation flip (in memory only; the on-disk STL
    # is never modified).
    if stl_orientation == "bow_at_xLpp_fwd":
        mesh = _flip_x(mesh)
        notes.append(
            "declared bow_at_xLpp_fwd: applied x-reversal "
            "x' = (x_min + x_max) - x; mesh now in bow_at_x0_aft convention"
        )

    # 1.6. Geometric orientation auto-check on the convention-frame
    # mesh (bow must be at min-x after any declared flip). Aborts with
    # STLDetectionError if the geometry contradicts the declared
    # orientation. VALIDATION MODE ONLY: the fineness/forefoot signatures
    # hold for conventional merchant hulls but not for arbitrary forms
    # (e.g. a fore-aft symmetric Wigley hull, or a hull with a WL
    # entrance wider than its stern). The particulars-free mode is for
    # machine-generated geometry in a known convention.
    T_input = T / scale_factor
    if mode == "validation":
        _check_orientation_geometry(mesh, T_input, stl_orientation, notes)
    elif mode == "prediction":
        if orientation_check:
            _check_orientation_geometry(mesh, T_input, stl_orientation, notes)
        else:
            notes.append(
                "WARNING: orientation auto-check disabled "
                "(orientation_check: false); the declared stl_orientation "
                "is trusted without a geometric check"
            )
            logger.warning(
                "orientation auto-check disabled by orientation_check: false"
            )
    else:
        notes.append(
            "orientation auto-check skipped (no_particulars mode: STL "
            "convention guaranteed by generator)"
        )

    # 2. Half-body / clip.
    half_body_input = _is_half_body(mesh)
    if half_body_input:
        notes.append("half-body input detected; no clip applied")
    else:
        notes.append("full-body input detected; clipping to y <= 0 (cap=False)")
        mesh = _clip_to_port(mesh)
        _require_port_geometry(mesh, stl_path)
        notes.append(f"after clip: {len(mesh.faces)} faces")

    # 3-4. FP / AP detection at INPUT scale (T_input computed above).
    if mode == "prediction" and not detect_perpendiculars:
        fp_stl = ap_stl = L_pp_stl = float("nan")
        notes.append("FP/AP detection skipped (reference length is L_WL)")
    else:
        fp_stl = _detect_fp(mesh, T_input)
        ap_stl, ap_method = _detect_ap(mesh, T_input)
        L_pp_stl = ap_stl - fp_stl
    if not np.isnan(L_pp_stl):
        notes.append(
            f"FP={fp_stl:.4f}, AP={ap_stl:.4f} (input scale; AP via {ap_method})"
        )
        notes.append(f"L_pp_stl={L_pp_stl:.4f} (input scale)")

    # 5. Resolve L_pp_used at MODEL scale + cross-check.
    L_pp_relerr_pct: float | None = None
    if mode == "validation":
        assert L_pp_declared is not None  # guarded above; for mypy
        L_pp_used = float(L_pp_declared)
        L_pp_stl_model = L_pp_stl * scale_factor
        L_pp_relerr_pct = (
            abs(L_pp_stl_model - L_pp_declared) / L_pp_declared * 100.0
        )
        notes.append(
            f"validation L_pp cross-check: declared={L_pp_declared:.4f} m, "
            f"scale_factor*L_pp_stl={L_pp_stl_model:.4f} m, "
            f"|err|={L_pp_relerr_pct:.2f}%"
        )
        if L_pp_relerr_pct > LPP_VALIDATION_TOLERANCE_PCT:
            logger.warning(
                "L_pp cross-check: the STL's length from the bow at the "
                "design waterline to the transom, times scale_factor, is "
                "%.4f m; the declared L_pp is %.4f m, %.2f%% apart (more "
                "than %.2f%%). A few per cent is normal, because the transom "
                "of a stern overhang lies aft of the AP and the stem can lie "
                "forward of the FP; a factor of 10 or 1000 means the STL is "
                "in the wrong units or scale_factor is wrong. Warning only; "
                "the case continues.",
                L_pp_stl_model,
                L_pp_declared,
                L_pp_relerr_pct,
                LPP_VALIDATION_TOLERANCE_PCT,
            )
    elif mode == "prediction":
        assert L_pp_declared is not None  # guarded above
        L_pp_used = float(L_pp_declared)
        if not np.isnan(L_pp_stl):
            L_pp_stl_model = L_pp_stl * scale_factor
            L_pp_relerr_pct = (
                abs(L_pp_stl_model - L_pp_used) / L_pp_used * 100.0
            )
            notes.append(
                f"L_pp cross-check: declared={L_pp_used:.4f} m, "
                f"scale_factor*L_pp_stl={L_pp_stl_model:.4f} m, "
                f"|err|={L_pp_relerr_pct:.2f}% (warn-only)"
            )
    else:  # no_particulars
        LOA_input = float(mesh.bounds[1, 0] - mesh.bounds[0, 0])
        _validate_lpp_no_particulars(L_pp_stl, LOA_input)
        L_pp_used = L_pp_stl * scale_factor
        notes.append(
            f"no_particulars L_pp/LOA={L_pp_stl / LOA_input:.4f} "
            f"(in [{LPP_OVER_LOA_MIN}, {LPP_OVER_LOA_MAX}])"
        )

    # 6. Apply scale (mesh now at model scale).
    mesh = _apply_scale(mesh, scale_factor)
    notes.append(
        f"applied scale_factor={scale_factor}; mesh now at model scale"
    )

    # 7. Apply case-coordinate transform.
    mesh = _apply_case_transform(
        mesh, L_pp_used=L_pp_used, T=T, x_ref_fwd=x_ref_fwd
    )
    notes.append(
        f"applied case transform "
        f"(x'=L_pp_used/2-x, y'=y, z'=z-T) with "
        f"L_pp_used={L_pp_used:.4f}, T={T:.4f}"
    )
    if x_ref_fwd:
        notes.append(
            f"case frame shifted so the reference length's forward end "
            f"(x_stl={x_ref_fwd:.6f} m, model scale) sits at x=+L/2"
        )

    # 7.5. Strip pre-existing cap triangles on the symmetry plane.
    # Source STLs from CAD exports often include a
    # flat polygon at y=0 to keep the mesh watertight. trimesh's
    # slice_mesh_plane(cap=False) doesn't remove these coplanar
    # triangles, so they are stripped here — otherwise snappyHexMesh
    # meshes them as hull patch surface, with a spurious pressure force.
    mesh, n_stripped = _strip_symmetry_plane_triangles(mesh)
    if n_stripped > 0:
        notes.append(
            f"stripped {n_stripped} symmetry-plane (y≈0) cap triangles"
        )
        logger.info(
            "Stripped %d cap triangles at y=0 symmetry plane", n_stripped
        )

    # 8. Diagnostic.
    is_watertight = bool(mesh.is_watertight)
    notes.append(f"is_watertight (post-transform; diagnostic): {is_watertight}")

    return STLIngestionResult(
        mesh=mesh,
        fp_stl=float(fp_stl),
        ap_stl=float(ap_stl),
        L_pp_stl=float(L_pp_stl),
        L_pp_used=float(L_pp_used),
        L_pp_relerr_pct=L_pp_relerr_pct,
        half_body_input=bool(half_body_input),
        is_watertight=is_watertight,
        notes=notes,
    )


# ---------------------- Private helpers -----------------------------


def _load_hull_surface(path: str | Path) -> trimesh.Trimesh:
    """Load the hull surface from an STL or OBJ file as one triangle mesh.

    OBJ: every object and group is
    merged into one mesh, faces with more than three vertices are split
    into triangles, and materials, textures and normals are dropped (the
    mesh is rebuilt from vertices and faces alone, which also welds the
    vertices that objects share). Either way the surface must then pass
    :func:`_require_closed`.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".stl":
        mesh = trimesh.load(path, process=True, force="mesh")
    elif suffix == ".obj":
        loaded = trimesh.load(
            path, file_type="obj", process=False, force="mesh", skip_materials=True
        )
        mesh = trimesh.Trimesh(
            vertices=np.asarray(loaded.vertices, dtype=np.float64),
            faces=np.asarray(loaded.faces),
            process=True,
        )
    else:
        raise ValueError(
            f"{path.name}: unsupported surface format {path.suffix!r}; "
            f"use one of {', '.join(SUPPORTED_SURFACE_SUFFIXES)}"
        )
    if len(mesh.faces) == 0:
        raise STLDetectionError(f"{path.name}: no triangles in the surface file")
    _require_closed(mesh, path)
    return mesh


def _require_closed(mesh: trimesh.Trimesh, path: Path) -> None:
    """Raise if the surface is open anywhere except the centreplane.

    The check runs on a copy whose vertices closer than
    ``CLOSED_CHECK_WELD_FRAC`` times the x-extent are welded (the mesh
    passed on is not changed). An open edge is an edge used by one
    triangle only. A full-body hull must have none; a port half-body may
    be open at ``y = 0``, where the domain's symmetry plane closes it.
    """
    vertices, faces = _weld_vertices(
        mesh.vertices, mesh.faces, CLOSED_CHECK_WELD_FRAC * float(mesh.extents[0])
    )
    edges = np.sort(faces[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    boundary = trimesh.grouping.group_rows(edges, require_count=1)
    if len(boundary) == 0:
        return
    ends = vertices[edges[boundary]]                       # (n, 2, 3)
    tol = CENTREPLANE_OPEN_TOL_FRAC * float(np.max(np.abs(vertices[:, 1])))
    off = np.any(np.abs(ends[:, :, 1]) > tol, axis=1)
    n_open = int(np.count_nonzero(off))
    if n_open:
        length = float(np.linalg.norm(ends[off, 1] - ends[off, 0], axis=1).sum())
        raise STLDetectionError(
            f"{Path(path).name}: the surface is not watertight: {n_open} open "
            f"edges (edges used by one triangle only), {length:.4g} long in "
            f"total in file units, after welding vertices closer than "
            f"{CLOSED_CHECK_WELD_FRAC:g} of the hull length. Close the surface "
            f"in the CAD tool, or locate the openings with OpenFOAM's "
            f"surfaceCheck and repair them with surfaceClean, then retry. A "
            f"port half-body may be open on the centreplane y = 0 only."
        )


def _weld_vertices(
    vertices: np.ndarray, faces: np.ndarray, tol: float
) -> tuple[np.ndarray, np.ndarray]:
    """Merge vertices within ``tol`` of each other (transitively) and drop
    the triangles that collapse; return the new vertices and faces."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    n = len(vertices)
    pairs = cKDTree(vertices).query_pairs(tol, output_type="ndarray")
    if len(pairs) == 0:
        return vertices, faces
    graph = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(n, n))
    _, label = connected_components(graph, directed=False)
    faces = label[faces]
    keep = (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (
        faces[:, 2] != faces[:, 0]
    )
    merged = np.zeros((label.max() + 1, 3))
    merged[label] = vertices
    return merged, faces[keep]


def _check_orientation(stl_orientation: str) -> None:
    """Validate ``stl_orientation`` against :data:`SUPPORTED_ORIENTATIONS`."""
    if stl_orientation not in SUPPORTED_ORIENTATIONS:
        raise NotImplementedError(
            f"stl_orientation={stl_orientation!r} is not supported; "
            f"must be one of {SUPPORTED_ORIENTATIONS}. Reorient the "
            f"input STL to a supported orientation."
        )


def _flip_x(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    """Reverse x about the mesh's x mid-extent: ``x' = (x_min + x_max) - x``.

    Applied when the input declares ``stl_orientation:
    bow_at_xLpp_fwd`` so the rest of the pipeline sees the default
    convention (bow at min-x). y and z are unchanged, so the keel
    stays at z=0 and symmetry about y=0 is preserved. The reflection
    has determinant -1; trimesh's :meth:`Trimesh.apply_transform`
    flips triangle winding for negative-determinant transforms, so
    outward normals are preserved.

    If the input mesh is watertight, the flipped mesh must remain
    watertight with positive volume — verified here, raising
    :class:`STLDetectionError` on failure (winding corruption would
    silently poison hydrostatics downstream). Non-watertight inputs
    skip the volume check (volume is ill-defined for open meshes).
    """
    x_min = float(mesh.bounds[0, 0])
    x_max = float(mesh.bounds[1, 0])
    was_watertight = bool(mesh.is_watertight)

    M = np.eye(4)
    M[0, 0] = -1.0
    M[0, 3] = x_min + x_max
    out = mesh.copy()
    out.apply_transform(M)

    if was_watertight and not (out.is_watertight and float(out.volume) > 0):
        raise STLDetectionError(
            f"x-reversal for bow_at_xLpp_fwd corrupted the mesh: "
            f"watertight={out.is_watertight}, volume={float(out.volume):.6g} "
            f"(input was watertight with positive volume). Triangle "
            f"winding was not preserved — check the trimesh version."
        )
    return out


def _waterplane_points(mesh, draught, axis, lower, upper):
    """Exact polygon-plane intersections clipped to one coordinate band.

    A valid coarse CAD surface need not have any vertices near the waterline.
    This fallback reads the supplied triangles; it does not refine the hull.
    """
    segments = trimesh.intersections.mesh_plane(mesh, [0, 0, 1], [0, 0, draught])
    if not len(segments):
        return np.empty((0, 3))
    start = segments[:, 0]
    delta = segments[:, 1] - start
    varying = delta[:, axis] != 0
    first, last = np.zeros(len(start)), np.ones(len(start))
    a = (lower - start[varying, axis]) / delta[varying, axis]
    b = (upper - start[varying, axis]) / delta[varying, axis]
    first[varying] = np.maximum(0, np.minimum(a, b))
    last[varying] = np.minimum(1, np.maximum(a, b))
    valid = (first <= last) & (varying | ((start[:, axis] >= lower) & (start[:, axis] <= upper)))
    return np.concatenate((start[valid] + first[valid, None] * delta[valid],
                           start[valid] + last[valid, None] * delta[valid]))


def _check_orientation_geometry(
    mesh: trimesh.Trimesh,
    T: float,
    declared: str,
    notes: list[str],
) -> None:
    """Geometric bow/stern auto-check on the convention-frame mesh.

    Runs after any declared flip, so the bow must be at min-x. ``T``
    is the design draft at the same scale as ``mesh`` (input scale).
    Two independent signatures are required:

    1. **Waterline fineness.** Max half-width ``|y|`` of
       waterline-band vertices (``|z - T| <= WATERLINE_BAND_PCT*T``)
       in the forward :data:`ORIENT_END_BAND_FRAC` of the x-extent
       must be strictly smaller than in the aft
       :data:`ORIENT_END_BAND_FRAC` (fine entrance vs transom run). If the
       input lacks vertices in either end band, use exact triangle/waterplane
       intersections clipped to those end regions instead.
    2. **Forefoot presence.** At least one vertex with
       ``z < ORIENT_FWD_SUBMERGED_Z_FRAC * T`` within the forward
       :data:`ORIENT_FWD_SUBMERGED_FRAC` of the x-extent — a bow
       carries forefoot/bulb geometry well below half-draft; a stern
       counter overhang does not (its first submerged geometry sits
       just below the WL).

    Raises
    ------
    STLDetectionError
        If either signature contradicts the expected orientation,
        quoting the measured half-widths, or if the waterline band
        and exact waterplane both lack one of the end sections (cannot check).
    """
    v = mesh.vertices
    x = v[:, 0]
    x_min = float(x.min())
    x_max = float(x.max())
    L = x_max - x_min
    if L <= 0:
        raise STLDetectionError("orientation check: mesh has zero x-extent")

    z_band = WATERLINE_BAND_PCT * T
    wl_mask = (v[:, 2] >= T - z_band) & (v[:, 2] <= T + z_band)
    fwd_mask = wl_mask & (x <= x_min + ORIENT_END_BAND_FRAC * L)
    aft_mask = wl_mask & (x >= x_max - ORIENT_END_BAND_FRAC * L)
    if np.any(fwd_mask) and np.any(aft_mask):
        fwd_halfwidth = float(np.max(np.abs(v[fwd_mask, 1])))
        aft_halfwidth = float(np.max(np.abs(v[aft_mask, 1])))
    else:
        forward = _waterplane_points(mesh, T, 0, x_min, x_min + ORIENT_END_BAND_FRAC * L)
        aft = _waterplane_points(mesh, T, 0, x_max - ORIENT_END_BAND_FRAC * L, x_max)
        if not len(forward) or not len(aft):
            raise STLDetectionError(
                "orientation check: neither the vertex band nor the exact waterplane "
                "provides both end sections; cannot verify orientation. Check the "
                "draught and input scale. For an unconventional hull, review its "
                "declared direction explicitly."
            )
        fwd_halfwidth = float(np.abs(forward[:, 1]).max())
        aft_halfwidth = float(np.abs(aft[:, 1]).max())
        notes.append("orientation check used exact waterplane intersections because the input has no waterline-band vertices in one or both end regions")

    forefoot_mask = (x <= x_min + ORIENT_FWD_SUBMERGED_FRAC * L) & (
        v[:, 2] < ORIENT_FWD_SUBMERGED_Z_FRAC * T
    )
    has_forefoot = bool(np.any(forefoot_mask))

    if fwd_halfwidth >= aft_halfwidth or not has_forefoot:
        raise STLDetectionError(
            f"orientation auto-check FAILED for declared "
            f"stl_orientation={declared!r}: after any declared flip the "
            f"bow must be at min-x, but the geometry disagrees. "
            f"Waterline-band max half-width in forward "
            f"{ORIENT_END_BAND_FRAC:.0%} = {fwd_halfwidth:.4f} vs aft "
            f"{ORIENT_END_BAND_FRAC:.0%} = {aft_halfwidth:.4f} "
            f"(bow must be narrower); forefoot geometry below "
            f"{ORIENT_FWD_SUBMERGED_Z_FRAC}·T in forward "
            f"{ORIENT_FWD_SUBMERGED_FRAC:.0%}: {has_forefoot}. "
            f"The STL is most likely in the other x-orientation — "
            f"declare stl_orientation accordingly "
            f"(supported: {SUPPORTED_ORIENTATIONS})."
        )
    notes.append(
        f"orientation auto-check passed: fwd/aft waterline half-widths "
        f"{fwd_halfwidth:.4f}/{aft_halfwidth:.4f}, forefoot present"
    )


def _is_half_body(mesh: trimesh.Trimesh) -> bool:
    """Return ``True`` if the mesh is essentially ``y <= 0`` (half-body).

    Test: ``y_max <= +HALF_BODY_THRESHOLD * max(|y|)``. This treats
    small numerical noise on the symmetry plane as half-body and any
    significant positive-y extent as full body.
    """
    y = mesh.vertices[:, 1]
    y_max_abs = float(np.max(np.abs(y)))
    if y_max_abs <= 0:
        # Degenerate; treat as half-body and let downstream catch it.
        return True
    return float(y.max()) <= +HALF_BODY_THRESHOLD * y_max_abs


def _clip_to_port(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    """Slice at ``y = 0``, keeping ``y <= 0`` (port).

    Uses ``cap=False``: the ``y = 0`` face is **intentionally not
    closed** because that plane is the OpenFOAM domain symmetry
    boundary, handled by the patch BC. A capped half-body would have
    a phantom surface there that snappyHexMesh would treat as hull.
    :attr:`STLIngestionResult.is_watertight` is therefore ``False``
    after the clip.
    """
    return slice_mesh_plane(
        mesh,
        plane_normal=np.array([0.0, -1.0, 0.0]),
        plane_origin=np.array([0.0, 0.0, 0.0]),
        cap=False,
    )


def _require_port_geometry(mesh: trimesh.Trimesh, stl_path: Path) -> None:
    """Raise if clipping to the port side (``y <= 0``) left no geometry.

    That happens for a half-body STL modelled on the starboard side
    (``y >= 0``): it is not recognised as a half-body (which must be
    ``y <= 0``), so it is clipped to port and nothing remains.
    """
    if len(mesh.faces) == 0:
        raise STLDetectionError(
            f"{Path(stl_path).name}: clipping to the port side (y <= 0) left "
            f"no geometry. The STL appears to be a starboard-only half-body "
            f"(y >= 0). Mirror it about y = 0 to the port side, or supply the "
            f"full hull."
        )


def move_keel_to_z0(mesh: trimesh.Trimesh) -> tuple[trimesh.Trimesh, float]:
    """Move a surface vertically so that its lowest point is at ``z = 0``.

    A rigid translation in z of a copy; x, y and the shape are unchanged.
    The workflow measures the draught from ``z = 0``, so after the move
    the draught is measured from the lowest point of the supplied surface,
    which is the keel only if nothing (a skeg, a bulb, an appendage) reaches
    below it. Returns ``(mesh, dz)`` with ``dz`` the distance moved, in the
    units of ``mesh``.
    """
    moved = mesh.copy()
    dz = -float(moved.bounds[0, 2])
    moved.apply_translation([0.0, 0.0, dz])
    return moved, dz


def load_oriented_mesh(
    stl_path: str | Path,
    scale_factor: float,
    stl_orientation: str = "bow_at_x0_aft",
    keel_to_z0: bool = False,
) -> tuple[trimesh.Trimesh, bool]:
    """Model-scale port half-body in the input frame (keel at ``z = 0``).

    Applies the same steps as :func:`ingest_stl` up to, but excluding,
    FP/AP detection and the case transform: load, declared-orientation
    flip, port clip (or keep a port half-body), uniform scale, and the
    symmetry-plane cap strip. Bow at min-x. Used to resolve draft and
    waterline length before ingestion in prediction mode.

    Returns ``(mesh, half_body_input)``.
    """
    _check_orientation(stl_orientation)
    if not (0 < scale_factor <= 1):
        raise ValueError(f"scale_factor must be in (0, 1], got {scale_factor}")
    mesh = _load_hull_surface(stl_path)
    if keel_to_z0:
        mesh, _ = move_keel_to_z0(mesh)
    if stl_orientation == "bow_at_xLpp_fwd":
        mesh = _flip_x(mesh)
    half_body_input = _is_half_body(mesh)
    if not half_body_input:
        mesh = _clip_to_port(mesh)
        _require_port_geometry(mesh, Path(stl_path))
    mesh = _apply_scale(mesh, scale_factor)
    mesh, _ = _strip_symmetry_plane_triangles(mesh)
    return mesh, half_body_input


def _strip_symmetry_plane_triangles(
    mesh: trimesh.Trimesh,
    epsilon: float = SYMMETRY_PLANE_STRIP_EPSILON,
) -> tuple[trimesh.Trimesh, int]:
    """Remove faces whose three vertices are all within ``epsilon`` of ``y = 0``.

    Ship STLs are typically watertight closed meshes that include a
    flat polygon on the symmetry plane to close the hull. After the half-body
    clip those coplanar triangles remain: ``trimesh.slice_mesh_plane``
    with ``cap=False`` only suppresses NEW capping geometry from
    straddling triangles, not pre-existing coplanar faces. If left
    in place, snappyHexMesh meshes them as hull patch surface,
    yielding spurious pressure forces.

    Returns
    -------
    (new_mesh, n_stripped)
        The mesh with cap faces removed (unreferenced vertices also
        dropped) and the count of removed faces.
    """
    face_y = mesh.vertices[mesh.faces, 1]      # shape (n_faces, 3)
    max_abs_y = np.max(np.abs(face_y), axis=1)
    keep_mask = max_abs_y > epsilon
    n_stripped = int((~keep_mask).sum())
    if n_stripped == 0:
        return mesh, 0
    out = mesh.copy()
    out.update_faces(keep_mask)
    out.remove_unreferenced_vertices()
    return out, n_stripped


def _detect_fp(mesh: trimesh.Trimesh, T: float) -> float:
    """Return the forward perpendicular x in input convention.

    Bow is at MIN x (default convention). Filters mesh vertices to a
    band around the design waterline (``|z - T| <= WATERLINE_BAND_PCT
    * T``) and to the centerline (``|y| <= CENTERLINE_BAND_PCT *
    max(|y|)``); returns the minimum-x of the filtered set. If no vertex
    qualifies, use actual triangle/waterplane intersections in that same
    centreline band, so sparse valid surfaces do not need artificial vertices.
    """
    v = mesh.vertices
    y_max_abs = float(np.max(np.abs(v[:, 1])))
    z_band = WATERLINE_BAND_PCT * T
    cl_band = CENTERLINE_BAND_PCT * y_max_abs

    mask = (
        (v[:, 2] >= T - z_band)
        & (v[:, 2] <= T + z_band)
        & (np.abs(v[:, 1]) <= cl_band)
    )
    if not np.any(mask):
        section = _waterplane_points(mesh, T, 1, -cl_band, cl_band)
        if len(section):
            return float(section[:, 0].min())
        raise STLDetectionError(
            f"FP detection: no vertex in z-band "
            f"[{T - z_band:.4f}, {T + z_band:.4f}] near centerline "
            f"(|y| <= {cl_band:.4f}). Check that T is correct and at the "
            f"same scale as the unscaled mesh, and that the STL has a "
            f"waterline near it."
        )
    return float(v[mask, 0].min())


def _detect_ap(mesh: trimesh.Trimesh, T: float) -> tuple[float, str]:
    """Return ``(ap_x, method)`` for the aft perpendicular in input convention.

    Primary (``method="transom_density"``): bin x into
    ``TRANSOM_NUM_BINS`` slices; in the aft region
    (``x > x_min + TRANSOM_AFT_FRACTION * (x_max - x_min)``), find
    bins whose vertex count exceeds ``TRANSOM_DENSITY_FACTOR * median
    bin count``; AP = aftmost actual coordinate in the aftmost selected bin.

    Fallback (``method="fallback_aftmost_waterline"``): aftmost vertex
    matching the FP-style waterline + centerline filter, restricted
    to the aft half (``x > x_mid``).

    Raises :class:`STLDetectionError` when both fail.
    """
    v = mesh.vertices
    x = v[:, 0]
    x_min = float(x.min())
    x_max = float(x.max())
    aft_threshold = x_min + TRANSOM_AFT_FRACTION * (x_max - x_min)

    counts, edges = np.histogram(x, bins=TRANSOM_NUM_BINS)
    median_count = float(np.median(counts))
    bin_centers = 0.5 * (edges[:-1] + edges[1:])
    transom_mask = (
        (bin_centers > aft_threshold)
        & (counts > TRANSOM_DENSITY_FACTOR * max(median_count, 1.0))
    )
    if np.any(transom_mask):
        index = int(np.flatnonzero(transom_mask)[-1])
        # Use geometry in the chosen cluster, not a histogram bin centre.

        members = (x >= edges[index]) & (
            (x <= edges[index + 1]) if index == len(counts) - 1 else (x < edges[index + 1])
        )
        return float(x[members].max()), "transom_density"

    # Fallback.
    y_max_abs = float(np.max(np.abs(v[:, 1])))
    z_band = WATERLINE_BAND_PCT * T
    cl_band = CENTERLINE_BAND_PCT * y_max_abs
    x_mid = 0.5 * (x_min + x_max)
    fallback_mask = (
        (v[:, 2] >= T - z_band)
        & (v[:, 2] <= T + z_band)
        & (np.abs(v[:, 1]) <= cl_band)
        & (x > x_mid)
    )
    if np.any(fallback_mask):
        return float(v[fallback_mask, 0].max()), "fallback_aftmost_waterline"

    section = _waterplane_points(mesh, T, 1, -cl_band, cl_band)
    section = section[section[:, 0] > x_mid]
    if len(section):
        return float(section[:, 0].max()), "fallback_aftmost_waterplane_intersection"

    raise STLDetectionError(
        f"AP detection failed: no transom-density bin in aft "
        f"{int((1.0 - TRANSOM_AFT_FRACTION) * 100)}% of x-range "
        f"(median bin count={median_count:.1f}, "
        f"required>{TRANSOM_DENSITY_FACTOR * median_count:.1f}); "
        f"and fallback found no waterline-centerline vertex aft of midship."
    )


def _validate_lpp_no_particulars(L_pp_stl: float, LOA_input: float) -> None:
    """Sanity-check ``LPP_OVER_LOA_MIN <= L_pp_stl/LOA_input <= LPP_OVER_LOA_MAX``."""
    if LOA_input <= 0:
        raise STLDetectionError(
            f"LOA_input={LOA_input} is non-positive; mesh has zero "
            f"x-extent?"
        )
    ratio = L_pp_stl / LOA_input
    if not (LPP_OVER_LOA_MIN <= ratio <= LPP_OVER_LOA_MAX):
        raise STLDetectionError(
            f"L_pp/LOA sanity check failed: "
            f"L_pp_stl={L_pp_stl:.4f}, LOA={LOA_input:.4f}, "
            f"ratio={ratio:.4f} not in "
            f"[{LPP_OVER_LOA_MIN}, {LPP_OVER_LOA_MAX}]. "
            f"Possible FP/AP detection error."
        )


def _apply_scale(mesh: trimesh.Trimesh, scale_factor: float) -> trimesh.Trimesh:
    """Return a copy of ``mesh`` scaled uniformly by ``scale_factor``."""
    out = mesh.copy()
    out.apply_scale(scale_factor)
    return out


def _apply_case_transform(
    mesh: trimesh.Trimesh,
    L_pp_used: float,
    T: float,
    x_ref_fwd: float = 0.0,
) -> trimesh.Trimesh:
    """Apply ``x' = L_pp_used/2 - (x - x_ref_fwd)``, ``y' = y``, ``z' = z - T``.

    ``x_ref_fwd`` (model scale, input frame) is the forward end of the
    reference length; ``0`` puts the FP at ``x_stl = 0`` (validation).

    Both ``L_pp_used`` and ``T`` must be at model scale (same scale as
    ``mesh``). The negative x-scaling reverses orientation; trimesh's
    :meth:`Trimesh.apply_transform` flips face winding when the
    determinant of the upper-left 3×3 is negative, so outward normals
    are preserved.
    """
    M = np.array(
        [
            [-1.0, 0.0, 0.0, L_pp_used / 2.0 + x_ref_fwd],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, -T],
            [0.0, 0.0, 0.0, 1.0],
        ]
    )
    out = mesh.copy()
    out.apply_transform(M)
    return out
