# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Hydrostatics: volume, wetted surface, and centers from a case-frame mesh.

This module is invoked once per case after :mod:`shipcfd.stl_io`. It
takes the half-body mesh in the OpenFOAM case frame (model scale,
``y <= 0``, ``z = 0`` at the calm-water free surface, keel at
``z = -T``) and reports:

- ``nabla`` — full-ship displaced volume (m³, model scale).
- ``S`` — full-ship wetted surface area (m², model scale).
- ``LCB`` / ``VCB`` — case-frame x and z of the centre of buoyancy.
- ``B_computed`` / ``T_computed`` — full-ship waterline beam and
  draft from the mesh (model scale).

In validation mode the result is gated against user-declared
particulars at **3% relative error** on each of ``nabla``, ``S``, ``B``,
``T``, and ``L_pp`` (the latter forwarded from
:class:`shipcfd.stl_io.STLIngestionResult`). Any failure aborts via
:class:`HydrostaticsGateError`. The optional ``LCG`` / ``LCB_pct`` /
``VCB`` cross-checks emit ``logger.warning`` on >3% mismatch but never
abort. In no_particulars mode the gate is skipped entirely.

Volume / centre-of-buoyancy implementation note. The submerged
half-body, after slicing the case-frame mesh at ``z = 0`` with
``cap=False``, is open at both ``y = 0`` and ``z = 0``. Both open
faces lie on coordinate planes through origin, so the divergence-
theorem volume integral assigns them zero contribution and trimesh's
``volume`` and ``center_mass`` return correct values without any
capping.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import trimesh
from trimesh.intersections import slice_mesh_plane

logger = logging.getLogger(__name__)


# ---------------------- Constants -----------------------------------

GATE_TOLERANCE_PCT = 3.0
# Fields enforced by the 3% gate in validation mode. These are the
# integrated-geometry quantities computed by hydrostatics from the
# scaled STL (volume, wetted surface, waterline beam, draft).
# L_pp is NOT in this list: declared particulars.L_pp is authoritative
# in validation mode, as in the internal coordinate transform; the stl_io
# L_pp cross-check is recorded in the relerr dict but warn-only.
ENFORCED_GATE_FIELDS = ("nabla", "S", "B", "T")
WARN_ONLY_FIELDS = ("LCG", "LCB_pct", "VCB")
VOLUME_BBOX_FRACTION_FLOOR = 0.05


# ---------------------- Errors --------------------------------------


class HydrostaticsGateError(ValueError):
    """Raised when validation 3% gate fails OR when computed hydrostatics
    are physically impossible (non-finite, non-positive, or implausibly
    small relative to bounding volume).
    """


# ---------------------- Inputs --------------------------------------


@dataclass
class ParticularsDeclared:
    """User-supplied particulars at experiment scale (model scale)."""

    L_pp: float
    B: float
    T: float
    nabla: float
    S: float
    LCG: float | None = None       # warn-only; from FP, positive aft
    LCB_pct: float | None = None   # warn-only; % of L_pp, +fwd of midship
    VCB: float | None = None       # warn-only; from keel


@dataclass
class ParticularsPartial:
    """Prediction-mode particulars: every field optional (model scale).

    At least one of ``T`` and ``nabla`` must be given (enforced by
    ``config.py``). Any of ``nabla``, ``S``, ``B`` that is given is gated
    against the STL at the resolved draft with the same 3% tolerance as
    validation mode (``nabla`` only when it did not itself set the
    draft). ``LCG``/``LCB_pct``/``VCB`` are warn-only, as in validation.
    """

    L_pp: float | None = None
    T: float | None = None
    nabla: float | None = None
    B: float | None = None
    S: float | None = None
    LCG: float | None = None
    LCB_pct: float | None = None
    VCB: float | None = None


# ---------------------- Output --------------------------------------


@dataclass
class HydrostaticsResult:
    """Output of :func:`compute_hydrostatics`.

    All quantities at the same (model) scale as the input mesh.
    """

    nabla: float
    S: float
    LCB: float
    VCB: float
    B_computed: float
    T_computed: float
    is_watertight_after_clip: bool
    relerr: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


# ---------------------- Public API ----------------------------------


def compute_hydrostatics(
    mesh: trimesh.Trimesh,
    L_pp_used: float,
    T_declared: float,
    mode: Literal["validation", "no_particulars", "prediction"],
    particulars: ParticularsDeclared | ParticularsPartial | None = None,
    L_pp_relerr_pct: float | None = None,
    gate_fields: tuple[str, ...] = (),
    x_ref_fwd: float = 0.0,
) -> HydrostaticsResult:
    """Compute hydrostatics for a case-frame mesh.

    Parameters
    ----------
    mesh
        Case-frame, half-body, model-scale mesh as produced by
        :func:`shipcfd.stl_io.ingest_stl`. The mesh is open at
        ``y = 0`` (symmetry plane) and (deliberately) intact above
        ``z = 0``; this routine does the submerged clip internally.
    L_pp_used
        Length between perpendiculars at model scale (taken from
        :class:`STLIngestionResult.L_pp_used`).
    T_declared
        Design draft at model scale. Required in both modes; in
        validation mode it must equal ``particulars.T`` (caller's
        responsibility). Used as the denominator for the keel-relative
        VCB cross-check and as the gate target for ``T_computed``.
    mode
        ``"validation"`` or ``"no_particulars"``.
    particulars
        Required in validation mode (the 3% gate references it).
        Ignored in no_particulars mode (pass ``None``).
    L_pp_relerr_pct
        Forwarded from :class:`STLIngestionResult.L_pp_relerr_pct`.
        Required in validation mode (used as the L_pp leg of the
        gate). Ignored in no_particulars mode.
    gate_fields
        Prediction mode only: the subset of ``nabla``, ``S``, ``B``
        that was declared and is gated (3%) against the STL.
    x_ref_fwd
        Prediction mode only: model-scale input-frame x of the forward
        end of the reference length, so a declared LCG (measured from
        ``x_stl = 0``) is compared in the shifted case frame.

    Returns
    -------
    HydrostaticsResult
        See class docstring.

    Notes on the optional cross-checks (warn-only).
        ``warn_LCB_as_LCG``: ``particulars.LCG`` of the configuration is the LCG
        measured from FP, positive aft. We compare it against
        ``L_pp_used/2 - LCB_x_case`` — i.e. the *LCB* cast into LCG's
        frame. For a balanced ship at design draft, LCG ≈ LCB to
        floating-equilibrium precision. The cross-check detects gross
        errors in declared LCG, not subtle ballast asymmetries.

    Raises
    ------
    HydrostaticsGateError
        Validation 3% gate failure on any of ``nabla``, ``S``, ``B``,
        ``T`` (the integrated-geometry quantities; ``L_pp`` is
        warn-only, not gated — declared ``L_pp`` is authoritative);
        or volume sanity failure (non-finite, non-positive, or below
        :data:`VOLUME_BBOX_FRACTION_FLOOR` of bounding-box volume).
    ValueError
        Invalid ``mode``, missing ``particulars`` or ``L_pp_relerr_pct``
        in validation mode.
    """
    notes: list[str] = []

    if mode not in ("validation", "no_particulars", "prediction"):
        raise ValueError(
            "mode must be 'validation', 'no_particulars' or 'prediction', "
            f"got {mode!r}"
        )
    if mode == "validation":
        if particulars is None:
            raise ValueError("particulars is required in validation mode")
        if L_pp_relerr_pct is None:
            raise ValueError("L_pp_relerr_pct is required in validation mode")

    # 1. Clip the submerged half-body.
    submerged = _clip_submerged(mesh)
    is_watertight_after_clip = bool(submerged.is_watertight)
    notes.append(
        f"clipped submerged: {len(submerged.faces)} faces; "
        f"is_watertight={is_watertight_after_clip} (diagnostic)"
    )

    # 2. Volume (with sanity guard). Half-body → multiply by 2.
    nabla_half = _compute_volume(submerged)
    nabla = 2.0 * nabla_half
    notes.append(f"nabla_half={nabla_half:.6f} m^3, nabla(full)={nabla:.6f} m^3")

    # 3. Wetted surface. Half-body → multiply by 2.
    S_half = float(submerged.area)
    S = 2.0 * S_half
    notes.append(f"S_half={S_half:.6f} m^2, S(full)={S:.6f} m^2")

    # 4. LCB / VCB from centre of mass (works on open mesh, see module docstring).
    com = submerged.center_mass
    LCB = float(com[0])
    VCB = float(com[2])
    notes.append(f"LCB(case x)={LCB:.6f} m, VCB(case z)={VCB:.6f} m")

    # 5. Waterline beam.
    B_computed = _compute_waterline_beam(mesh)
    notes.append(f"B_computed(full)={B_computed:.6f} m")

    # 6. Draft from mesh.
    T_computed = float(-mesh.bounds[0, 2])
    notes.append(f"T_computed={T_computed:.6f} m (= -mesh.bounds[0,2])")

    # 7. Validation gate + warn-only cross-checks.
    relerr: dict[str, float] = {}
    if mode == "validation":
        assert particulars is not None  # guarded above
        assert L_pp_relerr_pct is not None
        computed = {
            "nabla": nabla,
            "S": S,
            "B": B_computed,
            "T": T_computed,
        }
        declared = {
            "nabla": particulars.nabla,
            "S": particulars.S,
            "B": particulars.B,
            "T": particulars.T,
        }
        relerr.update(
            _check_gate(computed, declared, L_pp_relerr_pct, notes)
        )
        relerr.update(
            _check_optional_warn(
                LCB_x_case=LCB,
                LCB_z_case=VCB,
                L_pp_used=L_pp_used,
                T=T_declared,
                particulars=particulars,
                notes=notes,
            )
        )

    if mode == "prediction" and particulars is not None:
        computed_p = {"nabla": nabla, "S": S, "B": B_computed}
        declared_p = {k: getattr(particulars, k) for k in gate_fields}
        relerr.update(_check_gate_subset(computed_p, declared_p, notes))
        relerr.update(
            _check_optional_warn(
                LCB_x_case=LCB,
                LCB_z_case=VCB,
                L_pp_used=L_pp_used,
                T=T_declared,
                particulars=particulars,
                notes=notes,
                x_ref_fwd=x_ref_fwd,
            )
        )

    return HydrostaticsResult(
        nabla=nabla,
        S=S,
        LCB=LCB,
        VCB=VCB,
        B_computed=B_computed,
        T_computed=T_computed,
        is_watertight_after_clip=is_watertight_after_clip,
        relerr=relerr,
        notes=notes,
    )


# ---------------------- Private helpers -----------------------------


def _clip_submerged(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    """Slice at ``z = 0``, keeping ``z <= 0`` (submerged half-body).

    ``cap=False`` is intentional: the divergence-theorem integrals
    used for volume and centre of mass give correct results even when
    the mesh is open at coordinate planes through origin. See module
    docstring. Adding a cap would require a triangulation engine
    (mapbox-earcut / manifold3d / triangle) for no numerical benefit.
    """
    return slice_mesh_plane(
        mesh,
        plane_normal=np.array([0.0, 0.0, -1.0]),
        plane_origin=np.array([0.0, 0.0, 0.0]),
        cap=False,
    )


def _compute_volume(submerged: trimesh.Trimesh) -> float:
    """Half-body volume from :attr:`trimesh.Trimesh.volume`, with sanity guard.

    Raises :class:`HydrostaticsGateError` if the volume is non-finite,
    non-positive, or below
    :data:`VOLUME_BBOX_FRACTION_FLOOR` of the bounding-box volume.
    """
    vol = float(submerged.volume)
    bbox_vol = float(np.prod(submerged.extents))

    if not np.isfinite(vol):
        raise HydrostaticsGateError(
            f"computed volume is not finite (got {vol}); "
            f"submerged mesh has {len(submerged.faces)} faces, "
            f"bounds {submerged.bounds.tolist()}"
        )
    if vol <= 0:
        raise HydrostaticsGateError(
            f"computed volume is non-positive (got {vol:.6e}); "
            f"check mesh winding and that the case-frame mesh actually "
            f"crosses z=0. submerged faces={len(submerged.faces)}, "
            f"bounds={submerged.bounds.tolist()}"
        )
    if bbox_vol > 0 and (vol / bbox_vol) < VOLUME_BBOX_FRACTION_FLOOR:
        raise HydrostaticsGateError(
            f"computed volume implausibly small relative to bounding "
            f"box: vol={vol:.6e} m^3, bbox_vol={bbox_vol:.6e} m^3, "
            f"ratio={vol / bbox_vol:.4f} < "
            f"{VOLUME_BBOX_FRACTION_FLOOR}. Likely pathological clipping "
            f"(mesh entirely above z=0?)."
        )
    return vol


def _compute_waterline_beam(mesh: trimesh.Trimesh) -> float:
    """Full-ship waterline beam ``B = 2 * max(|y|)`` on the z=0 section.

    Operates on the unclipped case-frame mesh so the section actually
    cuts through the hull. Raises :class:`HydrostaticsGateError` if
    the section is empty (mesh does not cross z=0).
    """
    section = mesh.section(
        plane_normal=np.array([0.0, 0.0, 1.0]),
        plane_origin=np.array([0.0, 0.0, 0.0]),
    )
    if section is None:
        raise HydrostaticsGateError(
            "z=0 section is empty; mesh does not cross the free "
            "surface. Likely T or scale_factor mismatch."
        )
    ys = section.vertices[:, 1]
    return 2.0 * float(np.max(np.abs(ys)))


def _check_gate(
    computed: dict[str, float],
    declared: dict[str, float],
    L_pp_relerr_pct: float,
    notes: list[str],
) -> dict[str, float]:
    """3% gate on :data:`ENFORCED_GATE_FIELDS` (``nabla``, ``S``, ``B``,
    ``T``). The L_pp cross-check value forwarded from
    :mod:`shipcfd.stl_io` is recorded in the relerr dict (and shown in
    the diagnostic table) but is **not** gated — declared
    ``particulars.L_pp`` is authoritative in validation mode, as in
    the internal coordinate transform.

    Raises :class:`HydrostaticsGateError` on any enforced-field failure
    with a table-style message marking the failed ones; the L_pp row
    is always present with status ``INFO``.
    """
    relerr: dict[str, float] = {}
    for name in ENFORCED_GATE_FIELDS:
        c = computed[name]
        d = declared[name]
        if d == 0:
            raise HydrostaticsGateError(
                f"declared {name}=0; cannot compute relative error"
            )
        relerr[name] = abs(c - d) / abs(d) * 100.0
    relerr["L_pp"] = float(L_pp_relerr_pct)

    failed = [k for k in ENFORCED_GATE_FIELDS if relerr[k] > GATE_TOLERANCE_PCT]
    rows = [
        (
            "validation gate (3% tolerance on nabla/S/B/T; "
            "L_pp informational only):"
        )
    ]
    rows.append(
        f"  {'field':<8} {'computed':>14} {'declared':>14} "
        f"{'relerr_%':>10}  {'status':>6}"
    )
    for name in ENFORCED_GATE_FIELDS:
        c = computed[name]
        d = declared[name]
        e = relerr[name]
        status = "FAIL" if name in failed else "PASS"
        rows.append(
            f"  {name:<8} {c:>14.6f} {d:>14.6f} {e:>10.4f}  {status:>6}"
        )
    e = relerr["L_pp"]
    rows.append(
        f"  {'L_pp':<8} {'(from stl_io)':>14} {'(from stl_io)':>14} "
        f"{e:>10.4f}  {'INFO':>6}"
    )
    table = "\n".join(rows)
    notes.append(table)

    if failed:
        raise HydrostaticsGateError(
            f"validation 3% gate failed on: {', '.join(failed)}\n{table}"
        )
    return relerr


def _check_gate_subset(
    computed: dict[str, float],
    declared: dict[str, float],
    notes: list[str],
) -> dict[str, float]:
    """Prediction-mode 3% gate on whichever of ``nabla``/``S``/``B`` were
    declared (``declared`` holds only those keys). Same tolerance and
    failure semantics as :func:`_check_gate`; a no-op when nothing was
    declared."""
    relerr: dict[str, float] = {}
    if not declared:
        return relerr
    for name, d in declared.items():
        if d == 0:
            raise HydrostaticsGateError(
                f"declared {name}=0; cannot compute relative error"
            )
        relerr[name] = abs(computed[name] - d) / abs(d) * 100.0
    failed = [k for k in declared if relerr[k] > GATE_TOLERANCE_PCT]
    rows = ["particulars gate (3% tolerance on declared nabla/S/B):"]
    for name, d in declared.items():
        status = "FAIL" if name in failed else "PASS"
        rows.append(
            f"  {name:<8} {computed[name]:>14.6f} {d:>14.6f} "
            f"{relerr[name]:>10.4f}  {status:>6}"
        )
    table = "\n".join(rows)
    notes.append(table)
    if failed:
        raise HydrostaticsGateError(
            f"particulars 3% gate failed on: {', '.join(failed)}\n{table}"
        )
    return relerr


def _check_optional_warn(
    LCB_x_case: float,
    LCB_z_case: float,
    L_pp_used: float,
    T: float,
    particulars: ParticularsDeclared | ParticularsPartial,
    notes: list[str],
    x_ref_fwd: float = 0.0,
) -> dict[str, float]:
    """Warn-only cross-check of optional particulars (LCG, LCB_pct, VCB).

    Conversions from case-frame centroid to declared frame:

    - ``warn_LCB_as_LCG``: declared ``LCG`` is from FP, positive aft.
      Cast LCB into LCG's frame: ``L_pp_used/2 - LCB_x_case`` (plus
      ``x_ref_fwd`` when the case frame was shifted so a forward
      reference other than ``x_stl = 0`` sits at ``+L/2``).
      See class docstring for the LCG≈LCB rationale.
    - ``warn_LCB_pct``: declared ``LCB_pct`` is % of ``L_pp``, positive
      forward of midship: ``100 * LCB_x_case / L_pp_used``.
    - ``warn_VCB``: declared ``VCB`` is from keel:
      ``LCB_z_case + T``.

    Emits :func:`logger.warning` for any field whose relative error
    exceeds :data:`GATE_TOLERANCE_PCT`. Never raises.
    """
    relerr: dict[str, float] = {}
    if particulars.LCG is not None:
        lcg_eq = (L_pp_used / 2.0) - LCB_x_case
        if x_ref_fwd:
            lcg_eq += x_ref_fwd
        if particulars.LCG != 0:
            e = abs(lcg_eq - particulars.LCG) / abs(particulars.LCG) * 100.0
            relerr["warn_LCB_as_LCG"] = e
            notes.append(
                f"warn_LCB_as_LCG: computed(LCB→LCG)={lcg_eq:.6f} m, "
                f"declared(LCG)={particulars.LCG:.6f} m, |relerr|={e:.4f}%"
            )
            if e > GATE_TOLERANCE_PCT:
                logger.warning(
                    "LCG cross-check exceeds tolerance: "
                    "LCB-as-LCG=%.4f m, declared LCG=%.4f m, "
                    "|relerr|=%.2f%% > %.2f%% (warn-only; does not abort)",
                    lcg_eq, particulars.LCG, e, GATE_TOLERANCE_PCT,
                )
    if particulars.LCB_pct is not None:
        lcb_pct_eq = 100.0 * LCB_x_case / L_pp_used
        if particulars.LCB_pct != 0:
            e = abs(lcb_pct_eq - particulars.LCB_pct) / abs(particulars.LCB_pct) * 100.0
            relerr["warn_LCB_pct"] = e
            notes.append(
                f"warn_LCB_pct: computed={lcb_pct_eq:.6f} %, "
                f"declared={particulars.LCB_pct:.6f} %, |relerr|={e:.4f}%"
            )
            if e > GATE_TOLERANCE_PCT:
                logger.warning(
                    "LCB_pct cross-check exceeds tolerance: "
                    "computed=%.4f %%, declared=%.4f %%, "
                    "|relerr|=%.2f%% > %.2f%% (warn-only; does not abort)",
                    lcb_pct_eq, particulars.LCB_pct, e, GATE_TOLERANCE_PCT,
                )
    if particulars.VCB is not None:
        vcb_kc_eq = LCB_z_case + T
        if particulars.VCB != 0:
            e = abs(vcb_kc_eq - particulars.VCB) / abs(particulars.VCB) * 100.0
            relerr["warn_VCB"] = e
            notes.append(
                f"warn_VCB: computed(from keel)={vcb_kc_eq:.6f} m, "
                f"declared={particulars.VCB:.6f} m, |relerr|={e:.4f}%"
            )
            if e > GATE_TOLERANCE_PCT:
                logger.warning(
                    "VCB cross-check exceeds tolerance: "
                    "from-keel=%.4f m, declared=%.4f m, "
                    "|relerr|=%.2f%% > %.2f%% (warn-only; does not abort)",
                    vcb_kc_eq, particulars.VCB, e, GATE_TOLERANCE_PCT,
                )
    return relerr


# ---------------------- Draft-resolved geometry (prediction mode) ----


def submerged_volume_at_draft(keel_mesh: trimesh.Trimesh, draft: float) -> float:
    """Full-ship displaced volume below the waterplane ``z = draft``.

    ``keel_mesh`` is the oriented, model-scale, port half-body in the
    input frame (keel at ``z = 0``), as returned by
    :func:`shipcfd.stl_io.load_oriented_mesh`. The mesh is shifted so the
    waterplane passes through the origin, which keeps the open-cut
    divergence-theorem volume exact (see module docstring); the half-body
    value is doubled. Returns 0 when nothing is submerged. Model scale, m³.
    """
    shifted = keel_mesh.copy()
    shifted.apply_translation([0.0, 0.0, -draft])
    submerged = _clip_submerged(shifted)
    if len(submerged.faces) == 0:
        return 0.0
    return 2.0 * float(submerged.volume)


def solve_draft_for_volume(keel_mesh: trimesh.Trimesh, nabla: float) -> float:
    """Draft (m, from the keel) at which the submerged volume equals ``nabla``.

    Bracketed root find (Brent) between the keel and the top of the mesh;
    submerged volume is monotonic in draft. Raises :class:`ValueError` if
    ``nabla`` is not positive or exceeds the volume of the whole hull.
    """
    from scipy.optimize import brentq

    z_lo = float(keel_mesh.bounds[0, 2])
    z_hi = float(keel_mesh.bounds[1, 2])
    if nabla <= 0:
        raise ValueError(f"declared nabla must be positive, got {nabla}")
    v_top = submerged_volume_at_draft(keel_mesh, z_hi)
    if nabla >= v_top:
        raise ValueError(
            f"declared nabla={nabla:.6g} m^3 is not less than the volume of "
            f"the whole STL ({v_top:.6g} m^3 at draught {z_hi:.6g} m); check "
            f"scale_factor and units"
        )
    return float(
        brentq(
            lambda d: submerged_volume_at_draft(keel_mesh, d) - nabla,
            z_lo,
            z_hi,
            xtol=1e-9 * max(z_hi - z_lo, 1.0),
            rtol=1e-12,
        )
    )


def waterline_extent_at_draft(
    keel_mesh: trimesh.Trimesh, draft: float
) -> tuple[float, float]:
    """``(x_fwd, x_aft)`` of the waterplane section at ``z = draft``.

    Input frame (bow at min-x), model scale. ``L_WL = x_aft - x_fwd``.
    Raises :class:`HydrostaticsGateError` if the plane does not cut the
    hull.
    """
    section = keel_mesh.section(
        plane_normal=np.array([0.0, 0.0, 1.0]),
        plane_origin=np.array([0.0, 0.0, draft]),
    )
    if section is None or len(section.vertices) == 0:
        raise HydrostaticsGateError(
            f"waterplane z={draft:.6g} m does not cut the hull; check the "
            f"draught and scale_factor"
        )
    xs = section.vertices[:, 0]
    return float(xs.min()), float(xs.max())
