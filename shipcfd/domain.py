# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Compute model-scale domain bounds, near-isotropic background grid,
free-surface refinement boxes, snappy refinement levels, and the
snappyHexMesh locator for a single CFD case.

Invoked once per case after :mod:`shipcfd.hydrostatics`. Takes scalar
hull dimensions plus the highest Fn in the user's sweep, returns a
fully-populated :class:`DomainConfig`. Pure: no I/O.

Coordinate frame: OpenFOAM case-frame, model scale — bow at
``+L_pp/2``, stern at ``-L_pp/2``, port side ``y <= 0`` (symmetry
plane at ``y = 0``), WL at ``z = 0``, keel at ``z = -T``. This matches
the output of :func:`shipcfd.stl_io.ingest_stl`.

Domain bounds follow ITTC 7.5-03-02-03 ratios.

Refinement architecture.
    Refinement is performed by **snappyHexMesh natively**, in 3-D:
    ``refinementSurfaces`` for the hull and two ``refinementRegions``
    (``searchableBox``) straddling the free surface. Both boxes are 3-D,
    so snappy refines through the interface vertically as well as
    horizontally. Cells that are refined in x and y only stay tall at the
    interface, which smears it and lets air be drawn under the hull.

    Background is **near-isotropic**: a single blockMesh hex with
    base cell ``h0 = h0_ratio * L_pp`` in all three directions, so
    snappy's octree refinement stays isotropic at the interface
    (an anisotropic background would reintroduce tall interface
    cells).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

# ---------------------- ITTC ratios ---------------------------------

ITTC_INLET_RATIO = 1.5      # added to +L_pp/2 → x_inlet = +2·L_pp
ITTC_SIDE_RATIO = 2.0       # |y_side| floor = 2·L_pp (Fn-aware beyond it)
ITTC_BOTTOM_RATIO = 1.5     # z_bottom = -(T + 1.5·L_pp)
ITTC_TOP_RATIO = 1.0        # z_top = +1·L_pp
# The outlet has no fixed ratio: it sits one Kelvin-scaled beach downstream of
# the aft edge of the FS-outer box (see "Far-field wave damping").

# ---------------------- Free-surface band ---------------------------

FS_BAND_AMP_FACTOR = 2.0    # 2·amplitude
FS_BAND_T_FLOOR = 0.1       # 0.1·T floor (low-Fn case)
FS_BAND_LAMBDA_CAP = 0.20   # 0.20·lambda_K cap

# ---------------------- Free-surface refinement boxes ---------------
# x/y extents as fractions of L_pp (case-frame); z extents as multiples
# of the FS band half-height. All boxes are clipped to the ITTC domain
# bounds and to y_max = 0 (never refine across the midPlane symmetry).
#
# fsInner: the high-level 3-D box straddling z=0. fsOuter: a coarser
#          transition box so the fine interface cells step down to the
#          background gradually.
FS_INNER_X_FWD_RATIO = 1.5      # +1.5·L_pp ahead of midship (bow wave)
FS_INNER_X_AFT_RATIO = -2.0     # -2.0·L_pp behind midship (transom/wake)
FS_INNER_Y_RATIO = -1.0         # outboard to -1.0·L_pp
FS_INNER_Z_MARGIN = 1.15        # box z half-height = 1.15 · fs_band_half

FS_OUTER_X_FWD_RATIO = 2.0
FS_OUTER_X_AFT_RATIO = -3.0
FS_OUTER_Y_RATIO = -1.5
FS_OUTER_Z_MULT = 3.0           # outer z half-height = 3 · inner z half-height

# ---------------------- Parametric FS auto-level (batch-invariant) --
# When a preset sets ``fs_auto_level=True`` the free-surface inner-box
# refinement level AND the FS-box z half-heights are DERIVED per case from
# the Kelvin wavelength λ_K = 2π·U²/g (U = U_max, the same U as the rest of
# the case), so the free surface is resolved to a fixed cells-per-wavelength
# target for ANY hull and ANY Fn with no manual retuning. Mirrors the y+
# auto-level activation pattern (yplus_target_level → hull_level_max
# derived); see _fs_inner_level_for_resolution and _hull_level_for_yplus.
#
# The inner level targets FS_CELLS_PER_WAVELENGTH cells across λ_K; the
# z-band is a fraction of λ_K centered on the still waterline (z=0), so the
# interface is resolved by ~2·FS_BAND_INNER_LAMBDA·CPW cells across the fine
# band (0.15·40·2 ≈ 12, above the ITTC ~10-cell minimum).
FS_CELLS_PER_WAVELENGTH = 40
FS_BAND_INNER_LAMBDA = 0.15     # inner fine band z ∈ [-0.15λ,+0.15λ] → ~12 cells
FS_BAND_OUTER_LAMBDA = 0.35     # outer transition band, one level coarser

# ---------------------- Waterline collar (hull interface) ----------
# An extra refinement box hugging the hull footprint at the waterline, to
# resolve the air-water interface WHERE IT MEETS THE HULL (Gray-Stephens
# et al., JOMAE 2021) — the far field stays on the coarse self-damping FS
# band. Enabled only for presets with MeshPreset.wl_collar=True. All fractions
# are of L_pp; the symmetry overlap is an absolute model-scale length (m).
WL_COLLAR_LEVEL_BUMP = 2        # collar level = fs_inner_level + this (clip ≤ hull max - 1)
WL_COLLAR_Z_DOWN_CELLS = 2      # z_lo drop = this·h_fs_inner + wave term (below WL)
WL_COLLAR_Z_DOWN_WAVE_FRAC = 0.40  # + this·U²/2g below WL, to cover the wave trough at any hull and Fn
WL_COLLAR_Z_UP_WAVE_FRAC = 0.6  # z_hi = this·U²/2g above WL
WL_COLLAR_X_FWD_FRAC = 0.07     # extend +this·L_pp forward of the bow end
WL_COLLAR_X_AFT_FRAC = 0.10     # extend +this·L_pp aft of the stern end
WL_COLLAR_Y_MARGIN_FRAC = 0.04  # hull-side edge at B/2 + this·L_pp (outboard)
WL_COLLAR_Y_SYMMETRY_OVERLAP = 0.05  # y_max: +this m PAST y=0 (deliberate overlap)

# ---------------------- Grid-convergence study (frozen mesh) -------
# ITTC 7.5-03-01-01 / GCI grid study: three systematically refined grids with
# the cell-size ratio r=√2. The fine-fs-coarse mesh (h0_ratio 0.0311127) is the
# MIDDLE grid; freeze_levels builds the coarse (0.0311127·√2 = 0.0440) and fine
# (0.0311127/√2 = 0.0220) grids by scaling ONLY the background cell size h0.
# fs_auto_level and yplus_target_level derive refinement LEVELS from h0, so
# scaling h0 alone could change a level and destroy the uniform ratio the GCI
# needs. In a study every level and every refinement box is therefore held at the
# values of the middle grid; h0 (hence the blockMesh counts and every snappy cell
# size, including the relativeSizes prism stack) is the only variable.
#
# The levels are held by evaluating the ordinary derivations at the preset's own
# h0 (``h0_lvl = preset.h0_ratio · L_pp``) instead of the overridden one. They are
# then the hull's own levels, and the middle grid is the ordinary mesh of ANY hull.
#
# GRID_STUDY_REFERENCE_H0_RATIO anchors the h0-dependent GEOMETRY (the collar's
# z_lo term), so that all three grids refine the same regions. It must equal
# PRESET_MAP['fine-fs-coarse'].h0_ratio; the assertion after PRESET_MAP checks it.
GRID_STUDY_REFERENCE_H0_RATIO = 0.0311127  # == fine-fs-coarse h0_ratio (guarded)

# Reference levels for the tests, not configuration: the levels that fine-fs-coarse
# gives for the KCS model at Fn 0.26. compute_domain never reads them. Every hull
# derives its own levels at run time from preset.h0_ratio * L_pp.
GRID_STUDY_KCS_HULL_LEVEL_MAX = 5      # KCS resolved hull_level_max
GRID_STUDY_KCS_FS_INNER_LEVEL = 2      # KCS resolved fs_inner_level
GRID_STUDY_KCS_FS_OUTER_LEVEL = 1      # KCS resolved fs_outer_level
GRID_STUDY_KCS_WL_COLLAR_LEVEL = 4     # KCS resolved wl_collar_level

# ---------------------- Far-field wave damping (beach + sides) -----
# Every wave-relevant boundary reflects (inlet fixedValue, outlet pins
# velocity, sides/bottom are symmetry planes), so the only defence against
# domain basin resonance is mesh coarsening that numerically dissipates
# outgoing waves before they reach a boundary. ESI v2412 has no
# `verticalDamping` fvOption (Foundation-only), so a mesh-based ramp is the
# portable route. Two ramps do this, both sized in Kelvin wavelengths so that
# they follow the speed:
#
#   Aft beach: starts at the fsOuter aft edge (-3·L_pp, where the wave is
#       still resolved) and runs to the outlet. Length =
#       BEACH_LENGTH_WAVELENGTHS · λ_K, so x_outlet = -3·L_pp - 3·λ_K.
#   Side ramp: starts at the fsOuter side edge (-1.5·L_pp) and runs
#       outboard, width SIDE_COARSEN_WAVELENGTHS · λ_K, damping the
#       transverse basin modes.
#
# Both coarsen geometrically from the background cell h0 at a gentle
# per-cell ratio (1.1) — no abrupt size jump for waves to reflect off.
# All values are dimensionless or derived from λ_K / L_pp.
BEACH_LENGTH_WAVELENGTHS = 3.0           # aft beach length in λ_K
SIDE_COARSEN_WAVELENGTHS = 2.0           # side ramp width in λ_K
BEACH_EXPANSION_RATIO_PER_CELL = 1.1     # gentle geometric growth (aft)
SIDE_EXPANSION_RATIO_PER_CELL = 1.1      # gentle geometric growth (side)
BEACH_FS_GAP_TOL = 1e-6         # slack so junction == fsOuter aft edge passes

# Hull/transition cell allowance for the cell-count estimator. snappy
# surface refinement plus the level-to-level transition buffers add a
# modest fraction on top of the background + FS-region cells. Calibrated
# against actual checkMesh cell counts.
HULL_TRANSITION_ALLOWANCE = 0.05

# ---------------------- snappyHexMesh locator ----------------------

# Snappy locator placement: fractions of DOMAIN BOUNDS, not hull
# bounds. Places the keypoint in the outer coarse-mesh region, outside
# both FS refinement boxes — verified at runtime by
# _validate_locator_outside_refinement.
LOCATOR_X_RATIO_OUTLET = 0.25   # 0.25 · x_outlet  → ≈ -L_pp (deep in wake)
LOCATOR_Y_RATIO_SIDE = 0.6      # 0.6  · y_side    → -1.2·L_pp (outboard)
LOCATOR_Z_RATIO_BOTTOM = 0.45   # 0.45 · z_bottom  → deep, well below FS boxes

# ---------------------- Physical constant --------------------------

G = 9.81

# ---------------------- Boundary-layer sizing ----------------------
# The wall-adjacent first-layer thickness is COMPUTED per case from a
# target y+ (see _first_layer_thickness), never frozen. TARGET_YPLUS is
# a physics target (log-layer centre), valid for any ship/scale; the
# resulting dimensional thickness scales with (U, L_pp, nu). The
# remaining knobs are dimensionless and scale-invariant by construction.
TARGET_YPLUS = 60.0                          # cell-centre y+ target
LAYER_EXPANSION_RATIO = 1.2                  # wall-normal growth ratio
# snappy's `minThickness` is the minimum TOTAL stack thickness
# (layerParameters.H), NOT a fraction of the first layer. MIN_STACK_FRAC is a
# fraction of the requested total stack: snappy may compress the stack to at most
# this fraction, below which it drops layers instead of thinning the wall cell
# further. This bounds the thinning of the wall cell to 1/MIN_STACK_FRAC.
MIN_STACK_FRAC = 0.5                         # minThickness = frac · total stack
# Medial-axis layer settings, as in the DTCHullMoving tutorial. The coverage of the
# layers is controlled by the relaxed mesh-quality block below: strict quality
# metrics reject the prisms during layer addition.
LAYER_MAX_THICKNESS_TO_MEDIAL_RATIO = 0.3
LAYER_N_BUFFER_CELLS_NO_EXTRUDE = 0

# Relaxed mesh-quality metrics — applied by snappy ONLY during layer
# addition (meshQualityControls "relaxed" block). Looser than the strict values,
# so that prism layers hold on real ship hulls. Dimensionless, scale-invariant.
# The strict (non-relaxed) metrics are unchanged.
RELAXED_MIN_TWIST = 0.02  # strict 0.05
RELAXED_MIN_DETERMINANT = 0.0001  # strict 0.001
RELAXED_MIN_VOL_RATIO = 0.001  # strict 0.01

# ---------------------- Relative-layer settings (non-absolute presets) ---
# The standard presets (coarse/medium/medium-fine/fine) use snappy's
# RELATIVE layer scheme (relativeSizes true): layers are sized as a
# fraction of the local surface cell, so there is no fine-layer-to-coarse-
# volume mismatch that collapses absolute layers. y+ is targeted NOT by an
# absolute first-layer thickness (that path is the wf-* presets)
# but by sizing the near-wall SURFACE CELL via the hull refinement level
# (_hull_level_for_yplus): the relative layers then sit on top of that cell.
#
# RELATIVE_TARGET_YPLUS is the in-band target (log-layer, wall-function regime),
# inside the gate band [30,300]. A lower target asks for a higher hull level and a
# much larger mesh. All values dimensionless.
RELATIVE_TARGET_YPLUS = 120.0                # in-band y+ target (surface-level sizing)
LAYER_FINAL_THICKNESS_FRAC = 0.5             # finalLayerThickness (relative)
LAYER_MIN_THICKNESS_FRAC_REL = 0.25          # minThickness (relative)
LAYER_N_SMOOTH_SURFACE_NORMALS = 3           # warp prevention during shrink
LAYER_N_SMOOTH_NORMALS = 10                  # warp prevention during shrink
LAYER_N_SMOOTH_THICKNESS = 10                # thickness smoothing
LAYER_N_BUFFER_CELLS_NO_EXTRUDE_REL = 1      # graceful termination at thin transom
LAYER_N_LAYER_ITER = 50                      # baseline layer-add iterations
LAYER_N_RELAXED_ITER = 20                    # iter after which relaxed quality engages
# How far the y+-driven hull level may rise above the preset's geometry
# value (caps cell-count growth; never goes below the preset value).
HULL_LEVEL_YPLUS_MAX_BUMP = 2


# ---------------------- Dataclasses --------------------------------


@dataclass(frozen=True)
class BoxBounds:
    """Axis-aligned box. All members in metres, case-frame, model scale."""

    x_min: float
    x_max: float
    y_min: float
    y_max: float
    z_min: float
    z_max: float


@dataclass(frozen=True)
class CoarseningGrading:
    """One axis's two-segment grading: a geometric coarsening ramp at the
    outer boundary plus a uniform core toward the interior. Used for both
    the aft beach (x-grading) and the side ramp (y-grading).

    Segments are listed in blockMesh edge order, which runs from the OUTER
    boundary inward (x: vertex 0 at ``x_outlet``, edge 0->1 is outlet->inlet;
    y: edge 1->2 is ``y_side``->midPlane), so the coarsening ramp is the
    FIRST segment. Each member maps to one entry of a blockMesh multi-grading
    triplet ``(length_fraction cell_fraction expansion)``; ``expansion`` is
    ``last_cell / first_cell`` along the local (outer->inner) direction.

    ``coarsen_expansion = 1 / E < 1`` (``E = ratio**(n_coarsen-1)``) makes
    the cell **largest at the outer boundary**, shrinking to the background
    cell ``h0`` at the junction with the uniform core (``core_expansion =
    1.0``). So resolution never increases toward the boundary.
    """

    coarsen_length_frac: float
    coarsen_cell_frac: float
    coarsen_expansion: float       # = 1 / E  (cell largest at outer boundary)
    core_length_frac: float
    core_cell_frac: float
    core_expansion: float          # = 1.0 (uniform core)
    n_coarsen_cells: int
    n_core_cells: int
    junction_coord: float          # case-frame coord of the ramp/core junction


@dataclass(frozen=True)
class MeshPreset:
    """Internal knobs resolved from preset name.

    Refinement is snappy-native. ``hull_level_min``/``hull_level_max``
    set ``refinementSurfaces hull level (min max)``; ``fs_inner_level``
    and ``fs_outer_level`` set the two FS ``refinementRegions`` levels;
    ``h0_ratio`` sets the near-isotropic background base cell
    (``h0 = h0_ratio · L_pp``).
    """

    h0_ratio: float
    hull_level_min: int
    hull_level_max: int
    fs_inner_level: int
    fs_outer_level: int
    boundary_layers: int
    # When True, use the absolute layer scheme (relativeSizes false): the
    # wall-adjacent first-layer thickness is computed per case from
    # :data:`TARGET_YPLUS` in :func:`compute_domain` (requires nu_water).
    # When False, keep the relative scheme (finalLayerThickness). No
    # frozen thickness lives on the preset.
    absolute_layers: bool = False
    # When True (relative scheme only), hull_level_max is driven from
    # RELATIVE_TARGET_YPLUS so the near-wall cell sizes y+ into band (see
    # _hull_level_for_yplus). The coarse and medium presets keep their fixed
    # geometry level.
    yplus_target_level: bool = False
    # When True, fs_inner_level and the FS-box z half-heights are DERIVED
    # per case from the Kelvin wavelength (fs_inner_level via
    # _fs_inner_level_for_resolution → ~FS_CELLS_PER_WAVELENGTH cells/λ_K,
    # fs_outer_level = inner-1, z-band = ±FS_BAND_{INNER,OUTER}_LAMBDA·λ_K).
    # Parallel to yplus_target_level: it makes the stored fs_inner_level/
    # fs_outer_level fields advisory. An explicit fs_cpw_override takes
    # precedence over the derived level.
    fs_auto_level: bool = False
    # Per-preset override for the absolute-scheme first-layer y+ target. Only
    # consulted on the absolute_layers branch. None -> the module-level
    # TARGET_YPLUS.
    target_yplus: float | None = None
    # When True, add the waterline collar refinement box (searchableBox hugging
    # the hull footprint at the WL, level fs_inner+WL_COLLAR_LEVEL_BUMP) — see
    # the "Waterline collar" constants.
    wl_collar: bool = False
    # Resolution targets of the two derived levels. `fs_cells_per_wavelength`
    # feeds _fs_inner_level_for_resolution (FS cells across λ_K);
    # `relative_target_yplus` feeds _hull_level_for_yplus (near-wall surface-cell
    # y+ target). At a fixed h0 a finer target gives a higher refinement level.
    fs_cells_per_wavelength: int = FS_CELLS_PER_WAVELENGTH
    relative_target_yplus: float = RELATIVE_TARGET_YPLUS


# Preset table (snappy-native refinement). The interface offers 'fine-fs-coarse'
# as Fine and 'extra-fine' as Extra fine.
PRESET_MAP: dict[str, MeshPreset] = {
    "coarse": MeshPreset(
        h0_ratio=0.100, hull_level_min=1, hull_level_max=2,
        fs_inner_level=2, fs_outer_level=1, boundary_layers=3,
    ),
    # 'coarse' and 'medium' check a geometry at low cost. Their near-wall surface
    # cell is too large for a wall function at model scale, so they are not used
    # to compute a resistance.
    "medium": MeshPreset(
        h0_ratio=0.070, hull_level_min=2, hull_level_max=2,
        fs_inner_level=3, fs_outer_level=1, boundary_layers=3,
    ),
    "medium-fine": MeshPreset(
        h0_ratio=0.055, hull_level_min=2, hull_level_max=3,
        fs_inner_level=3, fs_outer_level=2, boundary_layers=4,
    ),
    "fine": MeshPreset(
        h0_ratio=0.044, hull_level_min=2, hull_level_max=3,
        fs_inner_level=4, fs_outer_level=2, boundary_layers=5,
        yplus_target_level=True,
    ),
    # 'fine-fs-coarse': the levels at the free surface and the hull are derived for
    # each case from the targets below (fs_auto_level, yplus_target_level); the
    # stored levels are the starting values. The layers are sized relative to the
    # surface cell. The waterline collar refines the interface where it meets the
    # hull, and the far field stays on the coarser, self-damping band. The targets
    # are rules, so they apply to any hull and speed.
    "fine-fs-coarse": MeshPreset(
        h0_ratio=0.0311127, hull_level_min=2, hull_level_max=3,
        fs_inner_level=2, fs_outer_level=1, boundary_layers=5,
        yplus_target_level=True,
        fs_auto_level=True,
        wl_collar=True,
        fs_cells_per_wavelength=64,
        relative_target_yplus=56.0,
    ),
    # A finer mesh. Both the hull and the wave targets are finer here; a finer
    # background alone would be counteracted by the derived levels.
    "extra-fine": MeshPreset(
        h0_ratio=0.0311127 / (2 ** 0.5), hull_level_min=2, hull_level_max=4,
        fs_inner_level=2, fs_outer_level=1, boundary_layers=5,
        yplus_target_level=True, fs_auto_level=True, wl_collar=True,
        fs_cells_per_wavelength=128, relative_target_yplus=39.0,
    ),
    # --- Layers of absolute thickness: the first-layer thickness is computed
    # per case from TARGET_YPLUS (see compute_domain / _first_layer_thickness).
    # Adjacent region levels differ by at most 1.
    "wf-A": MeshPreset(
        h0_ratio=0.057, hull_level_min=2, hull_level_max=2,
        fs_inner_level=3, fs_outer_level=2, boundary_layers=3,
        absolute_layers=True,
    ),
    "wf-B": MeshPreset(
        h0_ratio=0.045, hull_level_min=2, hull_level_max=3,
        fs_inner_level=3, fs_outer_level=2, boundary_layers=3,
        absolute_layers=True,
    ),
    "wf-C": MeshPreset(
        h0_ratio=0.065, hull_level_min=2, hull_level_max=3,
        fs_inner_level=4, fs_outer_level=3, boundary_layers=3,
        absolute_layers=True,
    ),
}

# The grid study's geometry anchor must equal the background of its middle grid
# (see GRID_STUDY_REFERENCE_H0_RATIO).
assert GRID_STUDY_REFERENCE_H0_RATIO == PRESET_MAP["fine-fs-coarse"].h0_ratio, (
    f"GRID_STUDY_REFERENCE_H0_RATIO ({GRID_STUDY_REFERENCE_H0_RATIO}) must equal "
    f"fine-fs-coarse h0_ratio ({PRESET_MAP['fine-fs-coarse'].h0_ratio}); the "
    f"grid-study anchor must follow the preset."
)

MeshPresetName = Literal[
    "coarse", "medium", "medium-fine", "fine", "fine-fs-coarse", "extra-fine",
    "wf-A", "wf-B", "wf-C"
]


@dataclass
class DomainConfig:
    """Output of :func:`compute_domain`.

    All linear quantities in metres, in case-frame, at model scale.
    """

    # ITTC bounds
    x_inlet: float
    x_outlet: float
    y_side: float
    y_symmetry: float        # == 0.0; recorded for template use
    z_bottom: float
    z_top: float
    # FS band (sizes the FS refinement boxes' z-extent)
    fs_band_lower: float
    fs_band_upper: float
    fs_band_half_height: float
    kelvin_wavelength: float
    wave_amplitude_estimate: float
    U_max: float
    # near-isotropic background blockMesh (single hex)
    h0: float
    nx: int
    ny: int
    nz: int
    # snappy-native refinement (preset-resolved)
    hull_level_min: int
    hull_level_max: int
    fs_inner_level: int
    fs_outer_level: int
    boundary_layers: int
    first_layer_thickness: float | None   # absolute (m); None → relative scheme
    min_layer_thickness: float | None     # absolute (m); None → relative scheme
    yplus_estimate: float                 # estimated cell-centre y+ on the hull
    # FS refinement boxes (case-frame, clipped to domain and y_max=0)
    fs_inner_box: BoxBounds
    fs_outer_box: BoxBounds
    # Waterline collar refinement box (case-frame). None unless the preset sets
    # wl_collar=True. Intentionally overlaps y=0 (not clipped to the midPlane)
    # so it fully covers hull cells straddling the symmetry plane.
    wl_collar_box: BoxBounds | None
    wl_collar_level: int | None
    # far-field wave-damping ramps: aft beach (x) and side coarsening (y)
    beach: CoarseningGrading
    side: CoarseningGrading
    # snappy locator
    location_in_mesh: tuple[float, float, float]
    # diagnostics
    notes: list[str] = field(default_factory=list)


# ---------------------- Public API ---------------------------------


def compute_domain(
    L_pp_used: float,
    B_computed: float,
    T: float,
    Fn_max: float,
    mesh_preset: MeshPresetName,
    snappy_override: int | None = None,
    layers_override: int | None = None,
    fs_cpw_override: int | None = None,
    nu_water: float | None = None,
    g: float = G,
    h0_ratio_override: float | None = None,
    freeze_levels: bool = False,
) -> DomainConfig:
    """Compute domain bounds, background grid, FS refinement boxes,
    snappy levels, and locator for one CFD case.

    Parameters
    ----------
    L_pp_used
        Length between perpendiculars, model scale, metres.
    B_computed
        Full-ship waterline beam at model scale, metres. Recorded for
        traceability; not load-bearing in domain computation.
    T
        Design draft, model scale, metres.
    Fn_max
        Highest Froude number in the user's sweep. Drives the FS-box
        z-extent (mesh once at worst-case Fn).
    mesh_preset
        ``"coarse"`` | ``"medium"`` | ``"medium-fine"`` | ``"fine"``.
    snappy_override
        If not None, overrides the preset's ``hull_level_max``.
    layers_override
        If not None, overrides the preset's ``boundary_layers``.
    fs_cpw_override
        If not None, the FS inner-box level is derived so the Kelvin
        wavelength is resolved by this many cells
        (``fs_band_cells_per_wavelength``), overriding the preset's
        ``fs_inner_level``.
    nu_water
        Kinematic viscosity (m²/s), model scale. REQUIRED for
        absolute-layer presets (``wf-*``): the first-layer thickness is
        sized from it via :func:`_first_layer_thickness` at
        :data:`TARGET_YPLUS`. Unused (may be None) for the relative-layer
        presets. There is no default — passing None with an absolute-layer
        preset raises, rather than silently sizing against a wrong ν.
    g
        Gravity. Default :data:`G`.
    h0_ratio_override
        If not None, replaces the preset's ``h0_ratio`` verbatim for the
        background cell size ``h0``. For the GCI grid study (see the
        ``GRID_STUDY_*`` constants) — must be paired with ``freeze_levels`` so
        the derived refinement levels don't jump with h0. The config layer
        rejects an override without freeze.
    freeze_levels
        If True (grid study), the fs/y+/collar level derivations are evaluated at
        **this hull's production h0** (``preset.h0_ratio · L_pp``) rather than at
        the overridden h0, and the h0-dependent collar geometry is anchored to
        :data:`GRID_STUDY_REFERENCE_H0_RATIO` — so only the background grid
        (nx/ny/nz and every snappy cell size) varies with ``h0_ratio_override``,
        meshing identical geometry on all three grids. Because the levels come
        from the hull's own production resolution rather than from pinned
        constants, the middle grid equals the production mesh for any hull.

    Returns
    -------
    DomainConfig

    Raises
    ------
    ValueError
        For invalid ``mesh_preset``, non-positive inputs, or an
        absolute-layer preset called without ``nu_water``.
    """
    if mesh_preset not in PRESET_MAP:
        raise ValueError(
            f"mesh_preset must be one of {list(PRESET_MAP)}, got {mesh_preset!r}"
        )
    if L_pp_used <= 0 or T <= 0 or Fn_max <= 0 or g <= 0:
        raise ValueError(
            f"L_pp_used, T, Fn_max, g must be positive; got "
            f"L_pp_used={L_pp_used}, T={T}, Fn_max={Fn_max}, g={g}"
        )

    notes: list[str] = []
    preset = PRESET_MAP[mesh_preset]

    # Kelvin wavelength first — the far-field damping ramps (and hence the
    # outlet/side extents) are sized in λ_K, so the FS band must precede
    # the domain bounds.
    fs_half, lambda_K, amplitude, U_max = _compute_fs_band(
        L_pp_used, T, Fn_max, g
    )
    fs_lower = -fs_half
    fs_upper = +fs_half
    notes.append(
        f"FS band half-height={fs_half:.6f} m (amplitude={amplitude:.6f}, "
        f"2*amp={FS_BAND_AMP_FACTOR * amplitude:.6f}, "
        f"0.1*T={FS_BAND_T_FLOOR * T:.6f}, "
        f"0.20*lambda_K={FS_BAND_LAMBDA_CAP * lambda_K:.6f})"
    )

    beach_length = BEACH_LENGTH_WAVELENGTHS * lambda_K
    side_coarsen_width = SIDE_COARSEN_WAVELENGTHS * lambda_K

    # Background cell size h0 is resolved BEFORE the domain bounds because the
    # z-bounds snap to whole h0 cells (design waterline on a cell FACE — see
    # _compute_bounds). Grid study (freeze_levels): h0_ratio_override scales the
    # background cell only; h0_geom (production basis) drives every FROZEN
    # h0-dependent geometry term so all three grids mesh identical refinement.
    h0_ratio_used = (
        preset.h0_ratio if h0_ratio_override is None else h0_ratio_override
    )
    h0 = h0_ratio_used * L_pp_used
    h0_geom = (GRID_STUDY_REFERENCE_H0_RATIO * L_pp_used) if freeze_levels else h0
    # h0_lvl drives every h0-dependent LEVEL derivation (y+ hull level, fs_auto
    # level, fs cells-per-wavelength). Under a grid study it is the hull's own
    # PRODUCTION h0, so the ordinary derivations below reproduce the production
    # levels exactly and the scaled background cannot jump a level. Outside a
    # study it is h0, so the normal path is unchanged.
    h0_lvl = (preset.h0_ratio * L_pp_used) if freeze_levels else h0

    (
        x_inlet, x_outlet, y_side, z_bottom, z_top,
        beach_start_x, side_junction_y,
    ) = _compute_bounds(L_pp_used, T, beach_length, side_coarsen_width, h0)
    notes.append(
        f"Fn-aware bounds (λ_K={lambda_K:.4f}): x in [{x_outlet:.4f}, "
        f"{x_inlet:.4f}] (beach {BEACH_LENGTH_WAVELENGTHS}·λ_K from "
        f"{beach_start_x:.4f}), y in [{y_side:.4f}, 0] (side "
        f"{SIDE_COARSEN_WAVELENGTHS}·λ_K to {side_junction_y:.4f}), "
        f"z in [{z_bottom:.4f}, {z_top:.4f}]"
    )

    # Near-isotropic background with Fn-aware aft beach (x) + side ramp (y).
    beach = _build_coarsening(
        total_span=x_inlet - x_outlet,
        ramp_length=beach_length,
        n_core=max(round((x_inlet - beach_start_x) / h0), 1),
        h0=h0,
        ratio=BEACH_EXPANSION_RATIO_PER_CELL,
        junction_coord=beach_start_x,
    )
    side = _build_coarsening(
        total_span=0.0 - y_side,
        ramp_length=side_coarsen_width,
        n_core=max(round((0.0 - side_junction_y) / h0), 1),
        h0=h0,
        ratio=SIDE_EXPANSION_RATIO_PER_CELL,
        junction_coord=side_junction_y,
    )
    nx = beach.n_coarsen_cells + beach.n_core_cells
    ny = side.n_coarsen_cells + side.n_core_cells
    # z-bounds are snapped to whole h0 cells (see _compute_bounds), so
    # (z_top - z_bottom)/h0 is an exact integer (= n_below + n_above) and
    # dz == h0 exactly; the design waterline z=0 lands on a cell FACE.
    nz = round((z_top - z_bottom) / h0)
    notes.append(
        f"background h0={h0:.6f} m, nx={nx} (beach {beach.n_coarsen_cells}"
        f"+core {beach.n_core_cells}), ny={ny} (side {side.n_coarsen_cells}"
        f"+core {side.n_core_cells}), nz={nz}"
    )

    # The design waterline must sit on a background cell face, else setFields,
    # which fills cells by CELL CENTRE, initialises the tank at the wrong level.
    # The notes record the alignment.
    dz = (z_top - z_bottom) / nz
    align_ratio = (0.0 - z_bottom) / h0
    if abs(align_ratio - round(align_ratio)) > 1e-9:
        raise ValueError(
            f"Domain z-bounds not aligned to the background cell: the design "
            f"waterline z=0 must fall on a cell face, but (0 - z_bottom)/h0 = "
            f"{align_ratio!r} is non-integer (z_bottom={z_bottom!r}, h0={h0!r}). "
            f"setFields fills by cell centre, so an unaligned grid initialises "
            f"the free surface at the wrong level."
        )
    notes.append(
        f"waterline alignment: (0 - z_bottom)/h0 = {align_ratio:.6f} (integer "
        f"→ z=0 on cell face), dz = {dz:.6f} m == h0 = {h0:.6f} m"
    )

    # Resolve snappy levels (with overrides).
    hull_level_min = preset.hull_level_min
    boundary_layers = (
        preset.boundary_layers if layers_override is None else layers_override
    )

    if preset.absolute_layers:
        # Untouched absolute scheme (wf-* presets): y+ via an absolute
        # first-layer thickness, relativeSizes false.
        if nu_water is None:
            raise ValueError(
                f"mesh_preset {mesh_preset!r} uses the absolute layer scheme "
                f"and requires nu_water (m²/s) to size the first layer from "
                f"a target y+; got None"
            )
        hull_level_max = (
            preset.hull_level_max if snappy_override is None else snappy_override
        )
        target_yplus = (
            preset.target_yplus
            if preset.target_yplus is not None
            else TARGET_YPLUS
        )
        first_layer_thickness = _first_layer_thickness(
            U_max, L_pp_used, nu_water, target_yplus
        )
        # minThickness is a fraction of the REQUESTED TOTAL stack (geometric
        # series firstLayer·(r^n - 1)/(r - 1)), not of the first layer — see
        # MIN_STACK_FRAC. r == 1 degenerates to firstLayer·n.
        r = LAYER_EXPANSION_RATIO
        n = boundary_layers
        total_stack = (
            first_layer_thickness * n
            if abs(r - 1.0) < 1e-12
            else first_layer_thickness * (r**n - 1.0) / (r - 1.0)
        )
        min_layer_thickness = MIN_STACK_FRAC * total_stack
        yplus_estimate = _yplus_from_first_layer(
            U_max, L_pp_used, nu_water, first_layer_thickness
        )
        notes.append(
            f"absolute layers: firstLayerThickness={first_layer_thickness:.6e} m "
            f"(target y+={target_yplus}, nu={nu_water:.3e}, U_max={U_max:.4f}), "
            f"totalStack={total_stack:.6e} m (r={r}, n={n}), "
            f"minThickness={min_layer_thickness:.6e} m "
            f"({MIN_STACK_FRAC}·totalStack), "
            f"expansionRatio={LAYER_EXPANSION_RATIO}, nSurfaceLayers={boundary_layers}"
        )
    else:
        # Relative scheme (standard presets): target y+ by sizing the
        # near-wall SURFACE CELL via the hull refinement level. The relative
        # layers sit on top of that cell, so no absolute first-layer height.
        first_layer_thickness = None
        min_layer_thickness = None
        if nu_water is None:
            raise ValueError(
                f"mesh_preset {mesh_preset!r} uses the relative layer scheme, "
                f"which targets y+ via the near-wall surface level and "
                f"requires nu_water (m²/s); got None"
            )
        if snappy_override is not None:
            hull_level_max = snappy_override
            level_src = "override"
        elif preset.yplus_target_level:
            wanted = _hull_level_for_yplus(
                U_max, L_pp_used, nu_water, preset.relative_target_yplus, h0_lvl,
                LAYER_FINAL_THICKNESS_FRAC, LAYER_EXPANSION_RATIO,
                boundary_layers,
            )
            # Never coarser than the preset's geometry level; cap the rise
            # so the y+ target can't blow up the cell count.
            hull_level_max = max(
                preset.hull_level_max,
                min(wanted, preset.hull_level_max + HULL_LEVEL_YPLUS_MAX_BUMP),
            )
            level_src = f"y+-driven, target={preset.relative_target_yplus}" + (
                " @ production h0 (grid study)" if freeze_levels else ""
            )
        else:
            # Dev presets: keep the fixed geometry level (no y+ targeting).
            hull_level_max = preset.hull_level_max
            level_src = "preset geometry"
        first_abs = _first_layer_abs_relative(
            h0, hull_level_max, boundary_layers
        )
        yplus_estimate = _yplus_from_first_layer(
            U_max, L_pp_used, nu_water, first_abs
        )
        notes.append(
            f"relative layers: hull_level_max={hull_level_max} ({level_src}, "
            f"est y+={yplus_estimate:.1f}), "
            f"finalLayerThickness={LAYER_FINAL_THICKNESS_FRAC}, "
            f"expansionRatio={LAYER_EXPANSION_RATIO}, "
            f"nSurfaceLayers={boundary_layers}"
        )

    # FS refinement level + z-band. Precedence: an explicit fs_cpw_override
    # wins; else the preset's parametric fs_auto_level derives both level and
    # z-band from λ_K; else the stored preset levels + fs_half z-band.
    fs_auto = False
    if fs_cpw_override is not None:
        fs_inner_level = _fs_level_from_cpw(fs_cpw_override, h0_lvl, lambda_K)
        fs_outer_level = preset.fs_outer_level
        notes.append(
            f"fs_inner_level={fs_inner_level} from "
            f"fs_band_cells_per_wavelength={fs_cpw_override} "
            f"(lambda_K={lambda_K:.6f}, h0={h0:.6f})"
        )
    elif preset.fs_auto_level:
        fs_auto = True
        fs_inner_level = _fs_inner_level_for_resolution(
            U_max, h0_lvl, hull_level_max, preset.fs_cells_per_wavelength
        )
        fs_outer_level = max(0, fs_inner_level - 1)
        achieved_cell = h0 / (2 ** fs_inner_level)
        notes.append(
            f"fs_auto_level: fs_inner_level={fs_inner_level} "
            f"(target {preset.fs_cells_per_wavelength} cells/lambda_K, achieved "
            f"{lambda_K / achieved_cell:.1f}; U_max={U_max:.4f}, "
            f"lambda_K={lambda_K:.6f}, h0={h0:.6f}, clip<=hull "
            f"{hull_level_max}), fs_outer_level={fs_outer_level}, "
            f"z-band inner=±{FS_BAND_INNER_LAMBDA * lambda_K:.4f} m "
            f"(±{FS_BAND_INNER_LAMBDA}·lambda_K), outer="
            f"±{FS_BAND_OUTER_LAMBDA * lambda_K:.4f} m "
            f"(±{FS_BAND_OUTER_LAMBDA}·lambda_K)"
        )
    else:
        fs_inner_level = preset.fs_inner_level
        fs_outer_level = preset.fs_outer_level
    notes.append(
        f"preset='{mesh_preset}': hull_level=({hull_level_min} "
        f"{hull_level_max})"
        + (" (max override)" if snappy_override is not None else "")
        + f", fs_inner_level={fs_inner_level}, "
        f"fs_outer_level={fs_outer_level}, "
        f"boundary_layers={boundary_layers}"
        + (" (override)" if layers_override is not None else "")
    )

    # In the auto path the FS-box z half-heights are wavelength fractions
    # (±FS_BAND_{INNER,OUTER}_LAMBDA·λ_K) centered on z=0; otherwise the
    # fs_half·z_margin band is used.
    inner_z_half = FS_BAND_INNER_LAMBDA * lambda_K if fs_auto else None
    outer_z_half = FS_BAND_OUTER_LAMBDA * lambda_K if fs_auto else None
    fs_inner_box = _fs_box(
        L_pp_used, fs_half,
        FS_INNER_X_AFT_RATIO, FS_INNER_X_FWD_RATIO, FS_INNER_Y_RATIO,
        FS_INNER_Z_MARGIN,
        x_outlet, x_inlet, y_side, z_bottom, z_top,
        z_half_override=inner_z_half,
    )
    fs_outer_box = _fs_box(
        L_pp_used, fs_half,
        FS_OUTER_X_AFT_RATIO, FS_OUTER_X_FWD_RATIO, FS_OUTER_Y_RATIO,
        FS_INNER_Z_MARGIN * FS_OUTER_Z_MULT,
        x_outlet, x_inlet, y_side, z_bottom, z_top,
        z_half_override=outer_z_half,
    )
    notes.append(
        f"fs_inner_box z=[{fs_inner_box.z_min:.4f}, {fs_inner_box.z_max:.4f}], "
        f"fs_outer_box z=[{fs_outer_box.z_min:.4f}, {fs_outer_box.z_max:.4f}]"
    )

    # Waterline collar: refine the interface where it meets the hull only
    # (preset opt-in). Uses the RESOLVED fs_inner_level and hull_level_max.
    # The z_lo term is h0-dependent (h_fs_inner = h0/2^fs_inner_level); under a
    # grid study it uses h0_geom (production basis) so the box is frozen — all
    # three grids get the identical collar. h0_geom == h0 when not freezing, so
    # the normal path is unchanged.
    if preset.wl_collar:
        wl_collar_box, wl_collar_level = _wl_collar(
            L_pp_used, B_computed, U_max, h0_geom, fs_inner_level, hull_level_max, g
        )
        notes.append(
            f"waterline collar: level={wl_collar_level} (fs_inner "
            f"{fs_inner_level}+{WL_COLLAR_LEVEL_BUMP}, clip<=hull-1 {hull_level_max - 1}), "
            f"x=[{wl_collar_box.x_min:.4f}, {wl_collar_box.x_max:.4f}], "
            f"y=[{wl_collar_box.y_min:.4f}, {wl_collar_box.y_max:.4f}], "
            f"z=[{wl_collar_box.z_min:.4f}, {wl_collar_box.z_max:.4f}]"
        )
    else:
        wl_collar_box = None
        wl_collar_level = None

    if freeze_levels:
        # GCI grid-study diagnostic: h0 is the sole variable; every level and
        # box is frozen. The EFFECTIVE refinement ratio is measured post-mesh
        # from (N_fine/N_coarse)^(1/3) — nx/ny/nz are rounded from h0, so they
        # do NOT scale exactly by √2. Surface the cell-count-relevant numbers.
        notes.append(
            f"GRID STUDY (freeze_levels): h0_used={h0:.6f} m "
            f"(h0_ratio={h0_ratio_used:.7f}, geometry anchored to "
            f"h0_ratio={GRID_STUDY_REFERENCE_H0_RATIO}, levels derived at this "
            f"hull's production h0={h0_lvl:.6f}); frozen levels "
            f"hull=({hull_level_min} {hull_level_max}), fs_inner={fs_inner_level}, "
            f"fs_outer={fs_outer_level}, collar={wl_collar_level}; "
            f"background nx={nx}, ny={ny}, nz={nz}"
        )

    _validate_beach_inside_fs_gap(beach.junction_coord, fs_outer_box)
    notes.append(
        f"aft beach: {BEACH_LENGTH_WAVELENGTHS}·λ_K={beach_length:.4f} m, "
        f"{beach.n_coarsen_cells} cells, per-cell ratio "
        f"{BEACH_EXPANSION_RATIO_PER_CELL}, junction x={beach.junction_coord:.4f} "
        f"(fsOuter aft edge x={fs_outer_box.x_min:.4f})"
    )
    notes.append(
        f"side ramp: {SIDE_COARSEN_WAVELENGTHS}·λ_K={side_coarsen_width:.4f} m, "
        f"{side.n_coarsen_cells} cells, per-cell ratio "
        f"{SIDE_EXPANSION_RATIO_PER_CELL}, junction y={side.junction_coord:.4f} "
        f"(fsOuter side edge y={fs_outer_box.y_min:.4f})"
    )

    locator = _compute_locator(x_outlet, y_side, z_bottom)
    _validate_locator_outside_refinement(locator, [fs_inner_box, fs_outer_box])
    notes.append(f"location_in_mesh={locator}")

    return DomainConfig(
        x_inlet=x_inlet,
        x_outlet=x_outlet,
        y_side=y_side,
        y_symmetry=0.0,
        z_bottom=z_bottom,
        z_top=z_top,
        fs_band_lower=fs_lower,
        fs_band_upper=fs_upper,
        fs_band_half_height=fs_half,
        kelvin_wavelength=lambda_K,
        wave_amplitude_estimate=amplitude,
        U_max=U_max,
        h0=h0,
        nx=nx,
        ny=ny,
        nz=nz,
        hull_level_min=hull_level_min,
        hull_level_max=hull_level_max,
        fs_inner_level=fs_inner_level,
        fs_outer_level=fs_outer_level,
        boundary_layers=boundary_layers,
        first_layer_thickness=first_layer_thickness,
        min_layer_thickness=min_layer_thickness,
        yplus_estimate=yplus_estimate,
        fs_inner_box=fs_inner_box,
        fs_outer_box=fs_outer_box,
        wl_collar_box=wl_collar_box,
        wl_collar_level=wl_collar_level,
        beach=beach,
        side=side,
        location_in_mesh=locator,
        notes=notes,
    )


def estimate_cell_count(domain: DomainConfig) -> dict[str, float]:
    """Predict the post-snappy total cell count from the domain config.

    Pure arithmetic model (no snappy run): each refinement region is
    filled with isotropic cells of size ``h0 / 2**level``; the FS-outer
    box excludes the FS-inner volume it contains; a flat
    :data:`HULL_TRANSITION_ALLOWANCE` covers hull surface refinement and
    level-transition buffers.

    Returns a breakdown dict with keys ``background``, ``fs_inner``,
    ``fs_outer``, ``hull_allowance``, ``total``.
    """
    background = float(domain.nx * domain.ny * domain.nz)

    def _box_volume(b: BoxBounds) -> float:
        return (
            (b.x_max - b.x_min)
            * (b.y_max - b.y_min)
            * (b.z_max - b.z_min)
        )

    v_inner = _box_volume(domain.fs_inner_box)
    v_outer = _box_volume(domain.fs_outer_box)

    inner_cell = domain.h0 / (2 ** domain.fs_inner_level)
    outer_cell = domain.h0 / (2 ** domain.fs_outer_level)

    fs_inner = v_inner / inner_cell ** 3
    fs_outer = max(v_outer - v_inner, 0.0) / outer_cell ** 3

    core = background + fs_inner + fs_outer
    hull_allowance = HULL_TRANSITION_ALLOWANCE * core
    total = core + hull_allowance
    return {
        "background": background,
        "fs_inner": fs_inner,
        "fs_outer": fs_outer,
        "hull_allowance": hull_allowance,
        "total": total,
    }


# ---------------------- Private helpers ----------------------------


def _compute_bounds(
    L_pp: float, T: float, beach_length: float, side_coarsen_width: float,
    h0: float,
) -> tuple[float, float, float, float, float, float, float]:
    """Return Fn-aware domain bounds plus the two damping-ramp junctions.

    Returns ``(x_inlet, x_outlet, y_side, z_bottom, z_top, beach_start_x,
    side_junction_y)``, all metres, case-frame, model scale.

    - ``x_inlet = +2·L_pp`` (ITTC, unchanged).
    - The aft **beach** starts at the fsOuter aft edge
      ``beach_start_x = FS_OUTER_X_AFT_RATIO·L_pp`` (= -3·L_pp) and runs to
      ``x_outlet = beach_start_x - beach_length`` — so the outlet sits one
      Kelvin-scaled beach downstream of the resolved region.
    - The **side** ramp ends at ``y_side``, floored at the ITTC
      ``-2·L_pp`` for blockage safety and pushed further out only when a
      long ``side_coarsen_width`` requires it. The ramp itself is always
      exactly ``side_coarsen_width`` wide, ending at
      ``side_junction_y = y_side + side_coarsen_width``; when the floor
      binds the extra space becomes uniform core.
    - z bounds take the ITTC bottom/top clearances as MINIMA, then snap
      OUTWARD to a whole number of background cells ``h0`` so the design
      waterline ``z = 0`` lands on a cell FACE (see below).
    """
    x_inlet = +0.5 * L_pp + ITTC_INLET_RATIO * L_pp        # +2·L_pp
    beach_start_x = FS_OUTER_X_AFT_RATIO * L_pp            # -3·L_pp
    x_outlet = beach_start_x - beach_length
    fs_outer_y_edge = FS_OUTER_Y_RATIO * L_pp             # -1.5·L_pp
    y_side = min(-ITTC_SIDE_RATIO * L_pp, fs_outer_y_edge - side_coarsen_width)
    side_junction_y = y_side + side_coarsen_width
    # z-bounds: the ITTC clearances are MINIMA; snap OUTWARD to whole h0 cells
    # so the design waterline z=0 sits on a cell FACE, not mid-cell. setFields
    # fills cells by CELL CENTRE, so a grid unaligned to z=0 initialises the
    # tank at the wrong level (the straddling cell fills/empties wholesale).
    # snappy refinement BISECTS cells, so a face at level 0 remains a face at
    # every refinement level — this single alignment makes setFields exact for
    # every hull, every Fn, and every preset, and also makes the inlet's
    # fixedValue profile exact, removing the mass drift. math.ceil (never
    # round): the physical clearance must never decrease below the ITTC minima.
    z_bottom_req = ITTC_BOTTOM_RATIO * L_pp + T   # |z_bottom| lower bound
    z_top_req = ITTC_TOP_RATIO * L_pp             # z_top lower bound
    n_below = math.ceil(z_bottom_req / h0)
    n_above = math.ceil(z_top_req / h0)
    z_bottom = -n_below * h0
    z_top = +n_above * h0
    return (
        x_inlet, x_outlet, y_side, z_bottom, z_top,
        beach_start_x, side_junction_y,
    )


def _geometric_cell_count(length: float, first_cell: float, ratio: float) -> int:
    """Number of cells to span ``length`` starting at ``first_cell`` and
    growing geometrically by ``ratio`` per cell.

    From the geometric-series sum ``first·(ratio^n - 1)/(ratio - 1) =
    length``: ``n = ceil( log(1 + length·(ratio-1)/first) / log(ratio) )``.
    Falls back to uniform spacing when ``ratio <= 1``. Always ≥ 1.
    """
    if length <= 0 or first_cell <= 0:
        return 1
    if ratio <= 1.0:
        return max(round(length / first_cell), 1)
    n = math.log1p(length * (ratio - 1.0) / first_cell) / math.log(ratio)
    return max(math.ceil(n), 1)


def _build_coarsening(
    total_span: float,
    ramp_length: float,
    n_core: int,
    h0: float,
    ratio: float,
    junction_coord: float,
) -> CoarseningGrading:
    """Build a two-segment :class:`CoarseningGrading` (ramp + uniform core).

    The ramp spans ``ramp_length`` with ``n`` cells starting at ``h0`` and
    growing by ``ratio`` per cell; total expansion ``E = ratio**(n-1)``.
    blockMesh lists the ramp first (outer boundary), so its multi-grading
    expansion is ``1/E`` (coarsest cell at the boundary). ``total_span`` is
    the full block edge length so the length fractions sum to 1.
    """
    n_ramp = _geometric_cell_count(ramp_length, h0, ratio)
    E = ratio ** (n_ramp - 1)
    n_total = n_core + n_ramp
    core_length = total_span - ramp_length
    return CoarseningGrading(
        coarsen_length_frac=ramp_length / total_span,
        coarsen_cell_frac=n_ramp / n_total,
        coarsen_expansion=1.0 / E,
        core_length_frac=core_length / total_span,
        core_cell_frac=n_core / n_total,
        core_expansion=1.0,
        n_coarsen_cells=n_ramp,
        n_core_cells=n_core,
        junction_coord=junction_coord,
    )


def _first_layer_thickness(
    U: float, L_pp: float, nu: float, yplus_target: float
) -> float:
    """Wall-adjacent first-layer CELL HEIGHT for a target cell-centre y+.

    Pipeline: ``Re = U·L_pp/ν`` → ITTC-57 ``C_f = 0.075/(log10(Re)-2)²``
    → ``u_τ = U·√(C_f/2)`` → cell-centre wall distance
    ``y_centre = y⁺·ν/u_τ``. snappy's ``firstLayerThickness`` is the cell
    HEIGHT and OpenFOAM evaluates y+ at the cell centre (height/2), so the
    height is ``2·y_centre``. Density cancels in ``u_τ`` so ρ is not needed. Returns metres,
    model scale. All inputs SI.
    """
    Re = U * L_pp / nu
    Cf = 0.075 / (math.log10(Re) - 2.0) ** 2
    u_tau = U * math.sqrt(Cf / 2.0)
    y_centre = yplus_target * nu / u_tau
    return 2.0 * y_centre


def _yplus_from_first_layer(
    U: float, L_pp: float, nu: float, first_layer_abs: float
) -> float:
    """Estimated cell-centre y+ implied by an absolute first-layer cell HEIGHT.

    Inverse of :func:`_first_layer_thickness`: the cell centre sits at
    ``height/2``; ``y+ = (height/2)·u_τ/ν`` with ``u_τ = U·√(C_f/2)`` from
    ITTC-57. Used to score both layer schemes against the gate band.
    Dimensionless. All inputs SI.
    """
    Re = U * L_pp / nu
    Cf = 0.075 / (math.log10(Re) - 2.0) ** 2
    u_tau = U * math.sqrt(Cf / 2.0)
    return 0.5 * first_layer_abs * u_tau / nu


def _first_layer_abs_relative(h0: float, level: int, n_layers: int) -> float:
    """Absolute wall-adjacent first-layer thickness for the RELATIVE scheme.

    ``finalLayerThickness`` is the outermost layer relative to the surface
    cell ``surfcell = h0 / 2^level``; with growth ratio ``er`` the first
    (wall) layer is ``final_frac · surfcell / er^(n-1)``. Metres, model
    scale.
    """
    surfcell = h0 / (2 ** level)
    return (
        LAYER_FINAL_THICKNESS_FRAC * surfcell
        / (LAYER_EXPANSION_RATIO ** (n_layers - 1))
    )


def estimate_hull_yplus(
    domain: DomainConfig, L_pp: float, nu: float, n_surface_layers: int
) -> float:
    """Estimated cell-centre hull y+ for a given layer count, reusing the
    domain's near-wall cell sizing (built at ``domain.U_max``).

    For the absolute scheme the first-layer thickness is fixed, so the layer
    count is irrelevant; for the relative scheme it sets the first-layer
    thickness. Used by the mesh-gate retry to re-score y+ after dropping
    ``nSurfaceLayers``.
    """
    if domain.first_layer_thickness is not None:
        first_abs = domain.first_layer_thickness
    else:
        first_abs = _first_layer_abs_relative(
            domain.h0, domain.hull_level_max, n_surface_layers
        )
    return _yplus_from_first_layer(domain.U_max, L_pp, nu, first_abs)


def _hull_level_for_yplus(
    U: float,
    L_pp: float,
    nu: float,
    target_yplus: float,
    h0: float,
    final_frac: float,
    expansion_ratio: float,
    n_layers: int,
) -> int:
    """Hull surface refinement level whose near-wall RELATIVE first layer
    lands the cell-centre y+ near ``target_yplus``.

    With ``relativeSizes true`` the first-layer absolute thickness is
    ``final_frac · surfcell / er^(n-1)`` where ``surfcell = h0 / 2^level``.
    Setting ``y+ = (first/2)·u_τ/ν = target`` and solving:
        ``surfcell_target = target·ν / (u_τ · final_frac/(2·er^(n-1)))``,
        ``level = round( log2(h0 / surfcell_target) )``.
    Returns the rounded level (≥ 0); the caller clamps to the preset's
    geometry floor and a cell-count cap.
    """
    Re = U * L_pp / nu
    Cf = 0.075 / (math.log10(Re) - 2.0) ** 2
    u_tau = U * math.sqrt(Cf / 2.0)
    k = final_frac / (2.0 * expansion_ratio ** (n_layers - 1))
    surfcell_target = target_yplus * nu / (u_tau * k)
    return max(0, round(math.log2(h0 / surfcell_target)))


def _compute_fs_band(
    L_pp: float, T: float, Fn_max: float, g: float
) -> tuple[float, float, float, float]:
    """Return (band_half_height, lambda_K, amplitude, U_max)."""
    U_max = Fn_max * math.sqrt(g * L_pp)
    amplitude = 0.5 * Fn_max**2 * L_pp / math.pi
    lambda_K = 2.0 * math.pi * U_max**2 / g
    raw = max(FS_BAND_AMP_FACTOR * amplitude, FS_BAND_T_FLOOR * T)
    half = min(raw, FS_BAND_LAMBDA_CAP * lambda_K)
    return half, lambda_K, amplitude, U_max


def _fs_inner_level_for_resolution(
    u_inlet: float,
    h0: float,
    hull_level_max: int,
    cells_per_wavelength: int = FS_CELLS_PER_WAVELENGTH,
) -> int:
    """FS inner-box snappy level resolving λ_K to ~``cells_per_wavelength``.

    Derived per case from the Kelvin wavelength ``λ_K = 2π·u_inlet²/g``
    (``u_inlet`` = the case ``U_max``): the target FS cell is
    ``λ_K / cells_per_wavelength`` and the level is
    ``round(log2(h0 / target_cell))`` (round-half-up). Clipped to
    ``[1, hull_level_max]`` so the free surface is never refined finer than
    the hull surface, nor below one level. Batch-invariant: correct for any
    hull/Fn with no manual retuning. Mirrors the y+ auto-level
    (:func:`_hull_level_for_yplus`) as the FS-side derived rule.

    ``cells_per_wavelength`` is the per-preset target (defaulting to the
    module constant :data:`FS_CELLS_PER_WAVELENGTH`); the caller passes
    ``preset.fs_cells_per_wavelength`` so a preset can raise it without a
    global change. Parameters are SI (m/s, m); returns a dimensionless level.
    """
    lam = 2.0 * math.pi * u_inlet**2 / G
    target_cell = lam / cells_per_wavelength
    level = math.floor(math.log2(h0 / target_cell) + 0.5)   # round half up
    return max(1, min(level, hull_level_max))


def _fs_level_from_cpw(cpw: int, h0: float, lambda_K: float) -> int:
    """Map a desired free-surface cells-per-wavelength to a snappy
    refinement level: cell = lambda_K / cpw; level = log2(h0 / cell).
    Clamped to [0, 6].
    """
    if cpw <= 0:
        raise ValueError(f"fs_band_cells_per_wavelength must be > 0, got {cpw}")
    target_cell = lambda_K / cpw
    level = round(math.log2(h0 / target_cell)) if target_cell > 0 else 0
    return max(0, min(6, level))


def _fs_box(
    L_pp: float,
    fs_half: float,
    x_aft_ratio: float,
    x_fwd_ratio: float,
    y_ratio: float,
    z_margin: float,
    x_outlet: float,
    x_inlet: float,
    y_side: float,
    z_bottom: float,
    z_top: float,
    z_half_override: float | None = None,
) -> BoxBounds:
    """Build an FS refinement box from L_pp-fraction x/y extents and a
    z half-height. Clipped to the ITTC domain bounds and to ``y_max = 0``
    (never refine across the midPlane).

    The z half-height is ``z_margin · fs_half`` unless
    ``z_half_override`` is given (parametric auto path), in which case the
    box spans ``[-z_half_override, +z_half_override]`` — a wavelength
    fraction centered on the still waterline. Both are centered on z=0.
    """
    z_half = z_half_override if z_half_override is not None else z_margin * fs_half
    x_min = max(x_aft_ratio * L_pp, x_outlet)
    x_max = min(x_fwd_ratio * L_pp, x_inlet)
    y_min = max(y_ratio * L_pp, y_side)
    y_max = 0.0
    z_min = max(-z_half, z_bottom)
    z_max = min(+z_half, z_top)
    return BoxBounds(x_min, x_max, y_min, y_max, z_min, z_max)


def _wl_collar(
    L_pp: float,
    B: float,
    U_max: float,
    h0: float,
    fs_inner_level: int,
    hull_level_max: int,
    g: float,
) -> tuple[BoxBounds, int]:
    """Waterline collar refinement box + level (case-frame, model scale, m).

    Refines the air-water interface WHERE IT MEETS THE HULL (Gray-Stephens
    et al., JOMAE 2021): a box hugging the hull footprint at the still
    waterline. The far field keeps the coarse self-damping FS band.

    - ``level`` = ``fs_inner_level + WL_COLLAR_LEVEL_BUMP`` clipped to
      ``hull_level_max - 1`` (and floored at 1) — kept strictly below the
      hull surface refinement so the layer phase does not invert collar
      cells (see the inline note on the ``level`` assignment).
    - z (about z=0, the design WL): down to
      ``-(WL_COLLAR_Z_DOWN_CELLS·h_fs_inner + WL_COLLAR_Z_DOWN_WAVE_FRAC·U²/2g)``
      and up to ``+WL_COLLAR_Z_UP_WAVE_FRAC·U²/2g``. ``h_fs_inner = h0/2^fs_inner_level``
      is the FS inner-band cell; ``U²/2g`` is the Fn-parametric wave scale.
    - x: the hull footprint ``[-L_pp/2, +L_pp/2]`` (case frame: bow at +L_pp/2,
      stern at -L_pp/2) extended ``WL_COLLAR_X_FWD_FRAC·L_pp`` forward of the bow
      and ``WL_COLLAR_X_AFT_FRAC·L_pp`` aft of the stern.
    - y: from ``+WL_COLLAR_Y_SYMMETRY_OVERLAP`` (deliberately past the y=0
      midPlane, to cover cells straddling it) outboard to
      ``-(B/2 + WL_COLLAR_Y_MARGIN_FRAC·L_pp)`` on the kept (port, y<=0) side.

    All inputs SI; returns metres, model scale.
    """
    # Cap the collar ONE level below the hull surface, not AT it. When the
    # collar equals hull_level_max the snappy layer phase — which shrinks the
    # volume mesh away from the wall — propagates that displacement across the
    # collar region's refinement transition and can invert cells at its
    # outboard-top corner. With hull_level_max == 1 the floor of 1 equals the
    # hull level; the presets with a collar resolve hull_level_max >= 3.
    level = max(1, min(fs_inner_level + WL_COLLAR_LEVEL_BUMP, hull_level_max - 1))
    h_fs_inner = h0 / (2**fs_inner_level)
    wave = U_max**2 / (2.0 * g)
    z_min = -(WL_COLLAR_Z_DOWN_CELLS * h_fs_inner + WL_COLLAR_Z_DOWN_WAVE_FRAC * wave)
    z_max = WL_COLLAR_Z_UP_WAVE_FRAC * wave
    x_max = L_pp / 2.0 + WL_COLLAR_X_FWD_FRAC * L_pp    # forward of the bow (+x)
    x_min = -L_pp / 2.0 - WL_COLLAR_X_AFT_FRAC * L_pp   # aft of the stern (-x)
    y_max = WL_COLLAR_Y_SYMMETRY_OVERLAP               # past the midPlane
    y_min = -(B / 2.0 + WL_COLLAR_Y_MARGIN_FRAC * L_pp)  # outboard (port)
    return BoxBounds(x_min, x_max, y_min, y_max, z_min, z_max), level


def _validate_beach_inside_fs_gap(
    beach_start_x: float, fs_outer_box: BoxBounds
) -> None:
    """Guard: the aft beach must lie entirely in the FS-refinement-free gap
    ``[x_outlet, fsOuter.x_min]``.

    If the beach/core junction extends forward past ``fsOuter``'s aft edge
    (``fs_outer_box.x_min``), snappy would subdivide the coarsened beach
    cells to ``fs_outer_level`` and defeat the beach. By construction the
    junction sits **exactly** on the fsOuter aft edge — both equal
    ``FS_OUTER_X_AFT_RATIO·L_pp`` (= -3·L_pp): the beach starts where the FS
    box ends, with neither overlap nor gap. :data:`BEACH_FS_GAP_TOL` absorbs
    the floating-point equality at that coincidence.
    """
    if beach_start_x > fs_outer_box.x_min + BEACH_FS_GAP_TOL:
        raise ValueError(
            f"aft beach junction x={beach_start_x:.4f} extends forward "
            f"past fsOuter aft edge x={fs_outer_box.x_min:.4f}; snappy would "
            f"re-refine the beach. Reduce BEACH_LENGTH_WAVELENGTHS' reach or "
            f"truncate fsOuter's aft x-extent."
        )


def _compute_locator(
    x_outlet: float,
    y_side: float,
    z_bottom: float,
) -> tuple[float, float, float]:
    """Place snappy keypoint in the outer coarse-mesh region of the
    domain (deep in the wake, far outboard, well below the FS boxes).
    """
    return (
        LOCATOR_X_RATIO_OUTLET * x_outlet,
        LOCATOR_Y_RATIO_SIDE * y_side,
        LOCATOR_Z_RATIO_BOTTOM * z_bottom,
    )


def _validate_locator_outside_refinement(
    locator: tuple[float, float, float],
    boxes: list[BoxBounds],
) -> None:
    """Sanity check: locator must be outside every FS refinement box.

    A point is INSIDE a box iff all three coords are within range. If
    the locator lands inside any FS box, snappy's flood-fill may
    misidentify the fluid region. Raises :class:`ValueError` with the
    offending box bounds.
    """
    x, y, z = locator
    for i, box in enumerate(boxes, start=1):
        x_in = box.x_min <= x <= box.x_max
        y_in = box.y_min <= y <= box.y_max
        z_in = box.z_min <= z <= box.z_max
        if x_in and y_in and z_in:
            raise ValueError(
                f"snappy locator {locator} is INSIDE FS refinement box {i} "
                f"(x=[{box.x_min:.4f}, {box.x_max:.4f}], "
                f"y=[{box.y_min:.4f}, {box.y_max:.4f}], "
                f"z=[{box.z_min:.4f}, {box.z_max:.4f}])."
            )
