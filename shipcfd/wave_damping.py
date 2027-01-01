# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Wave-damping sponge-zone generator (coded fvOption sinks on U, k, omega).

ESI v2412 has no stock ``verticalDamping`` fvOption (Foundation-only), so
far-field wave absorption beyond the mesh-coarsening beach is done with
runtime-compiled coded sources over one union cellZone, each a relaxation
sink toward a reference with the SAME spatial ramp ``lambda(x, y)``:

    S_phi = -c * lambda(x, y) * (phi - phi_ref)

- ``U`` (vectorCodedSource), ``U_ref = (-U_inlet, 0, 0)``, rho-weighted
  (``c = rho``): the zero vertical component damps ``w`` fully to zero
  while ``u`` is only *relaxed* toward the tow speed, so the mean
  streamwise flow is preserved. interFoam's UEqn calls
  ``fvOptions(rho, U)`` -> the sink lives in ``codeAddSupRho``.
- ``k``, ``omega`` (scalarCodedSource), toward calm freestream references
  ``k_inf``, ``omega_inf``, KINEMATIC (``c = 1``, no rho): interFoam's
  incompressible VOF turbulence calls the 2-arg ``addSup(eqn, fieldi)``
  (alpha=rho=1), so these sinks live in ``codeAddSup``, not
  ``codeAddSupRho``. Damping U alone leaves the forced velocity gradient
  in the zone free to raise the turbulence production without bound, so
  k and omega are relaxed on the same ramp.

``lambda`` ramps quadratically from 0 at each strip's inner edge to
``lambda_max`` at the boundary.

Two strips form ONE union cellZone (``waveDampingZone``):
    - outlet strip: the last :data:`OUTLET_STRIP_LPP`·L_pp ahead of the
      outlet boundary;
    - side strip: the outermost :data:`SIDE_STRIP_LPP`·L_pp off the side
      boundary.
The coded source computes per-cell ``lambda = lambda_max * max(s_out^2,
s_side^2)``, so the overlap corner is damped once, never twice. Both
strips are full-depth/full-height boxes — self-limiting at depth, where
``U ≈ U_ref`` already and the sink vanishes.

``lambda_max`` default follows the arXiv 1505.04087 forcing-zone scaling
``lambda ~ 2*pi*f_peak`` with ``f_peak = U/lambda_Kelvin = g/(2*pi*U)``,
i.e. ``lambda_max = g / U_inlet``.

Zone boxes are computed from the case's OWN domain bounds, parsed out of
``system/blockMeshDict`` (:func:`read_domain_bounds`) — never hardcoded,
and shared by the CLI and the pipeline path so they cannot drift from the
actual mesh.

CLI (for an existing case dir)::

    python -m shipcfd.wave_damping \\
        --case-dir cases/batch/kcs_Fn260 \\
        --fn 0.26 --u-inlet 2.196 \\
        [--lambda-max 4.47] [--l-pp 7.2786] [--l-t 0.728]

When ``--l-pp`` is omitted it is derived from ``L_pp = (U/Fn)^2 / g``
(exact up to the rounding of the supplied U). The pipeline path
(``case_builder``) passes the exact ``L_pp_used`` instead. After writing
the dicts, run ``topoSet`` (parallel, on the decomposed mesh) before
``interFoam`` so the cellZone exists when fvOptions loads.
"""

from __future__ import annotations

from shipcfd import command_name

import argparse
import re
import sys
from pathlib import Path

from shipcfd.domain import BoxBounds, G
from shipcfd.meshing import JINJA_ENV, CaseMethodError, check_time_domain_case

# Strip widths in units of L_pp (model scale). The outlet strip sits
# inside the mesh-coarsening beach; the side strip inside the side ramp —
# the explicit sink complements the numerical dissipation there.
OUTLET_STRIP_LPP = 1.0
SIDE_STRIP_LPP = 0.5

CELLZONE_NAME = "waveDampingZone"

# Freestream turbulence references for the sponge (relax k/omega toward
# calm values so the forced velocity field cannot spike production and
# blow up). Standard k-omega estimates:
#   k_inf     = 1.5 * (I * U)^2
#   omega_inf = sqrt(k_inf) / (Cmu^0.25 * L_t),   L_t = SPONGE_LT_OVER_LPP*L_pp
# I is a modest freestream intensity. Distinct from the INLET BC
# intensity (case_builder.TURBULENCE_INTENSITY=0.006): this is the
# in-zone relaxation target, not the tow-tank inflow condition.
SPONGE_TURB_INTENSITY = 0.05  # I for k_inf
SPONGE_CMU = 0.09  # k-omega Cmu
SPONGE_LT_OVER_LPP = 0.1  # turbulence length scale L_t / L_pp

# blockMeshDict parsing: the vertices block, then each "(x y z)" triplet.
_VERTICES_BLOCK_RE = re.compile(r"vertices\s*\((.*?)\)\s*;", re.DOTALL)
_TRIPLET_RE = re.compile(r"\(\s*([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s*\)")


class WaveDampingError(Exception):
    """Raised on a missing/unparseable blockMeshDict, an over-wide strip or a case
    that these dictionaries do not belong to."""


def default_lambda_max(u_inlet: float, g: float = G) -> float:
    """Sponge-zone peak damping coefficient [1/s].

    arXiv 1505.04087 forcing-zone scaling: ``lambda ~ 2*pi*f_peak`` with
    ``f_peak = U / lambda_Kelvin`` and ``lambda_Kelvin = 2*pi*U^2/g``,
    which collapses to ``lambda_max = g / U``. All inputs SI.
    """
    if u_inlet <= 0:
        raise WaveDampingError(f"u_inlet must be > 0, got {u_inlet}")
    return g / u_inlet


def derive_l_pp(fn: float, u_inlet: float, g: float = G) -> float:
    """L_pp [m, model scale] implied by ``U = Fn*sqrt(g*L_pp)``."""
    if fn <= 0 or u_inlet <= 0:
        raise WaveDampingError(
            f"fn and u_inlet must be > 0, got fn={fn}, u_inlet={u_inlet}"
        )
    return (u_inlet / fn) ** 2 / g


def freestream_k(u_inlet: float, intensity: float = SPONGE_TURB_INTENSITY) -> float:
    """Freestream TKE reference ``k_inf = 1.5*(I*U)^2`` [m^2/s^2]."""
    if u_inlet <= 0:
        raise WaveDampingError(f"u_inlet must be > 0, got {u_inlet}")
    return 1.5 * (intensity * u_inlet) ** 2


def freestream_omega(k_inf: float, l_t: float, cmu: float = SPONGE_CMU) -> float:
    """Freestream specific-dissipation reference
    ``omega_inf = sqrt(k_inf) / (Cmu^0.25 * L_t)`` [1/s]."""
    if l_t <= 0:
        raise WaveDampingError(f"l_t must be > 0, got {l_t}")
    return k_inf**0.5 / (cmu**0.25 * l_t)


def read_domain_bounds(case_dir: Path | str) -> BoxBounds:
    """Parse the domain bounding box out of ``case_dir/system/blockMeshDict``.

    Reads the ``vertices`` block (our generated single-hex format has 8;
    any >= 8 is accepted) and returns per-axis min/max. Raises
    :class:`WaveDampingError` if the file or block is missing or holds
    fewer than 8 vertices — never guesses bounds.
    """
    case_dir = Path(case_dir)
    bmd = case_dir / "system" / "blockMeshDict"
    if not bmd.is_file():
        raise WaveDampingError(
            f"no blockMeshDict at {bmd}; the wave-damping zones are sized "
            f"from the case's own domain bounds (build the case first)."
        )
    block = _VERTICES_BLOCK_RE.search(bmd.read_text())
    if block is None:
        raise WaveDampingError(f"{bmd}: no 'vertices ( ... );' block found")
    triplets = _TRIPLET_RE.findall(block.group(1))
    if len(triplets) < 8:
        raise WaveDampingError(f"{bmd}: expected >= 8 vertices, found {len(triplets)}")
    xs = [float(t[0]) for t in triplets]
    ys = [float(t[1]) for t in triplets]
    zs = [float(t[2]) for t in triplets]
    return BoxBounds(
        x_min=min(xs),
        x_max=max(xs),
        y_min=min(ys),
        y_max=max(ys),
        z_min=min(zs),
        z_max=max(zs),
    )


def compute_zone_boxes(bounds: BoxBounds, l_pp: float) -> tuple[BoxBounds, BoxBounds]:
    """Return ``(outlet_box, side_box)`` for the two sponge strips.

    Outlet strip: ``x in [x_min, x_min + OUTLET_STRIP_LPP*l_pp]``, full
    y/z. Side strip: ``y in [y_min, y_min + SIDE_STRIP_LPP*l_pp]``, full
    x/z. Raises :class:`WaveDampingError` if a strip would span its whole
    domain axis (wrong l_pp or degenerate domain).
    """
    if l_pp <= 0:
        raise WaveDampingError(f"l_pp must be > 0, got {l_pp}")
    w_out = OUTLET_STRIP_LPP * l_pp
    w_side = SIDE_STRIP_LPP * l_pp
    if w_out >= (bounds.x_max - bounds.x_min):
        raise WaveDampingError(
            f"outlet strip width {w_out:.4f} m >= domain x-extent "
            f"{bounds.x_max - bounds.x_min:.4f} m; check l_pp"
        )
    if w_side >= (bounds.y_max - bounds.y_min):
        raise WaveDampingError(
            f"side strip width {w_side:.4f} m >= domain y-extent "
            f"{bounds.y_max - bounds.y_min:.4f} m; check l_pp"
        )
    outlet_box = BoxBounds(
        x_min=bounds.x_min,
        x_max=bounds.x_min + w_out,
        y_min=bounds.y_min,
        y_max=bounds.y_max,
        z_min=bounds.z_min,
        z_max=bounds.z_max,
    )
    side_box = BoxBounds(
        x_min=bounds.x_min,
        x_max=bounds.x_max,
        y_min=bounds.y_min,
        y_max=bounds.y_min + w_side,
        z_min=bounds.z_min,
        z_max=bounds.z_max,
    )
    return outlet_box, side_box


def _holds_the_mesh_outline_only(case_dir: Path) -> bool:
    """Whether the folder has no file besides ``blockMeshDict`` and the two written here."""
    own = {case_dir / "system" / name for name in ("blockMeshDict", "fvOptions", "topoSetDict")}
    return all(path in own or path.is_dir() for path in case_dir.rglob("*"))


def write_wave_damping_dicts(
    case_dir: Path | str,
    fn: float,
    u_inlet: float,
    *,
    lambda_max: float | None = None,
    l_pp: float | None = None,
    l_t: float | None = None,
    g: float = G,
) -> list[Path]:
    """Write ``system/fvOptions`` + ``system/topoSetDict`` for one case.

    Parameters
    ----------
    case_dir
        Case directory with an existing ``system/blockMeshDict`` (the
        zone boxes are sized from its bounds). Where the folder holds
        more than that outline, it must be a fixed hull solved by
        ``interFoam`` in physical time
        (:func:`shipcfd.meshing.check_time_domain_case`); otherwise
        :class:`WaveDampingError` is raised before anything is written.
    fn, u_inlet
        Froude number and tow speed [m/s] of THIS run (not Fn_max) —
        the sink relaxes U/k/omega toward the operative freestream.
    lambda_max
        Peak damping coefficient [1/s]. Default
        :func:`default_lambda_max` (= g/U, arXiv 1505.04087 scaling).
    l_pp
        L_pp [m, model scale] for strip sizing. Default derived via
        :func:`derive_l_pp`; the pipeline passes the exact value.
    l_t
        Turbulence length scale [m] for ``omega_inf``. Default
        :data:`SPONGE_LT_OVER_LPP`·``l_pp``.
    g
        Gravity. Default :data:`shipcfd.domain.G`.

    Returns
    -------
    list[Path]
        The two written paths, ``[fvOptions, topoSetDict]``.
    """
    case_dir = Path(case_dir)
    if not _holds_the_mesh_outline_only(case_dir):
        try:
            check_time_domain_case(case_dir)
        except CaseMethodError as e:
            raise WaveDampingError(str(e)) from None
    if lambda_max is None:
        lambda_max = default_lambda_max(u_inlet, g)
    if l_pp is None:
        l_pp = derive_l_pp(fn, u_inlet, g)
    if l_t is None:
        l_t = SPONGE_LT_OVER_LPP * l_pp

    # Freestream turbulence references (relax k/omega in the zone).
    k_inf = freestream_k(u_inlet)
    omega_inf = freestream_omega(k_inf, l_t)

    bounds = read_domain_bounds(case_dir)
    outlet_box, side_box = compute_zone_boxes(bounds, l_pp)

    fv_options = JINJA_ENV.get_template("fvOptions.j2").render(
        m_u_inlet=-u_inlet,
        lambda_max=lambda_max,
        k_inf=k_inf,
        omega_inf=omega_inf,
        outlet_start_x=outlet_box.x_max,  # s=0 inner edge
        outlet_width=outlet_box.x_max - outlet_box.x_min,
        side_start_y=side_box.y_max,  # s=0 inner edge
        side_width=side_box.y_max - side_box.y_min,
    )
    topo_set = JINJA_ENV.get_template("topoSetDict.j2").render(
        outlet_box=outlet_box,
        side_box=side_box,
        outlet_strip_lpp=OUTLET_STRIP_LPP,
        side_strip_lpp=SIDE_STRIP_LPP,
    )

    written: list[Path] = []
    for name, content in (("fvOptions", fv_options), ("topoSetDict", topo_set)):
        path = case_dir / "system" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        written.append(path)
    return written


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=command_name("wave_damping"),
        description=(
            "Write system/fvOptions (coded sources damping U, k and omega) "
            "+ system/topoSetDict (waveDampingZone union cellZone) for an "
            "existing case. Zone boxes are sized from the case's own "
            "blockMeshDict bounds. Run topoSet before interFoam."
        ),
    )
    p.add_argument("--case-dir", required=True, help="Existing case directory")
    p.add_argument("--fn", required=True, type=float, help="Froude number")
    p.add_argument("--u-inlet", required=True, type=float, help="Tow speed U [m/s]")
    p.add_argument(
        "--lambda-max",
        type=float,
        default=None,
        help="Peak damping coefficient [1/s]; default g/U "
        "(arXiv 1505.04087 forcing-zone scaling)",
    )
    p.add_argument(
        "--l-pp",
        type=float,
        default=None,
        help="L_pp [m, model scale] for strip sizing; default (U/Fn)^2/g",
    )
    p.add_argument(
        "--l-t",
        type=float,
        default=None,
        help="Turbulence length scale [m] for omega_inf; default 0.1*L_pp",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        written = write_wave_damping_dicts(
            args.case_dir,
            args.fn,
            args.u_inlet,
            lambda_max=args.lambda_max,
            l_pp=args.l_pp,
            l_t=args.l_t,
        )
    except WaveDampingError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    lam = (
        args.lambda_max
        if args.lambda_max is not None
        else default_lambda_max(args.u_inlet)
    )
    l_pp = args.l_pp if args.l_pp is not None else derive_l_pp(args.fn, args.u_inlet)
    k_inf = freestream_k(args.u_inlet)
    l_t = args.l_t if args.l_t is not None else SPONGE_LT_OVER_LPP * l_pp
    omega_inf = freestream_omega(k_inf, l_t)
    print(
        f"wave damping: lambda_max={lam:g} 1/s, L_pp={l_pp:g} m, "
        f"k_inf={k_inf:g} m2/s2, omega_inf={omega_inf:g} 1/s "
        f"(L_t={l_t:g} m); outlet strip {OUTLET_STRIP_LPP:g}*L_pp, side "
        f"strip {SIDE_STRIP_LPP:g}*L_pp (union cellZone '{CELLZONE_NAME}', "
        f"damping U/k/omega). Run topoSet (parallel) before interFoam."
    )
    for w in written:
        print(f"  wrote {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
