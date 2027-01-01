# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The force history of a Quick estimate solve: C_V, its shear and pressure parts.

The forces function object writes the force on the half hull at every iteration. The
reading is that of the tested recipe:

- **Complete.** The history ends at the iteration the case declares (``ITERATIONS``), with
  every iteration of its last two windows. A shorter history is incomplete; one that runs
  past the declared end is an overrun. Either is read and marked, and gives no estimate.
- **Settled.** The means of the total force over the last two windows of ``WINDOW``
  iterations differ by less than ``SETTLED_CHANGE``, and the 95 % batch-means half-width of
  the last window is below ``SETTLED_HALFWIDTH`` of its mean. The pressure and the shear part
  must pass the same tests, each as a share of the mean total (a part can be small).
- **Result.** C_V is the mean over the last ``WINDOW`` iterations; its parts likewise.

The resistance is minus the x-force (the flow is along -x in the case frame); the sign is
fixed, so a mean that is not a drag shows as a negative coefficient and is not eligible.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath

import numpy as np

from shipcfd.post import (
    FORCE_COL_PRESSURE_X,
    FORCE_COL_TIME,
    FORCE_COL_TOTAL_X,
    FORCE_COL_VISCOUS_X,
    HALF_BODY_FACTOR,
    _ittc57,
    batch_means_ci,
    load_histories,
)
from shipcfd.quick_estimate.case import ITERATIONS

WINDOW = 1000                 # iterations in each of the two successive windows
WINDOW_STEP = 100             # the settlement test is made every so many iterations
SETTLED_CHANGE = 0.005        # the two window means differ by less than 0.5 %
SETTLED_HALFWIDTH = 0.01      # 95 % batch-means half-width below 1 % of the mean
YPLUS_BAND = (30.0, 300.0)    # the tool's band for wall functions (shipcfd.mesh_gate)
DISTRIBUTION_STATIONS = 20
HULL_SURFACE = "hullSurface.vtp"
SPLIT_TOLERANCE = 0.02        # surface integral against the forces function object
MESH_FILES = ("points", "faces", "owner", "neighbour", "boundary")


def settled_at(force: np.ndarray, *, forces: np.ndarray | None = None, window: int = WINDOW,
               step: int = WINDOW_STEP, change: float = SETTLED_CHANGE,
               halfwidth: float = SETTLED_HALFWIDTH) -> dict:
    """The first sample count at which the settlement criteria hold, with the two
    measures of the total at the end of the record.

    ``settled_at_total`` is the first pass of the total force alone. Given the whole force
    record ``forces``, ``settled_at`` is the first count at which the total and both its
    parts (``components_at_end`` on the record up to that count) pass together; without it,
    ``settled_at`` is the first pass of the total."""
    n = len(force)
    out: dict = {"settled_at": None, "settled_at_total": None, "window": window, "samples": n,
                 "settled_at_tests": ("total, pressure and shear" if forces is not None
                                      else "total only")}
    if n < 2 * window:
        out["note"] = f"record shorter than two windows of {window}"
        return out

    def measures(end: int) -> tuple[float, float | None, float | None]:
        a = float(force[end - 2 * window:end - window].mean())
        b = float(force[end - window:end].mean())
        if b == 0.0:          # no scale: the ratios are undefined (null) and nothing settles
            return b, None, None
        t = np.arange(window, dtype=float)
        bm = batch_means_ci(t, force[end - window:end], time_weighted=False)
        return b, abs(b - a) / abs(b), bm.ci_halfwidth / abs(b)

    def passes(dchange, dhalf) -> bool:
        return dchange is not None and dchange < change and dhalf < halfwidth

    for end in range(2 * window, n + 1, step):
        _mean, dchange, dhalf = measures(end)
        if not passes(dchange, dhalf):
            continue
        if out["settled_at_total"] is None:
            out["settled_at_total"] = end
        parts = None if forces is None else components_at_end(forces[:end], window)
        if parts is None or parts["settled_at_end"]:
            out["settled_at"] = end
            break
    mean, dchange, dhalf = measures(n)
    out.update({"mean_last_window": mean, "change_last_two_windows": dchange,
                "halfwidth_last_window": dhalf,
                "settled_at_end": passes(dchange, dhalf)})
    return out


def components_at_end(forces: np.ndarray, window: int = WINDOW) -> dict | None:
    """Terminal stability of the pressure and shear parts: for each, the change between
    the last two windows and the 95 % batch-means half-width of the last window, both over
    the mean total of the last window. A part may be near zero, so its own mean is not the
    scale."""
    n = len(forces)
    if n < 2 * window:
        return None
    scale = abs(float(forces[n - window:, FORCE_COL_TOTAL_X].mean()))
    if scale == 0.0:
        return {"settled_at_end": False,
                "note": "the mean total of the last window is zero: no scale for the parts"}
    out: dict = {}
    for name, col in (("pressure", FORCE_COL_PRESSURE_X), ("viscous", FORCE_COL_VISCOUS_X)):
        a = float(forces[n - 2 * window:n - window, col].mean())
        b = float(forces[n - window:, col].mean())
        bm = batch_means_ci(np.arange(window, dtype=float), forces[n - window:, col],
                            time_weighted=False)
        change, half = abs(b - a) / scale, bm.ci_halfwidth / scale
        out[name] = {"change_last_two_windows_over_total": change,
                     "halfwidth_last_window_over_total": half,
                     "settled_at_end": bool(change < SETTLED_CHANGE and half < SETTLED_HALFWIDTH)}
    out["settled_at_end"] = bool(out["pressure"]["settled_at_end"]
                                 and out["viscous"]["settled_at_end"])
    return out


def completeness(forces: np.ndarray, declared: int = ITERATIONS, window: int = WINDOW) -> dict:
    """Whether the force history ends at the declared iteration, with every iteration of
    its last two windows present (the force object writes each iteration). A shorter one
    is incomplete; one that runs past it is an overrun."""
    iters = forces[:, FORCE_COL_TIME] if len(forces) else np.zeros(0)
    last = float(iters[-1]) if len(iters) else None
    reached = bool(len(iters) and np.any(np.abs(iters - declared) < 0.5))
    overrun = bool(len(iters) and float(iters.max()) > declared + 0.5)
    ends_there = bool(last is not None and abs(last - declared) < 0.5)
    complete = bool(reached and ends_there and not overrun)
    tail = iters[-2 * window:]
    contiguous = bool(len(iters) >= 2 * window and np.all(np.abs(np.diff(tail) - 1.0) < 1e-6))
    out = {"declared_iterations": declared, "last_iteration": last, "samples": len(iters),
           "reached_declared_iteration": reached, "overrun": overrun,
           "complete": complete, "final_two_windows_contiguous": contiguous}
    if overrun:
        out["note"] = (f"the history runs to iteration {float(iters.max()):g}, past the "
                       f"declared {declared}")
    elif not complete:
        out["note"] = (f"the history ends at iteration {last if last is None else f'{last:g}'} "
                       f"of {declared}")
    elif len(iters) < 2 * window:
        out["note"] = (f"the history holds {len(iters)} iterations, fewer than two windows of "
                       f"{window}")
    elif not contiguous:
        out["note"] = "the last two windows do not hold every iteration"
    return out


def read_forces(forces: np.ndarray, *, U: float, S: float, rho: float, Re: float,
                declared: int = ITERATIONS) -> dict:
    """C_V and its parts from a force history, with its completeness and settlement."""
    per_newton = -HALF_BODY_FACTOR / (0.5 * rho * S * U * U)
    n = len(forces)
    s = settled_at(forces[:, FORCE_COL_TOTAL_X], forces=forces)
    parts = components_at_end(forces)
    if parts is not None:
        s["components"] = parts
        s["settled_at_end"] = bool(s["settled_at_end"] and parts["settled_at_end"])
    # settled_at counts samples. It names an iteration only where the history holds every
    # iteration from the first; otherwise an earlier settlement is unknown and only the
    # terminal verdict (settled_at_end) stands.
    it = forces[:, FORCE_COL_TIME] if n else np.zeros(0)
    whole = bool(n and abs(it[0] - 1.0) < 0.5 and np.all(np.abs(np.diff(it) - 1.0) < 1e-6))
    for key in ("settled_at", "settled_at_total"):
        samples = s.pop(key)
        s[f"{key}_samples"] = samples
        s[f"{key}_iteration"] = float(it[samples - 1]) if samples and whole else None
    if not whole:
        s["first_settlement"] = ("unknown: the history does not hold every iteration from the "
                                 "first, so only the verdict at its end is stated")
    comp = completeness(forces, declared)
    lo = max(0, n - WINDOW)

    def mean(col: int) -> float:
        return float(forces[lo:, col].mean()) if n else float("nan")

    c_total = per_newton * mean(FORCE_COL_TOTAL_X)
    eligible = bool(n >= 2 * WINDOW and comp["complete"] and comp["final_two_windows_contiguous"]
                    and c_total > 0)
    c_f = _ittc57(Re)
    out = {
        "samples": n,
        "averaging": {
            "first_iteration": float(forces[lo, FORCE_COL_TIME]) if n else None,
            "last_iteration": float(forces[-1, FORCE_COL_TIME]) if n else None,
            "iterations": n - lo,
            "rule": f"mean of the last {WINDOW} iterations",
        },
        "completeness": comp,
        "settlement": s,
        "is_a_drag": bool(c_total > 0),
        "eligible": eligible,
        "usable_for_estimate": bool(eligible and s.get("settled_at_end") is True),
        "coefficient_per_newton_half_hull_x_force": per_newton,
        "C_V": c_total,
        "C_shear": per_newton * mean(FORCE_COL_VISCOUS_X),
        "C_viscous_pressure": per_newton * mean(FORCE_COL_PRESSURE_X),
        "C_F_ITTC57": c_f,
        "one_plus_k": c_total / c_f,
        "R_V_N": 0.5 * rho * S * U * U * c_total,
    }
    return out


def _numeric_dirs(folder: Path) -> list[Path]:
    out = []
    for d in folder.iterdir() if folder.is_dir() else ():
        try:
            out.append((float(d.name), d))
        except ValueError:
            continue
    return [d for _, d in sorted(out)]


COMPONENTS = {"p": 1, "yPlus": 1, "wallShearStress": 3, "U": 3}


def read_surface(path: Path, fields: tuple[str, ...] = ()) -> dict:
    """A surface written by the solver (VTK XML polygons): the area vector and the centre of
    each face, the named fields on the faces and, in ``lowest``, the smallest value of each as
    written. Read with the reader of the viewer. Raises ``ValueError`` where the polygons or a
    field are not whole. A face without area is kept and carries no weight: the file holds
    single precision, in which a very small face can collapse."""
    from shipcfd.gui import viewer

    root, piece, appended = viewer._vtp_document(Path(path))
    n_points = int(piece.get("NumberOfPoints", "0"))
    n_faces = int(piece.get("NumberOfPolys", "0"))
    if not n_points or not n_faces:
        raise ValueError(f"{Path(path).name} holds no polygons")
    points = viewer._vtp_array(piece.find("./Points/DataArray"), root, appended,
                               n_points * 3).reshape(-1, 3).astype(np.float64)

    def indices(name: str, count: int, **kw) -> np.ndarray:
        values = viewer._vtp_array(piece.find(f'./Polys/DataArray[@Name="{name}"]'),
                                   root, appended, count, **kw)
        if values.dtype.kind not in "iu":
            raise ValueError(f"{Path(path).name}: the polygon {name} are not integers")
        return values.astype(np.int64)

    offsets = indices("offsets", n_faces)
    starts = np.concatenate(([0], offsets[:-1]))
    sizes = offsets - starts
    if sizes.min() < 3:
        raise ValueError(f"{Path(path).name} has a face of fewer than three points")
    conn = indices("connectivity", int(offsets[-1]), connectivity=True)
    if conn.min() < 0 or conn.max() >= n_points:
        raise ValueError(f"{Path(path).name} has a face with a point that does not exist")
    area = np.zeros((n_faces, 3))
    centre = np.zeros((n_faces, 3))
    for size in np.unique(sizes):
        which = np.flatnonzero(sizes == size)
        v = points[conn[starts[which][:, None] + np.arange(size)[None, :]]]
        # Half the sum of the cross products of successive vertices: the area vector of a
        # planar or mildly warped polygon, by the right-hand rule of its order.
        area[which] = 0.5 * np.cross(v, np.roll(v, -1, axis=1)).sum(axis=1)
        centre[which] = v.mean(axis=1)
    if not 0.0 < np.linalg.norm(area, axis=1).sum() < np.inf:
        raise ValueError(f"{Path(path).name} has no area")
    out: dict = {"area": area, "centre": centre, "lowest": {}}
    for name in fields:
        node = piece.find(f'./CellData/DataArray[@Name="{name}"]')
        count, at_points = n_faces, False
        if node is None:
            node = piece.find(f'./PointData/DataArray[@Name="{name}"]')
            count, at_points = n_points, True
        if node is None:
            raise ValueError(f"{Path(path).name} has no field {name!r}")
        width = int(node.get("NumberOfComponents", "1"))
        if width != COMPONENTS.get(name, width):
            raise ValueError(f"{Path(path).name}: {name} has {width} components")
        values = viewer._vtp_array(node, root, appended, count * width).astype(np.float64)
        out["lowest"][name] = float(values.min())
        values = values.reshape(count, width) if width > 1 else values
        if at_points:
            values = np.add.reduceat(values[conn], starts, axis=0)
            values = values / (sizes[:, None] if width > 1 else sizes)
        out[name] = values
    return out


def hull_surface(case_dir: Path, forces: np.ndarray, *, per_newton: float, rho: float,
                 length: float) -> dict | None:
    """Where along the hull the pressure and the shear force act, and the y+ of the hull
    faces, from the hull surface written when the solve ends. The surface holds kinematic
    pressure and wall shear stress; each is scaled so that its sum is the force of the forces
    function object at that iteration, and the scale is reported against the water density
    (``consistent`` when it is 1 within ``SPLIT_TOLERANCE``). A part whose sum over the surface
    is zero or not a number has no scale and no distribution; the y+ does not depend on it, and
    is left out (``y_plus`` None) where the file holds a negative one.

    Only the surface of the last iteration of the force history is used; ``other_iterations``
    names any later one. Raises ``ValueError`` where the case holds surfaces of other
    iterations only."""
    case_dir = Path(case_dir)
    folders = [d for d in _numeric_dirs(case_dir / "postProcessing" / "hullSurface")
               if (d / HULL_SURFACE).is_file()]
    if not folders or not len(forces):
        return None
    last = float(forces[-1, FORCE_COL_TIME])
    folder = next((d for d in folders if float(d.name) == last), None)
    if folder is None:
        raise ValueError(f"the hull surface written last is of iteration {folders[-1].name}, and "
                         f"the solve ended at iteration {last:g}")
    surface = read_surface(folder / HULL_SURFACE, ("p", "wallShearStress", "yPlus"))
    magnitude = np.linalg.norm(surface["area"], axis=1)
    raw = {"pressure": surface["p"] * surface["area"][:, 0],
           "shear": surface["wallShearStress"][:, 0] * magnitude}
    recorded = {"pressure": float(forces[-1, FORCE_COL_PRESSURE_X]),
                "shear": float(forces[-1, FORCE_COL_VISCOUS_X])}
    x = surface["centre"][:, 0]
    edges = np.linspace(x.min(), x.max(), DISTRIBUTION_STATIONS + 1)
    station = np.clip(np.digitize(x, edges) - 1, 0, DISTRIBUTION_STATIONS - 1)
    yp = surface["yPlus"]
    lo, hi = YPLUS_BAND
    out: dict = {
        "iteration": float(folder.name), "faces": len(x),
        "note": "half hull; x from midship, positive towards the bow",
        "area_m2": float(magnitude.sum()),
        "other_iterations": [float(d.name) for d in folders if float(d.name) > last],
        "faces_without_area": int((magnitude == 0).sum()),
        "y_plus": None if surface["lowest"]["yPlus"] < 0 else {"area_mean": float((yp * magnitude).sum() / magnitude.sum()),
                   "min": float(yp.min()), "max": float(yp.max()),
                   "area_share_below_band": float(magnitude[yp < lo].sum() / magnitude.sum()),
                   "area_share_above_band": float(magnitude[yp > hi].sum() / magnitude.sum()),
                   "band": [lo, hi]},
        "x_over_L": [float(0.5 * (edges[k] + edges[k + 1]) / length)
                     for k in range(DISTRIBUTION_STATIONS)],
        "area_m2_by_station": [float(magnitude[station == k].sum())
                               for k in range(DISTRIBUTION_STATIONS)],
        "scale_over_density": {},
    }
    for name, values in raw.items():
        total = float(values.sum())
        if total == 0.0 or not np.isfinite(total) or not np.isfinite(recorded[name] / total):
            out["scale_over_density"][name] = None
            out[f"C_{name}_by_station"] = None
            continue
        scale = recorded[name] / total
        out["scale_over_density"][name] = scale / rho
        out[f"C_{name}_by_station"] = [per_newton * scale * float(values[station == k].sum())
                                       for k in range(DISTRIBUTION_STATIONS)]
    out["consistent"] = bool(all(v is not None and abs(abs(v) - 1.0) <= SPLIT_TOLERANCE
                                 for v in out["scale_over_density"].values()))
    return out


def yplus_from_function_object(case_dir: Path, iteration: float | None) -> dict | None:
    """The line of the yPlus function object for the hull at the given iteration, the last one
    of the solve: min, max and the face average (not area-weighted). Used where the hull
    surface of that iteration is not available. A line that cannot be read, or whose values are
    not 0 <= min <= average <= max, is passed over. None without a line that serves."""
    base = Path(case_dir) / "postProcessing" / "yPlus"
    files = sorted(base.glob("*/yPlus.dat"))
    for path in reversed(files):
        for line in reversed(path.read_text(errors="replace").splitlines()):
            row = line.split()
            if len(row) < 5 or row[1] != "hull":
                continue
            try:
                at, low, high, mean = (float(row[k]) for k in (0, 2, 3, 4))
            except ValueError:
                continue
            if at == iteration and 0 <= low <= mean <= high < float("inf"):
                return {"iteration": at, "min": low, "max": high, "face_mean": mean,
                        "band": list(YPLUS_BAND)}
    return None


def mesh_check(case_dir: Path) -> dict | None:
    """What checkMesh reported for the case, kept beside the result."""
    log = Path(case_dir) / "log.checkMesh"
    if not log.is_file():
        return None
    text = log.read_text(errors="replace")

    def number(pattern):
        m = re.search(pattern, text)
        return float(m.group(1)) if m else None

    failed = re.search(r"Failed (\d+) mesh checks", text)
    cells = re.search(r"(?m)^\s*cells:\s+(\d+)\s*$", text)
    return {"cells": int(cells.group(1)) if cells else None,
            "failed_checks": int(failed.group(1)) if failed else (0 if "Mesh OK" in text else None),
            "max_non_orthogonality": number(r"Mesh non-orthogonality Max: (\S+)"),
            "max_skewness": number(r"Max skewness = (\S+?),? ")}


def fingerprint_of_inventory(files: list[dict]) -> dict | None:
    """SHA-256 over the names and hashes of the mesh files, processor by processor for a
    decomposed case, from an inventory of ``{"path", "sha256"}`` relative to the case (the one
    the application seals before a solve, or :func:`mesh_fingerprint`'s own).

    Only the topology files that lie in ``constant/polyMesh`` count. The sealed inventory also
    lists what lies below it, such as the cell and face sets that checkMesh and topoSet write.
    Its paths are POSIX paths wherever they are read."""
    domains: dict[int, dict[str, tuple[str, str]]] = {}
    serial: dict[str, tuple[str, str]] = {}
    for entry in files:
        parts = PurePosixPath(entry["path"]).parts
        if len(parts) == 3 and parts[:2] == ("constant", "polyMesh"):
            found = serial
        elif (len(parts) == 4 and parts[1:3] == ("constant", "polyMesh")
              and re.fullmatch(r"processor\d+", parts[0])):
            found = domains.setdefault(int(parts[0][len("processor"):]), {})
        else:
            continue
        found[parts[-1]] = ("/".join(parts), entry["sha256"])
    meshes = [domains[n] for n in sorted(domains)] or [serial]
    digest, count = hashlib.sha256(), 0
    for mesh in meshes:
        for name in MESH_FILES:
            hit = mesh.get(name) or mesh.get(name + ".gz")
            if hit is None:
                return None
            digest.update(f"{hit[0]} {hit[1]}\n".encode())
            count += 1
    return {"sha256": digest.hexdigest(), "files": count, "domains": len(meshes)}


def mesh_fingerprint(case_dir: Path) -> dict | None:
    """The fingerprint (:func:`fingerprint_of_inventory`) of the mesh in a case folder."""
    case_dir = Path(case_dir)
    files = [{"path": f.relative_to(case_dir).as_posix(),
              "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}
             for f in sorted(case_dir.glob("processor[0-9]*/constant/polyMesh/*"))
             + sorted((case_dir / "constant" / "polyMesh").glob("*"))
             if f.is_file() and f.name.split(".")[0] in MESH_FILES]
    return fingerprint_of_inventory(files)


def force_history(case_dir: Path) -> np.ndarray:
    """The merged force history of the case, as the time-domain method reads it."""
    return load_histories(Path(case_dir)).forces
