# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Single-case CLI runner.

Wraps :func:`shipcfd.case_builder.build_case` + the Allmesh /
Allreconstruct / Allsolve subprocesses +
:func:`shipcfd.post.process_case` + the appropriate output writer
into one command. Designed to be invoked once per (case, Fn) pair,
either directly or from a sweep/cluster script.

``--skip-solver`` builds the case directory and run scripts without
invoking OpenFOAM, so the user can inspect the case or submit it to a
cluster. Tests use ``--skip-solver`` or mock ``subprocess.run`` to
avoid actually running OpenFOAM.

CLI::

    python -m shipcfd.run_case \\
        --config batch_config.yaml \\
        --case-id kcs \\
        --fn 0.26 \\
        [--force] [--skip-solver] [--verbose]

Exit codes:
    0  success (or skipped because postProcessing/ already exists)
    1  config error or case-id/Fn resolution error
    2  build_case error (e.g. validation 3% gate failure)
    3  Allsolve exited non-zero (post-processing may still have run).
       A skipped reconstructPar (no reconstructed mesh) does not cause it;
       the row's notes say that reconstructed fields are unavailable.
    4  process_case error (forces file missing or insufficient samples)
    5  mesh-coverage gate failed after retry; solve skipped (row written)
"""

from __future__ import annotations

from shipcfd import command_name

import argparse
import logging
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from shipcfd.case_builder import (
    CaseSpec,
    HydrostaticsGateError,
    build_case,
    reference_wetted_surface,
)
from shipcfd.clean_case import INIT_MARKER, MESH_RECONSTRUCTION_RECORD
from shipcfd.config import (
    BatchConfig,
    ConfigError,
    ExperimentalPoint,
    load_batch_config,
)
from shipcfd.domain import estimate_hull_yplus
from shipcfd.mesh_gate import (
    MESH_RETRY_N_LAYER_ITER,
    MESH_RETRY_N_LAYERS,
    MeshGateError,
    MeshGateResult,
    evaluate_mesh_gate,
    read_measured_yplus,
)
from shipcfd.meshing import rewrite_snappy_for_retry
from shipcfd.post import PostProcessingError, PostResult, process_case
from shipcfd.stl_io import STLDetectionError
from shipcfd.validation import write_validation_row

logger = logging.getLogger(__name__)


# ---------------------- Exit codes ---------------------------------

EXIT_OK = 0
EXIT_CONFIG_ERROR = 1
EXIT_BUILD_ERROR = 2
EXIT_RUN_ERROR = 3
EXIT_POST_ERROR = 4
EXIT_MESH_GATE_FAILED = 5   # mesh gate failed after retry; solve skipped


# ---------------------- Constants ----------------------------------

MESH_SCRIPT_NAME = "Allmesh"
RECONSTRUCT_SCRIPT_NAME = "Allreconstruct"
SOLVE_SCRIPT_NAME = "Allsolve"
MESH_LOG_NAME = "log.allmesh"
RECONSTRUCT_LOG_NAME = "log.allreconstruct"
SOLVE_LOG_NAME = "log.allsolve"
FN_FLOAT_MATCH_TOL = 1e-6   # for comparing user --fn to schema-defined sweeps


# ---------------------- Public API ---------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint. Returns process exit code."""
    args = _build_parser().parse_args(argv)
    _setup_logging(args.verbose)

    try:
        config = load_batch_config(Path(args.config))
        if config.solver.start_time:
            # A run of this command starts at 0 s; a saved time belongs to a continuation that
            # the application prepares from a verified checkpoint.
            raise ConfigError("solver.start_time: a run of this command starts at 0 s")
    except ConfigError as e:
        logger.error("config error: %s", e)
        return EXIT_CONFIG_ERROR

    try:
        spec, experimental_for_fn, case_form_factor = _resolve_case(
            config, args.case_id, args.fn
        )
    except ConfigError as e:
        logger.error("case resolution error: %s", e)
        return EXIT_CONFIG_ERROR

    if (spec.case_dir / "postProcessing").exists() and not args.force:
        logger.warning(
            "postProcessing/ already exists in %s; skipping "
            "(use --force to rebuild)",
            spec.case_dir,
        )
        return EXIT_OK

    if args.force:
        _clean_run_artifacts(spec.case_dir)

    try:
        manifest = build_case(spec)
    except (STLDetectionError, HydrostaticsGateError, ValueError) as e:
        logger.error("build_case failed: %s", e)
        return EXIT_BUILD_ERROR

    if config.mesh.freeze_levels:
        # GCI grid study: surface the frozen-level / h0-only summary so the
        # operator can confirm the grid before meshing.
        d = manifest.domain
        logger.info(
            "GRID STUDY (freeze_levels): h0=%.6f m (h0_ratio=%s), frozen "
            "hull=(%d %d), fs_inner=%d, fs_outer=%d, collar=%s; "
            "background nx=%d, ny=%d, nz=%d",
            d.h0, config.mesh.h0_ratio_override,
            d.hull_level_min, d.hull_level_max, d.fs_inner_level,
            d.fs_outer_level, d.wl_collar_level, d.nx, d.ny, d.nz,
        )

    if args.skip_solver:
        logger.info(
            "--skip-solver: case dir built at %s but OpenFOAM not invoked",
            spec.case_dir,
        )
        return EXIT_OK

    # Mesh stage + coverage gate (+ one bounded retry). Never solve on a
    # sub-threshold mesh: a collapsed boundary layer would give an
    # unphysical (wrong-low) C_T, so we gate before invoking the solver.
    gate, mesh_seconds = _mesh_and_gate(spec.case_dir, manifest)

    if gate is None or not gate.passed:
        reason = gate.reason if gate is not None else "mesh gate parse error"
        cov = f"{gate.coverage_pct:.1f}%" if gate is not None else "unknown"
        yp = f"{gate.yplus_estimate:.1f}" if gate is not None else "unknown"
        logger.error(
            "mesh gate failed for %s Fn=%s: %s — solve skipped",
            spec.case_id, spec.Fn, reason,
        )
        post = PostResult.skipped(
            [
                f"mesh gate failed (no solve): {reason}",
                f"layer coverage={cov}; y+ estimate={yp}",
            ]
        )
        _write_output_row(
            config=config,
            spec=spec,
            manifest=manifest,
            post=post,
            experimental=experimental_for_fn,
            case_form_factor=case_form_factor,
            case_id=args.case_id,
            run_seconds=mesh_seconds,
        )
        print(_summary_line(spec, post, mesh_seconds))
        return EXIT_MESH_GATE_FAILED

    # Serial global copy of the accepted mesh (gate passed). Acceptance is
    # already decided and is not revisited: a failure is recorded in the
    # case, the solve still runs on the accepted processor meshes, and
    # Allsolve then skips reconstructPar (display-only) with a message.
    reconstruct_seconds, reconstruct_rc = _invoke_script(
        spec.case_dir, RECONSTRUCT_SCRIPT_NAME, RECONSTRUCT_LOG_NAME
    )
    if reconstruct_rc != 0:
        logger.warning(
            "Allreconstruct returned %d; see %s. Reconstructed mesh unavailable "
            "for display; mesh acceptance is unchanged and the solve continues, "
            "but reconstructPar will be skipped.",
            reconstruct_rc,
            spec.case_dir / RECONSTRUCT_LOG_NAME,
        )

    # Solve stage (gate passed).
    solve_seconds, returncode = _invoke_script(
        spec.case_dir, SOLVE_SCRIPT_NAME, SOLVE_LOG_NAME
    )
    run_seconds = mesh_seconds + reconstruct_seconds + solve_seconds
    if returncode != 0:
        logger.error(
            "Allsolve returned %d; see %s. Continuing to post-processing.",
            returncode,
            spec.case_dir / SOLVE_LOG_NAME,
        )

    # Wetted-surface source for C_T normalization: the DECLARED
    # particulars.S when given (validation always; the towing tank
    # normalized its C_T by its own S, so the comparison must use the same
    # reference), else the wetted area computed from the STL at the
    # case's draft. The computed S is recorded in the report notes.
    S_used, S_source = reference_wetted_surface(spec, manifest)

    try:
        post = process_case(
            case_dir=spec.case_dir,
            L_pp_used=manifest.L_pp_used,
            S=S_used,
            U_inlet=manifest.U_inlet,
            rho_water=manifest.rho_water,
            nu_water=manifest.nu_water,
            com_z_initial=manifest.com_z,
            form_factor=case_form_factor,
            solver_mode=manifest.solver_mode,
        )
    except PostProcessingError as e:
        logger.error("process_case failed: %s", e)
        return EXIT_POST_ERROR

    post.notes.append(_s_note(S_used, S_source, manifest.S))
    unavailable = _reconstructed_fields_unavailable(spec)
    if unavailable:
        # Reported apart from the solve's outcome; forces do not need it.
        logger.warning("%s", unavailable)
        post.notes.append(unavailable)

    # Record measured vs estimated hull y+ for traceability (the gate
    # decided pre-solve on the estimate; this is the post-solve check).
    measured_yplus = read_measured_yplus(spec.case_dir)
    if measured_yplus is not None:
        post.notes.append(
            f"measured hull y+ (avg)={measured_yplus:.1f}; "
            f"gate y+ estimate={gate.yplus_estimate:.1f}; "
            f"layer coverage={gate.coverage_pct:.1f}%"
        )
    else:
        post.notes.append(
            f"gate y+ estimate={gate.yplus_estimate:.1f}; "
            f"layer coverage={gate.coverage_pct:.1f}%; measured y+ unavailable"
        )

    _write_output_row(
        config=config,
        spec=spec,
        manifest=manifest,
        post=post,
        experimental=experimental_for_fn,
        case_form_factor=case_form_factor,
        case_id=args.case_id,
        run_seconds=run_seconds,
    )

    print(_summary_line(spec, post, run_seconds))

    return EXIT_RUN_ERROR if returncode != 0 else EXIT_OK


# ---------------------- argparse + logging -------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=command_name("run_case"),
        description=(
            "Build, run, and post-process one (case, Fn) pair. "
            "Reads batch_config.yaml; writes the per-case directory "
            "under cases/batch/ and one output row to outputs/."
        ),
    )
    p.add_argument("--config", required=True, help="Path to batch_config.yaml")
    p.add_argument(
        "--case-id",
        required=True,
        help="case_id of one entry under cases",
    )
    p.add_argument(
        "--fn",
        required=True,
        type=float,
        help="Froude number from the case's fn_sweep",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even if postProcessing/ already exists",
    )
    p.add_argument(
        "--skip-solver",
        action="store_true",
        help="Build case dir + write run scripts but do not invoke OpenFOAM",
    )
    p.add_argument(
        "--verbose",
        action="store_true",
        help="INFO-level logging to stderr (default WARNING)",
    )
    return p


def _setup_logging(verbose: bool) -> None:
    level = logging.INFO if verbose else logging.WARNING
    logging.basicConfig(
        level=level,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


# ---------------------- Case resolution ----------------------------


def resolve_case(
    config: BatchConfig, case_id: str, fn: float, *, case_dir: Path
) -> tuple[CaseSpec, ExperimentalPoint | None, float]:
    """Resolve the complete sweep into an explicitly owned output directory.

    The caller chooses run identity; Fn is never rounded to choose this path.
    The legacy CLI retains its existing directory naming through _resolve_case.
    """
    from dataclasses import replace

    cases = (config.prediction or config.validation).cases
    case = next((c for c in cases if c.case_id == case_id), None)
    if case is None or fn not in case.fn_sweep:
        raise ConfigError("explicit resolution requires an exact saved speed")
    spec, experimental, form_factor = _resolve_case(config, case_id, fn)
    exact = [point for point in case.experimental if point.Fn == fn]
    if exact:
        experimental = exact[0]
    elif len([point for point in case.experimental if abs(point.Fn - fn) < FN_FLOAT_MATCH_TOL]) > 1:
        raise ConfigError("ambiguous experimental point for the selected speed")
    return replace(spec, case_dir=Path(case_dir)), experimental, form_factor


def _resolve_case(
    config: BatchConfig, case_id: str, fn: float
) -> tuple[CaseSpec, ExperimentalPoint, float]:
    """Build a CaseSpec from config + (case_id, fn).

    Returns ``(spec, experimental_point, case_form_factor)``. In
    prediction mode ``experimental_point`` is ``None`` when the config has
    no experimental value at this Fn.
    """
    if config.mode == "prediction":
        return _resolve_prediction_case(config, case_id, fn)
    return _resolve_validation_case(config, case_id, fn)


def _resolve_prediction_case(
    config: BatchConfig, case_id: str, fn: float
) -> tuple[CaseSpec, ExperimentalPoint | None, float]:
    assert config.prediction is not None
    matching = [c for c in config.prediction.cases if c.case_id == case_id]
    if not matching:
        raise ConfigError(f"case_id {case_id!r} not found in cases")
    case = matching[0]
    if not _fn_in_sweep(fn, case.fn_sweep):
        raise ConfigError(
            f"Fn {fn} not in case {case_id!r}'s fn_sweep={case.fn_sweep}"
        )
    matching_exp = [
        p for p in case.experimental if abs(p.Fn - fn) < FN_FLOAT_MATCH_TOL
    ]
    exp_point = matching_exp[0] if matching_exp else None
    spec = CaseSpec(
        case_id=case_id,
        Fn=fn,
        Fn_max=max(case.fn_sweep),
        mode="prediction",
        stl_path=case.stl_path,
        particulars=case.particulars,
        stl_orientation=case.stl_orientation,
        orientation_check=case.orientation_check,
        keel_to_z0=case.keel_to_z0,
        scale_factor=case.scale_factor,
        mesh_preset=config.mesh.preset,
        case_dir=_case_dir_for(case_id, fn),
        mesh_snappy_override=config.mesh.snappy_surface_level,
        mesh_layers_override=config.mesh.boundary_layers,
        mesh_fs_cpw_override=config.mesh.fs_band_cells_per_wavelength,
        mesh_h0_ratio_override=config.mesh.h0_ratio_override,
        mesh_freeze_levels=config.mesh.freeze_levels,
        end_time=config.solver.end_time,
        write_interval=config.solver.write_interval,
        n_cores=config.solver.n_cores,
        motion_mode=config.solver.motion_mode,
        solver_mode=config.solver.solver_mode,
        wave_damping=config.solver.wave_damping,
        form_factor=case.form_factor,
        tolerance_pct=case.tolerance_pct,
        rho_water=case.environment.rho_water,
        nu_water=case.environment.nu_water,
        rho_air=case.environment.rho_air,
        nu_air=case.environment.nu_air,
        g=case.environment.g,
    )
    return spec, exp_point, case.form_factor


def _resolve_validation_case(
    config: BatchConfig, case_id: str, fn: float
) -> tuple[CaseSpec, ExperimentalPoint, float]:
    assert config.validation is not None
    val = config.validation
    matching = [c for c in val.cases if c.case_id == case_id]
    if not matching:
        raise ConfigError(
            f"case_id {case_id!r} not found in validation.cases"
        )
    case = matching[0]
    if not _fn_in_sweep(fn, case.fn_sweep):
        raise ConfigError(
            f"Fn {fn} not in case {case_id!r}'s fn_sweep={case.fn_sweep}"
        )

    matching_exp = [
        p for p in case.experimental if abs(p.Fn - fn) < FN_FLOAT_MATCH_TOL
    ]
    if len(matching_exp) != 1:
        raise ConfigError(
            f"validation case {case_id!r}: expected exactly one "
            f"experimental point at Fn={fn}, found {len(matching_exp)}"
        )
    exp_point = matching_exp[0]

    Fn_max = max(case.fn_sweep)
    case_dir = _case_dir_for(case_id, fn)
    spec = CaseSpec(
        case_id=case_id,
        Fn=fn,
        Fn_max=Fn_max,
        mode="validation",
        stl_path=case.stl_path,
        particulars=case.particulars,
        stl_orientation=case.stl_orientation,
        scale_factor=case.scale_factor,
        mesh_preset=config.mesh.preset,
        case_dir=case_dir,
        mesh_snappy_override=config.mesh.snappy_surface_level,
        mesh_layers_override=config.mesh.boundary_layers,
        mesh_fs_cpw_override=config.mesh.fs_band_cells_per_wavelength,
        mesh_h0_ratio_override=config.mesh.h0_ratio_override,
        mesh_freeze_levels=config.mesh.freeze_levels,
        end_time=config.solver.end_time,
        write_interval=config.solver.write_interval,
        n_cores=config.solver.n_cores,
        motion_mode=config.solver.motion_mode,
        solver_mode=config.solver.solver_mode,
        wave_damping=config.solver.wave_damping,
        form_factor=case.form_factor,
        tolerance_pct=case.tolerance_pct,
        rho_water=case.environment.rho_water,
        nu_water=case.environment.nu_water,
        rho_air=case.environment.rho_air,
        nu_air=case.environment.nu_air,
        g=case.environment.g,
    )
    return spec, exp_point, case.form_factor


def _fn_in_sweep(fn: float, sweep: list[float]) -> bool:
    return any(abs(fn - x) < FN_FLOAT_MATCH_TOL for x in sweep)


def _case_dir_for(case_id: str, fn: float) -> Path:
    """``cases/batch/<case_id>_Fn<nnn>/`` where nnn = round(fn × 1000).

    Path is relative to cwd at invocation time.
    """
    return Path("cases/batch") / f"{case_id}_Fn{round(fn * 1000):03d}"


# ---------------------- Prior-run cleanup --------------------------


def _clean_run_artifacts(case_dir: Path) -> list[Path]:
    """Remove prior-run artifacts from ``case_dir`` before a ``--force`` rebuild.

    Re-running a case over a dirty directory fails two ways: leftover
    ``processor*`` dirs collide with the new blockMesh -> snappyHexMesh
    (hexRef8 crash), and a stale ``postProcessing/.../force.dat`` makes
    OpenFOAM write ``force_0.dat`` on the restart, which ``post.py`` cannot
    resolve. This removes everything a run *generates* while preserving
    everything ``build_case`` *writes* (the case inputs), so the subsequent
    ``build_case`` + the Allmesh/Allsolve scripts start from a clean slate.
    (Also reused between the two mesh-gate attempts to reset the mesh.)

    Removed (if present):
        - ``processor*/`` decomposition directories
        - ``postProcessing/`` (incl. the stale ``force.dat``)
        - numbered time directories (top-level dirs whose name parses as a
          float: ``0``, ``0.001``, ``1`` ...; ``0.orig`` is preserved)
        - ``log.*`` solver/utility logs (incl. ``log.run``)
        - ``.shipcfd_initialised``, the solve script's initialisation marker
        - ``.shipcfd_mesh_reconstruction``, the record of the serial global
          copy of the mesh (it describes a mesh that is removed here)
        - ``constant/polyMesh/`` and ``constant/extendedFeatureEdgeMesh/``
        - ``constant/triSurface/*.eMesh`` (surfaceFeatureExtract output)

    Preserved (build_case inputs, regenerated on rebuild but never deleted
    here): ``0.orig/``, ``system/``, the ``constant/`` dictionaries
    (``transportProperties``, ``turbulenceProperties``, ``g``, ``hRef``,
    ``dynamicMeshDict``), ``constant/triSurface/hull.stl``, and the
    ``Allmesh``/``Allreconstruct``/``Allsolve`` scripts.

    Parameters
    ----------
    case_dir
        The per-case directory. A no-op if it does not exist.

    Returns
    -------
    list[Path]
        The paths that were removed (for logging/tests).
    """
    removed: list[Path] = []
    if not case_dir.is_dir():
        return removed

    def _rm(path: Path) -> None:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        removed.append(path)
        logger.info("cleaned prior-run artifact: %s", path)

    # processor*/ decomposition directories
    for proc in sorted(case_dir.glob("processor*")):
        if proc.is_dir():
            _rm(proc)

    # postProcessing/ (stale force.dat lives here)
    pp = case_dir / "postProcessing"
    if pp.is_dir():
        _rm(pp)

    # Numbered time directories (name parses as float; 0.orig does not).
    for child in sorted(case_dir.iterdir()):
        if not child.is_dir():
            continue
        try:
            float(child.name)
        except ValueError:
            continue
        _rm(child)

    # Solver/utility logs.
    for log_file in sorted(case_dir.glob("log.*")):
        if log_file.is_file():
            _rm(log_file)

    # The solve script's initialisation marker: the processor*/0 fields it
    # vouches for are gone, so the rebuilt mesh must be initialised again.
    marker = case_dir / INIT_MARKER
    if marker.is_file():
        _rm(marker)

    # The record of the mesh's serial global copy goes with the mesh.
    record = case_dir / MESH_RECONSTRUCTION_RECORD
    if record.is_file():
        _rm(record)

    # Mesh artifacts under constant/ (hull.stl and dicts are NOT touched).
    constant = case_dir / "constant"
    for mesh_dir in ("polyMesh", "extendedFeatureEdgeMesh"):
        d = constant / mesh_dir
        if d.is_dir():
            _rm(d)
    tri = constant / "triSurface"
    if tri.is_dir():
        for emesh in sorted(tri.glob("*.eMesh")):
            if emesh.is_file():
                _rm(emesh)

    return removed


# ---------------------- Mesh / gate / solve ------------------------


def _invoke_script(
    case_dir: Path, script_name: str, log_name: str
) -> tuple[float, int]:
    """Invoke ``./<script_name>`` synchronously, capturing stdout+stderr to
    ``case_dir/<log_name>``. Returns (elapsed_seconds, returncode)."""
    log_path = case_dir / log_name
    start = time.monotonic()
    with log_path.open("wb") as logf:
        proc = subprocess.run(
            [f"./{script_name}"],
            cwd=case_dir,
            stdout=logf,
            stderr=logf,
            check=False,
        )
    elapsed = time.monotonic() - start
    return elapsed, proc.returncode


def _mesh_and_gate(
    case_dir: Path, manifest
) -> tuple[MeshGateResult | None, float]:
    """Run the mesh stage, gate on layer coverage + estimated y+, and on
    failure run ONE bounded deterministic retry (fewer layers, more
    iterations). Returns ``(gate_result, elapsed_seconds)``; ``gate_result``
    is ``None`` if the coverage parser raised on the final attempt (a
    mis-parse / absent table — treated by the caller as a gate failure,
    never a silent pass).
    """
    domain = manifest.domain

    elapsed, rc = _invoke_script(case_dir, MESH_SCRIPT_NAME, MESH_LOG_NAME)
    if rc != 0:
        logger.error(
            "Allmesh returned %d; see %s", rc, case_dir / MESH_LOG_NAME
        )
    gate = _gate_after_mesher(case_dir, domain.yplus_estimate, rc)
    if gate is not None and gate.passed:
        return gate, elapsed

    # One bounded fallback: drop nSurfaceLayers and raise nLayerIter.
    logger.warning(
        "mesh gate did not pass (%s); retrying once with "
        "nSurfaceLayers=%d, nLayerIter=%d",
        gate.reason if gate is not None else "parse error",
        MESH_RETRY_N_LAYERS,
        MESH_RETRY_N_LAYER_ITER,
    )
    _clean_run_artifacts(case_dir)
    rewrite_snappy_for_retry(
        case_dir, domain, MESH_RETRY_N_LAYERS, MESH_RETRY_N_LAYER_ITER
    )
    elapsed2, rc2 = _invoke_script(case_dir, MESH_SCRIPT_NAME, MESH_LOG_NAME)
    if rc2 != 0:
        logger.error("Allmesh (retry) returned %d", rc2)
    yplus_retry = estimate_hull_yplus(
        domain, manifest.L_pp_used, manifest.nu_water, MESH_RETRY_N_LAYERS
    )
    gate = _gate_after_mesher(case_dir, yplus_retry, rc2)
    return gate, elapsed + elapsed2


def _gate_after_mesher(
    case_dir: Path, yplus_estimate: float, returncode: int
) -> MeshGateResult | None:
    """A log-based pass cannot override a failed mesher process."""
    from dataclasses import replace

    gate = _safe_gate(case_dir, yplus_estimate)
    if gate is not None and returncode != 0:
        return replace(
            gate, passed=False,
            reason=f"Allmesh exited with status {returncode}; log checks: {gate.reason}",
        )
    return gate


def _safe_gate(case_dir: Path, yplus_estimate: float) -> MeshGateResult | None:
    """Evaluate the mesh gate, mapping a :class:`MeshGateError` (mis-parse /
    missing table) to ``None`` so the caller can treat it as a failure
    rather than crashing the run."""
    try:
        return evaluate_mesh_gate(case_dir, yplus_estimate)
    except MeshGateError as e:
        logger.error("mesh gate parse error: %s", e)
        return None


def _reconstructed_fields_unavailable(spec: CaseSpec) -> str | None:
    """Note for a parallel case whose reconstructPar was skipped, else None."""
    if spec.n_cores <= 1:
        return None
    record = spec.case_dir / MESH_RECONSTRUCTION_RECORD
    recorded = record.read_text().strip() if record.is_file() else None
    if recorded == "succeeded":
        return None
    return (
        "reconstructed mesh and fields unavailable: reconstructParMesh -constant "
        + ("failed" if recorded == "failed" else "has no recorded outcome")
        + ", so reconstructPar was skipped; parallel results remain in "
        "processor*/ (force histories do not need them)"
    )


# ---------------------- Output dispatch ----------------------------


def _write_output_row(
    config: BatchConfig,
    spec: CaseSpec,
    manifest,
    post,
    experimental: ExperimentalPoint | None,
    case_form_factor: float,
    case_id: str,
    run_seconds: float,
) -> None:
    """Write the report row for this (case, Fn).

    Validation: ``<output_dir>/validation_<case_id>_report.csv``.
    Prediction: ``<output_dir>/prediction_<case_id>_report.csv``, with the
    comparison columns empty when there is no experimental value.
    """
    S_used, S_source = reference_wetted_surface(spec, manifest)
    if config.mode == "prediction":
        assert config.prediction is not None
        report_csv = report_csv_path(config, case_id)
        write_validation_row(
            manifest=manifest,
            post=post,
            experimental_C_T=(
                experimental.C_T_e3 / 1000.0 if experimental is not None else None
            ),
            experimental_R_T_N=(
                experimental.R_T_N if experimental is not None else None
            ),
            tolerance_pct=spec.tolerance_pct,
            output_csv=report_csv,
            run_seconds=run_seconds,
            form_factor=case_form_factor,
            S_used=S_used,
            S_source=S_source,
        )
        return
    assert config.validation is not None
    assert experimental is not None
    report_csv = report_csv_path(config, case_id)
    write_validation_row(
        manifest=manifest,
        post=post,
        experimental_C_T=experimental.C_T_e3 / 1000.0,
        experimental_R_T_N=experimental.R_T_N,
        tolerance_pct=spec.tolerance_pct,
        output_csv=report_csv,
        run_seconds=run_seconds,
        form_factor=case_form_factor,
        S_used=S_used,
        S_source=S_source,
    )


def report_csv_path(config: BatchConfig, case_id: str) -> Path:
    """Report CSV for ``case_id``: ``<output_dir>/<mode>_<case_id>_report.csv``."""
    if config.mode == "prediction":
        assert config.prediction is not None
        return config.prediction.output_dir / f"prediction_{case_id}_report.csv"
    assert config.validation is not None
    return config.validation.output_dir / f"validation_{case_id}_report.csv"


def _s_note(S_used: float, S_source: str, S_computed: float) -> str:
    """Notes text recording which area normalised C_T."""
    if S_source == "declared":
        return (
            f"C_T normalized by declared S={S_used:.6g} m^2; "
            f"computed S={S_computed:.6g} m^2"
        )
    return f"C_T normalized by computed S={S_used:.6g} m^2 (no declared S)"


# ---------------------- Summary ------------------------------------


def _summary_line(spec: CaseSpec, post, run_seconds: float) -> str:
    return (
        f"case_id={spec.case_id} Fn={spec.Fn} "
        f"C_T={post.C_T:.3e} converged={post.converged} "
        f"run_seconds={run_seconds:.1f}"
    )


if __name__ == "__main__":
    sys.exit(main())
