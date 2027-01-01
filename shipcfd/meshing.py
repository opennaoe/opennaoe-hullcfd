# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Render OpenFOAM dictionaries from Jinja2 templates and write them
into a single CFD case directory.

This module is invoked once per case after :mod:`shipcfd.domain`. It
takes the :class:`~shipcfd.domain.DomainConfig` and case-level settings
(number of cores, time controls) and writes the base dictionaries into
``case_dir``. No further computation happens here — the templates do the
substitution.

Refinement is snappy-native (``refinementSurfaces`` + 3-D
``refinementRegions``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from shipcfd.domain import (
    LAYER_EXPANSION_RATIO,
    LAYER_FINAL_THICKNESS_FRAC,
    LAYER_MAX_THICKNESS_TO_MEDIAL_RATIO,
    LAYER_MIN_THICKNESS_FRAC_REL,
    LAYER_N_BUFFER_CELLS_NO_EXTRUDE,
    LAYER_N_BUFFER_CELLS_NO_EXTRUDE_REL,
    LAYER_N_LAYER_ITER,
    LAYER_N_RELAXED_ITER,
    LAYER_N_SMOOTH_NORMALS,
    LAYER_N_SMOOTH_SURFACE_NORMALS,
    LAYER_N_SMOOTH_THICKNESS,
    RELAXED_MIN_DETERMINANT,
    RELAXED_MIN_TWIST,
    RELAXED_MIN_VOL_RATIO,
    DomainConfig,
)

# ---------------------- Constants ----------------------------------

HULL_PATCH_NAME = "hull"
HULL_STL_FILENAME = "hull.stl"


@dataclass(frozen=True)
class TimeAccurateNumerics:
    """Time-accurate (Euler) step controls written to controlDict and
    fvSolution."""

    delta_t: float             # initial deltaT
    max_co: float
    max_alpha_co: float
    max_delta_t: float
    n_alpha_subcycles: int     # fvSolution "alpha.water.*" nAlphaSubCycles
    purge_write: int


# The settings of every run in the comparisons of Verification and validation (both hulls,
# every speed and grid).
TA_NUMERICS = TimeAccurateNumerics(
    delta_t=0.0001,
    max_co=5.0,
    max_alpha_co=0.75,
    max_delta_t=0.02,
    n_alpha_subcycles=2,
    purge_write=5,
)

HULL_EMESH_FILENAME = "hull.eMesh"


# ---------------------- Jinja2 environment -------------------------

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    trim_blocks=True,
    lstrip_blocks=True,
    undefined=StrictUndefined,
    keep_trailing_newline=True,
)


def _format_float(value: float, fmt: str = "%.6g") -> str:
    """Format a float for OpenFOAM dict output (default 6 significant figures).

    Registered as the ``fmt`` Jinja2 filter. Every float-valued
    substitution in the templates uses ``{{ value | fmt }}`` to avoid
    Python's default repr noise — e.g. ``-0.7 * 5.976`` renders as
    ``-4.1832`` (one cosmetic call to ``%.6g``) instead of
    ``-4.183199999999999``. Integer substitutions skip the filter.
    """
    return fmt % value


_ENV.filters["fmt"] = _format_float


# Public alias for case_builder.py and other downstream modules; the
# underscore prefix on _ENV is internal-only stylistic, this alias is
# the stable public name.
JINJA_ENV = _ENV


# ---------------------- Public API ---------------------------------


def write_mesh_dicts(
    case_dir: Path,
    domain: DomainConfig,
    L_pp_used: float,
    com_x: float,
    com_z: float,
    n_cores: int,
    end_time: float = 30.0,
    write_interval: float = 1.0,
    # None = TA_NUMERICS.
    delta_t: float | None = None,
    max_co: float | None = None,
    max_alpha_co: float | None = None,
    max_delta_t: float | None = None,
) -> list[Path]:
    """Render and write all OpenFOAM dictionaries for one CFD case.

    Parameters
    ----------
    case_dir
        Per-case directory (``cases/batch/<case_id>_Fn<nnn>``). Must
        exist or be creatable.
    domain
        Pre-computed :class:`~shipcfd.domain.DomainConfig`.
    L_pp_used
        Reference length of the hull at model scale (metres).
    com_x, com_z
        Centre of mass in case-frame (metres), the point that the moments of
        the forces FO are taken about. y is implicitly 0.
    n_cores
        ``numberOfSubdomains`` for decomposeParDict.
    end_time, write_interval, delta_t, max_co, max_alpha_co, max_delta_t
        controlDict time controls. ``None`` (the default) takes the
        value of :data:`TA_NUMERICS`; ``build_case`` passes the CaseSpec
        values.

    Returns
    -------
    list[Path]
        Paths of every file written, in render order.
    """
    case_dir = Path(case_dir)
    _ensure_case_dirs(case_dir)

    written: list[Path] = []
    written.append(_write_blockmesh(case_dir, domain))
    written.append(
        _write_control(
            case_dir,
            com_x=com_x,
            com_z=com_z,
            end_time=end_time,
            write_interval=write_interval,
            delta_t=delta_t,
            max_co=max_co,
            max_alpha_co=max_alpha_co,
            max_delta_t=max_delta_t,
        )
    )
    written.append(_write_snappy(case_dir, domain))
    written.append(_write_surface_feature_extract(case_dir))
    written.append(_write_mesh_quality(case_dir))
    written.append(_write_decompose_par(case_dir, n_cores))
    written.append(_write_set_fields(case_dir, domain, L_pp_used))
    written.append(_write_fv_schemes(case_dir))
    written.append(_write_fv_solution(case_dir))
    written.append(_write_dynamic_mesh(case_dir))

    return written


# ---------------------- Private helpers ----------------------------


def _ensure_case_dirs(case_dir: Path) -> None:
    (case_dir / "system").mkdir(parents=True, exist_ok=True)
    (case_dir / "constant").mkdir(parents=True, exist_ok=True)


def _render(template_name: str, **vars: Any) -> str:
    return _ENV.get_template(template_name).render(**vars)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _write_blockmesh(case_dir: Path, domain: DomainConfig) -> Path:
    content = _render(
        "blockMeshDict.j2",
        x_inlet=domain.x_inlet,
        x_outlet=domain.x_outlet,
        y_side=domain.y_side,
        y_symmetry=domain.y_symmetry,
        z_bottom=domain.z_bottom,
        z_top=domain.z_top,
        nx=domain.nx,
        ny=domain.ny,
        nz=domain.nz,
        beach=domain.beach,
        side=domain.side,
    )
    return _write(case_dir / "system" / "blockMeshDict", content)


def _write_control(
    case_dir: Path,
    *,
    com_x: float,
    com_z: float,
    end_time: float,
    write_interval: float,
    delta_t: float | None = None,
    max_co: float | None = None,
    max_alpha_co: float | None = None,
    max_delta_t: float | None = None,
) -> Path:
    # NB: no rho_water here. The forces FO uses the ``rho`` field
    # (interFoam is variable-density), not a uniform rhoInf.
    num = TA_NUMERICS
    content = _render(
        "controlDict.j2",
        end_time=end_time,
        write_interval=write_interval,
        delta_t=num.delta_t if delta_t is None else delta_t,
        max_co=num.max_co if max_co is None else max_co,
        max_alpha_co=num.max_alpha_co if max_alpha_co is None else max_alpha_co,
        max_delta_t=num.max_delta_t if max_delta_t is None else max_delta_t,
        purge_write=num.purge_write,
        com_x=com_x,
        com_z=com_z,
        hull_patch_name=HULL_PATCH_NAME,
    )
    return _write(case_dir / "system" / "controlDict", content)


def _write_snappy(
    case_dir: Path,
    domain: DomainConfig,
    *,
    n_surface_layers: int | None = None,
    rel_n_layer_iter: int = LAYER_N_LAYER_ITER,
) -> Path:
    """Render system/snappyHexMeshDict.

    ``n_surface_layers`` overrides ``domain.boundary_layers`` and
    ``rel_n_layer_iter`` overrides the baseline layer-add iteration count —
    both used by the mesh-gate retry (drop layers 5→3, raise nLayerIter
    50→90).
    """
    locator_x, locator_y, locator_z = domain.location_in_mesh
    boundary_layers = (
        domain.boundary_layers if n_surface_layers is None else n_surface_layers
    )
    content = _render(
        "snappyHexMeshDict.j2",
        hull_stl_filename=HULL_STL_FILENAME,
        hull_emesh_filename=HULL_EMESH_FILENAME,
        hull_patch_name=HULL_PATCH_NAME,
        hull_level_min=domain.hull_level_min,
        hull_level_max=domain.hull_level_max,
        fs_inner_level=domain.fs_inner_level,
        fs_outer_level=domain.fs_outer_level,
        fs_inner_box=domain.fs_inner_box,
        fs_outer_box=domain.fs_outer_box,
        wl_collar_box=domain.wl_collar_box,
        wl_collar_level=domain.wl_collar_level,
        boundary_layers=boundary_layers,
        # Absolute-layer (wf-*) branch.
        first_layer_thickness=domain.first_layer_thickness,
        min_thickness=domain.min_layer_thickness,
        expansion_ratio=LAYER_EXPANSION_RATIO,
        max_thickness_to_medial_ratio=LAYER_MAX_THICKNESS_TO_MEDIAL_RATIO,
        n_buffer_cells_no_extrude=LAYER_N_BUFFER_CELLS_NO_EXTRUDE,
        # Relative-layer branch.
        rel_expansion_ratio=LAYER_EXPANSION_RATIO,
        rel_final_thickness=LAYER_FINAL_THICKNESS_FRAC,
        rel_min_thickness=LAYER_MIN_THICKNESS_FRAC_REL,
        rel_n_smooth_surface_normals=LAYER_N_SMOOTH_SURFACE_NORMALS,
        rel_n_smooth_normals=LAYER_N_SMOOTH_NORMALS,
        rel_n_smooth_thickness=LAYER_N_SMOOTH_THICKNESS,
        rel_n_buffer_cells_no_extrude=LAYER_N_BUFFER_CELLS_NO_EXTRUDE_REL,
        rel_n_layer_iter=rel_n_layer_iter,
        rel_n_relaxed_iter=LAYER_N_RELAXED_ITER,
        locator_x=locator_x,
        locator_y=locator_y,
        locator_z=locator_z,
    )
    return _write(case_dir / "system" / "snappyHexMeshDict", content)


def rewrite_snappy_for_retry(
    case_dir: Path,
    domain: DomainConfig,
    n_surface_layers: int,
    n_layer_iter: int,
) -> Path:
    """Re-render system/snappyHexMeshDict for the mesh-gate fallback attempt
    (fewer layers, more layer-add iterations). Public so run_case/batch can
    drive the single bounded retry without rebuilding the whole case.
    """
    return _write_snappy(
        case_dir,
        domain,
        n_surface_layers=n_surface_layers,
        rel_n_layer_iter=n_layer_iter,
    )


def _write_surface_feature_extract(case_dir: Path) -> Path:
    content = _render(
        "surfaceFeatureExtractDict.j2",
        hull_stl_filename=HULL_STL_FILENAME,
    )
    return _write(case_dir / "system" / "surfaceFeatureExtractDict", content)


def _write_mesh_quality(case_dir: Path) -> Path:
    content = _render(
        "meshQualityDict.j2",
        relaxed_min_twist=RELAXED_MIN_TWIST,
        relaxed_min_determinant=RELAXED_MIN_DETERMINANT,
        relaxed_min_vol_ratio=RELAXED_MIN_VOL_RATIO,
    )
    return _write(case_dir / "system" / "meshQualityDict", content)


def _write_decompose_par(case_dir: Path, n_cores: int) -> Path:
    content = _render("decomposeParDict.j2", n_cores=n_cores)
    return _write(case_dir / "system" / "decomposeParDict", content)


def _write_set_fields(
    case_dir: Path, domain: DomainConfig, L_pp: float
) -> Path:
    # Over-extend the water box beyond the inlet/outlet/side/bottom
    # boundaries so boxToFace reliably wets those boundary faces below
    # the waterline. A box dimensioned to the exact domain extent misses
    # boundary face centres sitting on the box plane (the inlet at
    # x=x_inlet), leaving the inlet dry (all air) -> domain drains.
    # (DTC tutorial uses ±999 sentinels for the same reason.) Two bounds
    # stay PHYSICAL and are NOT padded: z_max=0 (design waterline) and
    # y_max=0 (midPlane symmetry — padding past it would push the box
    # into the empty starboard half and touch the midPlane faces).
    pad = L_pp
    content = _render(
        "setFieldsDict.j2",
        box_x_min=domain.x_outlet - pad,
        box_x_max=domain.x_inlet + pad,
        box_y_min=domain.y_side - pad,
        box_y_max=0.0,                    # midPlane — physical cut, not padded
        box_z_min=domain.z_bottom - pad,
        box_z_max=0.0,                    # waterline — physical cut, not padded
    )
    return _write(case_dir / "system" / "setFieldsDict", content)


def _write_fv_schemes(case_dir: Path) -> Path:
    content = _render("fvSchemes.j2")
    return _write(case_dir / "system" / "fvSchemes", content)


def _write_fv_solution(
    case_dir: Path,
    n_alpha_subcycles: int | None = None,
) -> Path:
    if n_alpha_subcycles is None:
        n_alpha_subcycles = TA_NUMERICS.n_alpha_subcycles
    content = _render("fvSolution.j2", n_alpha_subcycles=n_alpha_subcycles)
    return _write(case_dir / "system" / "fvSolution", content)


class CaseMethodError(Exception):
    """An existing case is not a fixed hull solved by interFoam in physical time."""


def _dictionary_text(path: Path) -> str:
    """An OpenFOAM dictionary without its comments."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise CaseMethodError(f"cannot read {path}: {e}; nothing is changed") from None
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", " ", text)


def _named(text: str, entry: str) -> str:
    """The value of ``entry``, or the values where a dictionary gives it more than once."""
    return " and ".join(dict.fromkeys(re.findall(rf"\b{entry}\s+(\w+)\s*;", text)))


def check_time_domain_case(case_dir: Path) -> None:
    """Raise :class:`CaseMethodError` unless the existing case is a fixed hull solved by
    ``interFoam`` in physical time, the only case the dictionaries of this module belong to.

    Read from the case's own files: the solver named in ``system/controlDict``, the time
    scheme of ``system/fvSchemes`` and the mesh of ``constant/dynamicMeshDict``. Where that
    file is absent OpenFOAM takes a static mesh; where it is compressed the case is refused.
    """
    case_dir = Path(case_dir)
    control = _dictionary_text(case_dir / "system" / "controlDict")
    schemes = _dictionary_text(case_dir / "system" / "fvSchemes")
    found = []
    solver = _named(control, "application")
    if solver != "interFoam":
        found.append(f"its solver is {solver or 'not named'}")
    block = re.search(r"\bddtSchemes\s*\{([^}]*)\}", schemes)
    default = _named(block.group(1), "default") if block else ""
    other = re.search(r"\b(localEuler|steadyState)\b", schemes)
    if not default or other:
        found.append(f"its time scheme is {other.group(1) if other else 'not named'}")
    motion = case_dir / "constant" / "dynamicMeshDict"
    if motion.exists():
        mesh = _named(_dictionary_text(motion), "dynamicFvMesh")
        if mesh != "staticFvMesh":
            found.append(f"its mesh is {mesh or 'not named'}")
    elif motion.with_name("dynamicMeshDict.gz").exists():
        found.append("its dynamicMeshDict is compressed and not read")
    if found:
        raise CaseMethodError(
            f"{case_dir} is not a fixed hull solved by interFoam in physical time: "
            + ", ".join(found)
            + "; nothing is changed"
        )


def _write_dynamic_mesh(case_dir: Path) -> Path:
    """The dynamicMeshDict of a fixed hull: a static mesh."""
    return _write(case_dir / "constant" / "dynamicMeshDict", _render("dynamicMeshDict.j2"))
