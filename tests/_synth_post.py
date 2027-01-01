# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Synthesis helpers for OpenFOAM postProcessing test fixtures.

File-writing helpers; no upstream module dependencies. The synthesized
files match OpenFOAM v2412's forces.C and sixDoFRigidBodyState.C
output formats exactly (verified against the OpenFOAM source).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np


def write_force_dat(
    case_dir: Path,
    time_array: np.ndarray,
    total_x_array: np.ndarray,
    with_porosity: bool = False,
    start_time: float = 0,
    filename: str = "force.dat",
) -> Path:
    """Synthesize a ``postProcessing/forces/<start_time>/force.dat``.

    Matches OpenFOAM 2412 ``forces`` function output (forces.C:425-495).
    Realistic decomposition: 60% pressure, 40% viscous (sums to total).
    """
    p = (
        case_dir
        / "postProcessing"
        / "forces"
        / str(start_time)
        / filename
    )
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Forces", "# CofR        : (0 0 0)", "#"]
    header_cols = (
        "# Time     total_x total_y total_z"
        "     pressure_x pressure_y pressure_z"
        "     viscous_x viscous_y viscous_z"
    )
    if with_porosity:
        header_cols += "     porous_x porous_y porous_z"
    lines.append(header_cols)
    for t, fx in zip(time_array, total_x_array):
        px = 0.6 * fx
        vx = 0.4 * fx
        if with_porosity:
            lines.append(
                f"{t} ({fx} 0 0) ({px} 0 0) ({vx} 0 0) (0 0 0)"
            )
        else:
            lines.append(f"{t} ({fx} 0 0) ({px} 0 0) ({vx} 0 0)")
    p.write_text("\n".join(lines) + "\n")
    return p


def write_motion_dat(
    case_dir: Path,
    time_array: np.ndarray,
    com_z_array: np.ndarray,
    rot_y_array: np.ndarray | None = None,
    start_time: float = 0,
    filename: str = "sixDoFRigidBodyState.dat",
) -> Path:
    """Synthesize a ``postProcessing/sixDoFRigidBodyState/<start_time>/sixDoFRigidBodyState.dat``.

    Matches OpenFOAM 2412 ``sixDoFRigidBodyState`` function output
    (sixDoFRigidBodyState.C:65-177) with ``angleFormat degrees``.
    """
    p = (
        case_dir
        / "postProcessing"
        / "sixDoFRigidBodyState"
        / str(start_time)
        / filename
    )
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Motion State",
        "# Angle Units    : degrees",
        "#",
        "# Time   centreOfRotation centreOfMass rotation velocity omega",
    ]
    if rot_y_array is None:
        rot_y_array = np.zeros_like(com_z_array)
    for t, cz, ry in zip(time_array, com_z_array, rot_y_array):
        lines.append(
            f"{t} (0 0 0) (0 0 {cz}) (0 {ry} 0) (0 0 0) (0 0 0)"
        )
    p.write_text("\n".join(lines) + "\n")
    return p


def synth_converged_case(
    case_dir: Path,
    steady_force: float = 10.0,
    com_z_final: float = -0.10,
    rot_y_final: float = 0.0,
    n_samples: int = 400,
    t_end: float = 10.0,
    com_z_initial: float = 0.0,
) -> None:
    """Write a complete converged synthetic case to ``case_dir``.

    Force / com_z / rot_y: linear ramp from initial to final for the
    first 50%, then steady at final for the rest. Produces a
    well-behaved time series that passes the convergence gate.
    """
    time = np.linspace(0.01, t_end, n_samples)
    transient = time < 0.5 * t_end
    force = np.where(
        transient,
        steady_force * (time / (0.5 * t_end)),
        steady_force,
    )
    com_z = np.where(
        transient,
        com_z_initial + (com_z_final - com_z_initial) * (time / (0.5 * t_end)),
        com_z_final,
    )
    rot_y = np.where(
        transient,
        rot_y_final * (time / (0.5 * t_end)),
        rot_y_final,
    )
    write_force_dat(case_dir, time, force)
    write_motion_dat(case_dir, time, com_z, rot_y)
