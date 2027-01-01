# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The result of a Quick estimate solve, from its case folder.

The result is one JSON object (schema ``shipcfd.quick-estimate/1``). Its fields, for the
interface, the table, the report and the export:

``identity``      the case: hull, speed, loading, water and the reference area of C_T;
``mesh``          cells, the mesh's SHA-256 fingerprint, what checkMesh reported, the layer
                  coverage of the mesh check and the estimated hull y+ of this mesh;
``solve``         the solver, the declared iterations, the iterations averaged, the
                  completeness of the force history and its settlement (total, pressure and
                  shear), with the first iteration at which all three settled;
``viscous``       C_V, its shear part C_shear and its pressure part C_viscous_pressure, the
                  ITTC-57 line at the case's Re and 1 + k = C_V / C_F,ITTC-57;
``empirical``     C_W, C_B and C_TR with the method, edition, entrance angle and Fn_WL;
``hull_form``     the hull form below the waterplane that the empirical terms take;
``bulb``          whether the hull has a bulb, its area and centroid height, and the cap;
``transom``       the immersed transom area found on the surface;
``wall``          the hull y+ of the solve against the band of the wall functions;
``total``         C_T and R_T, or null when a blocking condition stands;
``conditions``    every condition that limits the result (code, level, sentence, values);
``comparison``    the measured C_T and the difference, where the case carries one;
``distribution``  pressure and shear force along the hull, from the written hull surface.

Coefficients are on the reference area of ``identity`` (``S``, ``S_source``), forces are of
the whole hull (twice the half hull that is solved).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from shipcfd.quick_estimate import METHOD, NAME, RECIPE_ID, RESULT_SCHEMA
from shipcfd.quick_estimate import reading as qr
from shipcfd.quick_estimate.case import APPLICATION, recipe
from shipcfd.quick_estimate.estimate import estimate, finite

PREPARED_HULL = "constant/triSurface/hull.stl"
IDENTITY_KEYS = ("case_id", "Fn", "U", "L_pp", "length_basis", "B", "T", "S", "S_source",
                 "rho_water", "nu_water", "Re", "mesh_preset")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build_result(case_dir: Path, identity: dict, *, declared_iterations: int,
                 hull_path: Path | None = None,
                 hull_sha256: str | None = None, mesh_gate: dict | None = None,
                 yplus_estimate: float | None = None, measured: float | None = None,
                 extra_conditions: list[dict] | None = None,
                 mesh_identity: dict | None = None) -> dict:
    """Read the solve in ``case_dir`` and make the result. ``identity`` holds the keys of
    ``IDENTITY_KEYS``; ``hull_path`` is the prepared half hull (by default the case's own);
    ``hull_sha256``, when given, is the digest the case recorded for it, and a hull that no
    longer matches it is refused. ``mesh_identity`` is the fingerprint of the mesh the solver
    read, where it was taken before the case was copied (the application's sealed mesh); by
    default the fingerprint is taken of the mesh files in ``case_dir``."""
    case_dir = Path(case_dir)
    missing = [k for k in IDENTITY_KEYS if k not in identity]
    if missing:
        raise ValueError("the case identity lacks " + ", ".join(missing))
    hull = Path(hull_path) if hull_path is not None else case_dir / PREPARED_HULL
    digest = sha256(hull)
    if hull_sha256 is not None and digest != hull_sha256:
        raise ValueError("the prepared hull of the case is not the one recorded when it was "
                         "prepared")
    forces = qr.force_history(case_dir)
    reading = qr.read_forces(forces, U=identity["U"], S=identity["S"],
                             rho=identity["rho_water"], Re=identity["Re"],
                             declared=declared_iterations)
    diagnostics: dict = {}
    try:
        surface = qr.hull_surface(case_dir, forces,
                                  per_newton=reading["coefficient_per_newton_half_hull_x_force"],
                                  rho=identity["rho_water"], length=identity["L_pp"])
    except Exception as exc:  # the surface is optional: whatever is wrong with its file, the forces stand
        surface = None
        diagnostics["hull_surface_error"] = str(exc) or type(exc).__name__
    yplus = None
    if surface is None or surface["y_plus"] is None:
        if surface is not None:
            diagnostics["hull_surface_yplus"] = "left out: the file holds a negative y+"
        yplus = qr.yplus_from_function_object(case_dir, reading["completeness"]["last_iteration"])
    if surface is not None and surface["other_iterations"]:
        diagnostics["hull_surface_other_iterations"] = surface["other_iterations"]
    result = estimate(reading, hull, Fn=identity["Fn"], U=identity["U"],
                      rho=identity["rho_water"], nu=identity["nu_water"], S=identity["S"],
                      L_pp=identity["L_pp"], T=identity["T"], measured=measured,
                      surface=surface, yplus=yplus)
    conditions = list(extra_conditions or []) + result.pop("conditions")
    if any(c["level"] == "blocking" for c in conditions) and result["total"] is not None:
        result["total"], result["status"] = None, "no_estimate"
        if result.get("comparison"):
            result["comparison"]["difference"] = None
    out = {
        "schema": RESULT_SCHEMA,
        "method": METHOD,
        "method_name": NAME,
        "recipe": recipe(),
        "identity": {k: identity[k] for k in IDENTITY_KEYS},
        "prepared_hull_sha256": digest,
        "mesh": {
            "check": qr.mesh_check(case_dir),
            "fingerprint": (mesh_identity if mesh_identity is not None
                            else qr.mesh_fingerprint(case_dir)),
            "gate": mesh_gate,
            "yplus_estimate": yplus_estimate,
        },
        "solve": {
            "application": APPLICATION,
            "declared_iterations": declared_iterations,
            "samples": reading["samples"],
            "averaging": reading["averaging"],
            "completeness": reading["completeness"],
            "settlement": reading["settlement"],
            "eligible": reading["eligible"],
            "usable_for_estimate": reading["usable_for_estimate"],
        },
        **result,
        "conditions": conditions,
        "distribution": surface,
        "diagnostics": diagnostics,
        "recipe_id": RECIPE_ID,
    }
    return finite(out)


def summary_line(result: dict) -> str:
    """One line for a log or a terminal."""
    ident, v = result["identity"], result["viscous"]
    parts = [f"{ident['case_id']} Fn {ident['Fn']:g}", f"C_V {1e3 * v['C_V']:.4f}e-3"]
    if result["empirical"]:
        e = result["empirical"]
        parts.append(f"C_W {1e3 * e['C_W']:.4f}e-3 C_B {1e3 * e['C_B']:.4f}e-3 "
                     f"C_TR {1e3 * e['C_TR']:.4f}e-3")
    parts.append(f"C_T {1e3 * result['total']['C_T']:.4f}e-3" if result["total"]
                 else "no estimate")
    codes = [c["code"] for c in result["conditions"]]
    if codes:
        parts.append("conditions: " + ", ".join(codes))
    return "; ".join(parts)
