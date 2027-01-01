# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Case builder: orchestrates stl_io → hydrostatics → domain → meshing
into a ready-to-run OpenFOAM case directory.

One public function :func:`build_case` takes a :class:`CaseSpec`,
runs the 15-step pipeline, and returns a :class:`CaseManifest`. Raises
:class:`STLDetectionError`, :class:`HydrostaticsGateError`, or
:class:`ValueError` on failure — the batch runner catches and skips.

Pipeline:
    1. Validate spec (in CaseSpec.__post_init__).
    2. Resolve STL source (spec.stl_path as-is).
    3. Compute design draft T at model scale.
    4. Ingest STL (stl_io.ingest_stl).
    5. Hydrostatics (compute_hydrostatics; gates 3% in validation).
    6. Domain (compute_domain at Fn_max).
    7. Centre of mass (case-frame x and z).
    8. Boundary-condition values at THIS Fn (U, k, omega, Re).
    9. Make case directory tree (0.orig/, constant/triSurface/, system/).
    10. Write hull STL to constant/triSurface/hull.stl.
    11. Write mesh dicts (meshing.write_mesh_dicts).
    12. Write 0.orig/* initial conditions.
    13. Write constant/* fluid + reference properties.
    14. Write Allmesh + Allreconstruct + Allsolve run scripts (chmod 0o755).
    15. Return CaseManifest.

Why 0.orig/ instead of 0/. snappyHexMesh creates patches (hull,
atmosphere, inlet, outlet, sides, midPlane, bottom) that don't all
exist in blockMeshDict before snappy runs. Loading 0/ before snappy
would fail. As in the DTC tutorial, the files are written to 0.orig/ and
Allmesh copies them to 0/ with restore0Dir after snappy completes.

Turbulence BC defaults (TURBULENCE_INTENSITY, TURBULENT_LENGTH_OVER_T)
are towing-tank calm-water values.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from shipcfd.config import speed_range_note
from shipcfd.domain import DomainConfig, compute_domain
from shipcfd.hydrostatics import (
    HydrostaticsGateError,  # noqa: F401 — re-exported for run_case
    HydrostaticsResult,
    ParticularsDeclared,
    ParticularsPartial,
    compute_hydrostatics,
    solve_draft_for_volume,
    submerged_volume_at_draft,
    waterline_extent_at_draft,
)
from shipcfd.meshing import JINJA_ENV, write_mesh_dicts
from shipcfd.stl_io import (
    CENTREPLANE_OPEN_TOL_FRAC,
    SYMMETRY_PLANE_STRIP_EPSILON,
    STLDetectionError,  # noqa: F401 — re-exported for run_case
    STLIngestionResult,
    ingest_stl,
    load_oriented_mesh,
)
from shipcfd.wave_damping import write_wave_damping_dicts

logger = logging.getLogger(__name__)


# ---------------------- Constants ----------------------------------

# Turbulence BC defaults: towing-tank calm-water values.
TURBULENCE_INTENSITY = 0.006
TURBULENT_LENGTH_OVER_T = 0.05
CMU_QUARTER = 0.09**0.25  # ≈ 0.5477

# Default VCG when validation particulars.VCB is absent (container-ship
# convention: VCG ≈ 0.6·T above keel; case-frame z = -(1 - 0.6)·T = -0.4·T).
DEFAULT_VCG_OVER_T = 0.6

# Run script permission bits (Allmesh, Allreconstruct, Allsolve).
ALLRUN_FILE_MODE = 0o755

# Hull STL filename inside constant/triSurface/.
HULL_STL_FILENAME = "hull.stl"

# The same as in shipcfd.config, duplicated as literals here to keep
# case_builder decoupled from config.
MOTION_MODE = "fixed"
SOLVER_MODE = "time_accurate"


# ---------------------- Dataclasses --------------------------------


@dataclass
class CaseSpec:
    """Input to :func:`build_case`.

    Identity, hull source, all common settings, and output location.
    __post_init__ enforces mode/source consistency: ``stl_path`` and
    ``particulars`` are both required. In validation mode ``particulars``
    is a full :class:`ParticularsDeclared`; in prediction mode it is a
    :class:`ParticularsPartial` with at least ``T`` or ``nabla``.
    """

    # Identity
    case_id: str
    Fn: float
    Fn_max: float
    mode: Literal["validation", "prediction"]

    # Hull source
    stl_path: Path | None
    particulars: ParticularsDeclared | ParticularsPartial | None

    # Common settings
    scale_factor: float
    mesh_preset: Literal[
        "coarse", "medium", "medium-fine", "fine", "fine-fs-coarse", "extra-fine",
        "wf-A", "wf-B", "wf-C"
    ]
    case_dir: Path

    # Optional with defaults
    stl_orientation: str = "bow_at_x0_aft"
    mesh_snappy_override: int | None = None
    mesh_layers_override: int | None = None
    mesh_fs_cpw_override: int | None = None
    # GCI grid study: override the background cell size (h0_ratio) while
    # freezing every refinement level + box geometry (see domain.GRID_STUDY_*).
    mesh_h0_ratio_override: float | None = None
    mesh_freeze_levels: bool = False
    end_time: float = 30.0
    write_interval: float = 1.0
    # Time-accurate Courant + Δt controls. None = the validated settings,
    # shipcfd.meshing.TA_NUMERICS.
    delta_t: float | None = None
    max_co: float | None = None
    max_alpha_co: float | None = None
    max_delta_t: float | None = None
    n_cores: int = 26
    motion_mode: Literal["fixed"] = MOTION_MODE
    solver_mode: Literal["time_accurate"] = SOLVER_MODE
    # Wave-damping sponge zone: system/fvOptions momentum sink +
    # system/topoSetDict union cellZone (shipcfd.wave_damping). Default ON.
    wave_damping: bool = True
    # Always off. The key stands in saved records.
    stabilized_turbulence: Literal[False] = False
    form_factor: float = 0.0
    # No physical default for water properties: a silent default biases
    # Re / C_F / C_T for any ship that isn't the one it was set for.
    # Sentinel None + __post_init__ guard makes them effectively required
    # without reordering the dataclass. (config.py enforces the same at
    # the YAML boundary; this guards the programmatic path.)
    rho_water: float | None = None
    nu_water: float | None = None
    rho_air: float = 1.0
    nu_air: float = 1.48e-5
    g: float = 9.81
    tolerance_pct: float = 10.0
    # Prediction mode only: False skips the geometric orientation check
    # (a warning is recorded in the notes).
    orientation_check: bool = True
    # Prediction mode only: True uses the hull with its lowest point moved
    # to z = 0 (stl_io.move_keel_to_z0); the file is not changed.
    keel_to_z0: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("validation", "prediction"):
            raise ValueError(
                f"mode must be 'validation' or 'prediction', got {self.mode!r}"
            )
        if self.stl_path is None:
            raise ValueError(f"{self.mode} mode requires stl_path")
        if self.particulars is None:
            raise ValueError(f"{self.mode} mode requires particulars")
        if self.mode == "prediction" and (
            self.particulars.T is None and self.particulars.nabla is None
        ):
            raise ValueError("prediction mode requires particulars.T or .nabla")
        if self.Fn <= 0 or self.Fn_max <= 0:
            raise ValueError(
                f"Fn and Fn_max must be positive, got Fn={self.Fn}, "
                f"Fn_max={self.Fn_max}"
            )
        if self.Fn_max < self.Fn:
            raise ValueError(f"Fn_max ({self.Fn_max}) must be >= Fn ({self.Fn})")
        if not 0 < self.scale_factor <= 1:
            raise ValueError(f"scale_factor must be in (0, 1], got {self.scale_factor}")
        if self.n_cores < 1:
            raise ValueError(f"n_cores must be >= 1, got {self.n_cores}")
        # config.py checks the same for a configuration file.
        if (self.motion_mode, self.solver_mode) != (MOTION_MODE, SOLVER_MODE):
            raise ValueError(
                f"motion_mode must be {MOTION_MODE!r} and solver_mode {SOLVER_MODE!r}, "
                f"got {self.motion_mode!r} and {self.solver_mode!r}"
            )
        if self.stabilized_turbulence is not False:
            raise ValueError("stabilized_turbulence must be off")
        # Checked last so mode/Fn/scale errors surface first.
        if self.rho_water is None or self.nu_water is None:
            raise ValueError(
                "CaseSpec requires rho_water and nu_water (no default); "
                f"got rho_water={self.rho_water}, nu_water={self.nu_water}"
            )


@dataclass
class CaseManifest:
    """Output of :func:`build_case`.

    Captures resolved inputs + upstream artifacts + written files
    for downstream tracking (post-processing fills ``converged``).
    """

    # Echo of identity / settings
    case_id: str
    Fn: float
    Fn_max: float
    mode: str
    scale_factor: float
    rho_water: float  # kg/m³ — echoed from spec.rho_water
    nu_water: float  # m²/s — echoed from spec.nu_water
    mesh_preset: str
    case_dir: Path

    # Resolved
    L_pp_used: float  # model scale, metres
    B_computed: float  # model scale, metres
    T_computed: float  # model scale, metres (from hydrostatics)
    nabla: float  # full-ship m³, model scale
    S: float  # full-ship m², model scale
    LCB: float  # case-frame x
    VCB: float  # case-frame z
    com_z: float  # case-frame z of CoM (model scale, m)
    U_inlet: float  # Fn · √(g · L_pp_used)
    Re: float  # U_inlet · L_pp_used / nu_water

    # Upstream artifacts (full results)
    stl_ingestion: STLIngestionResult
    hydrostatics: HydrostaticsResult
    domain: DomainConfig

    # File paths written, in order
    files_written: list[Path]
    mesh_built: bool

    # Echoed from spec.solver_mode. Defaulted so existing programmatic
    # CaseManifest construction stays valid; build_case always sets it explicitly.
    solver_mode: str = "time_accurate"

    # Filled by post-processing
    converged: bool | None = None
    notes: list[str] = field(default_factory=list)

    # Reference-geometry provenance (report columns 24-30). Defaulted to
    # the validation-mode values; build_case sets them explicitly.
    length_basis: str = "L_pp"          # "L_pp" (declared) | "L_WL" (computed)
    T_used: float | None = None          # model-scale draft the case was built at
    T_source: str = "declared"           # "declared" | "solved_from_nabla"
    x_ref_fwd: float = 0.0               # input-frame x of the length's fwd end


# ---------------------- Public API ---------------------------------


def build_case(spec: CaseSpec) -> CaseManifest:
    """Build one ready-to-run OpenFOAM case directory from a CaseSpec.

    Returns :class:`CaseManifest` populated with all resolved fields,
    upstream artifacts, and the list of written file paths.

    Raises
    ------
    STLDetectionError
        FP/AP detection failed.
    HydrostaticsGateError
        Validation 3% gate failed on any of nabla, S, B, T, L_pp.
    ValueError
        Invalid spec or upstream contract violation.
    """
    notes: list[str] = []
    files: list[Path] = []

    # 2. Resolve STL source.
    stl_path = _resolve_stl_source(spec, files)

    # 3. T at model scale (and, in prediction mode, the reference length).
    if spec.mode == "prediction":
        geo = _resolve_prediction_geometry(spec, stl_path)
        T_model = geo["T"]
        notes.extend(geo["notes"])
    else:
        geo = None
        T_model = _compute_T_model(spec)
    notes.append(f"T_model={T_model:.6f} m (mode={spec.mode})")
    if (note := speed_range_note(spec.Fn)) is not None:
        notes.append(note)

    # 4. Ingest STL.
    if geo is not None:
        ingestion = ingest_stl(
            stl_path=stl_path,
            scale_factor=spec.scale_factor,
            T=T_model,
            L_pp_declared=geo["L"],
            mode="prediction",
            stl_orientation=spec.stl_orientation,
            orientation_check=spec.orientation_check,
            detect_perpendiculars=geo["length_basis"] == "L_pp",
            x_ref_fwd=geo["x_ref_fwd"],
            keel_to_z0=spec.keel_to_z0,
        )
        notes.extend(
            n for n in ingestion.notes if n.startswith("WARNING: orientation")
        )
    else:
        L_pp_declared = spec.particulars.L_pp if spec.mode == "validation" else None
        ingestion = ingest_stl(
            stl_path=stl_path,
            scale_factor=spec.scale_factor,
            T=T_model,
            L_pp_declared=L_pp_declared,
            mode=spec.mode,
            stl_orientation=spec.stl_orientation,
        )
    notes.append(
        f"ingestion: L_pp_used={ingestion.L_pp_used:.6f} m, "
        f"half_body_input={ingestion.half_body_input}"
    )

    # 5. Hydrostatics.
    if geo is not None:
        hydro = compute_hydrostatics(
            mesh=ingestion.mesh,
            L_pp_used=ingestion.L_pp_used,
            T_declared=T_model,
            mode="prediction",
            particulars=spec.particulars,
            gate_fields=geo["gate_fields"],
            x_ref_fwd=geo["x_ref_fwd"],
        )
    else:
        hydro = compute_hydrostatics(
            mesh=ingestion.mesh,
            L_pp_used=ingestion.L_pp_used,
            T_declared=T_model,
            mode=spec.mode,
            particulars=spec.particulars if spec.mode == "validation" else None,
            L_pp_relerr_pct=(
                ingestion.L_pp_relerr_pct if spec.mode == "validation" else None
            ),
        )
    notes.append(
        f"hydrostatics: nabla={hydro.nabla:.6f} m^3, S={hydro.S:.6f} m^2, "
        f"LCB={hydro.LCB:.6f}, VCB={hydro.VCB:.6f}"
    )

    # 6. Domain (at Fn_max — worst-case FS band).
    domain = compute_domain(
        L_pp_used=ingestion.L_pp_used,
        B_computed=hydro.B_computed,
        T=T_model,
        Fn_max=spec.Fn_max,
        mesh_preset=spec.mesh_preset,
        snappy_override=spec.mesh_snappy_override,
        layers_override=spec.mesh_layers_override,
        fs_cpw_override=spec.mesh_fs_cpw_override,
        nu_water=spec.nu_water,
        g=spec.g,
        h0_ratio_override=spec.mesh_h0_ratio_override,
        freeze_levels=spec.mesh_freeze_levels,
    )
    validate_hull_domain(ingestion.mesh, domain, ingestion.L_pp_used)
    notes.append(
        f"domain: h0={domain.h0:.4f}, nx={domain.nx}, ny={domain.ny}, "
        f"nz={domain.nz}, hull_level=({domain.hull_level_min} "
        f"{domain.hull_level_max}), fs_inner_level={domain.fs_inner_level}, "
        f"fs_band=±{domain.fs_band_half_height:.6f}"
    )

    # 7. Centre of mass.
    com_x = _compute_com_x(
        spec, hydro, ingestion.L_pp_used,
        x_ref_fwd=geo["x_ref_fwd"] if geo is not None else 0.0,
    )
    com_z = _compute_com_z(spec, T_model)
    notes.append(f"CoM: x={com_x:.6f}, y=0, z={com_z:.6f}")

    # 8. BC values at this Fn (NOT Fn_max).
    bcs = _compute_bc_values(spec, ingestion.L_pp_used, T_model)
    notes.append(
        f"BCs at Fn={spec.Fn}: U={bcs['U_inlet']:.6f}, "
        f"Re={bcs['Re']:.4e}, k={bcs['k_inlet']:.6e}, "
        f"omega={bcs['omega_inlet']:.6f}"
    )

    # 9. Case directory tree.
    _ensure_case_dirs(spec.case_dir)

    # 10. Hull STL.
    files.append(_write_hull_stl(ingestion.mesh, spec.case_dir))

    # 11. Mesh dicts (meshing.write_mesh_dicts).
    mesh_files = write_mesh_dicts(
        case_dir=spec.case_dir,
        domain=domain,
        L_pp_used=ingestion.L_pp_used,
        com_x=com_x,
        com_z=com_z,
        n_cores=spec.n_cores,
        end_time=spec.end_time,
        write_interval=spec.write_interval,
        delta_t=spec.delta_t,
        max_co=spec.max_co,
        max_alpha_co=spec.max_alpha_co,
        max_delta_t=spec.max_delta_t,
    )
    files.extend(mesh_files)

    # 11b. fvOptions + topoSetDict: the wave-damping sponge, sized from the
    # blockMeshDict just written (read back from disk — same path as the
    # standalone CLI, so bounds can never drift from the actual mesh) at THIS
    # Fn's tow speed.
    if spec.wave_damping:
        files.extend(
            write_wave_damping_dicts(
                spec.case_dir,
                fn=spec.Fn,
                u_inlet=bcs["U_inlet"],
                l_pp=ingestion.L_pp_used,
                g=spec.g,
            )
        )
        notes.append(
            f"wave damping: lambda_max={spec.g / bcs['U_inlet']:.6g} 1/s "
            f"(g/U), outlet strip 1.0*L_pp, side strip 0.5*L_pp"
        )

    # 12. Initial conditions in 0.orig/.
    files.extend(_write_initial_conditions(spec.case_dir, bcs))

    # 13. Constant/ fluid + reference properties.
    files.extend(_write_constant_dicts(spec.case_dir, spec))

    # 14. Run scripts (Allmesh, then Allreconstruct + Allsolve after run_case's gate).
    files.extend(_write_run_scripts(spec.case_dir, spec.wave_damping, spec.n_cores > 1))

    # 15. Build manifest.
    return CaseManifest(
        case_id=spec.case_id,
        Fn=spec.Fn,
        Fn_max=spec.Fn_max,
        mode=spec.mode,
        scale_factor=spec.scale_factor,
        rho_water=spec.rho_water,
        nu_water=spec.nu_water,
        mesh_preset=spec.mesh_preset,
        solver_mode=spec.solver_mode,
        case_dir=spec.case_dir,
        L_pp_used=ingestion.L_pp_used,
        B_computed=hydro.B_computed,
        T_computed=hydro.T_computed,
        nabla=hydro.nabla,
        S=hydro.S,
        LCB=hydro.LCB,
        VCB=hydro.VCB,
        com_z=com_z,
        U_inlet=bcs["U_inlet"],
        Re=bcs["Re"],
        stl_ingestion=ingestion,
        hydrostatics=hydro,
        domain=domain,
        files_written=files,
        mesh_built=True,
        converged=None,
        notes=notes,
        length_basis=geo["length_basis"] if geo is not None else "L_pp",
        T_used=T_model,
        T_source=geo["T_source"] if geo is not None else "declared",
        x_ref_fwd=geo["x_ref_fwd"] if geo is not None else 0.0,
    )


# ---------------------- Private helpers ----------------------------


def _resolve_stl_source(spec: CaseSpec, files: list[Path]) -> Path:
    """Return path to STL to ingest (``spec.stl_path``)."""
    assert spec.stl_path is not None  # guarded by __post_init__
    return spec.stl_path


def _compute_T_model(spec: CaseSpec) -> float:
    """Design draft at model scale."""
    assert spec.particulars is not None
    return spec.particulars.T


def _resolve_prediction_geometry(spec: CaseSpec, stl_path: Path) -> dict:
    """Resolve draft, reference length and gated fields for prediction mode.

    Draft (model scale, from the keel):
      - ``T`` declared → used as given (``T_source="declared"``);
      - only ``nabla`` → solved so the STL volume below ``z = T`` equals
        ``nabla`` (``T_source="solved_from_nabla"``).
    Length: declared ``L_pp`` (forward end at ``x_stl = 0``, as in
    validation), else the waterline length ``L_WL`` at the resolved draft,
    with the case frame shifted so the waterline's forward end sits at
    ``+L/2``. Returns a dict with ``T``, ``T_source``, ``L``,
    ``length_basis``, ``x_ref_fwd``, ``gate_fields`` and ``notes``.
    """
    p = spec.particulars
    assert isinstance(p, ParticularsPartial)
    keel_mesh, _ = load_oriented_mesh(
        stl_path, spec.scale_factor, spec.stl_orientation, spec.keel_to_z0
    )
    notes: list[str] = []
    if spec.keel_to_z0:
        file_mesh, _ = load_oriented_mesh(
            stl_path, spec.scale_factor, spec.stl_orientation
        )
        notes.append(
            "vertical datum: the hull is used with its lowest point moved to "
            f"z=0, by dz={-float(file_mesh.bounds[0, 2]):.9g} m at model scale "
            "(keel_to_z0: true); the draught is measured from that point and "
            "the source file is unchanged"
        )
    if p.T is not None:
        T, T_source = float(p.T), "declared"
    else:
        assert p.nabla is not None
        T, T_source = solve_draft_for_volume(keel_mesh, p.nabla), "solved_from_nabla"
        notes.append(
            f"draught solved from declared nabla={p.nabla:.6g} m^3: "
            f"T={T:.6f} m (volume at T="
            f"{submerged_volume_at_draft(keel_mesh, T):.6g} m^3)"
        )
    z_keel, z_top = (float(value) for value in keel_mesh.bounds[:, 2])
    if abs(z_keel) > max(z_top - z_keel, 1.0) * 1e-5:
        raise ValueError(
            f"The supplied hull keel is at z={z_keel:.6g} m; this workflow "
            "requires the keel datum at z=0. Choose 'Move the keel to z = 0' "
            "(keel_to_z0: true) to use the hull with its lowest point at z=0, "
            "or correct the file's vertical datum. The source file has not "
            "been changed."
        )
    if not z_keel < T < z_top:
        raise ValueError(
            f"Draught waterplane z={T:.6g} m must cut the supplied hull "
            f"between z={z_keel:.6g} and {z_top:.6g} m. "
            "Check the draught, scale and vertical datum before meshing."
        )
    if p.L_pp is not None:
        L, basis, x_ref_fwd = float(p.L_pp), "L_pp", 0.0
    else:
        x_fwd, x_aft = waterline_extent_at_draft(keel_mesh, T)
        L, basis, x_ref_fwd = x_aft - x_fwd, "L_WL", x_fwd
        notes.append(
            f"reference length L_WL={L:.6f} m measured at T={T:.6f} m "
            f"(waterline x {x_fwd:.6f}..{x_aft:.6f} m, model scale)"
        )
    gate_fields = tuple(k for k in ("S", "B") if getattr(p, k) is not None)
    if p.nabla is not None and T_source == "declared":
        gate_fields = ("nabla",) + gate_fields
    return {
        "T": T,
        "T_source": T_source,
        "L": L,
        "length_basis": basis,
        "x_ref_fwd": x_ref_fwd,
        "gate_fields": gate_fields,
        "notes": notes,
    }


def validate_hull_domain(mesh, domain, length):
    """Reject a misplaced hull before writing a case with no hull in its domain."""
    bounds = mesh.bounds
    tolerance = max(length, 1.0) * 1e-8
    limits = (
        ("x", domain.x_outlet, domain.x_inlet),
        ("y", domain.y_side, 0.0),
        ("z", domain.z_bottom, domain.z_top),
    )
    for axis, (name, lower, upper) in enumerate(limits):
        axis_tolerance = tolerance
        if name == "y":
            axis_tolerance = max(
                tolerance, SYMMETRY_PLANE_STRIP_EPSILON,
                CENTREPLANE_OPEN_TOL_FRAC * float(max(abs(bounds[:, 1]))),
            )
        if bounds[0, axis] < lower - axis_tolerance or bounds[1, axis] > upper + axis_tolerance:
            raise ValueError(
                f"The transformed hull extends outside the {name} domain "
                f"({bounds[0, axis]:.6g}–{bounds[1, axis]:.6g} m; "
                f"domain {lower:.6g}–{upper:.6g} m). "
                "Check file units, reference length and geometry origin. "
                "With a declared reference length, its forward origin must be at file x=0 "
                "after the selected bow-direction transform; the keel datum is z=0. "
                "No mesh has been started."
            )


def reference_wetted_surface(
    spec: CaseSpec, manifest: CaseManifest
) -> tuple[float, str]:
    """``(S, source)`` that normalises C_T: declared S if given, else the
    wetted area computed from the STL at the case's draft."""
    if spec.particulars is not None and spec.particulars.S is not None:
        return float(spec.particulars.S), "declared"
    return float(manifest.S), "computed"


def _compute_com_x(
    spec: CaseSpec,
    hydro: HydrostaticsResult,
    L_pp_used: float,
    x_ref_fwd: float = 0.0,
) -> float:
    """Case-frame x of centre of mass.

    Validation + declared LCG: LCG measured from FP positive aft, so
    case-frame x = L_pp/2 - LCG.
    Prediction + declared LCG: LCG is measured from ``x_stl = 0`` and gets
    the same shift as the hull, case-frame x = L/2 - (LCG - x_ref_fwd).
    Otherwise: LCB (≈ LCG at design draft for a balanced ship).
    """
    if (
        spec.mode == "validation"
        and spec.particulars is not None
        and spec.particulars.LCG is not None
    ):
        return L_pp_used / 2.0 - spec.particulars.LCG
    if (
        spec.mode == "prediction"
        and spec.particulars is not None
        and spec.particulars.LCG is not None
    ):
        return L_pp_used / 2.0 - (spec.particulars.LCG - x_ref_fwd)
    return hydro.LCB


def _compute_com_z(spec: CaseSpec, T_model: float) -> float:
    """Case-frame z of centre of mass.

    Validation + declared VCB: VCB measured from keel, so case-frame
    z = VCB - T (keel is at z=-T).
    Otherwise: container-ship default VCG ≈ 0.6·T above keel, so
    case-frame z = -(1 - DEFAULT_VCG_OVER_T) · T = -0.4·T.
    """
    if (
        spec.mode in ("validation", "prediction")
        and spec.particulars is not None
        and spec.particulars.VCB is not None
    ):
        return spec.particulars.VCB - T_model
    return -(1.0 - DEFAULT_VCG_OVER_T) * T_model


def _compute_bc_values(
    spec: CaseSpec, L_pp_used: float, T_model: float
) -> dict[str, float]:
    """Return BC scalars at this case's Fn (NOT Fn_max).

    Keys: U_inlet, mU_inlet, k_inlet, omega_inlet, Re.
    """
    U_inlet = spec.Fn * math.sqrt(spec.g * L_pp_used)
    Re = U_inlet * L_pp_used / spec.nu_water
    k_inlet = 1.5 * (TURBULENCE_INTENSITY * U_inlet) ** 2
    L_t = TURBULENT_LENGTH_OVER_T * T_model
    omega_inlet = math.sqrt(k_inlet) / (CMU_QUARTER * L_t)
    return {
        "U_inlet": U_inlet,
        "mU_inlet": -U_inlet,
        "k_inlet": k_inlet,
        "omega_inlet": omega_inlet,
        "Re": Re,
    }


def _ensure_case_dirs(case_dir: Path) -> None:
    """Create 0.orig/, constant/triSurface/, system/ under case_dir."""
    (case_dir / "0.orig").mkdir(parents=True, exist_ok=True)
    (case_dir / "constant" / "triSurface").mkdir(parents=True, exist_ok=True)
    (case_dir / "system").mkdir(parents=True, exist_ok=True)


def _write_hull_stl(mesh: Any, case_dir: Path) -> Path:
    """Export case-frame half-body mesh to constant/triSurface/hull.stl."""
    p = case_dir / "constant" / "triSurface" / HULL_STL_FILENAME
    mesh.export(p)
    return p


def _write_initial_conditions(
    case_dir: Path,
    bcs: dict[str, float],
) -> list[Path]:
    """Write the field files U, k, omega, p_rgh, alpha.water and nut to 0.orig/."""
    out: list[Path] = []
    out.append(
        _write_template(
            case_dir / "0.orig" / "U",
            "0.orig/U.j2",
            Umean=bcs["U_inlet"],
            mUmean=bcs["mU_inlet"],
        )
    )
    out.append(
        _write_template(
            case_dir / "0.orig" / "k",
            "0.orig/k.j2",
            k_inlet=bcs["k_inlet"],
        )
    )
    out.append(
        _write_template(
            case_dir / "0.orig" / "omega",
            "0.orig/omega.j2",
            omega_inlet=bcs["omega_inlet"],
        )
    )
    for name in ("p_rgh", "alpha.water", "nut"):
        out.append(
            _write_template(
                case_dir / "0.orig" / name,
                f"0.orig/{name}.j2",
            )
        )
    return out


def _write_constant_dicts(case_dir: Path, spec: CaseSpec) -> list[Path]:
    """Write 4 files to constant/."""
    out: list[Path] = []
    out.append(
        _write_template(
            case_dir / "constant" / "transportProperties",
            "constant/transportProperties.j2",
            rho_water=spec.rho_water,
            nu_water=spec.nu_water,
            rho_air=spec.rho_air,
            nu_air=spec.nu_air,
        )
    )
    out.append(
        _write_template(
            case_dir / "constant" / "g",
            "constant/g.j2",
            g_magnitude=spec.g,
        )
    )
    out.append(
        _write_template(
            case_dir / "constant" / "hRef",
            "constant/hRef.j2",
        )
    )
    out.append(
        _write_template(
            case_dir / "constant" / "turbulenceProperties",
            "constant/turbulenceProperties.j2",
        )
    )
    return out


def _write_run_scripts(case_dir: Path, wave_damping: bool, parallel: bool) -> list[Path]:
    """Render the three run scripts (chmod 0o755): Allmesh (mesh stage),
    Allreconstruct (serial global copy of an accepted parallel mesh) and
    Allsolve (solve stage).

    Split so the mesh-coverage gate (shipcfd.mesh_gate) runs after Allmesh —
    run_case invokes Allmesh, gates on layer coverage, optionally re-meshes
    once, then invokes Allreconstruct and Allsolve only if the gate passes.
    Acceptance therefore never depends on the serial reconstructParMesh; its
    outcome is recorded for Allsolve, which checks it before reconstructPar.
    One core uses serial utilities; MPI and reconstruction are used only for
    multiple cores.
    Refinement is snappy-native, so no topoSet/refineMesh
    loop in the MESH stage. When ``wave_damping`` is on, Allsolve runs
    ``topoSet`` (parallel) before setFields to build the waveDampingZone
    cellZone that fvOptions references.
    """
    out: list[Path] = []
    for name in ("Allmesh", "Allreconstruct", "Allsolve"):
        p = _write_template(case_dir / name, f"{name}.j2", wave_damping=wave_damping, parallel=parallel)
        p.chmod(ALLRUN_FILE_MODE)
        out.append(p)
    return out


def _write_template(path: Path, template_name: str, **vars: Any) -> Path:
    """Render one template and write it to ``path``."""
    content = JINJA_ENV.get_template(template_name).render(**vars)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path
