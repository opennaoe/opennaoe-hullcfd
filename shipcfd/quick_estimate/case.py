# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The double-body case of the Quick estimate.

It is made from the free-surface case that :func:`shipcfd.case_builder.build_case` writes
for the same hull, loading and speed, so the hull, its placement, the inlet turbulence, the
reference point of the forces and the cell size of the background mesh are those of the
time-domain method. The changes, all fixed here as the tested recipe:

- **Domain.** Cut at the still waterplane, z = 0; its top face becomes the symmetry patch
  ``waterplane``. Inlet, outlet, side, bottom and background cell size are unchanged.
- **Refinement.** The two boxes of the free surface keep their levels and are shrunk to the
  hull (``NEAR_INNER``, ``NEAR_OUTER``: lengths in L_pp from the hull's ends, widths in B
  from the centreplane, depths in T below the waterplane). The waterline collar is removed.
  The whole hull surface is refined to ``HULL_LEVEL``, with ``SURFACE_LAYERS`` prism layers.
- **Flow.** ``simpleFoam``, k-omega SST with wall functions, the inlet turbulence and the
  gradient, convection and diffusion schemes of the free-surface case; steady time scheme,
  bounded convection, SIMPLE with the consistent pressure correction; ``ITERATIONS``
  iterations from the uniform stream, forces on the hull at every iteration.

The mesh options were chosen and compared with measurements on the fine-fs-coarse settings
only, so the Quick estimate is prepared on those settings and refuses others.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from shipcfd import meshing
from shipcfd.apply_solver_dicts import extract_forces_params
from shipcfd.domain import BoxBounds, DomainConfig, estimate_hull_yplus
from shipcfd.quick_estimate import RECIPE_ID

TEMPLATES = meshing._TEMPLATES_DIR / "quick_estimate"

# The free-surface mesh refines two boxes around the still waterplane for the waves. Their
# inner band is deeper than the draught of the validation hulls, so the water around the hull
# and in its near wake is at the inner level over the whole draught. The double body has no
# waves, but it needs that resolution around the hull and in the wake: the boxes keep their
# levels and are shrunk to the hull. Lengths in L_pp from the hull's ends, widths in B from
# the centreplane, depths in T below the waterplane.
NEAR_INNER = {"aft": 1.0, "fwd": 0.25, "width": 1.0, "depth": 1.5}
NEAR_OUTER = {"aft": 2.0, "fwd": 0.5, "width": 2.0, "depth": 3.0}
# The boxes end above the waterplane, outside the domain, so that the domain's top face lies
# inside them and not on their boundary.
BOX_TOP_OVER_T = 1.0
WATERPLANE_PATCH = "waterplane"

MESH_PRESET = "fine-fs-coarse"
HULL_LEVEL = 5
SURFACE_LAYERS = 8
# The meshes compared with measurements were made with this value, which differs from the 500
# of the free-surface meshes.
MIN_REFINEMENT_CELLS = 0
APPLICATION = "simpleFoam"
ITERATIONS = 4000
WRITE_INTERVAL = 1000

# Files of the free-surface case that the single-phase case does not use.
TWO_PHASE_ONLY = (
    "system/fvOptions",
    "system/topoSetDict",
    "system/setFieldsDict",
    "constant/g",
    "constant/hRef",
    "constant/dynamicMeshDict",
    "0.orig/alpha.water",
    "0.orig/p_rgh",
    "Allsolve",
    "Allreconstruct",
)
FIELDS = ("U", "p", "k", "omega", "nut")


class QuickCaseError(ValueError):
    """The double-body case cannot be made for this input; nothing usable is left."""


def recipe() -> dict:
    """The frozen settings of the double-body case, as recorded with every result."""
    return {
        "id": RECIPE_ID,
        "mesh_preset": MESH_PRESET,
        "near_inner": dict(NEAR_INNER),
        "near_outer": dict(NEAR_OUTER),
        "box_top_over_T": BOX_TOP_OVER_T,
        "hull_level": HULL_LEVEL,
        "surface_layers": SURFACE_LAYERS,
        "min_refinement_cells": MIN_REFINEMENT_CELLS,
        "application": APPLICATION,
        "iterations": ITERATIONS,
        "write_interval": WRITE_INTERVAL,
        "start": "uniform stream",
        "top_patch": f"{WATERPLANE_PATCH} (symmetry) at z = 0",
        "waterline_collar": "removed",
    }


def near_hull_boxes(L_pp: float, B: float, T: float) -> tuple[BoxBounds, BoxBounds]:
    """The two refinement boxes, case frame (midship at x = 0, bow towards +x, the half
    hull at y <= 0, still waterplane at z = 0)."""

    def box(k: dict) -> BoxBounds:
        return BoxBounds(
            x_min=-(0.5 + k["aft"]) * L_pp,
            x_max=(0.5 + k["fwd"]) * L_pp,
            y_min=-k["width"] * B,
            y_max=0.0,
            z_min=-k["depth"] * T,
            z_max=BOX_TOP_OVER_T * T,
        )

    return box(NEAR_INNER), box(NEAR_OUTER)


def double_body_domain(domain: DomainConfig, L_pp: float, B: float, T: float,
                       nu: float) -> DomainConfig:
    """The free-surface domain cut at the still waterplane, with its cell size kept, the
    boxes shrunk to the hull, the whole hull at ``HULL_LEVEL`` and ``SURFACE_LAYERS``
    layers. ``yplus_estimate`` is that of this mesh."""
    if not domain.z_bottom < 0.0 < domain.z_top:
        raise QuickCaseError("the still waterplane z = 0 is not inside the domain")
    if domain.first_layer_thickness is not None:
        raise QuickCaseError(
            "the Quick estimate sizes its wall layers relative to the hull surface cell; "
            "these mesh settings fix an absolute first-layer thickness")
    if HULL_LEVEL < domain.hull_level_min:
        raise QuickCaseError(
            f"the hull refinement of the Quick estimate (level {HULL_LEVEL}) is below the "
            f"level these mesh settings give the hull ({domain.hull_level_min})")
    dz = (domain.z_top - domain.z_bottom) / domain.nz
    nz = max(1, round(-domain.z_bottom / dz))
    inner, outer = near_hull_boxes(L_pp, B, T)
    for name, b in (("inner", inner), ("outer", outer)):
        if b.x_min <= domain.x_outlet or b.x_max >= domain.x_inlet or b.y_min <= domain.y_side:
            raise QuickCaseError(f"the {name} near-hull box does not fit in the domain")
        if b.z_min <= domain.z_bottom:
            raise QuickCaseError(f"the {name} near-hull box reaches the bottom of the domain")
        x, y, z = domain.location_in_mesh
        if b.x_min <= x <= b.x_max and b.y_min <= y <= b.y_max and b.z_min <= z <= b.z_max:
            raise QuickCaseError(f"the point that marks the fluid lies inside the {name} "
                                 "near-hull box")
    if domain.location_in_mesh[2] >= 0.0:
        raise QuickCaseError("the point that marks the fluid is not below the waterplane")
    cut = dataclasses.replace(
        domain,
        z_top=0.0,
        nz=nz,
        fs_inner_box=inner,
        fs_outer_box=outer,
        wl_collar_box=None,
        wl_collar_level=None,
        hull_level_min=HULL_LEVEL,
        hull_level_max=max(HULL_LEVEL, domain.hull_level_max),
        boundary_layers=SURFACE_LAYERS,
        notes=[*domain.notes, (f"Quick estimate double body ({RECIPE_ID}): domain cut at "
                               "z = 0, near-hull boxes, no waterline collar, hull at level "
                               f"{HULL_LEVEL} with {SURFACE_LAYERS} layers")],
    )
    return dataclasses.replace(
        cut, yplus_estimate=estimate_hull_yplus(cut, L_pp, nu, SURFACE_LAYERS))


def _waterplane_patch(block_mesh: Path) -> None:
    """The top face of the cut domain becomes a symmetry patch, as the centreplane is."""
    text = block_mesh.read_text()
    pattern = re.compile(r"(?m)^([ \t]*)atmosphere(\s*\{\s*type\s+)patch;")
    if len(pattern.findall(text)) != 1:
        raise QuickCaseError("blockMeshDict: the atmosphere patch was not found exactly once")
    block_mesh.write_text(pattern.sub(rf"\g<1>{WATERPLANE_PATCH}\g<2>symmetry;", text))


def _min_refinement_cells(snappy: Path) -> None:
    text = snappy.read_text()
    pattern = re.compile(r"(?m)^([ \t]*minRefinementCells[ \t]+)\d+;")
    if len(pattern.findall(text)) != 1:
        raise QuickCaseError("snappyHexMeshDict: minRefinementCells was not found exactly once")
    snappy.write_text(pattern.sub(rf"\g<1>{MIN_REFINEMENT_CELLS};", text))


def _uniform(field: Path) -> str:
    m = re.search(r"(?m)^internalField\s+uniform\s+([^;\s]+);", field.read_text())
    if m is None:
        raise QuickCaseError(f"{field.name}: no uniform internal value")
    return m.group(1)


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    env.filters["fmt"] = meshing._format_float
    return env


def make_double_body(case_dir: Path, manifest, *,
                     mesh_preset: str) -> tuple[DomainConfig, dict, list[Path]]:
    """Turn the free-surface case in ``case_dir`` (built by ``build_case``, whose
    ``manifest`` is given) into the double-body case, in place.

    Returns the double-body domain, the record of the case (the recipe, the mesh and the
    values written) and the case's files, in the order of ``manifest.files_written`` with the
    files of the free-surface case that are removed left out and the new ones added."""
    case_dir = Path(case_dir)
    if mesh_preset != MESH_PRESET:
        raise QuickCaseError(
            f"the Quick estimate was tested on the {MESH_PRESET} mesh settings only, "
            f"not on {mesh_preset}")
    two_phase = manifest.domain
    L, B = manifest.L_pp_used, manifest.B_computed
    T = manifest.T_used if manifest.T_used else manifest.T_computed
    domain = double_body_domain(two_phase, L, B, T, manifest.nu_water)

    com_x, com_z, _ = extract_forces_params((case_dir / "system" / "controlDict").read_text())
    k_inlet = float(_uniform(case_dir / "0.orig" / "k"))
    omega_inlet = float(_uniform(case_dir / "0.orig" / "omega"))

    meshing._write_blockmesh(case_dir, domain)
    _waterplane_patch(case_dir / "system" / "blockMeshDict")
    meshing._write_snappy(case_dir, domain, n_surface_layers=SURFACE_LAYERS)
    _min_refinement_cells(case_dir / "system" / "snappyHexMeshDict")
    removed = []
    for rel in TWO_PHASE_ONLY:
        path = case_dir / rel
        if path.exists():
            path.unlink()
            removed.append(path)

    env = _env()
    values = {
        "mU": -manifest.U_inlet,
        "k_inlet": k_inlet,
        "omega_inlet": omega_inlet,
        "nu_water": manifest.nu_water,
        "rho_water": manifest.rho_water,
        "iterations": ITERATIONS,
        "write_interval": WRITE_INTERVAL,
        "hull_patch_name": meshing.HULL_PATCH_NAME,
        "com_x": com_x,
        "com_z": com_z,
        "grad_u_scheme": "grad(U)",
    }
    written = []
    for name in FIELDS:
        path = case_dir / "0.orig" / name
        path.write_text(env.get_template(f"{name}.j2").render(**values))
        written.append(path)
    path = case_dir / "constant" / "transportProperties"
    path.write_text(env.get_template("transportProperties.j2").render(**values))
    written.append(path)
    for name in ("controlDict", "fvSchemes", "fvSolution"):
        path = case_dir / "system" / name
        path.write_text(env.get_template(f"{name}.j2").render(**values))
        written.append(path)

    files = [p for p in manifest.files_written if p not in removed]
    files += [p for p in written if p not in files]
    files = [p for p in files if p.is_file()]
    record = {
        "recipe": recipe(),
        "mesh": {
            "h0": two_phase.h0,
            "cells_background": [domain.nx, domain.ny, domain.nz],
            "cells_background_free_surface_case": [two_phase.nx, two_phase.ny, two_phase.nz],
            "hull_levels": [domain.hull_level_min, domain.hull_level_max],
            "hull_levels_of_settings": [two_phase.hull_level_min, two_phase.hull_level_max],
            "surface_layers": SURFACE_LAYERS,
            "surface_layers_of_settings": two_phase.boundary_layers,
            "near_inner": {"level": domain.fs_inner_level,
                           **dataclasses.asdict(domain.fs_inner_box)},
            "near_outer": {"level": domain.fs_outer_level,
                           **dataclasses.asdict(domain.fs_outer_box)},
            "yplus_estimate": domain.yplus_estimate,
            "yplus_estimate_free_surface_case": two_phase.yplus_estimate,
        },
        "inlet": {"U": manifest.U_inlet, "k": k_inlet, "omega": omega_inlet},
        "forces_reference_point": [com_x, 0.0, com_z],
    }
    return domain, record, files


CONTROL_ENTRIES = {"application": APPLICATION, "writeControl": "timeStep",
                   "writeInterval": str(WRITE_INTERVAL), "purgeWrite": "2",
                   "writeCompression": "off", "startFrom": "latestTime", "stopAt": "endTime"}


def solver_controls(case_dir: Path, *, iterations: float) -> dict:
    """Check the solver controls of a Quick estimate case before its solve starts: the
    application, the saves every ``WRITE_INTERVAL`` iterations, the two kept saves and the
    declared end. Raises ``ValueError`` on any other value."""
    text = (Path(case_dir) / "system" / "controlDict").read_text()
    head = text.split("functions", 1)[0]

    def entry(key: str) -> str:
        found = re.findall(rf"(?m)^{re.escape(key)}[ \t]+([^;\n]+);", head)
        if len(found) != 1:
            raise ValueError(f"the solver controls do not give {key} exactly once")
        return found[0].strip()

    for key, expected in CONTROL_ENTRIES.items():
        if entry(key) != expected:
            raise ValueError(f"the solver controls give {key} {entry(key)}, not {expected}")
    if float(entry("endTime")) != float(iterations):
        raise ValueError(f"the solver controls end at {entry('endTime')}, not at the "
                         f"declared {iterations:g} iterations")
    return {"application": APPLICATION, "iterations": int(iterations),
            "write_interval": WRITE_INTERVAL, "kept_saves": 2}
