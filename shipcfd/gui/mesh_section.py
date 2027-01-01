# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Bounded, read-only z=0 section through saved volume faces.

Each line is the intersection of an actual saved face and the still-water
plane. Optional clipping limits the display to the neighbourhood of the hull.
No reconstruction, triangulated display grid or CFD computation is used.
"""
from __future__ import annotations

import time
from itertools import pairwise

import numpy as np

from shipcfd.foam_checkpoint import FieldReadError
from shipcfd.gui.mesh_surface import _count, _file, _raw, _reader
from shipcfd.gui.workspace import InputError


def _coordinates(case, check):
    with _reader(_file(case, "points"), check) as reader:
        if reader.header("points")["class"] not in (["vectorField"], ["pointField"]):
            raise FieldReadError("Unsupported saved mesh coordinates")
        count = _count(reader)
        if not 0 < count <= 10_000_000:
            raise FieldReadError("Waterplane display supports at most ten million points per partition")
        reader.expect("(")
        if reader.binary:
            dtype = np.dtype(reader.endian + ("f4" if reader.scalar == "f" else "f8"))
            data = reader.stream.read(count * 3 * dtype.itemsize)
            if len(data) != count * 3 * dtype.itemsize:
                raise FieldReadError("Truncated saved mesh coordinates")
            points = np.frombuffer(data, dtype=dtype).reshape(-1, 3)
        else:
            points = np.empty((count, 3))
            for row in points:
                reader.expect("(")
                row[:] = [float(reader.token()) for _ in range(3)]
                reader.expect(")")
        reader.expect(")")
        if reader.token() is not None or not np.isfinite(points).all():
            raise FieldReadError("Invalid saved mesh coordinates")
        check()
        return points


def _face_batches(case, check):
    with _reader(_file(case, "faces"), check) as reader:
        cls = reader.header("faces")["class"][0]
        count = _count(reader)
        if not 0 < count <= 30_000_001:
            raise FieldReadError("Waterplane face-count budget exceeded")
        dtype = np.dtype(reader.endian + ("i4" if reader.label == "i" else "i8"))
        if cls == "faceCompactList" and reader.binary:
            offsets = _raw(reader, count, dtype)
            if count < 2 or offsets[0] != 0:
                raise FieldReadError("Invalid compact face addressing")
            entries = _count(reader)
            if offsets[-1] != entries:
                raise FieldReadError("Compact face addressing disagrees with label count")
            reader.expect("(")
            for start in range(0, count - 1, 20000):
                check()
                local = offsets[start:min(start + 20001, count)]
                sizes = np.diff(local)
                if np.any(sizes < 3) or np.any(sizes > 64):
                    raise FieldReadError("Unsupported saved face size")
                size = int(local[-1] - local[0])
                raw = reader.stream.read(size * dtype.itemsize)
                if len(raw) != size * dtype.itemsize:
                    raise FieldReadError("Truncated saved faces")
                yield np.frombuffer(raw, dtype=dtype), local - local[0]
            reader.expect(")")
        elif cls == "faceList":
            reader.expect("(")
            labels, offsets = [], [0]
            for i in range(count):
                size = _count(reader)
                if not 3 <= size <= 64:
                    raise FieldReadError("Unsupported saved face size")
                if reader.binary:
                    labels.extend(_raw(reader, size, dtype).tolist())
                else:
                    reader.expect("(")
                    labels.extend(_count(reader) for _ in range(size))
                    reader.expect(")")
                offsets.append(len(labels))
                if len(offsets) == 20001 or i == count - 1:
                    check()
                    yield np.asarray(labels), np.asarray(offsets)
                    labels, offsets = [], [0]
            reader.expect(")")
        else:
            raise FieldReadError("Unsupported volume-face encoding")
        if reader.token() is not None:
            raise FieldReadError("Unexpected trailing mesh face data")


def _cut_face(vertices, tolerance):
    """Intersect a planar, possibly concave face; keep coplanar perimeters."""
    z = vertices[:, 2]
    signs = np.where(np.abs(z) <= tolerance, 0, np.sign(z))
    edges = list(zip(vertices, np.roll(vertices, -1, axis=0), signs, np.roll(signs, -1)))
    if np.all(signs == 0):
        return [(a[:2], b[:2]) for a, b, _, _ in edges]
    points, on_plane = [], []
    for a, b, sa, sb in edges:
        if sa == 0:
            points.append(a[:2])
        if sa == sb == 0:
            on_plane.append((a[:2], b[:2]))
        elif sa * sb < 0:
            points.append((a + (b - a) * (-a[2] / (b[2] - a[2])))[:2])
    if len(points) < 2:
        return on_plane
    points = np.asarray(points)
    axis = int(np.argmax(np.ptp(points, axis=0)))
    points = points[np.argsort(points[:, axis])]
    unique = [points[0]]
    for p in points[1:]:
        if np.linalg.norm(p - unique[-1]) > tolerance:
            unique.append(p)
    # In (horizontal section direction, z), a ray test selects only intervals
    # inside the face. This also handles tangencies and concave polygons.
    polygon = vertices[:, [axis, 2]]
    segments = list(on_plane)
    for a, b in pairwise(unique):
        x = (a[axis] + b[axis]) / 2
        inside = False
        for v, w in zip(polygon, np.roll(polygon, -1, axis=0)):
            if (v[1] > 0) != (w[1] > 0) and x < v[0] - v[1] * (w[0] - v[0]) / (w[1] - v[1]):
                inside = not inside
        if inside:
            segments.append((a, b))
    return segments


def _clip(a, b, bounds):
    if bounds is None:
        return a, b
    low, high = 0., 1.
    delta = b - a
    for i in range(2):
        if abs(delta[i]) < 1e-30:
            if a[i] < bounds[0][i] or a[i] > bounds[1][i]:
                return None
        else:
            x, y = sorted(((bounds[0][i] - a[i]) / delta[i], (bounds[1][i] - a[i]) / delta[i]))
            low, high = max(low, x), min(high, y)
            if low >= high:
                return None
    return a + low * delta, a + high * delta


def read_waterplane_mesh(case, topology, *, cancel=None, bounds=None, max_segments=100000):
    deadline = time.monotonic() + 180

    def check():
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")
        if time.monotonic() > deadline:
            raise InputError("Waterplane reading exceeded its three-minute display budget")

    parents = [case / f"processor{i}" for i in range(topology["processor_count"])] if topology["processor_count"] else [case]
    segments, seen, tolerance = [], set(), None
    def identity(path):
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    try:
        snapshot = {path: identity(path) for parent in parents for name in ("points", "faces") for path in [_file(parent, name)]}
        for parent in parents:
            check()
            points = _coordinates(parent, check)
            # One tolerance across partitions keeps shared edges identifiable.
            if tolerance is None:
                scale = max(1., float(np.max(np.abs(bounds if bounds is not None else points))))
                tolerance = scale * 1e-10
            for labels, offsets in _face_batches(parent, check):
                if labels.min() < 0 or labels.max() >= len(points):
                    raise FieldReadError("Saved face references an invalid point")
                p = points[labels]
                low = np.minimum.reduceat(p, offsets[:-1], axis=0)
                high = np.maximum.reduceat(p, offsets[:-1], axis=0)
                selected = (low[:, 2] <= tolerance) & (high[:, 2] >= -tolerance)
                if bounds is not None:
                    selected &= np.all(high[:, :2] >= bounds[0], axis=1) & np.all(low[:, :2] <= bounds[1], axis=1)
                for face in np.flatnonzero(selected):
                    check()
                    for a, b in _cut_face(p[offsets[face]:offsets[face + 1]], tolerance):
                        clipped = _clip(a, b, bounds)
                        if clipped is None:
                            continue
                        a, b = clipped
                        if np.linalg.norm(a - b) <= tolerance:
                            continue
                        key = tuple(sorted((tuple(round(float(v) / tolerance) for v in a), tuple(round(float(v) / tolerance) for v in b))))
                        if key in seen:
                            continue
                        if len(segments) >= max_segments:
                            raise InputError("Waterplane exceeds the complete display edge budget; use an external mesh viewer. No edges were omitted.")
                        seen.add(key)
                        segments.append([*a, 0., *b, 0.])
        if any(identity(path) != stamp for path, stamp in snapshot.items()):
            raise InputError("Saved mesh changed while its waterplane was read")
        if not segments:
            raise InputError("No saved mesh faces cross the still-water plane in this region")
        return {"geometry": "waterplane-section", "points": np.asarray(segments).reshape(-1).tolist(),
                "segments": [[2*i, 2*i+1] for i in range(len(segments))], "faces": [],
                "values": None, "saved_faces": 0, "display_faces": 0, "section_edges": len(segments),
                "sampled": False, "sample_stride": 1, "section_z": 0., "section_bounds": bounds}
    except (FieldReadError, ValueError, OSError, TypeError, OverflowError) as exc:
        raise InputError("Saved waterplane mesh could not be read: " + str(exc)) from exc
