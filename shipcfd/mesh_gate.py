# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Mesh-coverage gate — the meshing analogue of the hydrostatics 3% gate.

A reusable pipeline stage that runs after the mesh stage (Allmesh) and
before the solve stage (Allsolve) on EVERY hull, so a collapsed boundary
layer never reaches the solver. It gates on three signals:

- **Layer coverage %** — parsed from ``log.snappyHexMesh`` (the snappy
  "patch / faces / layers / overall thickness" summary table). Defined as
  ``layers_mesh / layers_target × 100`` for the hull patch — the
  area-weighted average number of prism layers actually added, as a
  fraction of the requested ``nSurfaceLayers``.
- **Estimated cell-centre y+** — computed pre-solve by
  :mod:`shipcfd.domain` from the near-wall cell size and ITTC-57 friction
  (``DomainConfig.yplus_estimate``). True y+ needs the flow field, so the
  gate decides on the estimate; the *measured* hull y+ is recorded in the
  output notes post-solve via :func:`read_measured_yplus`.

- **Mesh validity** — parsed from ``log.checkMesh`` (when present). The
  gate HARD-FAILS on any zero-or-negative-volume cell: such a mesh is
  unsolvable, whatever its layer coverage. Other checkMesh failures
  (skewness, non-orthogonality, …) are reported as non-fatal warnings.

Gate: ``coverage ≥ 80%`` AND ``y+ ∈ [30, 300]`` AND ``negative-volume
cells == 0``.

Robustness (this gate runs on the whole batch): the coverage parser
**raises** :class:`MeshGateError` if the snappy log is missing or its
layer-summary table / hull row cannot be found. It never silently returns
0% or 100% — a silent mis-parse would skip good hulls or pass bad ones.
"""

from __future__ import annotations

from shipcfd import command_name

import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path

from shipcfd.meshing import HULL_PATCH_NAME

logger = logging.getLogger(__name__)


# ---------------------- Gate thresholds (flagged constants) --------

MESH_COVERAGE_MIN_PCT = 80.0  # layer coverage pass threshold
MESH_YPLUS_BAND = (30.0, 300.0)  # acceptable cell-centre y+ band
MESH_RETRY_N_LAYERS = 3  # fallback nSurfaceLayers (from 5)
MESH_RETRY_N_LAYER_ITER = 90  # fallback nLayerIter (from 50)

# ---------------------- File layout --------------------------------

SNAPPY_LOG_NAME = "log.snappyHexMesh"
CHECKMESH_LOG_NAME = "log.checkMesh"
YPLUS_SUBDIR = "postProcessing/yPlus"
YPLUS_FILENAME = "yPlus.dat"

# checkMesh (like every OpenFOAM utility) prints a bare "End" line on clean
# termination. A log without it means the mesh check aborted mid-run (crash,
# killed job, truncated redirect), so its verdict is untrustworthy and the
# parser raises rather than reading a partial report. The marker is matched on
# the stripped line.
CHECKMESH_END_MARKER = "End"


# ---------------------- Errors -------------------------------------


class MeshGateError(Exception):
    """Raised when the snappy layer-coverage table cannot be parsed.

    Deliberately loud: the gate must never guess coverage. The caller
    treats this as a gate failure (skip the solve), recording the reason.
    """


# ---------------------- Result dataclasses -------------------------


@dataclass(frozen=True)
class LayerCoverage:
    """Parsed hull-patch layer summary from ``log.snappyHexMesh``."""

    coverage_pct: float  # layers_mesh / layers_target × 100
    total_faces: int  # hull patch face count
    layers_target: int  # requested nSurfaceLayers
    layers_mesh: float  # area-weighted mean layers actually added


@dataclass(frozen=True)
class CheckMeshResult:
    """Parsed validity summary from ``log.checkMesh``.

    ``mesh_ok`` mirrors checkMesh's own verdict (``failed_checks == 0``).
    ``negative_volume_cells`` is the load-bearing field for the gate: a mesh
    with any zero-or-negative-volume cell is categorically unsolvable. The
    quality metrics (non-orthogonality, skewness) are informational — they
    degrade accuracy but do not stop the solver.
    """

    failed_checks: int
    negative_volume_cells: int
    min_negative_volume: float | None
    max_non_ortho: float | None
    max_skewness: float | None
    mesh_ok: bool
    n_cells: int | None = None  # "cells:" in the mesh stats; informational


@dataclass(frozen=True)
class MeshGateResult:
    """Outcome of :func:`evaluate_mesh_gate`."""

    coverage_pct: float
    yplus_estimate: float
    passed: bool
    reason: str  # "pass" or a human-readable failure summary


# ---------------------- Public API ---------------------------------


def parse_layer_coverage(
    log_path: Path, patch_name: str = HULL_PATCH_NAME
) -> LayerCoverage:
    """Parse the snappy layer-addition summary table for ``patch_name``.

    The table snappy prints near the end of layer addition::

        patch faces        layers        overall thickness
                      target   mesh     [m]       [%]
        ----- -----    -----    ----     ---       ---
        hull 27438    3        2.87     0.0196    95.6

    Coverage is ``layers_mesh / layers_target × 100`` (here 2.87/3 = 95.6%).

    Raises
    ------
    MeshGateError
        If the log is missing, the summary header is absent, or the
        ``patch_name`` row is not found / not numeric. Never guesses.
    """
    if not log_path.is_file():
        raise MeshGateError(f"snappy log not found: {log_path}")

    lines = log_path.read_text(errors="replace").splitlines()

    # Anchor on the LAST summary header (the final layer iteration).
    header_idx: int | None = None
    for i, line in enumerate(lines):
        s = line.strip()
        if (
            s.startswith("patch")
            and "faces" in s
            and "layers" in s
            and "overall thickness" in s
        ):
            header_idx = i
    if header_idx is None:
        raise MeshGateError(
            f"layer-coverage summary table not found in {log_path} "
            f"(no 'patch ... layers ... overall thickness' header). "
            f"Refusing to guess coverage."
        )

    # Scan the rows following the header for the patch's data row.
    for line in lines[header_idx + 1 : header_idx + 50]:
        toks = line.strip().split()
        if len(toks) < 4 or toks[0] != patch_name:
            continue
        try:
            faces = float(toks[1])
            target = float(toks[2])
            mesh = float(toks[3])
        except ValueError:
            # Sub-header ("target mesh ...") or dashes — keep scanning.
            continue
        if target <= 0:
            raise MeshGateError(
                f"layer target {target} for patch {patch_name!r} in "
                f"{log_path} is non-positive; cannot compute coverage."
            )
        coverage = mesh / target * 100.0
        return LayerCoverage(
            coverage_pct=coverage,
            total_faces=int(faces),
            layers_target=int(target),
            layers_mesh=mesh,
        )

    raise MeshGateError(
        f"patch {patch_name!r} not found in the layer-coverage table of "
        f"{log_path}. Refusing to guess coverage."
    )


# checkMesh report lines. Matched on the STRIPPED, asterisk-trimmed line
# (checkMesh prefixes failures with a varying number of leading '*' and
# indentation), so we never anchor to column 0. See _clean_checkmesh_line.
_CM_NUM = r"[-+0-9.eE]+"
_CM_FAILED = re.compile(r"^Failed\s+(\d+)\s+mesh checks\.")
_CM_NEGVOL = re.compile(
    r"^Zero or negative cell volume detected\.\s+"
    r"Minimum negative volume:\s*(?P<vol>" + _CM_NUM + r"),\s*"
    r"Number of negative volume cells:\s*(?P<n>\d+)"
)
_CM_NONORTHO = re.compile(
    r"^Mesh non-orthogonality Max:\s*(?P<max>" + _CM_NUM + r")\s+average:"
)
_CM_CELLS = re.compile(r"^cells:\s*(?P<n>\d+)$")
_CM_SKEW = re.compile(
    r"^Max skewness\s*=\s*(?P<max>" + _CM_NUM + r"),\s*\d+\s+highly skew faces"
)


def _clean_checkmesh_line(line: str) -> str:
    """Strip surrounding whitespace and any leading ``*`` markers so the
    regexes match regardless of checkMesh's failure indentation/asterisks."""
    return line.strip().lstrip("*").strip()


def parse_checkmesh(log_path: Path) -> CheckMeshResult:
    """Parse an OpenFOAM ``log.checkMesh`` into a :class:`CheckMeshResult`.

    Mirrors :func:`parse_layer_coverage`: stripped-line matching, loud
    failure. Recognised lines (matched on the stripped, asterisk-trimmed
    line — leading whitespace and ``*`` markers vary)::

        Failed <N> mesh checks.
        Zero or negative cell volume detected.  Minimum negative volume: <F>,
            Number of negative volume cells: <N>
        Mesh non-orthogonality Max: <F> average: <G>
        Max skewness = <F>, <N> highly skew faces detected
        cells: <N>

    ``mesh_ok`` is ``failed_checks == 0``. Absent fields stay ``None``/``0``.

    Raises
    ------
    MeshGateError
        If the file is missing/unreadable, or does not contain checkMesh's
        end marker (:data:`CHECKMESH_END_MARKER`) — an aborted/truncated log
        whose verdict cannot be trusted. Never guesses validity.
    """
    if not log_path.is_file():
        raise MeshGateError(f"checkMesh log not found: {log_path}")

    lines = log_path.read_text(errors="replace").splitlines()

    failed_checks = 0
    negative_volume_cells = 0
    min_negative_volume: float | None = None
    max_non_ortho: float | None = None
    max_skewness: float | None = None
    n_cells: int | None = None
    saw_end = False

    for raw in lines:
        s = _clean_checkmesh_line(raw)
        if not s:
            continue
        if s == CHECKMESH_END_MARKER:
            saw_end = True
            continue
        m = _CM_FAILED.match(s)
        if m:
            failed_checks = int(m.group(1))
            continue
        m = _CM_NEGVOL.match(s)
        if m:
            min_negative_volume = float(m.group("vol"))
            negative_volume_cells = int(m.group("n"))
            continue
        m = _CM_NONORTHO.match(s)
        if m:
            max_non_ortho = float(m.group("max"))
            continue
        m = _CM_SKEW.match(s)
        if m:
            max_skewness = float(m.group("max"))
            continue
        m = _CM_CELLS.match(s)
        if m:
            n_cells = int(m.group("n"))
            continue

    if not saw_end:
        raise MeshGateError(
            f"checkMesh log {log_path} has no {CHECKMESH_END_MARKER!r} end "
            f"marker — the mesh check aborted or the log is truncated; its "
            f"validity verdict cannot be trusted. Refusing to guess."
        )

    return CheckMeshResult(
        failed_checks=failed_checks,
        negative_volume_cells=negative_volume_cells,
        min_negative_volume=min_negative_volume,
        max_non_ortho=max_non_ortho,
        max_skewness=max_skewness,
        mesh_ok=(failed_checks == 0),
        n_cells=n_cells,
    )


def evaluate_mesh_gate(
    case_dir: Path,
    yplus_estimate: float,
    *,
    patch_name: str = HULL_PATCH_NAME,
    coverage_min: float = MESH_COVERAGE_MIN_PCT,
    yplus_band: tuple[float, float] = MESH_YPLUS_BAND,
    checkmesh_log_name: str = CHECKMESH_LOG_NAME,
) -> MeshGateResult:
    """Gate a meshed case on layer coverage + estimated y+ + mesh validity.

    Pass iff ``coverage_pct ≥ coverage_min`` AND ``yplus_estimate`` is in
    ``yplus_band`` AND the mesh carries **no negative-volume cells**.

    Mesh validity is read from ``case_dir / checkmesh_log_name`` **when that
    log is present** (``Allmesh`` runs ``checkMesh``). Only
    ``negative_volume_cells > 0`` blocks the solve, because a mesh with
    negative volumes is unsolvable. Every other checkMesh failure (skewness,
    non-orthogonality, aspect ratio, …) is reported as a **non-fatal warning**
    appended to the reason and does NOT fail the gate: those metrics degrade
    accuracy, and ``meshQualityDict`` bounds them during meshing.

    Propagates :class:`MeshGateError` from either parser (a parse failure —
    including a truncated checkMesh log — is a gate failure for the caller,
    never a silent pass).
    """
    coverage = parse_layer_coverage(case_dir / SNAPPY_LOG_NAME, patch_name)
    y_lo, y_hi = yplus_band

    checkmesh_path = case_dir / checkmesh_log_name
    checkmesh = parse_checkmesh(checkmesh_path) if checkmesh_path.is_file() else None

    coverage_ok = coverage.coverage_pct >= coverage_min
    yplus_ok = y_lo <= yplus_estimate <= y_hi
    negative_ok = checkmesh is None or checkmesh.negative_volume_cells == 0
    passed = coverage_ok and yplus_ok and negative_ok

    reasons: list[str] = []
    warnings: list[str] = []
    if not coverage_ok:
        reasons.append(
            f"layer coverage {coverage.coverage_pct:.1f}% < {coverage_min:.0f}%"
        )
    if not yplus_ok:
        reasons.append(
            f"y+ estimate {yplus_estimate:.1f} outside [{y_lo:.0f}, {y_hi:.0f}]"
        )
    if checkmesh is not None and checkmesh.negative_volume_cells > 0:
        reasons.append(
            f"checkMesh: {checkmesh.negative_volume_cells} negative-volume "
            f"cells (min volume {checkmesh.min_negative_volume}); the solver "
            f"cannot run on this mesh"
        )
    elif checkmesh is not None and checkmesh.failed_checks > 0:
        # Non-fatal quality failures — pass but surface them.
        metrics = []
        if checkmesh.max_non_ortho is not None:
            metrics.append(f"maxNonOrtho={checkmesh.max_non_ortho}")
        if checkmesh.max_skewness is not None:
            metrics.append(f"maxSkewness={checkmesh.max_skewness}")
        detail = f" [{', '.join(metrics)}]" if metrics else ""
        warnings.append(
            f"checkMesh flagged {checkmesh.failed_checks} failed check(s)"
            f"{detail} but no negative volumes — non-fatal"
        )

    if passed:
        reason = "pass" if not warnings else "pass; " + "; ".join(warnings)
    else:
        reason = "; ".join(reasons + warnings)

    logger.info(
        "mesh gate %s: coverage=%.1f%% (target %d layers, mesh %.2f), "
        "y+ est=%.1f, checkMesh neg-vol=%s — %s",
        "PASS" if passed else "FAIL",
        coverage.coverage_pct,
        coverage.layers_target,
        coverage.layers_mesh,
        yplus_estimate,
        "n/a" if checkmesh is None else checkmesh.negative_volume_cells,
        reason,
    )
    return MeshGateResult(
        coverage_pct=coverage.coverage_pct,
        yplus_estimate=yplus_estimate,
        passed=passed,
        reason=reason,
    )


def read_measured_yplus(
    case_dir: Path, patch_name: str = HULL_PATCH_NAME
) -> float | None:
    """Read the measured average hull y+ from the ``yPlus`` function object
    (``postProcessing/yPlus/<time>/yPlus.dat``), latest time.

    Post-solve, informational (recorded in the output notes). Lenient:
    returns ``None`` if the file is absent or unparseable — unlike the
    coverage parser, a missing measured y+ must not fail anything.
    """
    base = case_dir / YPLUS_SUBDIR
    if not base.is_dir():
        return None
    time_dirs: list[tuple[float, Path]] = []
    for d in base.iterdir():
        if not d.is_dir():
            continue
        try:
            time_dirs.append((float(d.name), d / YPLUS_FILENAME))
        except ValueError:
            continue
    time_dirs.sort(key=lambda t: t[0])
    for _, dat in reversed(time_dirs):
        if not dat.is_file():
            continue
        average = _last_yplus_average(dat, patch_name)
        if average is not None:
            return average
    return None


def read_measured_yplus_summary(
    case_dir: Path, patch_name: str = HULL_PATCH_NAME
) -> dict | None:
    """Latest measured hull min/max/mean, with its actual time and source file.

    Informational only: an absent measurement never becomes an estimated
    measurement or a mesh-gate pass. Row values must be finite and ordered.
    """
    root = Path(case_dir)
    segments = []
    for dat in (root / YPLUS_SUBDIR).glob(f"*/{YPLUS_FILENAME}"):
        try:
            start = float(dat.parent.name)
        except ValueError:
            continue
        if math.isfinite(start) and start >= 0:
            segments.append((start, dat))
    # Match the CLI reader: the newest restart segment supersedes old writes,
    # even when an interrupted prior segment advanced beyond its checkpoint.
    for _, dat in sorted(segments, reverse=True):
        latest = None
        if not dat.is_file() or dat.is_symlink():
            continue
        try:
            with dat.open(errors="replace") as stream:
                for line in stream:
                    parts = line.split()
                    if len(parts) != 5 or parts[1] != patch_name:
                        continue
                    try:
                        time, minimum, maximum, mean = (
                            float(parts[i]) for i in (0, 2, 3, 4)
                        )
                    except ValueError:
                        continue
                    if not all(
                        math.isfinite(v) for v in (time, minimum, maximum, mean)
                    ) or not (time >= 0 and 0 <= minimum <= mean <= maximum):
                        continue
                    latest = {
                        "minimum": minimum,
                        "maximum": maximum,
                        "mean": mean,
                        "time": time,
                        "source": dat.relative_to(root).as_posix(),
                        "patch": patch_name,
                    }
        except OSError:
            continue
        if latest is not None:
            return latest
    return None


# ---------------------- Private helpers ----------------------------


# yPlus.dat data line: "<time>  <patch>  <min>  <max>  <average>".
_YPLUS_NUM = r"[-+0-9.eE]+"
_YPLUS_LINE = re.compile(
    rf"^\s*{_YPLUS_NUM}\s+(?P<patch>\S+)\s+{_YPLUS_NUM}\s+{_YPLUS_NUM}\s+"
    rf"(?P<avg>{_YPLUS_NUM})\s*$"
)


def _last_yplus_average(dat_path: Path, patch_name: str) -> float | None:
    """Return the last ``average`` value for ``patch_name`` in a yPlus.dat,
    or ``None`` if not found/parseable."""
    result: float | None = None
    for raw in dat_path.read_text(errors="replace").splitlines():
        if raw.lstrip().startswith("#"):
            continue
        m = _YPLUS_LINE.match(raw)
        if m and m.group("patch") == patch_name:
            try:
                result = float(m.group("avg"))
            except ValueError:
                continue
    return result


# ---------------------- CLI (gate an existing mesh) -----------------


def main(argv: list[str] | None = None) -> int:
    """Evaluate the mesh gate on an already-meshed case directory.

    Thin wrapper for meshes built outside ``run_case`` (e.g. with
    ``scripts/run_mesh.sh``), same pattern as ``python -m shipcfd.post``:
    the case is resolved from the config, ``build_case`` is re-run into a
    throwaway directory purely to obtain the deterministic y+ estimate
    (the meshed case directory is never modified), then
    :func:`evaluate_mesh_gate` reads ``log.snappyHexMesh`` and
    ``log.checkMesh`` from the case. ``case_id`` and Fn are parsed from
    the directory name ``<case_id>_Fn<nnn>``.

    ``--n-surface-layers`` re-scores the y+ estimate for a mesh built with
    a different prism-layer count (e.g. the retry's 3 layers) via the
    existing :func:`shipcfd.domain.estimate_hull_yplus`.

    CLI::

        python -m shipcfd.mesh_gate --config <config.yaml> \\
            --case-dir cases/batch/<case_id>_Fn<nnn> [--n-surface-layers N]

    Exit codes as ``run_case``: 0 pass, 1 config error, 2 build error,
    5 gate failed (including an unparseable log).
    """
    import argparse
    import dataclasses
    import tempfile

    from shipcfd.case_builder import HydrostaticsGateError, build_case
    from shipcfd.config import ConfigError, load_batch_config
    from shipcfd.domain import estimate_hull_yplus
    from shipcfd.run_case import (
        EXIT_BUILD_ERROR,
        EXIT_CONFIG_ERROR,
        EXIT_MESH_GATE_FAILED,
        EXIT_OK,
        _resolve_case,
        _setup_logging,
    )
    from shipcfd.stl_io import STLDetectionError

    p = argparse.ArgumentParser(
        prog=command_name("mesh_gate"),
        description=(
            "Evaluate the mesh gate (layer coverage, estimated y+, "
            "negative-volume cells) on an already-meshed case directory."
        ),
    )
    p.add_argument("--config", required=True, help="The config the case was built from")
    p.add_argument(
        "--case-dir",
        required=True,
        help="Meshed case directory, named <case_id>_Fn<nnn>",
    )
    p.add_argument(
        "--n-surface-layers",
        type=int,
        default=None,
        help="Prism-layer count the mesh was built with, if not the preset's",
    )
    p.add_argument("--verbose", action="store_true", help="INFO-level logging")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)

    case_dir = Path(args.case_dir)
    m = re.fullmatch(r"(.+)_Fn(\d{3})", case_dir.name)
    if m is None:
        logger.error("case directory name %r is not <case_id>_Fn<nnn>", case_dir.name)
        return EXIT_CONFIG_ERROR
    case_id, fn = m.group(1), int(m.group(2)) / 1000.0

    try:
        config = load_batch_config(Path(args.config))
        spec, _, _ = _resolve_case(config, case_id, fn)
    except ConfigError as e:
        logger.error("config error: %s", e)
        return EXIT_CONFIG_ERROR

    with tempfile.TemporaryDirectory() as tmp:
        try:
            manifest = build_case(
                dataclasses.replace(spec, case_dir=Path(tmp) / case_dir.name)
            )
        except (STLDetectionError, HydrostaticsGateError, ValueError) as e:
            logger.error("build_case failed: %s", e)
            return EXIT_BUILD_ERROR

    domain = manifest.domain
    if args.n_surface_layers is not None:
        yplus = estimate_hull_yplus(
            domain, manifest.L_pp_used, manifest.nu_water, args.n_surface_layers
        )
    else:
        yplus = domain.yplus_estimate

    try:
        gate = evaluate_mesh_gate(case_dir, yplus)
    except MeshGateError as e:
        print(f"mesh gate: FAIL (log parse error: {e})")
        return EXIT_MESH_GATE_FAILED
    print(
        f"mesh gate: {'PASS' if gate.passed else 'FAIL'} — "
        f"layer coverage={gate.coverage_pct:.1f}%, "
        f"y+ estimate={gate.yplus_estimate:.1f}; {gate.reason}"
    )
    return EXIT_OK if gate.passed else EXIT_MESH_GATE_FAILED


if __name__ == "__main__":
    import sys

    sys.exit(main())
