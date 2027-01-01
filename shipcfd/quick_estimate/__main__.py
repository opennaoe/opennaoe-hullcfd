# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Command line of the Quick estimate, for one case and one speed.

    python -m shipcfd.quick_estimate prepare --config C --case-id ID --fn FN --case-dir DIR
    python -m shipcfd.quick_estimate mesh --case-dir DIR
    python -m shipcfd.quick_estimate solve --case-dir DIR
    python -m shipcfd.quick_estimate read --case-dir DIR [--report FILE]
    python -m shipcfd.quick_estimate run --config C --case-id ID --fn FN --case-dir DIR

``prepare`` builds the free-surface case of the configuration and turns it into the double
body, and writes the case record ``quick_case.json``. ``mesh`` runs the mesher and the mesh
check (layer coverage at least 80 % and no negative-volume cells) and writes
``quick_mesh.json``; ``solve`` runs ``simpleFoam`` on an accepted mesh; ``read`` writes the
result ``quick_result.json`` and the report. ``run`` does all four. OpenFOAM v2412 must be on
the PATH (its ``etc/bashrc`` sourced) for ``mesh`` and ``solve``; the case runs on the number
of cores of its configuration.

Exit codes: 0 done (``read``: an estimate was stated); 1 input refused; 2 a program failed;
3 the mesh was not accepted; 4 the result states no estimate.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from shipcfd import command_name
from shipcfd.quick_estimate import RECIPE_ID

CASE_RECORD = "quick_case.json"
MESH_RECORD = "quick_mesh.json"
RESULT = "quick_result.json"
REPORT = "quick_report.html"
CASE_SCHEMA = "shipcfd.quick-case/1"

EXIT_OK, EXIT_INPUT, EXIT_PROGRAM, EXIT_MESH, EXIT_NO_ESTIMATE = 0, 1, 2, 3, 4


class CommandError(Exception):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


def _write_json(path: Path, value: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True, allow_nan=False) + "\n")
    tmp.replace(path)


def _read_json(path: Path, what: str) -> dict:
    if not path.is_file():
        raise CommandError(f"{path} not found: {what}", EXIT_INPUT)
    return json.loads(path.read_text())


def prepare(config: Path, case_id: str, fn: float, case_dir: Path) -> dict:
    """Build the double-body case and its record. Nothing is left on a failure."""
    from shipcfd.case_builder import build_case, reference_wetted_surface
    from shipcfd.config import load_batch_config
    from shipcfd.quick_estimate.case import make_double_body
    from shipcfd.quick_estimate.result import sha256
    from shipcfd.report import tool_version
    from shipcfd.run_case import resolve_case

    case_dir = Path(case_dir)
    if case_dir.exists():
        raise CommandError(f"{case_dir} exists; choose a new folder", EXIT_INPUT)
    cfg = load_batch_config(Path(config))
    spec, experimental, _ff = resolve_case(cfg, case_id, fn, case_dir=case_dir)
    try:
        manifest = build_case(spec)
        domain, mesh, files = make_double_body(case_dir, manifest, mesh_preset=spec.mesh_preset)
        S, S_source = reference_wetted_surface(spec, manifest)
        record = {
            "schema": CASE_SCHEMA,
            "recipe_id": RECIPE_ID,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "tool_version": tool_version(),
            "identity": {
                "case_id": spec.case_id, "Fn": spec.Fn, "U": manifest.U_inlet,
                "L_pp": manifest.L_pp_used, "length_basis": manifest.length_basis,
                "B": manifest.B_computed,
                "T": manifest.T_used if manifest.T_used else manifest.T_computed,
                "S": S, "S_source": S_source, "rho_water": manifest.rho_water,
                "nu_water": manifest.nu_water, "Re": manifest.Re,
                "mesh_preset": spec.mesh_preset,
            },
            "n_cores": spec.n_cores,
            "measured_C_T": None if experimental is None else experimental.C_T_e3 / 1000.0,
            "prepared_hull_sha256": sha256(case_dir / "constant/triSurface/hull.stl"),
            "declared_iterations": mesh["recipe"]["iterations"],
            "case": mesh,
            "files": [p.relative_to(case_dir).as_posix() for p in files],
        }
        _write_json(case_dir / CASE_RECORD, record)
        return record
    except Exception:
        shutil.rmtree(case_dir, ignore_errors=True)
        raise


def _command(argv: list[str], case_dir: Path, log: str) -> float:
    start = time.monotonic()
    with (case_dir / log).open("wb") as out:
        rc = subprocess.run(argv, cwd=case_dir, stdout=out, stderr=subprocess.STDOUT,
                            check=False).returncode
    if rc != 0:
        program = argv[3] if argv[0] == "mpirun" else argv[0]
        raise CommandError(f"{program} failed (exit {rc}); see {case_dir / log}", EXIT_PROGRAM)
    return time.monotonic() - start


def _parallel(n: int, *argv: str) -> list[str]:
    return ["mpirun", "-np", str(n), *argv, "-parallel"] if n > 1 else list(argv)


def mesh(case_dir: Path) -> dict:
    """Mesh the case and check the mesh."""
    from shipcfd.quick_estimate.gate import check_mesh

    case_dir = Path(case_dir)
    record = _read_json(case_dir / CASE_RECORD, "prepare the case first")
    n = int(record["n_cores"])
    seconds = 0.0
    seconds += _command(["surfaceFeatureExtract"], case_dir, "log.surfaceFeatureExtract")
    seconds += _command(["blockMesh"], case_dir, "log.blockMesh")
    if n > 1:
        seconds += _command(["decomposePar"], case_dir, "log.decomposePar")
    seconds += _command(_parallel(n, "snappyHexMesh", "-overwrite"), case_dir,
                        "log.snappyHexMesh")
    for target in (sorted(case_dir.glob("processor[0-9]*")) if n > 1 else [case_dir]):
        shutil.rmtree(target / "0", ignore_errors=True)
        shutil.copytree(case_dir / "0.orig", target / "0")
    seconds += _command(_parallel(n, "checkMesh", "-latestTime"), case_dir, "log.checkMesh")
    gate = check_mesh(case_dir, record["case"]["mesh"]["yplus_estimate"])
    out = {"gate": gate, "wall_seconds": seconds, "n_cores": n}
    _write_json(case_dir / MESH_RECORD, out)
    if not gate["passed"]:
        raise CommandError(f"mesh not accepted: {gate['reason']}", EXIT_MESH)
    return out


def solve(case_dir: Path) -> dict:
    case_dir = Path(case_dir)
    record = _read_json(case_dir / CASE_RECORD, "prepare the case first")
    meshed = _read_json(case_dir / MESH_RECORD, "mesh the case first")
    if not meshed["gate"]["passed"]:
        raise CommandError("the mesh was not accepted; no solve", EXIT_MESH)
    n = int(record["n_cores"])
    seconds = _command(_parallel(n, "simpleFoam"), case_dir, "log.simpleFoam")
    meshed["solve_wall_seconds"] = seconds
    _write_json(case_dir / MESH_RECORD, meshed)
    return meshed


def read(case_dir: Path, report: Path | None = None) -> dict:
    from shipcfd.quick_estimate import reading as qr
    from shipcfd.quick_estimate.report import render_html
    from shipcfd.quick_estimate.result import build_result, summary_line

    case_dir = Path(case_dir)
    record = _read_json(case_dir / CASE_RECORD, "prepare the case first")
    meshed = (json.loads((case_dir / MESH_RECORD).read_text())
              if (case_dir / MESH_RECORD).is_file() else {})
    result = build_result(
        case_dir, record["identity"], declared_iterations=record["declared_iterations"],
        hull_sha256=record["prepared_hull_sha256"], mesh_gate=meshed.get("gate"),
        yplus_estimate=record["case"]["mesh"]["yplus_estimate"],
        measured=record.get("measured_C_T"))
    _write_json(case_dir / RESULT, result)
    page = render_html(result, qr.force_history(case_dir))
    (report or case_dir / REPORT).write_text(page)
    print(summary_line(result))
    return result


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=command_name("quick_estimate"),
                                description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("prepare", "run"):
        s = sub.add_parser(name)
        s.add_argument("--config", required=True, type=Path)
        s.add_argument("--case-id", required=True)
        s.add_argument("--fn", required=True, type=float)
        s.add_argument("--case-dir", required=True, type=Path)
    for name in ("mesh", "solve"):
        sub.add_parser(name).add_argument("--case-dir", required=True, type=Path)
    s = sub.add_parser("read")
    s.add_argument("--case-dir", required=True, type=Path)
    s.add_argument("--report", type=Path, default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    from shipcfd.config import ConfigError
    from shipcfd.quick_estimate.case import QuickCaseError

    args = _parser().parse_args(argv)
    try:
        if args.command in ("prepare", "run"):
            if not (math.isfinite(args.fn) and args.fn > 0):
                raise CommandError("--fn must be a positive number", EXIT_INPUT)
            record = prepare(args.config, args.case_id, args.fn, args.case_dir)
            print(f"prepared {args.case_dir} ({record['recipe_id']}); estimated hull y+ "
                  f"{record['case']['mesh']['yplus_estimate']:.1f}")
            if args.command == "prepare":
                return EXIT_OK
        if args.command in ("mesh", "run"):
            out = mesh(args.case_dir)
            print(f"mesh accepted: {out['gate']['reason']}")
        if args.command in ("solve", "run"):
            solve(args.case_dir)
        if args.command in ("read", "run"):
            result = read(args.case_dir, getattr(args, "report", None))
            return EXIT_OK if result["total"] is not None else EXIT_NO_ESTIMATE
        return EXIT_OK
    except CommandError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except (ConfigError, QuickCaseError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
