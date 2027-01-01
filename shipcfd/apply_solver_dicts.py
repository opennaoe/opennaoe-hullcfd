# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""New time and step controls for an already-meshed, already-decomposed case.

Regenerates ONLY the three top-level solver dictionaries
``system/{fvSchemes,fvSolution,controlDict}``, so that the end time, the write
interval or the step controls of an existing case can change WITHOUT
re-meshing or re-decomposing. In a parallel run ``interFoam -parallel`` reads
the top-level ``system/`` dicts (they are NOT decomposed into
``processorN/``), so an existing N-way decomposition stays valid after this
apply.

Nothing under ``constant/`` (the mesh) or ``processor*/`` (the
decomposition + fields) is touched. ``CofR`` (com_x, com_z) of the ``forces``
function object is read from the case's *current* controlDict and kept. The
regenerated forces FO uses the ``rho`` field (``rho rho;``) and carries no
``rhoInf`` — matching the template. A legacy case whose forces FO still has a
``rhoInf <value>;`` entry is tolerated (the value is read for the summary log
but NOT re-written), so running this tool on an old case UPGRADES it to the
``rho rho`` form rather than preserving the stale uniform density.

CLI::

    python -m shipcfd.apply_solver_dicts \\
        --case-dir cases/batch/kcs_Fn260 \\
        --end-time 60

This does not run OpenFOAM and does not go through build_case (which would
rewrite every dict and, with --force, delete the decomposition).
"""

from __future__ import annotations

from shipcfd import command_name

import argparse
import re
import sys
from pathlib import Path

from shipcfd.config import ConfigError, check_end_time_multiple
from shipcfd.meshing import (
    TA_NUMERICS,
    CaseMethodError,
    _write_control,
    _write_fv_schemes,
    _write_fv_solution,
    check_time_domain_case,
)

# Default controlDict writeInterval (CaseSpec.write_interval's default);
# --write-interval changes it. The step controls are not set here: an omitted override takes
# its value of shipcfd.meshing.TA_NUMERICS, the values run_case writes, so applying with only
# the case's own --end-time changes nothing on a standard-built case.
_TA_WRITE_INTERVAL = 1.0

# forces FO fields in a rendered controlDict:
#   CofR            (<com_x> 0 <com_z>);          <- always present
#   rhoInf          <rho_water>;                  <- LEGACY ONLY (optional)
# Current template writes ``rho rho;`` and no rhoInf. ``_RHOINF_RE`` requires
# a numeric value after the keyword, so it matches only a real legacy entry —
# never the explanatory "... a uniform rhoInf ..." comment in the template.
_COFR_RE = re.compile(
    r"CofR\s*\(\s*([-\d.eE+]+)\s+[-\d.eE+]+\s+([-\d.eE+]+)\s*\)"
)
_RHOINF_RE = re.compile(r"rhoInf\s+([-\d.eE+]+)\s*;")


class ApplyError(Exception):
    """Raised when the case's controlDict is missing or unparseable, or the case is
    not one that these dictionaries belong to."""


def extract_forces_params(
    controldict_text: str,
) -> tuple[float, float, float | None]:
    """Return ``(com_x, com_z, rho_water)`` from a rendered controlDict's
    ``forces`` function object.

    ``CofR`` is always required — raises :class:`ApplyError` if absent (never
    guesses; a bad parse must be loud). ``rho_water`` is the legacy ``rhoInf``
    value if the FO still carries one, else ``None``: the current template
    writes ``rho rho;`` and no ``rhoInf``, so new cases return ``None``. The
    value, when present, is informational only (reported in the summary log);
    it is never re-written into the regenerated forces FO."""
    cofr = _COFR_RE.search(controldict_text)
    if cofr is None:
        raise ApplyError("could not find forces 'CofR (...)' in controlDict")
    rho = _RHOINF_RE.search(controldict_text)
    rho_water = float(rho.group(1)) if rho is not None else None
    return float(cofr.group(1)), float(cofr.group(2)), rho_water


def apply_solver_dicts(
    case_dir: Path | str,
    end_time: float,
    *,
    max_co: float | None = None,
    max_alpha_co: float | None = None,
    max_delta_t: float | None = None,
    n_alpha_subcycles: int | None = None,
    write_interval: float = _TA_WRITE_INTERVAL,
) -> tuple[list[Path], tuple[float, float, float | None]]:
    """Regenerate the three solver dicts in ``case_dir/system``.

    The step controls (``max_co``, ``max_alpha_co``, ``max_delta_t``,
    ``n_alpha_subcycles``) default to ``None``, meaning the value of
    :data:`~shipcfd.meshing.TA_NUMERICS` (what ``run_case`` writes).

    ``end_time`` must be an integer multiple of ``write_interval``, the
    rule the config loader applies (:func:`shipcfd.config.check_end_time_multiple`);
    otherwise :class:`ApplyError` is raised before anything is written. So it
    is when the case is not a fixed hull solved by ``interFoam`` in physical
    time (:func:`shipcfd.meshing.check_time_domain_case`).

    Returns ``(written_paths, (com_x, com_z, rho_water))`` where ``rho_water``
    is the legacy ``rhoInf`` value if the input controlDict still had one, else
    ``None`` (it is NOT written into the regenerated forces FO either way).
    Raises :class:`ApplyError` if there is no existing controlDict to read the
    preserved forces parameters from.
    """
    case_dir = Path(case_dir)
    if write_interval <= 0:
        raise ApplyError(f"write_interval must be > 0, got {write_interval:g}")
    try:
        check_end_time_multiple(end_time, write_interval)
    except ConfigError as e:
        raise ApplyError(str(e)) from None
    controldict = case_dir / "system" / "controlDict"
    if not controldict.is_file():
        raise ApplyError(
            f"no existing controlDict at {controldict}; this tool edits an "
            f"already-built case in place (it does not build one)."
        )
    try:
        check_time_domain_case(case_dir)
    except CaseMethodError as e:
        raise ApplyError(str(e)) from None
    com_x, com_z, rho_water = extract_forces_params(controldict.read_text())

    written = [
        _write_fv_schemes(case_dir),
        _write_fv_solution(case_dir, n_alpha_subcycles),
        _write_control(
            case_dir,
            com_x=com_x,
            com_z=com_z,
            end_time=end_time,
            write_interval=write_interval,
            max_co=max_co,
            max_alpha_co=max_alpha_co,
            max_delta_t=max_delta_t,
        ),
    ]
    return written, (com_x, com_z, rho_water)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=command_name("apply_solver_dicts"),
        description=(
            "Regenerate only system/{fvSchemes,fvSolution,controlDict} for "
            "an existing meshed+decomposed Time-domain case (new time and step controls without "
            "re-meshing/re-decomposing). constant/ and processor*/ are not modified."
        ),
    )
    p.add_argument("--case-dir", required=True, help="Existing case directory")
    p.add_argument(
        "--end-time",
        required=True,
        type=float,
        help="controlDict endTime in seconds",
    )
    p.add_argument(
        "--write-interval",
        type=float,
        default=_TA_WRITE_INTERVAL,
        help=f"controlDict writeInterval in seconds (default "
        f"{_TA_WRITE_INTERVAL:g}); --end-time must be an integer multiple of it",
    )
    # Optional step controls. Omitted = the value run_case writes.
    p.add_argument(
        "--max-co",
        type=float,
        help=f"controlDict maxCo (default {TA_NUMERICS.max_co:g})",
    )
    p.add_argument(
        "--max-alpha-co",
        type=float,
        help=f"controlDict maxAlphaCo (default {TA_NUMERICS.max_alpha_co:g})",
    )
    p.add_argument(
        "--max-delta-t",
        type=float,
        help=f"controlDict maxDeltaT (default {TA_NUMERICS.max_delta_t:g})",
    )
    p.add_argument(
        "--n-alpha-subcycles",
        type=int,
        help=f"fvSolution alpha.water nAlphaSubCycles (default "
        f"{TA_NUMERICS.n_alpha_subcycles})",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        written, (com_x, com_z, rho_water) = apply_solver_dicts(
            args.case_dir,
            args.end_time,
            max_co=args.max_co,
            max_alpha_co=args.max_alpha_co,
            max_delta_t=args.max_delta_t,
            n_alpha_subcycles=args.n_alpha_subcycles,
            write_interval=args.write_interval,
        )
    except ApplyError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    rho_note = (
        f"legacy rhoInf={rho_water:g} dropped (forces FO now uses rho field)"
        if rho_water is not None
        else "forces FO uses rho field (no rhoInf)"
    )
    print(
        f"regenerated {len(written)} solver dicts in "
        f"{args.case_dir}/system (end_time={args.end_time:g}); preserved forces "
        f"CofR=({com_x:g} 0 {com_z:g}); {rho_note}. "
        f"constant/ and processor*/ are not modified."
    )
    for w in written:
        print(f"  wrote {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
