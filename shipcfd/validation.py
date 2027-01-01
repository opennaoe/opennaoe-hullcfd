# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Write report rows (validation and prediction modes) and per-case summaries.

Two public functions:

- :func:`write_validation_row` — append one row per Fn to
  ``outputs/validation_<case_id>_report.csv`` (validation mode) or
  ``outputs/prediction_<case_id>_report.csv`` (prediction mode) and
  return a :class:`ValidationRowResult` for downstream aggregation.
- :func:`write_validation_summary` — append one summary line per case
  to ``outputs/validation_summary.csv``.

C_T is the only pass/fail gate (10% of the measured value unless a case sets ``tolerance_pct``). C_R reporting is informational; ``C_R_exp_optional`` is always
``NaN`` because per-Fn published C_R values are not available in
SIMMAN / Tokyo 2015 EFD tables.

Report schema (30 columns: the original 23, then 7 reference-geometry
columns appended at the end) and summary schema (5 columns) are fixed. When a row has no
experimental value (prediction mode), the comparison columns
``C_T_exp``, ``C_T_abs_err``, ``C_T_rel_err_pct``, ``C_T_pass`` and
``R_T_exp_N`` are left empty.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

from shipcfd._csv_serialize import NAN_LITERAL, format_float, join_notes
from shipcfd.case_builder import CaseManifest
from shipcfd.post import PostResult

# ---------------------- Schemas ------------------------------------

REPORT_COLUMNS: list[str] = [
    "case_id", "Fn", "U", "Re",
    "C_T_pred", "C_T_exp", "C_T_abs_err", "C_T_rel_err_pct", "C_T_pass",
    "C_T_ci95",
    "C_F_pred", "C_R_pred", "C_R_exp_optional",
    "R_T_pred_N", "R_T_exp_N",
    "form_factor", "scale_factor",
    "rho_water", "nu_water",
    "converged", "converged_stat", "run_seconds", "notes",
    # Reference geometry (appended; columns 24-30).
    "length_basis", "length_used_m", "T_used_m", "T_source",
    "nabla_m3", "S_used_m2", "S_source",
]
# 23 columns (adds C_T_ci95 + converged_stat, the batch-means statistical
# convergence pair — see shipcfd.post.batch_means_ci).

SUMMARY_COLUMNS: list[str] = [
    "case_id", "Fn_count", "C_T_passed", "C_T_failed", "max_rel_err_pct",
]


# ---------------------- Per-row result -----------------------------


@dataclass
class ValidationRowResult:
    """Outcome of one validation row, for summary aggregation."""

    Fn: float
    C_T_pred: float
    C_T_exp: float | None         # None: no experimental value
    C_T_rel_err_pct: float | None  # signed: 100 * (pred - exp) / exp
    C_T_pass: bool | None         # |C_T_rel_err_pct| <= tolerance_pct


# ---------------------- Public API ---------------------------------


def write_validation_row(
    manifest: CaseManifest,
    post: PostResult,
    experimental_C_T: float | None,
    experimental_R_T_N: float | None,
    tolerance_pct: float,
    output_csv: Path,
    run_seconds: float,
    form_factor: float,
    S_used: float | None = None,
    S_source: str = "declared",
    exact_fn: bool = False,
) -> ValidationRowResult:
    """Append one row to ``outputs/validation_<case_id>_report.csv``.

    Parameters
    ----------
    experimental_C_T
        Measured EFD C_T (dimensionless, NOT ``× 10³``). ``None`` when
        there is no experimental value: the comparison columns are then
        written empty.
    experimental_R_T_N
        Measured full-ship resistance in newtons. ``None`` if not
        reported by the EFD source; serialized as ``"NaN"`` (empty when
        ``experimental_C_T`` is ``None``).
    S_used, S_source
        The area that normalised C_T and where it came from
        (``"declared"`` | ``"computed"``). ``S_used=None`` records the
        computed wetted area ``manifest.S``.
    exact_fn
        Preserve the stored Fn for recorded-run exports. The legacy CSV
        formatting remains unchanged unless explicitly requested.
    tolerance_pct
        Pass/fail threshold on ``|C_T_rel_err_pct|``.
    form_factor
        Hull form factor used for C_R reporting. Not used to gate
        C_T; recorded for traceability.

    Returns
    -------
    ValidationRowResult
        For aggregation into :func:`write_validation_summary`.
    """
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = not output_csv.exists()

    C_T_pred = post.C_T
    if experimental_C_T is None:
        C_T_abs_err = C_T_rel_err_pct = C_T_pass = None
    else:
        C_T_abs_err, C_T_rel_err_pct, C_T_pass = _compute_C_T_metrics(
            C_T_pred, experimental_C_T, tolerance_pct
        )

    row = _build_validation_row(
        manifest,
        post,
        experimental_C_T=experimental_C_T,
        experimental_R_T_N=experimental_R_T_N,
        C_T_abs_err=C_T_abs_err,
        C_T_rel_err_pct=C_T_rel_err_pct,
        C_T_pass=C_T_pass,
        form_factor=form_factor,
        run_seconds=run_seconds,
    )
    row.extend(
        _reference_geometry_cells(
            manifest,
            S_used if S_used is not None else manifest.S,
            S_source,
        )
    )
    if exact_fn:
        row[REPORT_COLUMNS.index("Fn")] = repr(manifest.Fn)

    with output_csv.open("a", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(REPORT_COLUMNS)
        writer.writerow(row)

    return ValidationRowResult(
        Fn=manifest.Fn,
        C_T_pred=C_T_pred,
        C_T_exp=experimental_C_T,
        C_T_rel_err_pct=C_T_rel_err_pct,
        C_T_pass=C_T_pass,
    )


def write_validation_summary(
    case_id: str,
    row_results: list[ValidationRowResult],
    summary_csv: Path,
) -> None:
    """Append one summary row to ``outputs/validation_summary.csv``.

    Columns: ``case_id, Fn_count, C_T_passed, C_T_failed,
    max_rel_err_pct``. Creates the file with header on first call.
    """
    summary_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = not summary_csv.exists()

    n_fn = len(row_results)
    n_passed = sum(1 for r in row_results if r.C_T_pass)
    n_failed = sum(1 for r in row_results if r.C_T_pass is False)
    compared = [r for r in row_results if r.C_T_rel_err_pct is not None]
    if compared:
        max_rel_err = max(abs(r.C_T_rel_err_pct) for r in compared)
    else:
        max_rel_err = float("nan")

    row = [
        case_id,
        str(n_fn),
        str(n_passed),
        str(n_failed),
        format_float(max_rel_err),
    ]

    with summary_csv.open("a", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(SUMMARY_COLUMNS)
        writer.writerow(row)


# ---------------------- Private helpers ----------------------------


def _compute_C_T_metrics(
    C_T_pred: float, C_T_exp: float, tolerance_pct: float
) -> tuple[float, float, bool]:
    """Return (abs_err, signed_rel_err_pct, pass).

    ``C_T_exp = 0`` would be physically impossible (zero resistance);
    we don't guard for it explicitly and let the division surface as
    inf/nan if a caller feeds zero.
    """
    abs_err = abs(C_T_pred - C_T_exp)
    rel_err_pct = 100.0 * (C_T_pred - C_T_exp) / C_T_exp
    passed = abs(rel_err_pct) <= tolerance_pct
    return abs_err, rel_err_pct, passed


def _build_validation_row(
    manifest: CaseManifest,
    post: PostResult,
    *,
    experimental_C_T: float | None,
    experimental_R_T_N: float | None,
    C_T_abs_err: float | None,
    C_T_rel_err_pct: float | None,
    C_T_pass: bool | None,
    form_factor: float,
    run_seconds: float,
) -> list[str]:
    """Build the original 23 columns in order (comparison cells empty
    when ``experimental_C_T`` is ``None``)."""
    if experimental_C_T is None:
        exp_cells = ["", "", "", ""]
        R_T_exp_cell = ""
    else:
        exp_cells = [
            format_float(experimental_C_T),
            format_float(C_T_abs_err),
            format_float(C_T_rel_err_pct),
            str(C_T_pass),
        ]
        R_T_exp_cell = (
            format_float(experimental_R_T_N)
            if experimental_R_T_N is not None
            else NAN_LITERAL
        )
    return [
        manifest.case_id,
        format_float(manifest.Fn),
        format_float(manifest.U_inlet),
        format_float(manifest.Re),
        format_float(post.C_T),
        *exp_cells,
        format_float(post.C_T_ci95),
        format_float(post.C_F),
        format_float(post.C_R),
        format_float(math.nan),                # C_R_exp_optional
        format_float(post.R_T),
        R_T_exp_cell,
        format_float(form_factor),
        format_float(manifest.scale_factor),
        format_float(manifest.rho_water),
        format_float(manifest.nu_water),
        str(post.converged),
        str(post.converged_stat),
        format_float(run_seconds),
        join_notes(manifest.notes + post.notes),
    ]


def _reference_geometry_cells(
    manifest: CaseManifest, S_used: float, S_source: str
) -> list[str]:
    """Columns 24-30: length_basis, length_used_m, T_used_m, T_source,
    nabla_m3, S_used_m2, S_source."""
    T_used = manifest.T_used if manifest.T_used is not None else manifest.T_computed
    return [
        manifest.length_basis,
        format_float(manifest.L_pp_used),
        format_float(T_used),
        manifest.T_source,
        format_float(manifest.nabla),
        format_float(S_used),
        S_source,
    ]
