# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Read-only GUI guidance; never changes recorded numerical settings."""

from __future__ import annotations

from shipcfd import methods
from shipcfd.config import speed_range_note
from shipcfd.gui.assets import STATIC
from shipcfd.stl_io import LPP_VALIDATION_TOLERANCE_PCT


def preparation_notes(record):
    """Display passed comparisons as information; retain the frozen notes."""
    notes = (
        record.manifest.notes
        + record.manifest.stl_ingestion.notes
        + record.manifest.domain.notes
    )
    if getattr(record, "method", None) == methods.QUICK_ESTIMATE:
        # The shared case builder records the Time-domain note. Keep the
        # original manifest intact and show Quick guidance for this case.
        time_domain_note = speed_range_note(record.spec.Fn)
        if time_domain_note is not None:
            notes = [note for note in notes if note != time_domain_note]
    symmetric_example = (
        record.spec.stl_path.stat().st_size == (STATIC / "wigley-example.obj").stat().st_size
        and record.spec.stl_path.read_bytes() == (STATIC / "wigley-example.obj").read_bytes()
    )
    difference = record.manifest.stl_ingestion.L_pp_relerr_pct
    result = []
    for note in notes:
        if symmetric_example and note.startswith("WARNING: orientation auto-check disabled"):
            note = (
                "Symmetric Wigley example: bow and stern have identical shapes; "
                "the declared bow direction is used."
            )
        if (
            note.startswith("L_pp cross-check:")
            and difference is not None
            and difference <= LPP_VALIDATION_TOLERANCE_PCT
        ):
            note = note.replace("(warn-only)", "(within reference-length comparison tolerance)")
        result.append(note)
    return result


def _quick_speed_warning(fn):
    from shipcfd.quick_estimate.estimate import FN_COMPARED, FN_JUDGED_MAX, comparison_fn

    fn = comparison_fn(fn)
    low, high = FN_COMPARED
    if fn < low:
        return (
            f"Fn {fn:.3f} is below the lowest Quick estimate comparison speed "
            f"(Fn {low:.3f}). Treat this result as an extrapolation."
        )
    if fn > high:
        return (
            f"Fn {fn:.3f} exceeds the highest Quick estimate comparison speed "
            f"(Fn {high:.3f}). Treat this result as an extrapolation."
        )
    if fn > FN_JUDGED_MAX:
        return (
            f"Fn {fn:.3f} is above the range assessed for Quick estimate accuracy "
            f"(up to Fn {FN_JUDGED_MAX:.3f}). The trials reported higher speeds separately."
        )
    return None


def numerical_guidance(record):
    """Describe the selected run budget and the selected GUI settings."""
    flow_throughs = (
        record.spec.end_time * record.manifest.U_inlet / record.manifest.L_pp_used
    )
    mesh_warnings = []
    solve_warnings = []
    solve_allowed = record.spec.mesh_preset in {"fine-fs-coarse", "extra-fine"}
    mesh_block_reason = None
    if not solve_allowed:
        mesh_block_reason = (
            "Coarse is for geometry checks only. Prepare a Fine or Extra fine mesh before solving."
            if record.spec.mesh_preset == "coarse" else
            "This case uses older mesh settings that are no longer supported for resistance calculations. Prepare a new Fine or Extra fine mesh; existing results will be kept."
        )
        mesh_warnings.append(mesh_block_reason)
    # A declared Lpp is used as entered, also when it differs from the hull's own length: a perpendicular can lie
    # beyond a bare hull (a transom-hung rudder) or the file can be cut short. The difference is said in plain words.
    ingestion = getattr(record.manifest, "stl_ingestion", None)
    difference = getattr(ingestion, "L_pp_relerr_pct", None)
    if difference is not None and difference > LPP_VALIDATION_TOLERANCE_PCT:
        found = ingestion.L_pp_stl * record.spec.scale_factor
        entered = record.manifest.L_pp_used
        # the percentage is of the entered Lpp, as the tolerance is defined; the warning names that basis
        mesh_warnings.append(
            f"The length found from the hull at the simulated size is {found:.4g} m; the reference length Lpp "
            f"entered is {entered:.4g} m, a difference of {abs(found - entered):.4g} m ({difference:.0f}% of Lpp). "
            "Lpp as entered sets the speed from the Froude number and the size of the mesh. If this is not "
            "intended, correct Lpp for the scale ratio in Condition and save a new case."
        )
    if getattr(record, "method", None) == methods.QUICK_ESTIMATE:
        from shipcfd.quick_estimate.reading import WINDOW

        speed_note = _quick_speed_warning(record.spec.Fn)
        if speed_note:
            mesh_warnings.append(speed_note)
            solve_warnings.append(speed_note)
        return {
            "mesh_solve_allowed": solve_allowed,
            "mesh_block_reason": mesh_block_reason,
            "mesh_geometry_only": False,
            "declared_iterations": record.quick["declared_iterations"],
            "averaging_iterations": WINDOW,
            "mesh_warnings": mesh_warnings,
            "solve_warnings": solve_warnings,
            "warnings": list(mesh_warnings),
        }
    if flow_throughs < 10.6:
        solve_warnings.append(
            f"The run spans {flow_throughs:.3g} flow-through times (end time × U / L). "
            "This is shorter than the shortest historical reference run (10.6). "
            "Increase end time and check convergence; KCS Fn 0.108 used 90 s."
        )
    # A case prepared since this note existed carries it in its manifest, which
    # the preparation notes show; an earlier case is warned about here.
    note = speed_range_note(record.spec.Fn)
    if note is not None and note not in record.manifest.notes:
        mesh_warnings.append(note.removeprefix("WARNING: "))
    return {
        "mesh_solve_allowed": solve_allowed,
        "mesh_block_reason": mesh_block_reason,
        "mesh_geometry_only": record.spec.mesh_preset == "coarse",
        "flow_throughs": flow_throughs,
        "minimum_validated_flow_throughs": 10.6,
        "averaging_fraction": 0.5,
        "planned_averaging_start_s": record.spec.end_time / 2,
        "planned_averaging_end_s": record.spec.end_time,
        "averaging_note": "Default analysis uses the final 50% of available recorded physical time; incomplete runs may cover a shorter interval.",
        "mesh_warnings": mesh_warnings,
        "solve_warnings": solve_warnings,
        "warnings": mesh_warnings + solve_warnings,
    }
