# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Read one frozen boundary patch without loading a volume mesh into a solver.

OpenCFD ASCII faceList and binary faceCompactList/vectorField are streamed.
Only the selected face labels and their coordinates are retained. No mesh
reconstruction, function objects or external tools run on this path.
"""

from __future__ import annotations

import gzip
import time
from contextlib import contextmanager
from itertools import pairwise

import numpy as np

from shipcfd.foam_checkpoint import FieldReadError, _Reader
from shipcfd.gui.workspace import InputError
from shipcfd.run_record import _owned


def _file(case, name):
    if case.is_symlink():
        raise InputError("Linked saved mesh directory is unsupported")
    for suffix in ("", ".gz"):
        relative = "constant/polyMesh/" + name + suffix
        path = case
        for part in relative.split("/"):
            path = path / part
            if path.is_symlink():
                raise InputError("Linked saved mesh inputs are unsupported")
        checked = _owned(case, relative)
        if checked.is_file() or suffix:
            return checked


@contextmanager
def _reader(path, check):
    if not path.is_file():
        raise InputError("Saved boundary topology is missing")
    before = path.stat()
    if before.st_nlink != 1:
        raise InputError("Linked boundary topology is unsupported")
    with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as stream:
        reader = _Reader(stream, check)
        yield reader
    after = path.stat()
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if identity(before) != identity(after):
        raise InputError("Saved mesh changed while its boundary was read")


def _count(reader):
    token = reader.token()
    if not isinstance(token, str) or not token.isascii() or not token.isdigit() or len(token) > 10 or int(token) > 2**31:
        raise FieldReadError("Invalid saved mesh list size")
    return int(token)


def _raw(reader, count, dtype, first=0, take=None):
    """Select part of one framed binary array, checking the full byte extent."""
    if not count:
        return np.empty(0, dtype=dtype)
    reader.expect("(")
    start = reader.stream.tell()
    take = count if take is None else take
    if not 0 <= first <= first + take <= count:
        raise FieldReadError("Boundary addressing exceeds the saved mesh list")
    reader.stream.seek(start + first * dtype.itemsize)
    data = reader.stream.read(take * dtype.itemsize)
    if len(data) != take * dtype.itemsize:
        raise FieldReadError("Truncated saved mesh list")
    reader.stream.seek(start + count * dtype.itemsize)
    if reader.stream.read(1) != b")":
        raise FieldReadError("Saved mesh list length is inconsistent")
    reader.pulse()
    return np.frombuffer(data, dtype=dtype)


def _patch(case, name, check):
    with _reader(_file(case, "boundary"), check) as reader:
        if reader.header("boundary")["class"] != ["polyBoundaryMesh"]:
            raise FieldReadError("Unsupported saved boundary dictionary")
        count = _count(reader)
        if count > 512:
            raise FieldReadError("Too many saved boundary patches")
        reader.expect("(")
        selected, names = None, set()
        for _ in range(count):
            key = reader.token()
            if key in names:
                raise FieldReadError("Duplicate saved boundary patch")
            names.add(key)
            reader.expect("{")
            body = reader.dictionary("}")
            if key == name:
                start, size = body.get("startFace"), body.get("nFaces")
                if not isinstance(start, list) or len(start) != 1 or not str(start[0]).isdigit() or not isinstance(size, list) or len(size) != 1 or not str(size[0]).isdigit():
                    raise FieldReadError("Invalid saved boundary addressing")
                selected = int(start[0]), int(size[0])
        reader.expect(")")
        if reader.token() is not None:
            raise FieldReadError("Unexpected trailing boundary data")
        return selected


def _faces(case, first, size, check, max_vertices):
    with _reader(_file(case, "faces"), check) as reader:
        cls = reader.header("faces")["class"][0]
        count = _count(reader)
        if cls == "faceCompactList" and reader.binary:
            if not 0 <= first < first + size < count:
                raise FieldReadError("Boundary faces exceed the compact mesh addressing")
            dtype = np.dtype(reader.endian + ("i4" if reader.label == "i" else "i8"))
            offsets = _raw(reader, count, dtype, first, size + 1)
            lengths = np.diff(offsets)
            if offsets[0] < 0 or np.any(lengths < 3) or np.any(lengths > 64) or offsets[-1] - offsets[0] > max_vertices:
                raise FieldReadError("Unsupported or excessive boundary polygon sizes")
            entries = _count(reader)
            labels = _raw(reader, entries, dtype, int(offsets[0]), int(offsets[-1] - offsets[0]))
            local = offsets - offsets[0]
            result = [labels[int(a):int(b)].tolist() for a, b in pairwise(local)]
        elif cls == "faceList":
            if first + size > count:
                raise FieldReadError("Boundary faces exceed the saved mesh addressing")
            reader.expect("(")
            result, vertices = [], 0
            for index in range(count):
                length = _count(reader)
                if not 3 <= length <= 64:
                    raise FieldReadError("Unsupported saved mesh polygon size")
                if reader.binary:
                    dtype = np.dtype(reader.endian + ("i4" if reader.label == "i" else "i8"))
                    labels = _raw(reader, length, dtype).tolist()
                else:
                    reader.expect("(")
                    labels = [_count(reader) for _ in range(length)]
                    reader.expect(")")
                if first <= index < first + size:
                    vertices += length
                    if vertices > max_vertices:
                        raise FieldReadError("Boundary exceeds the display polygon budget")
                    result.append(labels)
            reader.expect(")")
        else:
            raise FieldReadError("Unsupported native face encoding; use the external mesh viewer")
        if reader.token() is not None:
            raise FieldReadError("Unexpected trailing face data")
        return result


def _points(case, used, check):
    with _reader(_file(case, "points"), check) as reader:
        if reader.header("points")["class"] not in (["vectorField"], ["pointField"]):
            raise FieldReadError("Unsupported saved mesh coordinate encoding")
        count = _count(reader)
        if not used or used[0] < 0 or used[-1] >= count:
            raise FieldReadError("Boundary references an invalid saved mesh point")
        points = np.empty((len(used), 3), dtype=np.float64)
        reader.expect("(")
        if reader.binary:
            dtype = np.dtype(reader.endian + ("f4" if reader.scalar == "f" else "f8"))
            start = reader.stream.tell()
            # Forward-only runs also keep compressed-file traversal bounded.
            index = 0
            while index < len(used):
                end = index + 1
                while end < len(used) and used[end] == used[end - 1] + 1:
                    end += 1
                reader.stream.seek(start + used[index] * 3 * dtype.itemsize)
                raw = reader.stream.read((end - index) * 3 * dtype.itemsize)
                if len(raw) != (end - index) * 3 * dtype.itemsize:
                    raise FieldReadError("Truncated saved mesh coordinates")
                points[index:end] = np.frombuffer(raw, dtype=dtype).reshape(-1, 3)
                index = end
                reader.pulse()
            reader.stream.seek(start + count * 3 * dtype.itemsize)
            if reader.stream.read(1) != b")":
                raise FieldReadError("Saved mesh coordinate count is inconsistent")
        else:
            selected = {point: index for index, point in enumerate(used)}
            for point in range(count):
                reader.expect("(")
                values = [float(reader.token()) for _ in range(3)]
                reader.expect(")")
                if point in selected:
                    points[selected[point]] = values
            reader.expect(")")
        if reader.token() is not None or not np.isfinite(points).all():
            raise FieldReadError("Invalid saved mesh coordinates")
        return points


def read_boundary_mesh(case, patch, topology, *, cancel=None, max_faces=100000, max_vertices=600000, max_triangles=300000):
    parents = [case / f"processor{i}" for i in range(topology["processor_count"])] if topology["processor_count"] else [case]
    # Older synthetic converter tests and incomplete legacy meshes may have no
    # native topology. Leave the existing converter's explicit error path intact.
    if any(not _file(parent, "faces").is_file() for parent in parents):
        return None
    deadline = time.monotonic() + 180

    def check():
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")
        if time.monotonic() > deadline:
            raise InputError("Boundary reading exceeded its three-minute display budget")

    points, faces, vertices, triangles = [], [], 0, 0
    try:
        for parent in parents:
            check()
            selected = _patch(parent, patch, check)
            if not selected or not selected[1]:
                continue
            first, count = selected
            if len(faces) + count > max_faces:
                raise InputError("Boundary patch exceeds the complete display face budget")
            polygons = _faces(parent, first, count, check, max_vertices - vertices)
            vertices += sum(map(len, polygons))
            triangles += sum(len(face) - 2 for face in polygons)
            if vertices > max_vertices or triangles > max_triangles:
                raise InputError("Boundary patch exceeds the complete display polygon budget")
            used = sorted({value for face in polygons for value in face})
            saved = _points(parent, used, check)
            offset = len(points) // 3
            lookup = {value: index + offset for index, value in enumerate(used)}
            points.extend(saved.reshape(-1).tolist())
            faces.extend([[lookup[value] for value in face] for face in polygons])
        if not faces:
            raise InputError("No saved faces are available for the selected patch")
        array = np.asarray(points).reshape(-1, 3)
        return {"points": points, "faces": faces, "values": None,
                "bounds": [array.min(axis=0).tolist(), array.max(axis=0).tolist()],
                "saved_faces": len(faces), "display_faces": len(faces),
                "sample_stride": 1, "sampled": False,
                "mesh_reader": "streamed native boundary topology; no volume-mesh conversion"}
    except (FieldReadError, ValueError, OSError, TypeError) as exc:
        raise InputError("Saved boundary mesh could not be read: " + str(exc)) from exc
