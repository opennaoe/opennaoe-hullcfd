# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Derive display surfaces from a complete selected saved write, privately.

No solver is advanced and no original file is changed. Candidate discovery is
shallow; a selected write is fully validated before any native tool runs.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import stat
import time

from shipcfd.gui.monitor import _plain
from shipcfd.gui.workspace import InputError
from shipcfd.native_worker import solver_fields_inventory
from shipcfd.solve_resume import inspect_checkpoint

TIME = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
PASSIVE_PATCH_TYPES = {
    "calculated", "zeroGradient", "fixedValue", "fixedGradient", "mixed",
    "inletOutlet", "outletInlet", "outletPhaseMeanVelocity", "pressureInletOutletVelocity",
    "totalPressure", "fixedFluxPressure", "variableHeightFlowRate", "movingWallVelocity",
    "noSlip", "slip", "symmetry", "symmetryPlane", "empty", "processor", "processorCyclic",
    "cyclic", "cyclicAMI", "kqRWallFunction", "omegaWallFunction", "nutkWallFunction",
    "nutUWallFunction", "nutUSpaldingWallFunction",
}
DISPLAY_FIELDS = {"alpha.water", "p", "p_rgh", "U", "yPlus"}
HULL_SURFACE_ANCHOR = "hullSurface {type patch; patches (hull); interpolate false;}"
MAX_COPY_BYTES = 4 * 1024**3
MAX_COPY_FILES = 32768


def parents(case, cores):
    return [_plain(case, f"processor{i}") for i in range(cores)] if cores > 1 else [case]


def candidates(case, cores):
    if not _plain(case, "0.orig").is_dir():
        return []
    ranks = parents(case, cores)
    names = []
    for parent in ranks:
        found = set()
        for i, path in enumerate(parent.iterdir()):
            if i > 20000:
                raise InputError("Too many saved entries for 3D discovery")
            if path.is_symlink():
                continue
            if path.is_dir() and TIME.fullmatch(path.name):
                value = float(path.name)
                if math.isfinite(value) and value > 0 and all(
                    _plain(path, name).is_file() and _plain(path, name).stat().st_size > 0
                    for name in ("alpha.water", "p", "U", "uniform/time")
                ):
                    found.add(path.name)
        names.append(found)
    return sorted(set.intersection(*names), key=float) if names else []


def fingerprint(case, cores, time_name, check=None):
    selected = {(f"processor{i}/" if cores > 1 else "") + time_name for i in range(cores)}
    return solver_fields_inventory(case, check, stat_only=True, selected_paths=selected)


def prepare(case, directory, cores, time_name, *, cancel=None, centreplane=False):
    """Return one protected display copy and its original byte/stat identities."""
    if type(cores) is not int or not 1 <= cores <= 256 or not isinstance(time_name, str) or not TIME.fullmatch(time_name) or not 0 < float(time_name) < float("inf"):
        raise InputError("Invalid saved-field display selection")
    deadline = time.monotonic() + 180

    def check():
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; saved simulation fields were kept")
        if time.monotonic() > deadline:
            raise InputError("Saved-field display preparation exceeded its three-minute budget")

    reasons = []
    before = fingerprint(case, cores, time_name, check)
    checkpoint = inspect_checkpoint(case, cores, check, diagnostics=reasons,
                                    at_time=float(time_name), allowed_patch_types=PASSIVE_PATCH_TYPES)
    if not checkpoint or checkpoint["time_names"] != [time_name] * cores:
        detail = "; ".join(item["path"] + ": " + item["reason"] for item in reasons[:5])
        raise InputError("This saved time is incomplete or unsupported for 3D generation. Select an earlier complete save. " + detail)
    paths, expected = [], {item["path"]: item["sha256"] for item in checkpoint["fields"]}
    for parent in parents(case, cores):
        mesh = _plain(parent, "constant/polyMesh")
        for path in mesh.rglob("*"):
            check()
            relative = path.relative_to(case).as_posix()
            path = _plain(case, relative)
            if path.is_file():
                paths.append(path)
            elif not path.is_dir():
                raise InputError("Nonregular mesh input cannot be used for a display")
        for name in sorted(DISPLAY_FIELDS):
            field = _plain(parent, time_name + "/" + name)
            if field.is_file():
                paths.append(field)
    if len(paths) > MAX_COPY_FILES:
        raise InputError("Too many files for protected 3D generation")
    size = sum(path.stat().st_size for path in paths)
    if size > MAX_COPY_BYTES or any(path.stat().st_size > 1024**3 for path in paths):
        raise InputError("This saved write exceeds the protected 4 GiB display-copy limit; use an external viewer")
    if shutil.disk_usage(directory).free < size * 2 + 256 * 1024**2:
        raise InputError("Insufficient disk space for a private saved-field display copy")
    target = directory / "field-case"
    target.mkdir()
    for path in paths:
        check()
        relative = path.relative_to(case).as_posix()
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InputError("Linked or nonregular saved field input")
        out = target / relative
        out.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with path.open("rb") as incoming, out.open("xb") as outgoing:
            while chunk := incoming.read(1024 * 1024):
                check()
                if outgoing.tell() + len(chunk) > info.st_size:
                    raise InputError("Saved display input grew while copying")
                digest.update(chunk)
                outgoing.write(chunk)
        after = path.stat()
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if identity(info) != identity(after) or (relative in expected and digest.hexdigest() != expected[relative]):
            raise InputError("Saved inputs changed while the display copy was made")
    if before != fingerprint(case, cores, time_name, check):
        raise InputError("Saved fields changed during display preparation")
    system = target / "system"
    system.mkdir(exist_ok=True)

    def header(name):
        return f"FoamFile {{version 2.0;format ascii;class dictionary;object {name};}}\n"

    control = """application postProcess;
startFrom startTime; startTime 0; stopAt endTime; endTime 1; deltaT .002;
writeControl timeStep; writeInterval 1; writeFormat binary; writeCompression off;
runTimeModifiable no;
functions {
 freeSurface {
  type surfaces; libs (sampling); writeControl timeStep; writeInterval 1;
  surfaceFormat vtk; fields (p p_rgh U alpha.water yPlus);
  interpolationScheme cellPoint;
  surfaces {
   interface {type isoSurface; isoField alpha.water; isoValue 0.5; interpolate true;}
   hullSurface {type patch; patches (hull); interpolate false;}
  }
 }
}
"""
    if centreplane:
        # The half-domain midPlane is the actual y=0 flow section, including
        # its hull cutout. Sample its saved boundary values, not a flat mock-up.
        if control.count(HULL_SURFACE_ANCHOR) != 1:
            raise InputError("The private surface configuration has no unique hull anchor; centreplane generation was not started")
        control = control.replace(
            HULL_SURFACE_ANCHOR,
            HULL_SURFACE_ANCHOR + "\n"
            "   centreplane {type patch; patches (midPlane); interpolate false;}",
        )
    (system / "controlDict").write_text(header("controlDict") + control)
    (system / "fvSchemes").write_text(header("fvSchemes") + "ddtSchemes {default Euler;} gradSchemes {default Gauss linear;} divSchemes {default none;} laplacianSchemes {default Gauss linear corrected;} interpolationSchemes {default linear;} snGradSchemes {default corrected;}\n")
    (system / "fvSolution").write_text(header("fvSolution") + "solvers {}\n")
    (system / "decomposeParDict").write_text(header("decomposeParDict") + f"numberOfSubdomains {cores}; method scotch;\n")
    return {"case": target, "checkpoint": checkpoint, "source_stats": before,
            "cores": cores, "time": time_name}
