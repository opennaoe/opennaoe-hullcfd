# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Bounded read-only snapshots of the active solverInfo output."""

from __future__ import annotations

import math
import re
from pathlib import Path

from shipcfd.run_record import _owned

MAX_BYTES = 512 * 1024
MAX_SAMPLES = 2000
FIELDS = ("p_rgh", "k", "omega")
# The fields a Quick estimate solves for (simpleFoam); its rows are iterations.
QUICK_FIELDS = ("p", "Ux", "Uy", "Uz", "k", "omega")


def _plain(case, relative):
    path = case
    if path.is_symlink():
        raise ValueError("Linked solver output is unsupported")
    for part in relative.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("Linked solverInfo output is unsupported")
    return _owned(case, relative)


def _solver_info_history(case: Path, *, quick=False):
    result = {"time_s": [], "series": [], "label": "Waiting for completed iterations." if quick
              else "Waiting for completed solver timesteps."}
    base = _plain(case, "postProcessing/solverInfo")
    if not base.exists():
        return result
    candidates = []
    for index, path in enumerate(base.iterdir()):
        if index >= 128:
            raise ValueError("Too many solverInfo segments for a live snapshot")
        if path.is_symlink():
            raise ValueError("Linked solverInfo output is unsupported")
        if not path.is_dir() or not re.fullmatch(r"[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?", path.name):
            continue
        time = float(path.name)
        file = _plain(case, path.relative_to(case).as_posix() + "/solverInfo.dat")
        if file.is_file() and file.stat().st_nlink != 1:
            raise ValueError("Linked solverInfo output is unsupported")
        if math.isfinite(time) and file.is_file():
            candidates.append((time, file))
    if not candidates:
        return result
    _, path = max(candidates)
    with path.open("rb") as stream:
        header = stream.read(8192)
        columns = next((line.lstrip()[1:].split() for line in header.splitlines()
                        if line.lstrip().startswith(b"# Time")), None)
        if not columns or columns[0] != b"Time" or len(columns) != len(set(columns)):
            raise ValueError("The solverInfo column header is unavailable or invalid")
        selected = [(name, columns.index((name + "_initial").encode()), columns.index((name + "_final").encode()))
                    for name in (QUICK_FIELDS if quick else FIELDS) if (name + "_initial").encode() in columns
                    and (name + "_final").encode() in columns]
        if not selected:
            raise ValueError("No supported residual columns were written")
        start = max(0, path.stat().st_size - MAX_BYTES)
        stream.seek(start)
        raw = stream.read(MAX_BYTES)
    lines = raw.splitlines()
    if start:
        lines = lines[1:]
    if raw and not raw.endswith(b"\n"):
        lines = lines[:-1]
    rows = []
    for line in lines:
        if line.lstrip().startswith(b"#"):
            continue
        values = line.split()
        if len(values) != len(columns):
            continue
        try:
            time = float(values[0])
            numbers = [(float(values[a]), float(values[b])) for _, a, b in selected]
        except ValueError:
            continue
        if not math.isfinite(time) or time < 0 or any(not math.isfinite(v) or v < 0 for pair in numbers for v in pair):
            continue
        if rows and time < rows[-1][0]:
            continue
        if rows and time == rows[-1][0]:
            rows[-1] = (time, numbers)
        else:
            rows.append((time, numbers))
    rows = rows[-MAX_SAMPLES:]
    result.update(time_s=[time for time, _ in rows],
                  series=[{"name": name, "initial": [values[i][0] for _, values in rows],
                           "final": [values[i][1] for _, values in rows]}
                          for i, (name, _, _) in enumerate(selected)],
                  source=path.relative_to(case).as_posix(),
                  label=f"Residuals of each completed {'iteration' if quick else 'time step'} (recent samples). Small residuals alone do not establish a converged resistance.")
    return result


def residual_history(case: Path, *, quick=False):
    """Read existing solverInfo or complete timestep records from an older log.

    ``quick`` is a Quick estimate: simpleFoam's fields, against the iteration number."""
    failure = None
    try:
        result = _solver_info_history(case, quick=quick)
        if result["time_s"]:
            return result
    except (OSError, ValueError) as exc:
        failure = exc
        result = {"time_s": [], "series": [], "label": "Waiting for completed iterations." if quick
                  else "Waiting for completed solver timesteps."}
    log = "log.simpleFoam" if quick else "log.interFoam"
    path = _plain(case, log)
    if not path.is_file():
        if failure:
            raise failure
        return result
    if path.stat().st_nlink != 1:
        raise ValueError("Linked solver log is unsupported")
    with path.open("rb") as stream:
        start = max(0, path.stat().st_size - MAX_BYTES)
        stream.seek(start)
        raw = stream.read(MAX_BYTES)
    lines = raw.splitlines()
    if start:
        lines = lines[1:]
    if raw and not raw.endswith(b"\n"):
        lines = lines[:-1]
    current, pending, rows = None, {}, []
    number = r"[-+0-9.eE]+"
    pattern = re.compile(rf"Solving for ([A-Za-z][A-Za-z0-9_]*),\s*Initial residual = ({number}),\s*Final residual = ({number})(?:,|\s|$)")
    for raw_line in lines:
        line = raw_line.decode("ascii", errors="replace").strip()
        match = re.fullmatch(rf"Time\s*=\s*({number})", line)
        if match:
            try:
                current = float(match[1])
            except ValueError:
                current = None
            pending = {}
            if current is None or not math.isfinite(current) or current < 0:
                current = None
            continue
        match = pattern.search(line)
        if current is not None and match:
            try:
                name, first, last = match[1], float(match[2]), float(match[3])
            except ValueError:
                continue
            if name in (*FIELDS, "p", "Ux", "Uy", "Uz") and all(math.isfinite(v) and v >= 0 for v in (first, last)):
                pending[name] = (pending.get(name, (first, last))[0], last)
        if current is not None and line.startswith("ExecutionTime ="):
            if pending:
                if rows and current == rows[-1][0]:
                    rows[-1] = (current, pending)
                elif not rows or current > rows[-1][0]:
                    rows.append((current, pending))
            current, pending = None, {}
    rows = rows[-MAX_SAMPLES:]
    if not rows:
        return result
    names = [name for name in (*FIELDS, "p", "Ux", "Uy", "Uz") if any(name in row for _, row in rows)]
    return {"time_s": [t for t, _ in rows],
            "series": [{"name": name, "initial": [row.get(name, (None, None))[0] for _, row in rows],
                        "final": [row.get(name, (None, None))[1] for _, row in rows]} for name in names],
            "source": log, "label": f"Residuals of each completed {'iteration' if quick else 'time step'}, read from the solver log (recent samples). Small residuals alone do not establish a converged resistance."}
