# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Condition geometry, using the same resolution and hydrostatics as preparation.

No OpenFOAM command or run record is created by this read-only preview. Temporary
input files are scoped to this call and removed even if geometry checks fail.
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import numpy as np
import trimesh
import yaml

from shipcfd.case_builder import _resolve_prediction_geometry, validate_hull_domain
from shipcfd.config import load_batch_config
from shipcfd.domain import compute_domain
from shipcfd.gui.workspace import InputError, config_from_input
from shipcfd.hydrostatics import compute_hydrostatics, solve_draft_for_volume
from shipcfd.mesh_gate import MESH_YPLUS_BAND
from shipcfd.run_case import resolve_case
from shipcfd.stl_io import (
    SUPPORTED_ORIENTATIONS,
    STLDetectionError,
    _check_orientation_geometry,
    _flip_x,
    _load_hull_surface,
    ingest_stl,
    load_oriented_mesh,
    move_keel_to_z0,
)

MAX_SECTION_SEGMENTS = 20000
# Values that do not change the hull's geometry, so that a check can run
# before the later stages of the form are complete.
NEUTRAL_INPUT = {
    "rho": 1000,
    "nu": 1e-6,
    "water_type": "manual",
    "water_temperature_c": None,
    "fn_sweep": [0.2],
    "speed_unit": "fn",
    "n_cores": 1,
    "mesh_preset": "coarse",
    "end_time": 60,
    "write_interval": 1,
}


def bow_direction(data, workspace_path):
    """Which end the hull's shape shows as the bow, at the given draught.

    Preparation's own check (``_check_orientation_geometry``: a finer waterline
    and a forefoot below half the draught at the bow end) is applied to the
    surface as supplied (bow at minimum x) and to its x-reversal (bow at
    maximum x). Exactly one passing gives the direction. Neither passing (a
    symmetric or unconventional hull, or a waterplane that misses an end)
    gives none. Preparation checks the chosen direction again at the case's
    own draught. Nothing is written to the workspace.
    """
    if not isinstance(data, dict) or data.get("draught") is None:
        raise InputError("Bow detection expects the current hull and a draught")
    values = {**data, **NEUTRAL_INPUT, "orientation": "bow_at_x0_aft",
              "trust_declared_orientation": False, "volume": None}
    moved = values.get("keel_to_z0") is True
    hull, config = config_from_input(values, workspace_path=workspace_path)
    case = config["cases"][0]
    draught = float(values["draught"])
    # The check works on the file as supplied: the draught in file units.
    draught_input = draught / case["scale_factor"]
    with tempfile.TemporaryDirectory(prefix="opennaoe-bow-") as directory:
        path = Path(directory) / case["stl_path"]
        path.write_bytes(hull)
        try:
            surface = _load_hull_surface(path)
        except STLDetectionError as exc:
            return {"direction": None, "draught": draught, "reason": "surface", "detail": str(exc)}
    if moved:
        # the draught is then measured from the lowest point of the surface
        surface, _ = move_keel_to_z0(surface)
    passed, missing = [], 0
    for orientation in SUPPORTED_ORIENTATIONS:
        try:
            candidate = _flip_x(surface) if orientation == "bow_at_xLpp_fwd" else surface
            _check_orientation_geometry(candidate, draught_input, orientation, [])
        except STLDetectionError as exc:
            missing += "cannot verify orientation" in str(exc)
            continue
        passed.append(orientation)
    if len(passed) == 1:
        return {"direction": passed[0], "draught": draught, "reason": None}
    return {"direction": None, "draught": draught, "reason": "waterline" if missing else "shape"}


def _segments(mesh, normal, origin, axes):
    lines = trimesh.intersections.mesh_plane(mesh, normal, origin)
    if len(lines) > MAX_SECTION_SEGMENTS:
        # A partial outline can hide features. Keep the computed quantities,
        # but omit this drawing rather than silently sampling its geometry.
        return []
    return np.asarray(lines)[:, :, axes].tolist() if len(lines) else []


def hull_sections(surface):
    """Actual case-frame waterline and centreplane line segments.

    Surface ingestion removes centreplane caps. Its remaining boundary edges
    on y=0 therefore describe the centreplane profile without a convex envelope
    that could hide a bulb, overhang or recess.
    """
    waterplane = _segments(surface, [0, 0, 1], [0, 0, 0], [0, 1])
    edges, counts = np.unique(surface.edges_sorted, axis=0, return_counts=True)
    boundary = surface.vertices[edges[counts == 1]]
    tolerance = max(float(np.ptp(surface.vertices, axis=0).max()), 1.0) * 1e-7
    boundary = boundary[np.all(np.abs(boundary[:, :, 1]) <= tolerance, axis=1)]
    profile = (
        boundary[:, :, [0, 2]].tolist() if len(boundary) <= MAX_SECTION_SEGMENTS else []
    )
    return {"waterplane": waterplane, "profile": profile}


def condition_geometry(data, workspace_path):
    """Resolve an uploaded hull at the entered scale and waterplane elevation.

    Speed, fluid, CPU and mesh choices do not change hydrostatics. Neutral values
    here let users review their condition before completing those later fields.
    Geometry declarations retain all preparation gates, including orientation.
    """
    if not isinstance(data, dict):
        raise InputError("Geometry preview expects the current hull and condition")
    values = {**data, **NEUTRAL_INPUT}
    hull, config = config_from_input(values, workspace_path=workspace_path)
    with tempfile.TemporaryDirectory(prefix="opennaoe-geometry-") as directory:
        root = Path(directory)
        path = root / config["cases"][0]["stl_path"]
        path.write_bytes(hull)
        config_path = root / "condition.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        spec, _, _ = resolve_case(
            load_batch_config(config_path), "hull", 0.2, case_dir=root / "unused"
        )
        oriented, half = load_oriented_mesh(
            path, spec.scale_factor, spec.stl_orientation, spec.keel_to_z0
        )
        raw = _load_hull_surface(path)
        raw.apply_scale(spec.scale_factor)
        bounds = raw.bounds.tolist()
        # The lowest point of the file's surface at the simulated scale. With the keel moved to
        # z = 0 the hull is used raised by -keel_file; the drawing stays in the file's coordinates.
        keel_file = float(raw.bounds[0, 2])
        z_min, z_top = (float(v) for v in oriented.bounds[:, 2])
        depth = z_top - z_min
        draught = spec.particulars.T
        source = "declared"
        if draught is None:
            draught = solve_draft_for_volume(oriented, spec.particulars.nabla)
            source = "solved_from_nabla"
        draught = float(draught)
        freeboard = z_top - draught
        warnings = []
        if values.get("trust_declared_orientation") is True:
            warnings.append("Bow direction is user-declared; the automatic geometry check was explicitly disabled. Review the direction in Hull before preparing a case.")
        if abs(z_min) > max(depth, 1.0) * 1e-5:
            warnings.append(
                f"The lowest point of the hull is at z={z_min:.5g} m in the file, rather than z=0. "
                "The draught is measured from z=0: choose Move the keel to z = 0, or correct the file's vertical datum."
            )
        response = {
            "status": "ready",
            "can_prepare": True,
            "keel_file": keel_file,
            "keel_moved": spec.keel_to_z0,
            "bounds": bounds,
            "draught": draught,
            "draught_source": source,
            "actual_submergence": draught - z_min,
            "depth": depth,
            "freeboard": freeboard,
            "half_body_input": half,
            "volume": None,
            "area": None,
            "beam": None,
            "lwl": None,
            "length": None,
            "length_basis": None,
            "waterline_outline": [],
            "warnings": warnings,
        }
        if draught <= z_min or draught >= z_top:
            warnings.append(
                f"The waterplane z={draught:.5g} m lies outside the hull's vertical range "
                f"({z_min:.5g}–{z_top:.5g} m). Enter a draught within this range."
            )
            response.update(status="invalid", can_prepare=False)
            return response
        if freeboard <= 0.05 * depth:
            warnings.append(
                f"Only {freeboard:.5g} m remains between the waterplane and the top of the supplied hull "
                "(5% or less of its depth). Check the draught and whether deck immersion is intended."
            )
        if abs(z_min) > max(depth, 1.0) * 1e-5:
            response.update(status="invalid", can_prepare=False)
            return response
        geo = _resolve_prediction_geometry(spec, path)
        ingestion = ingest_stl(
            path,
            spec.scale_factor,
            draught,
            geo["L"],
            "prediction",
            stl_orientation=spec.stl_orientation,
            orientation_check=spec.orientation_check,
            detect_perpendiculars=geo["length_basis"] == "L_pp",
            x_ref_fwd=geo["x_ref_fwd"],
            keel_to_z0=spec.keel_to_z0,
        )
        hydro = compute_hydrostatics(
            ingestion.mesh,
            ingestion.L_pp_used,
            draught,
            "prediction",
            particulars=spec.particulars,
            gate_fields=geo["gate_fields"],
            x_ref_fwd=geo["x_ref_fwd"],
        )
        preview_domain = compute_domain(
            L_pp_used=ingestion.L_pp_used,
            B_computed=hydro.B_computed,
            T=draught,
            Fn_max=spec.Fn_max,
            mesh_preset=spec.mesh_preset,
            nu_water=spec.nu_water,
        )
        try:
            validate_hull_domain(ingestion.mesh, preview_domain, ingestion.L_pp_used)
        except ValueError as exc:
            warnings.append(str(exc))
            response.update(status="invalid", can_prepare=False)
        lines = _segments(
            raw, [0, 0, 1], [0, 0, draught + (keel_file if spec.keel_to_z0 else 0.0)], [0, 1, 2]
        )
        if not lines:
            warnings.append(
                "The waterline outline is unavailable; check the hull intersection before meshing."
            )
        case_lines = _segments(ingestion.mesh, [0, 0, 1], [0, 0, 0], [0, 1])
        if case_lines:
            xs = np.asarray(case_lines)[:, :, 0]
            response["lwl"] = float(np.ptp(xs))
        response.update(
            volume=hydro.nabla,
            area=hydro.S,
            beam=hydro.B_computed,
            length=ingestion.L_pp_used,
            length_basis=geo["length_basis"],
            waterline_outline=lines,
        )
        return response


# The meshes a resistance solve can use, and ITTC 7.5-03-02-04's y+ range for wall functions.
SOLVE_MESHES = ("fine-fs-coarse", "extra-fine")
RECOMMENDED_YPLUS = (30.0, 100.0)


def mesh_yplus_estimates(data):
    """The hull y+ each solving mesh would be estimated at, before cases are saved.

    The same ``compute_domain`` call as preparation, for the length between perpendiculars
    the case uses, the highest Froude number of the sweep (every case of a sweep is meshed
    for it) and the water's kinematic viscosity. The estimate does not depend on beam or
    draught, so model proportions stand in for them. ``solvable`` is the gate a solve meets.
    """
    if not isinstance(data, dict) or set(data) != {"length", "fn_max", "nu"}:
        raise InputError("The y+ estimate expects the length, the highest Froude number and the viscosity")
    try:
        length, fn_max, nu = (float(data[key]) for key in ("length", "fn_max", "nu"))
    except (TypeError, ValueError):
        raise InputError("The y+ estimate expects numbers") from None
    if not (all(math.isfinite(v) for v in (length, fn_max, nu))
            and 0 < length <= 1000 and 0 < fn_max <= 2 and 1e-8 <= nu <= 1e-4):
        raise InputError("The y+ estimate needs a positive length, a Froude number up to 2 and a water viscosity")
    low, high = MESH_YPLUS_BAND
    meshes = {}
    for preset in SOLVE_MESHES:
        value = compute_domain(length, 0.14 * length, 0.047 * length, fn_max, preset, nu_water=nu).yplus_estimate
        meshes[preset] = {"yplus": value, "solvable": low <= value <= high}
    return {"band": [low, high], "recommended": list(RECOMMENDED_YPLUS), "meshes": meshes}
