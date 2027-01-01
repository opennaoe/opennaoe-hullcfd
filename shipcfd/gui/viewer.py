# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Bounded boundary-surface display derived from stopped, app-owned cases.

Conversion never writes in the solver case. Complete bounded patches are
displayed without altering mesh, fields, acceptance or resistance analysis.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
from collections import Counter
import os
import re
import shutil
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import numpy as np

from shipcfd.gui.quick_surfaces import FLOW_PATCHES, coefficients, hull_shape
from shipcfd.gui.workspace import Conflict, InputError, _identifier
from shipcfd.local_jobs import JobError
from shipcfd.methods import QUICK_ESTIMATE
from shipcfd.native_runtime import (
    RECONSTRUCTION_STATUS,
    RECONSTRUCTION_UNAVAILABLE,
    VERSION,
    WORKER,
    guarded,
)
from shipcfd.run_record import RunRecordError, _atomic_write, _json_bytes, _owned, _sha

FIELDS = {"p", "p_rgh", "U", "alpha.water"}
# A Quick estimate saves these too, on the hull; its pressure and stress are divided by the density.
QUICK_FIELDS = {"p", "U", "yPlus", "wallShearStress"}
VECTORS = {"U", "wallShearStress"}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}\Z")
TIME = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
MAX_FACES = 100000
# A frame of an animation is reduced further: a dozen frames are kept in the browser
# at once, and each is drawn again for every step of the animation and of its GIF.
ANIMATION_MAX_FACES = 40000
BOUNDARY_BUDGET = "This free surface cannot fit the display budget while retaining its boundary"
MAX_VERTICES = 600000
MAX_TRIANGLES = 300000
MAX_POINTS = 3000000
MAX_FILE = 256 * 1024 * 1024
MAX_PATCH_FACES = MAX_FACES
MAX_SAVED_FACES = 3000000
MAX_SAVED_ENTRIES = MAX_POINTS * 3
MAX_VIEW_COPY_BYTES = 4 * 1024 * 1024 * 1024
MAX_VIEW_COPY_FILES = 32768
MAX_PROCESSORS = 256
SAVED_SURFACES = {"interface": {"z"}, "hullSurface": {"p", "p_rgh", "U", "alpha.water", "yPlus"},
                  "centreplane": {"p", "p_rgh", "U", "alpha.water"}}
# Surfaces generated from a saved write are kept (small VTP files only) so that the
# same write is not copied and post-processed again, up to this many bytes in all.
DERIVED_SCHEMA = "shipcfd.derived-surfaces/1"
DERIVED_RECORD = "derived.json"
DERIVED_LIMIT = 2 * 1024**3


def _stable_stats(stats):
    """Saved-field identities without the device number, which a restart of WSL can change."""
    if not isinstance(stats, list):
        return None
    return [
        {**item, "identity": item["identity"][1:]} if isinstance(item, dict) and isinstance(item.get("identity"), list) else item
        for item in stats
    ]


def surface_outline(vertices):
    """Bounded convex projections of the frozen, transformed hull for domain QA.

    These are labelled envelopes, never volume-mesh or concavity evidence.
    """
    from scipy.spatial import ConvexHull, QhullError

    vertices = np.asarray(vertices, dtype=float)
    if vertices.ndim != 2 or vertices.shape[1] != 3 or not np.isfinite(vertices).all():
        return None
    result = {"method": "convex envelope of the saved hull surface"}
    for name, axes in (("plan", [0, 1]), ("profile", [0, 2])):
        points = np.unique(vertices[:, axes], axis=0)
        try:
            outline = points[ConvexHull(points).vertices]
        except (QhullError, ValueError):
            return None
        # A domain drawing is a bounded summary; never drop saved CFD faces.
        if len(outline) > 512:
            outline = outline[np.linspace(0, len(outline) - 1, 512, dtype=int)]
        result[name] = outline.tolist()
    return result


def _text(path, limit):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        return stream.read(limit + 1).decode("utf-8", errors="replace")[:limit]


def _patches(case):
    path = _owned(case, "constant/polyMesh/boundary")
    if not path.is_file():
        path = _owned(case, "constant/polyMesh/boundary.gz")
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise InputError("No readable boundary mesh is saved for this attempt yet")
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        raw = stream.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise InputError("The saved boundary patch list exceeds the display limit")
    text = re.sub(
        r"/\*.*?\*/|//[^\n]*",
        "",
        raw.decode("utf-8", errors="replace"),
        flags=re.DOTALL,
    )
    content = re.sub(r"\bFoamFile\s*\{[^{}]*\}", "", text, count=1)
    inventory = re.fullmatch(r"\s*(\d+)\s*\((.*)\)\s*", content, flags=re.DOTALL)
    if not inventory:
        raise InputError(
            "The saved boundary patch inventory is incomplete or unsupported"
        )
    records = re.findall(r"([A-Za-z_][\w.-]*)\s*\{([^{}]*)\}", inventory[2])
    if (
        len(records) != int(inventory[1])
        or len(records) > 512
        or len({name for name, _ in records}) != len(records)
    ):
        raise InputError("The saved boundary patch inventory is inconsistent")
    result = []
    for name, body in records:
        count = re.search(r"\bnFaces\s+(\d+)\s*;", body)
        type_ = re.search(r"\btype\s+([A-Za-z_][\w.-]*)\s*;", body)
        if not count or not type_ or not NAME.fullmatch(name):
            raise InputError("The saved boundary patch inventory is incomplete")
        if int(count[1]) > 0:
            result.append(
                {
                    "name": name,
                    "faces": int(count[1]),
                    "type": type_[1],
                }
            )
    if (
        not result
        or len(result) > 256
        or len({p["name"] for p in result}) != len(result)
    ):
        raise InputError("The saved boundary patch list is unsupported")
    return result


FIELDS_UNAVAILABLE = (
    "Saved boundary fields are unavailable: the reconstructed mesh is unavailable "
    "because the serial reconstructParMesh -constant step did not succeed, so "
    "reconstructPar was skipped and the parallel fields were not combined. The "
    "solve's outcome is unaffected. Solver-written surfaces, if saved, are listed "
    "separately."
)


def _reconstruction_status(case):
    """Recorded outcome of the serial global copy made after mesh acceptance.

    None means no record: an attempt meshed before the record existed, or a
    mesh that was not accepted (the copy runs only after acceptance).
    """
    path = case / RECONSTRUCTION_STATUS
    if path.is_symlink():
        raise InputError("The saved mesh reconstruction record is linked")
    if not path.exists():
        return None
    if not path.is_file():
        raise InputError("The saved mesh reconstruction record is not a file")
    value = _text(path, 64).strip()
    if value not in {"succeeded", "failed"}:
        raise InputError("The saved mesh reconstruction record is unsupported")
    return value


def _mesh_boundaries(case):
    """Prefer actual decomposed topology over a serial blockMesh precursor.

    Parallel snappyHexMesh writes processor meshes. The root mesh is the
    original box unless the serial copy after acceptance succeeded
    (``reconstruction_status``); otherwise its patch list is not hull evidence.
    """
    entries = []
    for entry in case.iterdir():
        if len(entries) >= 20000:
            raise InputError("Too many saved case entries for mesh inspection")
        entries.append(entry)
    processors = sorted(
        (p for p in entries if re.fullmatch(r"processor[0-9]+", p.name)),
        key=lambda p: int(p.name.removeprefix("processor")),
    )
    if not processors:
        if any(
            re.fullmatch(r"processors[0-9]+(?:_[0-9]+-[0-9]+)?", p.name)
            for p in entries
        ):
            raise InputError(
                "This viewer requires separate processorN mesh directories; the saved collated processor layout is unsupported. Use an external mesh viewer rather than the serial background mesh."
            )
        return _patches(case), {
            "mesh_source": "constant/polyMesh",
            "processor_count": 0,
            "reconstruction_required": False,
            "reconstruction_status": None,
        }
    if len(processors) > MAX_PROCESSORS or [p.name for p in processors] != [
        f"processor{i}" for i in range(len(processors))
    ]:
        raise InputError("The saved processor mesh layout is incomplete or unsupported")
    decomposition = _owned(case, "system/decomposeParDict")
    if decomposition.is_file():
        count = re.search(
            r"\bnumberOfSubdomains\s+(\d+)\s*;", _text(decomposition, 65536)
        )
        if count and int(count[1]) != len(processors):
            raise InputError(
                "The saved processor mesh layout does not match numberOfSubdomains"
            )
    merged = {}
    for directory in processors:
        directory = _owned(case, directory.name)
        if not directory.is_dir():
            raise InputError("The saved processor mesh layout is incomplete")
        for patch in _patches(directory):
            if patch["type"].startswith("processor"):
                continue
            previous = merged.setdefault(patch["name"], {**patch, "faces": 0})
            if previous["type"] != patch["type"]:
                raise InputError(
                    "Saved processor patches disagree on their boundary type"
                )
            previous["faces"] += patch["faces"]
    if not merged or len(merged) > 256:
        raise InputError(
            "No supported physical boundary patches are saved in the processor meshes"
        )
    return list(merged.values()), {
        "mesh_source": "processor*/constant/polyMesh",
        "processor_count": len(processors),
        "reconstruction_required": True,
        "reconstruction_status": _reconstruction_status(case),
    }


def _field_path(case, time, field):
    path = _owned(case, f"{time}/{field}")
    return path if path.is_file() else _owned(case, f"{time}/{field}.gz")


def _units(case, time, field):
    if field == "mesh":
        return "metres"
    text = _text(_field_path(case, time, field), 65536)
    match = re.search(r"\bdimensions\s*\[([^\]]+)\]\s*;", text)
    if not match:
        raise InputError("The saved field has no readable physical dimensions")
    try:
        dims = tuple(float(v) for v in match[1].split())
    except ValueError as exc:
        raise InputError("Invalid saved field dimensions") from exc
    if len(dims) != 7 or not all(math.isfinite(v) for v in dims):
        raise InputError("Invalid saved field dimensions")
    return {
        (1, -1, -2, 0, 0, 0, 0): "Pa",
        (0, 2, -2, 0, 0, 0, 0): "m²/s² · magnitude of the wall shear stress divided by the density" if field == "wallShearStress"
        else "m²/s² (kinematic pressure)",
        (0, 1, -1, 0, 0, 0, 0): "m/s",
        (0, 0, 0, 0, 0, 0, 0): "dimensionless",
    }.get(dims, "dimensions [" + " ".join(f"{v:g}" for v in dims) + "]")


def read_surface(path, field="mesh", *, max_faces=MAX_FACES, cancel=None):
    """Read genuine legacy ASCII POLYDATA, retaining original polygon edges.

    Values are saved boundary-face values (U magnitude), without smoothing or
    point interpolation. Reject oversized patches rather than dropping faces:
    face sampling creates apparent holes in an otherwise continuous mesh.
    """
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
        raise InputError("This display surface exceeds the 256 MiB import limit")
    with path.open(encoding="ascii") as stream:
        header = [stream.readline().strip() for _ in range(4)]
        if not (
            header[0].startswith("# vtk DataFile Version")
            and header[2:] == ["ASCII", "DATASET POLYDATA"]
        ):
            raise InputError("Unsupported surface format; expected ASCII VTK POLYDATA")

        def tokens():
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise InputError("Oversized display data line")
                yield from line.split()

        values = iter(tokens())
        try:
            for _ in range(32):
                if next(values) == "POINTS":
                    break
            else:
                raise InputError("Surface points are missing")
            count = int(next(values))
            if not 0 < count <= MAX_POINTS or next(values) not in {"float", "double"}:
                raise InputError(
                    "Surface exceeds the three-million-point display limit"
                )
            points = np.fromiter(
                (float(next(values)) for _ in range(3 * count)),
                dtype=np.float64,
                count=3 * count,
            ).reshape(-1, 3)
            if not np.isfinite(points).all():
                raise InputError("Surface contains nonfinite coordinates")
            if next(values) != "POLYGONS":
                raise InputError("Boundary polygons are missing")
            faces, entries = int(next(values)), int(next(values))
            if not 0 < faces <= 3000000 or not 4 * faces <= entries <= 65 * faces:
                raise InputError("Invalid boundary polygon count")
            if faces > max_faces:
                raise InputError(
                    f"This patch has {faces:,} faces, above the {max_faces:,}-face "
                    "complete-view limit. Choose a smaller boundary patch. "
                    "No faces were dropped; the saved mesh is unchanged."
                )
            polygons, used, consumed, vertices, triangles = [], set(), 0, 0, 0
            for index in range(faces):
                if index % 1024 == 0 and cancel is not None and cancel.is_set():
                    raise InputError("View cancelled; simulation files were kept")
                size = int(next(values))
                if not 3 <= size <= 64:
                    raise InputError("Unsupported boundary polygon size")
                vertices += size
                triangles += size - 2
                if vertices > MAX_VERTICES or triangles > MAX_TRIANGLES:
                    raise InputError(
                        "This patch exceeds the complete-view polygon budget. "
                        "Choose a smaller boundary patch. No faces were dropped; "
                        "the saved mesh is unchanged."
                    )
                face = [int(next(values)) for _ in range(size)]
                if min(face) < 0 or max(face) >= count:
                    raise InputError("Boundary polygon references an invalid point")
                consumed += size + 1
                polygons.append(face)
                used.update(face)
            if consumed != entries:
                raise InputError("Boundary polygon inventory is inconsistent")
            scalars = None
            if field != "mesh":
                if (
                    next(values) != "CELL_DATA"
                    or int(next(values)) != faces
                    or next(values) != "FIELD"
                ):
                    raise InputError("Saved boundary-face data is missing")
                next(values)  # FIELD name, normally FieldData.
                nfields = int(next(values))
                if not 1 <= nfields <= 64:
                    raise InputError("Unsupported field count")
                for _ in range(nfields):
                    name, components, tuples, datatype = (
                        next(values),
                        int(next(values)),
                        int(next(values)),
                        next(values),
                    )
                    if (
                        not 1 <= components <= 9
                        or tuples != faces
                        or datatype not in {"float", "double", "int", "long"}
                    ):
                        raise InputError("Invalid boundary-face field shape")
                    captured = []
                    for index in range(tuples):
                        if index % 1024 == 0 and cancel is not None and cancel.is_set():
                            raise InputError(
                                "View cancelled; simulation files were kept"
                            )
                        vector = [float(next(values)) for _ in range(components)]
                        if name == field:
                            if not all(math.isfinite(v) for v in vector):
                                raise InputError(
                                    "Saved field contains nonfinite values"
                                )
                            captured.append(
                                math.hypot(*vector) if components == 3 else vector[0]
                            )
                    if name == field:
                        if (
                            components != (3 if field in VECTORS else 1)
                            or scalars is not None
                        ):
                            raise InputError("Unexpected or duplicate saved field")
                        scalars = captured
                if scalars is None or len(scalars) != len(polygons):
                    raise InputError(
                        "The requested field was not written for this patch"
                    )
            indices = sorted(used)
            lookup = {old: new for new, old in enumerate(indices)}
            return {
                "points": points[indices].reshape(-1).tolist(),
                "faces": [[lookup[i] for i in face] for face in polygons],
                "values": scalars,
                "bounds": [points.min(axis=0).tolist(), points.max(axis=0).tolist()],
                "saved_faces": faces,
                "display_faces": len(polygons),
                "sample_stride": 1,
                "sampled": False,
            }
        except InputError:
            raise
        except (StopIteration, ValueError, OverflowError, RuntimeError) as exc:
            raise InputError("Saved display data is incomplete or invalid") from exc


def _vtp_document(path):
    """Parse VTK XML without executing entities or touching case files."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
        raise InputError("Saved surface exceeds the 256 MiB display-file limit")
    raw = path.read_bytes()
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise InputError("Unsupported XML declarations in saved surface")
    appended = None
    match = re.search(rb'<AppendedData\s[^>]*encoding=[\'"]raw[\'"][^>]*>\s*_', raw)
    if match:
        end = raw.rfind(b"</AppendedData>")
        if end < match.end():
            raise InputError("Incomplete appended surface data")
        appended = raw[match.end() : end]
        raw = raw[: match.end() - 1] + raw[end:]
    try:
        root = ET.fromstring(raw)
        pieces = root.findall("./PolyData/Piece")
        if root.tag != "VTKFile" or root.get("type") != "PolyData" or len(pieces) != 1:
            raise InputError("Expected one VTK XML PolyData surface")
        if root.get("compressor") not in {None, "vtkZLibDataCompressor"}:
            raise InputError("Unsupported saved surface compression")
        if root.get("byte_order", "LittleEndian") not in {"LittleEndian", "BigEndian"}:
            raise InputError("Unsupported saved surface byte order")
        if root.get("header_type", "UInt32") not in {"UInt32", "UInt64"}:
            raise InputError("Unsupported saved surface header type")
        return root, pieces[0], appended
    except ET.ParseError as exc:
        raise InputError("Invalid VTK XML surface") from exc


def _base64_blocks(value):
    # VTK may encode its length/header and values as separate padded blocks.
    value = re.sub(rb"\s+", b"", value)
    if not re.fullmatch(rb"[A-Za-z0-9+/=]*", value):
        raise InputError("Invalid encoded surface data")
    try:
        return b"".join(
            base64.b64decode(part, validate=True)
            for part in re.findall(rb"[A-Za-z0-9+/]+={0,2}", value)
        )
    except (ValueError, base64.binascii.Error) as exc:
        raise InputError("Invalid encoded surface data") from exc


def _vtp_array(node, root, appended, expected, *, connectivity=False):
    if node is None or expected < 0 or expected > MAX_POINTS * 3:
        raise InputError("Saved surface array is missing or too large")
    types = {
        "Float32": "f4",
        "Float64": "f8",
        "Int32": "i4",
        "Int64": "i8",
        "UInt32": "u4",
        "UInt64": "u8",
        "UInt8": "u1",
    }
    if node.get("type") not in types:
        raise InputError("Unsupported saved surface array type")
    order = "<" if root.get("byte_order", "LittleEndian") == "LittleEndian" else ">"
    dtype = np.dtype(order + types[node.get("type")])
    format_ = node.get("format", "ascii")
    if format_ == "ascii":
        text = node.text or ""
        # fromstring alone silently accepts truncated/malformed trailing tokens.
        words = text.split()
        if len(words) != expected:
            raise InputError("Saved surface array length is inconsistent")
        try:
            values = np.asarray(words, dtype=dtype)
        except (ValueError, OverflowError) as exc:
            raise InputError("Invalid saved surface array values") from exc
    else:
        header = np.dtype(
            order + ("u8" if root.get("header_type") == "UInt64" else "u4")
        )
        if format_ == "binary":
            payload = _base64_blocks((node.text or "").encode("ascii"))
        elif format_ == "appended":
            try:
                offset = int(node.get("offset", "-1"))
            except ValueError as exc:
                raise InputError("Invalid saved surface data offset") from exc
            block = root.find("AppendedData")
            if offset < 0 or block is None:
                raise InputError("Missing appended surface data")
            if appended is not None:
                payload = appended[offset:]
            elif block.get("encoding") == "base64":
                encoded = re.sub(
                    rb"\s+", b"", (block.text or "").encode("ascii")
                ).lstrip(b"_")
                # VTK base64 appended offsets count encoded characters.
                payload = _base64_blocks(encoded[offset:])
            else:
                raise InputError("Unsupported appended surface encoding")
        else:
            raise InputError("Unsupported saved surface array encoding")
        limit = expected * dtype.itemsize
        if root.get("compressor"):
            if len(payload) < 3 * header.itemsize:
                raise InputError("Incomplete compressed surface header")
            blocks, block_size, last_size = map(
                int, np.frombuffer(payload[: 3 * header.itemsize], dtype=header)
            )
            # VTK writes a zero remainder when every block, including the
            # final one, is full-sized. It is not an empty final block.
            final_size = last_size or block_size
            if (
                not 1 <= blocks <= 65536
                or block_size <= 0
                or not 0 <= last_size <= block_size
                or (blocks - 1) * block_size + final_size != limit
            ):
                raise InputError("Invalid compressed surface size")
            start = (3 + blocks) * header.itemsize
            if len(payload) < start:
                raise InputError("Incomplete compressed surface header")
            sizes = np.frombuffer(payload[3 * header.itemsize : start], dtype=header)
            chunks = []
            for index, size in enumerate(sizes):
                size = int(size)
                if size <= 0 or start + size > len(payload):
                    raise InputError("Incomplete compressed surface block")
                expected_size = final_size if index == blocks - 1 else block_size
                decoder = zlib.decompressobj()
                chunk = decoder.decompress(
                    payload[start : start + size], expected_size + 1
                )
                if (
                    len(chunk) != expected_size
                    or not decoder.eof
                    or decoder.unused_data
                ):
                    raise InputError("Invalid compressed surface block")
                chunks.append(chunk)
                start += size
            decoded = b"".join(chunks)
        else:
            if len(payload) < header.itemsize:
                raise InputError("Incomplete saved surface header")
            length = int(np.frombuffer(payload[: header.itemsize], dtype=header)[0])
            # v2412 foamVtkPolyWriter.C writes connectivity's size as
            # sizeofData<label>(nConns) * sizeof(label), multiplying twice.
            # Restrict compatibility to one inline, uncompressed signed-label
            # connectivity array with EXACTLY the offset-derived byte count.
            # Never use this exception for coordinates/scalars or a truncated
            # array, and never alter the saved file.
            openfoam_connectivity = (
                connectivity
                and
                format_ == "binary"
                and node.get("Name") == "connectivity"
                and node.get("type") in {"Int32", "Int64"}
                and root.get("header_type") == "UInt64"
                and length == limit * dtype.itemsize
                and len(payload) == header.itemsize + limit
            )
            if not openfoam_connectivity and (length != limit or len(payload) < header.itemsize + length):
                raise InputError("Saved surface array length is inconsistent")
            if format_ == "binary" and len(payload) != header.itemsize + limit:
                raise InputError("Saved inline surface array has extra or missing bytes")
            decoded = payload[header.itemsize : header.itemsize + limit]
        values = np.frombuffer(decoded, dtype=dtype)
    if values.size != expected or not np.isfinite(values).all():
        raise InputError("Saved surface contains invalid array values")
    return values


def _simple_loops(points, face):
    """Split a saved polygon at repeated points into loops that are safe to fill.

    OpenFOAM's isosurface repeats a mesh point where the cut passes exactly
    through it, as at a flat free surface on a mesh plane early in a solve.
    Vertices with identical coordinates count as one, edges of no
    length and steps out and straight back are removed (_reduce_walk), and the
    walk is split into a loop wherever it returns to an earlier vertex. A loop
    is dropped only if all its points lie within
    1e-12 D of one line, D being its diameter (_on_one_line): a numerical
    tolerance that bounds the dropped area by 2e-12 D^2. A loop whose signed
    area cancels is kept and refused by the checks. One remaining loop
    goes to the ordinary single-outline checks. Several must form one safe
    arrangement: repeated points that do not alternate round the walk, each
    pair of lobes facing within 60 degrees of one another,
    the same way round in a common projection, and pairwise free of crossings,
    overlaps and containment, touching only at the repeated points. Otherwise
    the polygon is refused; nothing is filled twice and no gap is filled.
    """
    return _split_walk(points, face)[0]


def _reduce_walk(face):
    """The closed walk without repeated points or out-and-back steps.

    Consecutive copies of a point are merged, and a step out and straight back
    (x, y, x) is removed, round the closed walk too, until none remains. The
    result is the walk's reduced form, the same up to rotation from any start,
    and reversed when the walk is; the removed steps cover nothing and are
    returned as spikes, so that their edges can still be drawn.
    """
    stack, spikes = [], []
    for v in face:
        if stack and stack[-1] == v:
            continue
        if len(stack) > 1 and stack[-2] == v:
            spikes.append([v, stack.pop()])
            continue
        stack.append(v)
    while len(stack) > 1:
        if stack[-1] == stack[0]:
            stack.pop()
        elif len(stack) == 2:
            spikes.append(stack)
            stack = stack[:1]
        elif stack[-1] == stack[1]:
            spikes.append([stack[1], stack[0]])
            stack = stack[1:-1]
        elif stack[-2] == stack[0]:
            spikes.append([stack[0], stack[-1]])
            stack = stack[1:-1]
        else:
            break
    return stack, spikes


def _interleaved(walk):
    """True if two repeated points alternate round the walk (u, v, u, v)."""
    repeated = [v for v, count in Counter(walk).items() if count > 1]
    for i, u in enumerate(repeated):
        for v in repeated[i + 1:]:
            order = [x for x in walk if x == u or x == v]
            if sum(a != b for a, b in zip(order, order[1:] + order[:1])) > 2:
                return True
    return False


def _split_walk(points, face):
    """The kept loops and every piece of the split.

    The walk is reduced first (_reduce_walk). A reduced walk that traverses
    each of its edges as often in one direction as in the other has winding
    number zero everywhere: it covers nothing and is dropped whole (a triangle
    walked out and back). A crossed outline is not such a walk and is refused
    by the checks. If two repeated points alternate round the reduced walk, the
    walk can be split into lobes in more than one way, and lobes that touch at
    two or more points enclose a hole or overlap, so the polygon is refused.
    Otherwise every repeated point closes loops nested within the others, and
    splitting at each return gives the same loops from any start and either
    way round. The split starts from the least rotation (by coordinates) only
    so that each loop's first point is fixed.
    """
    first = {}
    face = [first.setdefault(tuple(points[v].tolist()), v) for v in face]
    walk, spikes = _reduce_walk(face)
    edges = Counter(zip(walk, walk[1:] + walk[:1]))
    if len(walk) < 3 or all(edges[(b, a)] == count for (a, b), count in edges.items()):
        return [], [walk] * (len(walk) > 1) + spikes
    if _interleaved(walk):
        raise InputError("Saved polygon lobes overlap or touch; cannot triangulate safely")
    keys = [tuple(points[v].tolist()) for v in walk]
    start = min(range(len(walk)), key=lambda k: keys[k:] + keys[:k])
    walk = walk[start:] + walk[:start]
    stack, where, loops = [], {}, []
    for v in walk:
        if v in where:
            k = where[v]
            loops.append(stack[k:])
            for u in stack[k + 1:]:
                del where[u]
            del stack[k + 1:]
        else:
            where[v] = len(stack)
            stack.append(v)
    loops.append(stack)
    kept = [loop for loop in loops if len(loop) >= 3 and not _on_one_line(points, loop)]
    if len(kept) > 1:
        _check_arrangement(points, kept)
    return kept, loops + spikes


def _slack():
    """How far apart two projected coordinates may be and still count as one.

    One value per projected axis, in units of the face's scale. The
    predicates judge the coordinates as given, in double precision. Their
    differences from the first point are exact or rounded relative to their own
    size, and the projection divides them by `scale` and adds `tilt` (at most
    0.5, a power of two) times the dropped coordinate, so every projected
    coordinate lies within [-1.5, 1.5] and carries at most a few units of
    rounding in the last place of 1. The slack is 32 such units. It does not
    depend on where the face lies: a motion that keeps every coordinate
    difference exact gives the same decisions. A copy moved in floating point
    holds re-rounded coordinates and is judged as the polygon it now is.
    """
    return 32 * np.finfo(float).eps, 32 * np.finfo(float).eps


def _on_one_line(points, loop):
    """True if every point of the loop lies within 1e-12 D of one line.

    D is the loop's diameter, the largest distance between two of its points,
    and the line passes through such a pair (ties broken by coordinates), so
    the decision does not depend on where the loop starts. The points then lie
    in a strip D long and 2e-12 D wide, which bounds a dropped loop's area by
    2e-12 D^2. The offsets are computed from differences of the coordinates as
    given, so they do not depend on where the loop lies.
    """
    xyz = points[loop].astype(float)
    if len(xyz) < 2:
        return True
    distance = np.linalg.norm(xyz[:, None, :] - xyz[None, :, :], axis=2)
    diameter = float(distance.max())
    if diameter == 0:
        return True
    pairs = [tuple(sorted((tuple(xyz[i]), tuple(xyz[j]))))
             for i, j in zip(*np.nonzero(distance == diameter))]
    first, second = (np.asarray(p) for p in min(pairs))
    direction = second - first
    offsets = np.linalg.norm(np.cross(xyz - first, direction), axis=1) / diameter
    return bool(offsets.max() <= 1e-12 * diameter)


def _newell(points, loop):
    located = points[loop].astype(np.float64)
    local = located - located[0]
    return np.cross(local, np.roll(local, -1, axis=0)).sum(axis=0)


def _check_arrangement(points, loops):
    """Refuse lobes that fold, face apart, cross, overlap or contain one another."""
    folds = "Saved polygon folds back on itself; cannot triangulate safely"
    normals = [_newell(points, loop) for loop in loops]
    total = np.sum(normals, axis=0)
    size = float(np.linalg.norm(total))
    if not math.isfinite(size) or size == 0:
        raise InputError(folds)
    lengths = [float(np.linalg.norm(normal)) for normal in normals]
    if min(lengths) == 0 or any(
        float(np.dot(normals[i], normals[j])) < 0.5 * lengths[i] * lengths[j]
        for i in range(len(normals)) for j in range(i + 1, len(normals))
    ):
        raise InputError(folds)
    every = [v for loop in loops for v in loop]
    located = points[every].astype(np.float64)
    origin = located[0]
    scale = float(np.abs(located - origin).max())
    axis = int(np.argmax(np.abs(total)))
    axes = [i for i in range(3) if i != axis]
    xy = {v: ((p - origin)[axes] / scale).tolist() for v, p in zip(every, located)}
    epsilon = 32 * np.finfo(float).eps
    sx, sy = _slack()

    def cross(a, b, c):
        # As in _triangulate_polygon_projection.
        u = (b[0] - a[0]) * (c[1] - a[1])
        w = (b[1] - a[1]) * (c[0] - a[0])
        difference = u - w
        spread = sx * (abs(c[1] - a[1]) + abs(b[1] - a[1])) + sy * (abs(b[0] - a[0]) + abs(c[0] - a[0]))
        return 0 if abs(difference) <= epsilon * (abs(u) + abs(w)) + 2 * spread else difference

    def on_segment(a, b, p):
        return (
            cross(a, b, p) == 0
            and min(a[0], b[0]) - sx <= p[0] <= max(a[0], b[0]) + sx
            and min(a[1], b[1]) - sy <= p[1] <= max(a[1], b[1]) + sy
        )

    def area(loop):
        return sum(xy[a][0] * xy[b][1] - xy[b][0] * xy[a][1] for a, b in zip(loop, loop[1:] + loop[:1]))

    signs = {math.copysign(1, area(loop)) if area(loop) else 0 for loop in loops}
    if len(signs) != 1 or 0 in signs:
        raise InputError(folds)

    def inside(loop, p):
        # Crossing number; a point on the boundary counts as inside.
        hit = False
        for a, b in zip(loop, loop[1:] + loop[:1]):
            pa, pb = xy[a], xy[b]
            if on_segment(pa, pb, p):
                return True
            if (pa[1] > p[1]) != (pb[1] > p[1]):
                x = pa[0] + (p[1] - pa[1]) * (pb[0] - pa[0]) / (pb[1] - pa[1])
                if x > p[0]:
                    hit = not hit
        return hit

    overlap = "Saved polygon lobes overlap or touch; cannot triangulate safely"
    for i, first_loop in enumerate(loops):
        for second_loop in loops[i + 1:]:
            for a, b in zip(first_loop, first_loop[1:] + first_loop[:1]):
                for c, d in zip(second_loop, second_loop[1:] + second_loop[:1]):
                    shared = {a, b} & {c, d}
                    if len(shared) == 2:
                        raise InputError(overlap)
                    pa, pb, pc, pd = xy[a], xy[b], xy[c], xy[d]
                    if shared:
                        # Touching at the repeated point is allowed; running
                        # along the other edge from it is not.
                        if (c not in shared and on_segment(pa, pb, pc)) or (
                            d not in shared and on_segment(pa, pb, pd)
                        ) or (a not in shared and on_segment(pc, pd, pa)) or (
                            b not in shared and on_segment(pc, pd, pb)
                        ):
                            raise InputError(overlap)
                        continue
                    ab_c, ab_d, cd_a, cd_b = cross(pa, pb, pc), cross(pa, pb, pd), cross(pc, pd, pa), cross(pc, pd, pb)
                    if ((ab_c > 0 > ab_d or ab_c < 0 < ab_d) and (cd_a > 0 > cd_b or cd_a < 0 < cd_b)) or any(
                        (on_segment(pa, pb, pc), on_segment(pa, pb, pd), on_segment(pc, pd, pa), on_segment(pc, pd, pb))
                    ):
                        raise InputError(overlap)
            for one, other in ((first_loop, second_loop), (second_loop, first_loop)):
                probes = [xy[v] for v in other if v not in one] + [
                    [(xy[a][0] + xy[b][0]) / 2, (xy[a][1] + xy[b][1]) / 2]
                    for a, b in zip(other, other[1:] + other[:1])
                ]
                if any(inside(one, p) for p in probes):
                    raise InputError(overlap)


def _triangulate_polygon(points, face):
    """Retain a simple 3D boundary, using a bounded oblique projection if needed."""
    if len(set(face)) != len(face) or len({tuple(points[v].tolist()) for v in face}) != len(face):
        triangles = []
        for loop in _simple_loops(points, face):
            triangles.extend(_triangulate_simple(points, loop))
        return triangles
    # A face whose points all lie on one line covers nothing.
    if _on_one_line(points, face):
        return []
    if len(face) == 3:
        return [tuple(face)]
    return _triangulate_simple(points, face)


def _triangulate_simple(points, face):
    """Triangulate one polygon whose vertices are all distinct."""
    original = None
    for tilt in ((0, 0), (.125, .0625), (-.125, -.0625), (.0625, -.125),
                 (-.0625, .125), (.5, .25), (-.5, -.25), (.25, -.5), (-.25, .5)):
        try:
            return _triangulate_polygon_projection(points, face, tilt)
        except InputError as exc:
            if not str(exc).startswith("Saved polygon "):
                raise
            if original is None:
                original = exc
    raise original


def _triangulate_polygon_projection(points, face, tilt):
    """Ear-clip a simple polygon in its dominant projection, never a blind fan.

    OpenFOAM cut faces can be concave. A fan can cross the hull cutout, so an
    unsupported/degenerate outline is rejected instead of filling its gaps.
    Polygon edges and saved face values are retained by the caller.
    """
    if len(face) == 3:
        return [tuple(face)]
    if len(set(face)) != len(face):
        raise InputError("Saved polygon repeats a vertex; cannot triangulate safely")
    # In double precision, where differences of saved Float32 coordinates are
    # exact unless one exceeds the other 2^29 times.
    located = points[face].astype(np.float64)
    local = located - located[0]
    scale = float(np.abs(local).max())
    if not math.isfinite(scale) or scale <= 0:
        raise InputError("Saved polygon has no usable display area")
    local = local / scale
    normal = np.cross(local, np.roll(local, -1, axis=0)).sum(axis=0)
    axis = int(np.argmax(np.abs(normal)))
    axes = [i for i in range(3) if i != axis]
    xy = (local[:, axes] + local[:, axis, None] * np.asarray(tilt)).tolist()
    epsilon = 32 * np.finfo(float).eps
    sx, sy = _slack()

    def cross(a, b, c):
        # Scale the orientation tolerance to its arithmetic, not the whole
        # face, so short real edges do not become false intersections, plus
        # the rounding of the projected coordinates themselves: x differences
        # multiply the y differences and the reverse (_slack).
        u = (b[0] - a[0]) * (c[1] - a[1])
        v = (b[1] - a[1]) * (c[0] - a[0])
        difference = u - v
        spread = sx * (abs(c[1] - a[1]) + abs(b[1] - a[1])) + sy * (abs(b[0] - a[0]) + abs(c[0] - a[0]))
        return 0 if abs(difference) <= epsilon * (abs(u) + abs(v)) + 2 * spread else difference

    def on_segment(a, b, p):
        return (
            cross(a, b, p) == 0
            and min(a[0], b[0]) - sx <= p[0] <= max(a[0], b[0]) + sx
            and min(a[1], b[1]) - sy <= p[1] <= max(a[1], b[1]) + sy
        )

    size = len(face)
    for i in range(size):
        a, b = xy[i], xy[(i + 1) % size]
        for j in range(i + 1, size):
            if j == i + 1 or (i == 0 and j == size - 1):
                continue
            c, d = xy[j], xy[(j + 1) % size]
            ab_c, ab_d, cd_a, cd_b = (
                cross(a, b, c),
                cross(a, b, d),
                cross(c, d, a),
                cross(c, d, b),
            )
            if (
                (
                    (ab_c > 0 and ab_d < 0)
                    or (ab_c < 0 and ab_d > 0)
                )
                and (
                    (cd_a > 0 and cd_b < 0)
                    or (cd_a < 0 and cd_b > 0)
                )
            ) or any(
                (
                    on_segment(a, b, c),
                    on_segment(a, b, d),
                    on_segment(c, d, a),
                    on_segment(c, d, b),
                )
            ):
                raise InputError(
                    "Saved polygon outline intersects itself; cannot triangulate safely"
                )
    area = sum(
        xy[i][0] * xy[(i + 1) % size][1] - xy[(i + 1) % size][0] * xy[i][1]
        for i in range(size)
    )
    if area == 0:
        raise InputError("Saved polygon has no usable projected display area")
    sign = 1 if area > 0 else -1
    remaining, result = list(range(size)), []
    while len(remaining) > 3:
        for k, b in enumerate(remaining):
            a, c = remaining[k - 1], remaining[(k + 1) % len(remaining)]
            turn = sign * cross(xy[a], xy[b], xy[c])
            if turn == 0 and on_segment(xy[a], xy[c], xy[b]):
                del remaining[k]
                break
            if turn <= 0:
                continue
            if any(
                min(
                    sign * cross(xy[a], xy[b], xy[p]),
                    sign * cross(xy[b], xy[c], xy[p]),
                    sign * cross(xy[c], xy[a], xy[p]),
                )
                >= 0
                for p in remaining
                if p not in (a, b, c)
            ):
                continue
            result.append((face[a], face[b], face[c]))
            del remaining[k]
            break
        else:
            raise InputError("Saved polygon cannot be triangulated safely")
    if len(remaining) != 3 or sign * cross(*(xy[i] for i in remaining)) <= 0:
        raise InputError("Saved polygon cannot be triangulated safely")
    result.append(tuple(face[i] for i in remaining))
    return result


_EPSILON = 32 * np.finfo(float).eps
_OTHER_AXES = np.array([[1, 2], [0, 2], [0, 1]])
_CHUNK = 1 << 21  # array elements per vectorized step, bounding memory


def _polygon_arrays(polygons):
    """Flat vertex indices and vertex counts of a list of polygons."""
    if isinstance(polygons, tuple):
        flat, counts = polygons
        return np.asarray(flat, dtype=np.int64), np.asarray(counts, dtype=np.int64)
    counts = np.fromiter((len(face) for face in polygons), dtype=np.int64, count=len(polygons))
    flat = np.fromiter((v for face in polygons for v in face), dtype=np.int64, count=int(counts.sum()))
    return flat, counts


def _row_sums(rows):
    """Sum each row in numpy's own order for one contiguous reduction.

    numpy adds fewer than eight values in sequence and otherwise in eight
    interleaved partial sums (pairwise summation; rows here are below its
    128-value block). Reproducing that order keeps every per-polygon mean
    bit-identical to ``values[face].mean(dtype=np.float64)``.
    """
    n = rows.shape[1]
    if n < 8:
        total = rows[:, 0].copy()
        for i in range(1, n):
            total = total + rows[:, i]
        return total
    partial = [rows[:, j].copy() for j in range(8)]
    i = 8
    while i < n - n % 8:
        for j in range(8):
            partial[j] = partial[j] + rows[:, i + j]
        i += 8
    total = ((partial[0] + partial[1]) + (partial[2] + partial[3])) + (
        (partial[4] + partial[5]) + (partial[6] + partial[7])
    )
    while i < n:
        total = total + rows[:, i]
        i += 1
    return total


def _polygon_means(values, flat, counts, cancel=None):
    """Per-polygon means of point values, equal to the one-polygon-at-a-time mean."""
    starts = np.zeros(len(counts), dtype=np.int64)
    starts[1:] = np.cumsum(counts)[:-1]
    means = np.empty(len(counts))
    for n in np.unique(counts).tolist():
        chosen = np.flatnonzero(counts == n)
        for first in range(0, len(chosen), max(1, _CHUNK // n)):
            if cancel is not None and cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            part = chosen[first:first + max(1, _CHUNK // n)]
            rows = values[flat[starts[part, None] + np.arange(n)]].astype(np.float64)
            means[part] = _row_sums(rows) / n
    return means


def _polygon_vector_magnitudes(vectors, flat, counts, cancel=None):
    """|mean of each polygon's point vectors|, equal to the one-polygon-at-a-time
    ``np.linalg.norm(vectors[face].mean(axis=0))``.

    numpy reduces axis 0 of a polygon's (n, 3) rows by adding the rows in turn;
    ``np.vecdot`` uses the same dot kernel as ``norm`` of a single vector.
    """
    starts = np.zeros(len(counts), dtype=np.int64)
    starts[1:] = np.cumsum(counts)[:-1]
    magnitudes = np.empty(len(counts))
    for n in np.unique(counts).tolist():
        chosen = np.flatnonzero(counts == n)
        for first in range(0, len(chosen), max(1, _CHUNK // n)):
            if cancel is not None and cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            part = chosen[first:first + max(1, _CHUNK // n)]
            rows = vectors[flat[starts[part, None] + np.arange(n)]]
            total = rows[:, 0, :].copy()
            for i in range(1, n):
                total = total + rows[:, i, :]
            mean = total / n
            magnitudes[part] = np.sqrt(np.vecdot(mean, mean))
    return magnitudes


def _unique_rows(rows):
    """np.unique(rows, axis=0, return_index=True, return_inverse=True), faster.

    Rows of whole numbers are ranked by one mixed-radix integer key that keeps
    their lexicographic order, so the unique rows, their order and the inverse
    are those np.unique gives. Rows whose key would not fit in 63 bits use
    np.unique itself.
    """
    rows = np.asarray(rows)
    low = rows.min(axis=0)
    span = rows.max(axis=0) - low + 1
    if rows.dtype.kind == "f" and not (rows == np.floor(rows)).all():
        span = None
    if span is not None and len(rows) and float(np.prod(span.astype(np.float64))) < 2.0 ** 62:
        shifted = (rows - low).astype(np.int64)
        key = shifted[:, 0].copy()
        for column in range(1, rows.shape[1]):
            key = key * int(span[column]) + shifted[:, column]
        _, index, inverse = np.unique(key, return_index=True, return_inverse=True)
        return rows[index], inverse
    unique, inverse = np.unique(rows, axis=0, return_inverse=True)
    return unique, inverse.reshape(-1)


def _turn(ax, ay, bx, by, cx, cy, sx, sy):
    """_triangulate_polygon_projection's orientation test, for many triples at once."""
    u = (bx - ax) * (cy - ay)
    v = (by - ay) * (cx - ax)
    difference = u - v
    spread = sx * (np.abs(cy - ay) + np.abs(by - ay)) + sy * (np.abs(bx - ax) + np.abs(cx - ax))
    return np.where(np.abs(difference) <= _EPSILON * (np.abs(u) + np.abs(v)) + 2 * spread, 0.0, difference)


def _on_segment(ax, ay, bx, by, px, py, sx, sy):
    return (
        (_turn(ax, ay, bx, by, px, py, sx, sy) == 0)
        & (np.minimum(ax, bx) - sx <= px) & (px <= np.maximum(ax, bx) + sx)
        & (np.minimum(ay, by) - sy <= py) & (py <= np.maximum(ay, by) + sy)
    )


def _fan_polygons(points, faces):
    """Which of these n-gons _triangulate_polygon would clip as a fan around its last vertex.

    For a simple, strictly convex outline the ear-clipping loop takes the ear at
    the first remaining vertex every time, giving (n-1, s, s+1) for s < n-3 and
    then (n-3, n-2, n-1). This repeats the loop's own checks in its first
    projection, with the same arithmetic and tolerances, and accepts a polygon
    only when every check would pass. Any other polygon goes through
    _triangulate_polygon itself, so results and errors are unchanged.
    """
    m, n = faces.shape
    ordered = np.sort(faces, axis=1)
    ok = ~(ordered[:, 1:] == ordered[:, :-1]).any(axis=1)
    located = points[faces].astype(np.float64)
    local = located - located[:, :1]
    scale = np.abs(local).max(axis=(1, 2))
    ok &= np.isfinite(scale) & (scale > 0)
    safe = np.where(ok, scale, 1)
    local = local / safe[:, None, None]
    crossed = np.cross(local, np.roll(local, -1, axis=1))
    normal = crossed[:, 0].copy()
    for i in range(1, n):
        normal = normal + crossed[:, i]
    axis = np.argmax(np.abs(normal), axis=1)
    # _slack of the first projection, as columns for each polygon's pairs and triples.
    sx = sy = np.full((m, 1), _EPSILON)
    kept = np.take_along_axis(local, _OTHER_AXES[axis][:, None, :], axis=2).astype(np.float64)
    tilt = np.take_along_axis(local, axis[:, None, None], axis=2).astype(np.float64) * 0.0
    x, y = (kept + tilt)[..., 0], (kept + tilt)[..., 1]
    # self-intersection: every pair of non-adjacent edges
    first, second = np.array([(i, j) for i in range(n) for j in range(i + 2, n) if not (i == 0 and j == n - 1)]).T
    ax, ay, bx, by = x[:, first], y[:, first], x[:, (first + 1) % n], y[:, (first + 1) % n]
    cx, cy, dx, dy = x[:, second], y[:, second], x[:, (second + 1) % n], y[:, (second + 1) % n]
    ab_c, ab_d, cd_a, cd_b = _turn(ax, ay, bx, by, cx, cy, sx, sy), _turn(ax, ay, bx, by, dx, dy, sx, sy), _turn(cx, cy, dx, dy, ax, ay, sx, sy), _turn(cx, cy, dx, dy, bx, by, sx, sy)
    crossing = (((ab_c > 0) & (ab_d < 0)) | ((ab_c < 0) & (ab_d > 0))) & (((cd_a > 0) & (cd_b < 0)) | ((cd_a < 0) & (cd_b > 0)))
    touching = _on_segment(ax, ay, bx, by, cx, cy, sx, sy) | _on_segment(ax, ay, bx, by, dx, dy, sx, sy) | _on_segment(cx, cy, dx, dy, ax, ay, sx, sy) | _on_segment(cx, cy, dx, dy, bx, by, sx, sy)
    ok &= ~(crossing | touching).any(axis=1)
    area = x[:, 0] * y[:, 1 % n] - x[:, 1 % n] * y[:, 0]
    for i in range(1, n):
        area = area + (x[:, i] * y[:, (i + 1) % n] - x[:, (i + 1) % n] * y[:, i])
    ok &= area != 0
    # _triangulate_polygon drops a face within 1e-12 D of one line (_on_one_line).
    # Its points then lie within h <= 1e-12 D of a segment at most D long, so its
    # projection covers at most 2hD + pi h^2, about 2e-12 D^2; and D is at most
    # 2 sqrt(3) in these scaled units, so the doubled scaled area is at most about
    # 4.8e-11. Above 1e-10 the face is certainly not dropped and the fan stands;
    # below, the face goes to _triangulate_polygon.
    ok &= np.abs(area) > 1e-10
    sign = np.where(area > 0, 1.0, -1.0)
    last = n - 1
    for s in range(n - 3):
        ok &= sign * _turn(x[:, last], y[:, last], x[:, s], y[:, s], x[:, s + 1], y[:, s + 1], sx[:, 0], sy[:, 0]) > 0
        for p in range(s + 2, n - 1):
            inside = np.minimum(np.minimum(
                sign * _turn(x[:, last], y[:, last], x[:, s], y[:, s], x[:, p], y[:, p], sx[:, 0], sy[:, 0]),
                sign * _turn(x[:, s], y[:, s], x[:, s + 1], y[:, s + 1], x[:, p], y[:, p], sx[:, 0], sy[:, 0])),
                sign * _turn(x[:, s + 1], y[:, s + 1], x[:, last], y[:, last], x[:, p], y[:, p], sx[:, 0], sy[:, 0]))
            ok &= inside < 0
    ok &= sign * _turn(x[:, n - 3], y[:, n - 3], x[:, n - 2], y[:, n - 2], x[:, last], y[:, last], sx[:, 0], sy[:, 0]) > 0
    return ok


def _triangulate_polygons(points, flat, counts, cancel=None, unfilled=None, reasons=None):
    """Display triangles and their source polygons, in polygon order.

    The result equals applying _triangulate_polygon to every polygon in turn;
    triangles and simple strictly convex polygons are triangulated in vectorized
    form, and every other polygon by _triangulate_polygon itself.

    A polygon that cannot be filled safely is refused by _triangulate_polygon.
    With `unfilled` (a list), such a polygon gets no triangle and its index is
    appended, so that one polygon does not withhold the whole surface;
    without it the refusal is raised, as before. Nothing is filled that the
    checks refuse. With `reasons` (a list), the first refusal's text is appended.
    """
    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")

    starts = np.zeros(len(counts), dtype=np.int64)
    starts[1:] = np.cumsum(counts)[:-1]
    fan = counts == 3
    # A triangle within 1e-12 D of one line (D its longest edge) is dropped by
    # _triangulate_polygon. Its doubled area is then at most 1e-12 D^2, so one
    # above 2e-12 D^2 certainly stands; any other goes to _triangulate_polygon,
    # as do triangles with a repeated point (no area).
    chosen = np.flatnonzero(fan)
    step = max(1, _CHUNK // 9)
    for first in range(0, len(chosen), step):
        check_cancel()
        part = chosen[first:first + step]
        corners = points[flat[starts[part, None] + np.arange(3)]].astype(np.float64)
        sides = corners[:, [1, 2, 2]] - corners[:, [0, 0, 1]]
        doubled = np.linalg.norm(np.cross(sides[:, 0], sides[:, 1]), axis=1)
        fan[part] = doubled > 2e-12 * (sides * sides).sum(axis=2).max(axis=1)
    for n in np.unique(counts).tolist():
        if n == 3:
            continue
        chosen = np.flatnonzero(counts == n)
        step = max(1, _CHUNK // (n * n * 4))
        for first in range(0, len(chosen), step):
            check_cancel()
            part = chosen[first:first + step]
            fan[part] = _fan_polygons(points, flat[starts[part, None] + np.arange(n)])
    others = {}
    for index in np.flatnonzero(~fan).tolist():
        if len(others) % 1024 == 0:
            check_cancel()
        start = int(starts[index])
        try:
            others[index] = _triangulate_polygon(points, flat[start:start + int(counts[index])].tolist())
        except InputError as exc:
            if unfilled is None or not str(exc).startswith("Saved polygon "):
                raise
            others[index] = []
            unfilled.append(index)
            if reasons is not None and not reasons:
                reasons.append(str(exc))
    sizes = np.where(fan, counts - 2, 0)
    for index, result in others.items():
        sizes[index] = len(result)
    first = np.zeros(len(counts), dtype=np.int64)
    first[1:] = np.cumsum(sizes)[:-1]
    triangles = np.empty((int(sizes.sum()), 3), dtype=np.int64)
    for n in np.unique(counts[fan]).tolist():
        check_cancel()
        chosen = np.flatnonzero(fan & (counts == n))
        faces = flat[starts[chosen, None] + np.arange(n)]
        for s in range(n - 3):
            triangles[first[chosen] + s] = faces[:, [n - 1, s, s + 1]]
        triangles[first[chosen] + n - 3] = faces[:, [n - 3, n - 2, n - 1]]
    for index, result in others.items():
        if result:
            triangles[first[index]:first[index] + len(result)] = result
    return triangles, np.repeat(np.arange(len(counts), dtype=np.int64), sizes)


def _reduce_surface(points, polygons, values, *, max_faces=MAX_FACES, cancel=None,
                    preserve_boundary=False, interface=False, unfilled=None, reasons=None):
    """Approximate a written result by deterministic spatial vertex clustering.

    Source polygons are triangulated for this display only. Coincident triangles
    with the same orientation use source-area-weighted colours; oppositely
    oriented duplicates are removed. This can alter small features/topology and
    must never be used to assess mesh quality or calculate resistance.
    Free surfaces cancel opposed copies in pairs, retaining a net sheet.
    Normally each source open edge is protected separately.
    With `unfilled` (a list), a source polygon that cannot be filled safely is
    left out of the display and its index appended (_triangulate_polygons). The
    reduced display has triangles only: neither the outline of such a polygon
    nor its place is in it, so it is reported as left out, not as drawn open. `reasons` (a list) receives the first refusal's text.
    """

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")

    check_cancel()
    flat, polygon_sizes = _polygon_arrays(polygons)
    boundary_vertices = np.empty(0, dtype=np.int64)
    if preserve_boundary:
        # The alpha=0.5 surface is open at the hull and domain boundaries.
        # Keep every original open edge exactly: averaging its points with
        # interior points can pull the water away from the separate hull layer.
        # Use source polygon perimeters, not triangulation diagonals. No weld,
        # extension to a hull, smoothing or filling of source gaps is allowed.
        starts = np.zeros(len(polygon_sizes), dtype=np.int64)
        starts[1:] = np.cumsum(polygon_sizes)[:-1]
        vertices = flat
        following = np.roll(vertices, -1)
        following[np.roll(starts, -1) - 1] = vertices[starts]
        keys = np.minimum(vertices, following) * len(points) + np.maximum(vertices, following)
        edges, counts = np.unique(keys, return_counts=True)
        open_edges = edges[counts == 1]
        boundary_vertices = np.unique(np.concatenate((open_edges // len(points), open_edges % len(points))))
        del vertices, following, keys, edges, counts, open_edges
        check_cancel()
    triangles, owners = _triangulate_polygons(points, flat, polygon_sizes, cancel, unfilled, reasons)
    a, b, c = (points[triangles[:, i]] for i in range(3))
    areas = np.linalg.norm(np.cross(b - a, c - a), axis=1) * 0.5
    valid = np.isfinite(areas) & (areas > 0)
    triangles, owners, areas = triangles[valid], owners[valid], areas[valid]
    if not len(triangles) or not math.isfinite(float(areas.sum())):
        raise InputError("Saved surface has no finite, nondegenerate display area")
    every = np.asarray(values, dtype=float)
    scalar = every[owners]
    source_min, source_max = every.min(), every.max()
    origin = points.min(axis=0)
    extent = points.max(axis=0) - origin
    if not np.isfinite(extent).all():
        raise InputError("Saved surface coordinate range is unsupported")
    # Keep the actual symmetry boundary separate from nearby interior vertices.
    # Otherwise averaging a boundary cluster moves y=0 inward, and reflecting
    # the reduced half-domain creates a false slit. Never close a source gap or
    # snap a full-domain surface to a plane it did not contain.
    plane_tolerance = max(float(np.max(extent)), 1.0) * 1e-12
    on_plane = np.abs(points[:, 1]) <= plane_tolerance
    half_domain = (
        np.any(on_plane)
        and (points[:, 1].max() <= plane_tolerance
             or points[:, 1].min() >= -plane_tolerance)
    )
    step = math.sqrt(float(areas.sum()) / max_faces) * 0.75
    if not math.isfinite(step) or step <= 0:
        raise InputError("Saved surface scale is unsupported")
    for _ in range(16):
        check_cancel()
        cells = np.floor((points - origin) / step)
        if len(boundary_vertices):
            # Each boundary point has its own cluster; interior points may
            # still be reduced within the existing display budget.
            fixed = np.full(len(points), -1, dtype=np.int64)
            fixed[boundary_vertices] = boundary_vertices
            cells = np.column_stack((cells, fixed))
        if half_domain:
            cells = np.column_stack((cells, on_plane))
        if not np.isfinite(cells).all():
            raise InputError("Saved surface scale is unsupported")
        _, inverse = _unique_rows(cells)
        mapped = inverse[triangles]
        valid = (
            (mapped[:, 0] != mapped[:, 1])
            & (mapped[:, 1] != mapped[:, 2])
            & (mapped[:, 0] != mapped[:, 2])
        )
        mapped = mapped[valid]
        if not len(mapped):
            raise InputError("No usable surface remains at the display budget")
        weight, field = areas[valid], scalar[valid]
        # Canonical vertex order plus permutation parity distinguishes opposite
        # faces; retaining both gives overlapping colours and false holes.
        canonical = np.sort(mapped, axis=1)
        direction = (
            (mapped[:, 0] > mapped[:, 1]).astype(np.int8)
            + (mapped[:, 0] > mapped[:, 2]).astype(np.int8)
            + (mapped[:, 1] > mapped[:, 2]).astype(np.int8)
        ) % 2
        unique, group = _unique_rows(canonical)
        forwards = np.bincount(group, weights=1 - direction, minlength=len(unique))
        backwards = np.bincount(group, weights=direction, minlength=len(unique))
        # At a cluster corner an intact interface can map to the same
        # triangle twice one way and once the other way. Dropping the
        # entire group cuts a triangular hole. Cancel opposite copies in
        # pairs and draw the net winding once. No new triangle is inferred.
        water = interface or preserve_boundary
        keep = (forwards != backwards if water else
                (forwards == 0) | (backwards == 0))
        faces = unique[keep]
        if not len(faces):
            raise InputError("No usable surface remains at the display budget")
        if len(faces) <= min(max_faces, MAX_VERTICES // 3, MAX_TRIANGLES):
            if water:
                # Only like-oriented contributions enter the flat-colour view.
                weight = np.where(direction == (backwards > forwards)[group], weight, 0.)
            totals = np.bincount(group, weights=weight, minlength=len(unique))
            weighted = np.bincount(group, weights=weight * field, minlength=len(unique))
            if not np.isfinite(weighted).all() or not np.isfinite(totals).all():
                raise InputError(
                    "Saved scalar range is unsupported for display reduction"
                )
            reduced_values = np.clip(
                weighted[keep] / totals[keep], source_min, source_max
            )
            reverse = backwards[keep] > forwards[keep]
            faces[reverse] = faces[reverse][:, [0, 2, 1]]
            counts = np.bincount(inverse)
            centroids = np.column_stack(
                [
                    np.bincount(inverse, weights=points[:, axis]) / counts
                    for axis in range(3)
                ]
            )
            if half_domain:
                plane_clusters = np.unique(inverse[on_plane])
                centroids[plane_clusters, 1] = 0.0
            if len(boundary_vertices):
                centroids[inverse[boundary_vertices]] = points[boundary_vertices]
            used, lookup = np.unique(faces, return_inverse=True)
            check_cancel()
            return (
                centroids[used],
                lookup.reshape(-1, 3).tolist(),
                reduced_values.tolist(),
            )
        step *= 1.35
    raise InputError(
        BOUNDARY_BUDGET + "; use an external viewer. The saved surface is unchanged"
        if preserve_boundary else
        "This surface could not be reduced within the display budget"
    )


def read_saved_surface(path, field, *, cancel=None, max_faces=None):
    """Read solver-written VTP; never regenerate or invent a missing surface.

    Point-valued fields and interface vertex z are averaged over each saved
    polygon for flat colours. Large surfaces are reduced for display only;
    original case files, source bounds, scalar range and counts are retained.
    ``max_faces`` defaults to ``MAX_FACES``, read when called; an animation frame
    passes ``ANIMATION_MAX_FACES``.
    """
    max_faces = MAX_FACES if max_faces is None else max_faces
    root, piece, appended = _vtp_document(path)
    try:
        count, faces = (
            int(piece.get("NumberOfPoints", "0")),
            int(piece.get("NumberOfPolys", "0")),
        )
        if count == 0 or faces == 0:
            raise InputError("This saved surface has no polygons. A water-fraction 0.5 interface may not exist at this time; select another complete saved time")
        if not 0 < count <= MAX_POINTS or not 0 < faces <= MAX_SAVED_FACES:
            raise InputError(
                "Saved surface exceeds the bounded input limit "
                f"({MAX_SAVED_FACES:,} polygons / {MAX_POINTS:,} points). "
                "The saved result is unchanged."
            )
        if any(
            int(piece.get(key, "0"))
            for key in ("NumberOfVerts", "NumberOfLines", "NumberOfStrips")
        ):
            raise InputError("Only polygon surfaces are supported")
        points_node = piece.find("./Points/DataArray")
        if points_node is None or points_node.get("NumberOfComponents", "1") != "3":
            raise InputError("Invalid saved surface coordinates")
        points = _vtp_array(points_node, root, appended, count * 3).reshape(-1, 3)
        offsets_node = piece.find('./Polys/DataArray[@Name="offsets"]')
        connection_node = piece.find('./Polys/DataArray[@Name="connectivity"]')
        offsets = _vtp_array(offsets_node, root, appended, faces)
        if (
            offsets.dtype.kind not in "iu"
            or np.any(np.diff(offsets.astype(np.int64)) < 3)
            or offsets[0] < 3
        ):
            raise InputError("Invalid saved surface polygon offsets")
        entries = int(offsets[-1])
        if entries > MAX_SAVED_ENTRIES:
            raise InputError(
                "Saved surface exceeds the bounded input connectivity limit. "
                "The saved result is unchanged."
            )
        connectivity = _vtp_array(connection_node, root, appended, entries, connectivity=True)
        if (
            connectivity.dtype.kind not in "iu"
            or connectivity.min() < 0
            or connectivity.max() >= count
        ):
            raise InputError("Saved surface polygon has an invalid point")
        if cancel is not None and cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")
        counts = np.diff(offsets.astype(np.int64), prepend=0)
        if counts.min() < 3 or counts.max() > 64:
            raise InputError("Unsupported saved surface polygon size")
        flat = connectivity.astype(np.int64)
        polygons = (flat, counts)
        if field == "z":
            values = _polygon_means(points[:, 2], flat, counts, cancel)
            association = (
                "mean saved vertex elevation per polygon; no surface reconstruction"
            )
        else:
            node = piece.find(f'./CellData/DataArray[@Name="{field}"]')
            at_points = node is None
            if at_points:
                node = piece.find(f'./PointData/DataArray[@Name="{field}"]')
            components = 3 if field == "U" else 1
            if node is None or node.get("NumberOfComponents", "1") != str(components):
                raise InputError(
                    "Requested scalar was not written on this saved surface"
                )
            saved = _vtp_array(node, root, appended, (count if at_points else faces) * components)
            if field == "U":
                vectors = saved.reshape(-1, 3).astype(np.float64)
                values = _polygon_vector_magnitudes(vectors, flat, counts, cancel) if at_points else np.linalg.norm(vectors, axis=1)
            else:
                values = _polygon_means(saved, flat, counts, cancel) if at_points else saved.astype(np.float64)
            association = (
                "mean of saved point values per polygon"
                if at_points
                else "saved polygon values; no smoothing"
            )
            if field == "U":
                association += "; magnitude of the saved velocity vector"
        bounds = [points.min(axis=0).tolist(), points.max(axis=0).tolist()]
        value_range = [float(values.min()), float(values.max())]
        reduced = (
            faces > max_faces
            or entries > MAX_VERTICES
            or entries - 2 * faces > MAX_TRIANGLES
        )
        # Source polygons the reduction could not fill safely, which it leaves out;
        # the complete view sends every polygon as saved and the browser decides
        # the same way, drawing the outline of one it does not fill.
        unfilled, reasons, edges_reduced = [], [], False
        if reduced:
            try:
                reduction = _reduce_surface(
                    points, polygons, values, max_faces=max_faces, cancel=cancel,
                    preserve_boundary=field == "z", interface=field == "z",
                    unfilled=unfilled, reasons=reasons,
                )
            except InputError as exc:
                # A free surface whose open edges cannot all be kept within the display
                # budget is still shown, reduced as a whole and said so.
                if field != "z" or not str(exc).startswith(BOUNDARY_BUDGET):
                    raise
                del unfilled[:], reasons[:]
                edges_reduced = True
                reduction = _reduce_surface(
                    points, polygons, values, max_faces=max_faces, cancel=cancel,
                    preserve_boundary=False, interface=True, unfilled=unfilled, reasons=reasons,
                )
            points, polygons, values = reduction
            association += "; source-area-weighted colours on reduced display triangles"
            if edges_reduced:
                association += "; open edges reduced with the rest of the surface"
        else:
            polygons = [face.tolist() for face in np.split(connectivity, np.cumsum(counts)[:-1])]
            values = values.tolist()
        return {
            "points": points.reshape(-1).tolist(),
            "faces": polygons,
            "values": values,
            "bounds": bounds,
            "saved_faces": faces,
            "display_faces": len(polygons),
            "unfilled_faces": len(unfilled),
            "unfilled_reason": reasons[0] if reasons else "",
            "edges_reduced": edges_reduced,
            "sample_stride": 1,
            "sampled": False,
            "decimated": reduced,
            "display_method": "spatial vertex clustering"
            if reduced
            else "complete written surface",
            "source_value_range": value_range,
            "association": association,
        }
    except InputError:
        raise
    except (ValueError, OverflowError, IndexError, zlib.error) as exc:
        raise InputError("Saved surface data is incomplete or invalid") from exc


def _surface_metadata(path):
    """Discover arrays without allocating or decoding the full VTK payload.

    This is a catalogue hint only. read_saved_surface still validates all data
    and hashes the selected file before it can be displayed.
    """
    from xml.parsers import expat

    info = path.stat()
    if path.is_symlink() or not path.is_file() or info.st_size > MAX_FILE:
        raise InputError("Saved surface exceeds the display-file limit")
    parser = expat.ParserCreate()
    stack, fields, pieces = [], set(), []

    class AppendedData(Exception):
        pass

    def start(name, attrs):
        if name == "AppendedData":
            raise AppendedData
        if not stack and (name != "VTKFile" or attrs.get("type") != "PolyData"):
            raise InputError("Expected VTK PolyData")
        if name == "Piece":
            pieces.append(int(attrs.get("NumberOfPolys", "0")))
        if name == "DataArray" and stack and stack[-1] in {"PointData", "CellData"}:
            fields.add(attrs.get("Name"))
        stack.append(name)

    def forbidden(*_):
        raise InputError("Unsupported XML declarations in saved surface")

    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _: stack.pop()
    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(65536):
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
    except AppendedData:
        pass
    except (expat.ExpatError, IndexError) as exc:
        raise InputError("Incomplete saved surface header") from exc
    identity = lambda stat: (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if len(pieces) != 1 or identity(path.stat()) != identity(info):
        raise InputError("Saved surface changed or has unsupported pieces")
    return pieces[0], fields


def _saved_catalogue(case, cache=None, first_only=False):
    base = _owned(case, "postProcessing/freeSurface")
    if not base.is_dir():
        return [], []
    times, patch_counts = [], {}
    entries = list(base.iterdir())
    if len(entries) > 20000:
        raise InputError("Too many saved surface times")
    for directory in entries:
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or not TIME.fullmatch(directory.name)
            or not 0 < float(directory.name) < float("inf")
        ):
            continue
        fields_by_patch = {}
        for patch, supported in SAVED_SURFACES.items():
            path = _owned(base, f"{directory.name}/{patch}.vtp")
            if not path.is_file():
                continue
            try:
                info = path.stat()
                key = (str(path), info.st_dev, info.st_ino, info.st_size,
                       info.st_mtime_ns, info.st_ctime_ns)
                metadata = cache.get(key) if cache is not None else None
                if metadata is None:
                    metadata = _surface_metadata(path)
                    if cache is not None:
                        if len(cache) >= 128:
                            cache.clear()
                        cache[key] = metadata
                count, available = metadata
                fields = (
                    ["z"] if patch == "interface" else sorted(supported & available)
                )
                if count > 0 and fields:
                    fields_by_patch[patch] = fields
                    patch_counts[patch] = max(count, patch_counts.get(patch, 0))
            except (InputError, ValueError):
                continue
        if fields_by_patch:
            times.append(
                {
                    "time": directory.name,
                    "fields": sorted(
                        {v for values in fields_by_patch.values() for v in values}
                    ),
                    "patch_fields": fields_by_patch,
                }
            )
            if first_only:
                break
    times.sort(key=lambda row: float(row["time"]))
    return times, [
        {"name": name, "faces": count} for name, count in patch_counts.items()
    ]


def _animation_catalogue(case, cache=None, first_only=False):
    """The free-surface frames a solve wrote for an animation, oldest first; with
    ``first_only``, no more than the first readable one found."""
    base = _owned(case, "postProcessing/animation")
    if not base.is_dir():
        return [], []
    entries = list(base.iterdir())
    if len(entries) > 20000:
        raise InputError("Too many saved animation frames")
    times, faces = [], 0
    for directory in entries:
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or not TIME.fullmatch(directory.name)
            or not 0 < float(directory.name) < float("inf")
        ):
            continue
        path = _owned(base, f"{directory.name}/interface.vtp")
        if not path.is_file():
            continue
        try:
            info = path.stat()
            key = (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            metadata = cache.get(key) if cache is not None else None
            if metadata is None:
                metadata = _surface_metadata(path)
                if cache is not None:
                    if len(cache) >= 128:
                        cache.clear()
                    cache[key] = metadata
            count, _ = metadata
        except (InputError, ValueError, OSError):
            continue  # a frame still being written, or not a surface, is not listed
        if count > 0:
            times.append({"time": directory.name, "fields": ["z"], "patch_fields": {"interface": ["z"]}})
            faces = max(faces, count)
            if first_only:
                break
    times.sort(key=lambda row: float(row["time"]))
    return times, ([{"name": "interface", "faces": faces}] if times else [])


class ViewerManager:
    def __init__(self, workspace, queue, runtime):
        self.workspace, self.queue, self.runtime = workspace, queue, runtime
        self.lock = threading.Lock()
        self.current = None
        self.thread = None
        self.cancel = threading.Event()
        self.closing = threading.Event()
        self.blocked = False
        self.catalogue_cache = {}
        self.fields_cache = {}  # by case folder: the times and sizes of its folders of times, and whether it has one to show
        # Tools whose OpenFOAM v2412 identity was checked this session, by path and
        # SHA-256; the same executable is not started again just to print -help.
        self.verified_tools = {}
        self.pruned = False

    def _run(self, run_id):
        _identifier(run_id)
        state = self.workspace.state()
        run = next(
            (
                r
                for r in state.get("retained_runs", state["runs"])
                if r["run_id"] == run_id
            ),
            None,
        )
        if run is None:
            raise InputError("Select a published case")
        return run

    def _ended_case(self, state):
        """The case folder of a job whose solve has ended, or None."""
        if (
            state["phase"] != "solve"
            or state["status"] != "finished"
            or not state["active_attempt"]
            or (state.get("result") or {}).get("processes_stopped") is not True
        ):
            return None
        return _owned(self.workspace.path, state["active_attempt"] + "/case")

    def animation_saved(self, state):
        """Whether the ended solve of a job has a readable animation frame, its own or one kept from
        the solve it continued: what the catalogue would show, without reading every frame."""
        try:
            case = self._ended_case(state)
            return case is not None and bool(_animation_catalogue(case, self.catalogue_cache, first_only=True)[0])
        except (InputError, OSError):
            return False

    def fields_saved(self, state):
        """Whether the ended Time-domain solve of a job has a saved time to show: written surfaces, the
        fields they can be made from, or boundary fields of the whole mesh. Output that cannot be read
        counts, so that the page says why. The fields are searched again when a folder that holds times
        changes and after the case is opened."""
        from shipcfd.gui.field_surfaces import candidates

        try:
            case = self._ended_case(state)
            if case is None:
                return False
            stamp = tuple(
                (folder.stat().st_mtime_ns, sum(1 for _ in folder.iterdir())) if folder.is_dir() else None
                for folder in (case, case / "processor0")
            )
            # The written surfaces are looked up each time, as the frames are; a search of the fields is kept.
            if _saved_catalogue(case, self.catalogue_cache, first_only=True)[0]:
                return True
            known = self.fields_cache.get(case)
            if known and known[0] == stamp:
                return known[1]
            names = [item.name for item in case.iterdir()]
            cores = sum(1 for name in names if re.fullmatch(r"processor\d+", name)) or 1
            found = (
                any(TIME.fullmatch(name) and 0 < float(name) < math.inf and any(_field_path(case, name, f).is_file() for f in FIELDS)
                    for name in names)
                or bool(candidates(case, cores))
            )
            self.fields_cache[case] = (stamp, found)
            return found
        except (InputError, ValueError, OSError):
            return True

    def _sources(self, run_id):
        self._run(run_id)
        try:
            state = self.queue.get(run_id)
        except JobError:
            return []
        sources = []
        mesh = state.get("accepted_mesh")
        stopped = (state.get("result") or {}).get("processes_stopped") is True
        if mesh:
            sources.append(
                {
                    "kind": "mesh",
                    "case": mesh["case"],
                    "diagnostic": False,
                    "outcome": "accepted mesh",
                }
            )
        elif (
            state["phase"] == "mesh"
            and state["status"] == "finished"
            and stopped
            and state["active_attempt"]
        ):
            sources.append(
                {
                    "kind": "mesh",
                    "case": state["active_attempt"] + "/case",
                    "diagnostic": True,
                    "outcome": state["outcome"] or "failed mesh",
                }
            )
        active_solve = state["phase"] == "solve" and state["status"] in {"running", "stop_requested"}
        if (
            state["phase"] == "solve"
            and state["status"] == "finished"
            and stopped
            and state["active_attempt"]
        ):
            sources.append(
                {
                    "kind": "fields",
                    "case": state["active_attempt"] + "/case",
                    "diagnostic": state["outcome"] != "completed",
                    "outcome": state["outcome"],
                }
            )
            sources.append(dict(sources[-1], kind="surfaces"))
            # Frames for an animation are offered once the solver has stopped, so that
            # every frame is complete.
            sources.append(dict(sources[-1], kind="animation"))
        elif active_solve and state["active_attempt"]:
            sources.append({"kind": "surfaces", "case": state["active_attempt"] + "/case",
                            "diagnostic": True, "outcome": "solve in progress · provisional snapshot",
                            "live_snapshot": True})
        return sources

    def catalogue(self, run_id):
        with self.lock:
            prune, self.pruned = not self.pruned, True
        if prune:
            # Once per session: free private copies left by earlier versions or
            # interrupted generations, and bound the stored surfaces.
            try:
                self._prune_stored_surfaces()
            except OSError:
                pass
        result, notices, storage = [], [], None
        quick = self._run(run_id).get("method") == QUICK_ESTIMATE
        for source in self._sources(run_id):
            if quick and source["kind"] in {"surfaces", "animation"}:
                # No free surface is computed; the saved boundary fields are shown instead.
                continue
            case = _owned(self.workspace.path, source["case"])
            self.fields_cache.pop(case, None)       # what is found now is also what the list says next
            if source["kind"] == "animation":
                try:
                    times, patches = _animation_catalogue(case, self.catalogue_cache)
                except (InputError, OSError) as exc:
                    notices.append("Saved animation frames are unavailable: " + str(exc))
                    continue
                if times:
                    result.append(
                        {k: v for k, v in source.items() if k != "case"}
                        | {"attempt": case.parent.name, "times": times, "patches": patches}
                    )
                continue
            if source["kind"] == "surfaces":
                times, patches = _saved_catalogue(case, self.catalogue_cache)
                from shipcfd.gui.field_surfaces import candidates, parents
                from shipcfd.gui.monitor import _plain

                try:
                    boundaries, topology = _mesh_boundaries(case)
                    cores = topology["processor_count"] or 1
                    controls = _text(_owned(case, "system/controlDict"), 65536)
                    interval = re.search(r"\bwriteInterval\s+([0-9.eE+\-]+)\s*;", controls)
                    control = re.search(r"\bwriteControl\s+(\w+)\s*;", controls)
                    seconds = float(interval[1]) if interval and control and control[1] in {"runTime", "adjustableRunTime"} else None
                    storage = {"processor_count": cores, "field_path": "processorN/<time>/" if cores > 1 else "<time>/",
                               "write_interval_s": seconds if seconds and math.isfinite(seconds) else None}
                    has_centreplane = any(p["name"] == "midPlane" and p["faces"] for p in boundaries)
                    available = candidates(case, cores) if any(p["name"] == "hull" and p["faces"] for p in boundaries) else []
                    known = {item["time"]: item for item in times}
                    for time_name in available:
                        hull_fields = ["p", "p_rgh", "U", "alpha.water"]
                        if all(_plain(parent, time_name + "/yPlus").is_file() for parent in parents(case, cores)):
                            hull_fields.append("yPlus")
                        item = known.get(time_name)
                        if item is None:
                            item = {"time": time_name, "fields": [], "patch_fields": {}}
                            times.append(item)
                        offered = [("hullSurface", hull_fields), ("interface", ["z"])]
                        if has_centreplane:
                            offered.append(("centreplane", ["p", "p_rgh", "U", "alpha.water"]))
                        for patch_name, fields in offered:
                            if patch_name not in item["patch_fields"]:
                                item["patch_fields"][patch_name] = fields
                                item["derive"] = True
                        item["fields"] = sorted({f for fields in item["patch_fields"].values() for f in fields})
                    times.sort(key=lambda item: float(item["time"]))
                    if available:
                        for name in ("hullSurface", "interface", *(["centreplane"] if has_centreplane else [])):
                            if not any(p["name"] == name for p in patches):
                                patches.append({"name": name, "faces": 0})
                except (InputError, ValueError, OSError) as exc:
                    notices.append("Saved-field surface generation is unavailable: " + str(exc))
                if times:
                    result.append(
                        {k: v for k, v in source.items() if k != "case"}
                        | {
                            "attempt": case.parent.name,
                            "times": times,
                            "patches": patches,
                        }
                    )
                continue
            try:
                patches, topology = _mesh_boundaries(case)
                status = topology["reconstruction_status"]
                if topology["reconstruction_required"] and status == "failed":
                    # Say so rather than showing the root blockMesh box or
                    # repeating the same serial step in a private copy.
                    notices.append(
                        RECONSTRUCTION_UNAVAILABLE
                        if source["kind"] == "mesh"
                        else FIELDS_UNAVAILABLE
                    )
                    continue
                if topology["reconstruction_required"] and (
                    source["kind"] == "fields" or status == "succeeded"
                ):
                    global_patches = _patches(case)
                    if sorted(
                        (p["name"], p["faces"], p["type"]) for p in patches
                    ) != sorted(
                        (p["name"], p["faces"], p["type"]) for p in global_patches
                    ):
                        notices.append(
                            "Saved boundary fields are unavailable: the global mesh does not match the saved processor mesh. Solver-written surfaces, if saved, are listed separately."
                            if source["kind"] == "fields"
                            else "The recorded global mesh does not match the saved processor mesh; it is not displayed."
                        )
                        continue
                    patches = global_patches
                    topology = {
                        **topology,
                        "mesh_source": "constant/polyMesh",
                        "reconstruction_required": False,
                    }
            except InputError as exc:
                notices.append(str(exc))
                continue
            times = []
            if source["kind"] == "mesh":
                times.append({"time": "0", "fields": ["mesh"]})
            else:
                entries = list(case.iterdir())
                if len(entries) > 20000:
                    raise InputError("Too many saved entries for the surface viewer")
                for path in entries:
                    if (
                        path.is_symlink()
                        or not path.is_dir()
                        or not TIME.fullmatch(path.name)
                    ):
                        continue
                    number = float(path.name)
                    if not math.isfinite(number) or number <= 0:
                        continue
                    fields = sorted(
                        f for f in (QUICK_FIELDS if quick else FIELDS)
                        if _field_path(case, path.name, f).is_file()
                    )
                    if fields:
                        item = {"time": path.name, "fields": fields}
                        if quick:
                            # The water does not move at the hull, and y+ and the wall shear
                            # stress exist only there.
                            item["patch_fields"] = {
                                name: [f for f in fields if (f != "U" if name == "hull"
                                                             else f in {"p", "U"})]
                                for name in FLOW_PATCHES}
                        times.append(item)
                times.sort(key=lambda item: float(item["time"]))
                if quick:
                    patches = [p for p in patches if p["name"] in FLOW_PATCHES]
            if times:
                has_hull = any(p["name"] == "hull" for p in patches)
                detail = (
                    "Saved processor patches are combined for display using a private mesh copy; the source case is unchanged. "
                    if topology["reconstruction_required"]
                    else ""
                )
                if source["kind"] == "mesh" and not has_hull:
                    detail += "No nonempty hull boundary patch is saved in this mesh. Outer box patches alone do not show a hull-conforming mesh or a hull cutout."
                # The domain of a Quick estimate ends at the still waterline, so its waterplane is
                # a boundary of the mesh and no section is added.
                if source["kind"] == "mesh" and has_hull and not any(p["name"] == "waterplane" for p in patches):
                    from shipcfd.gui.mesh_surface import _file
                    parents = [case / f"processor{i}" for i in range(topology["processor_count"])] if topology["processor_count"] else [case]
                    if all(_file(parent, "faces").is_file() and _file(parent, "points").is_file() for parent in parents):
                        patches = [*patches, {"name": "waterplane", "faces": 0, "type": "section at z=0"}]
                result.append(
                    {k: v for k, v in source.items() if k != "case"}
                    | {
                        "attempt": case.parent.name,
                        "times": times,
                        "patches": patches,
                        **topology,
                        "has_hull": has_hull,
                        "detail": detail.strip(),
                    }
                )
        try:
            state = self.queue.get(run_id)
        except JobError:
            state = {}
        active_solve = state.get("phase") == "solve" and state.get("status") in {
            "queued",
            "running",
            "stop_requested",
        }
        confirmed_stopped = (state.get("result") or {}).get("processes_stopped") is True
        if active_solve:
            availability = "The solve is running. Its complete saved times can be shown now; the flow may still be in its start-up transient. A write still in progress cannot be displayed."
        elif state.get("phase") == "solve" and state.get("status") in {
            "waiting",
            "paused",
        }:
            availability = "This case has no flow results yet. Start or resume the solver in Solve."
        elif state.get("phase") == "solve" and not confirmed_stopped:
            availability = "It is not confirmed that the solver has stopped, so its results cannot be shown yet. The mesh can be shown."
        elif not any(s["kind"] in {"fields", "surfaces"} for s in result):
            availability = "No complete saved flow results were found for this solve. The mesh can be shown."
        else:
            availability = "Every complete saved time is listed. Results of a short, stopped or failed solve are provisional."
        if quick and state.get("phase") == "solve":
            saved = any(s["kind"] == "fields" for s in result)
            if active_solve:
                availability = "The solve is running. Its flow fields can be shown when it ends."
            elif saved:
                availability = "Saved iterations: pressure, wall y⁺ and skin friction on the hull; pressure and flow speed on the centreplane and the waterplane. A stopped or failed solve is provisional."
            elif confirmed_stopped:
                availability = "No complete saved flow results were found for this solve. The mesh can be shown."
        return {
            "run_id": run_id,
            "sources": result,
            "results_available": any(
                s["kind"] in {"fields", "surfaces"} for s in result
            ),
            "active_solve": active_solve,
            "storage": storage,
            "detail": " ".join([availability, *dict.fromkeys(notices)]),
            # What stands in the way of a surface, without the sentence on the flow results: the Mesh view
            # shows this alone.
            "notices": " ".join(dict.fromkeys(notices)),
        }

    def start(self, request):
        if not isinstance(request, dict) or set(request) != {
            "run_id",
            "input_sha256",
            "attempt",
            "kind",
            "time",
            "patch",
            "field",
        }:
            raise InputError("Unsupported surface-view request")
        run = self._run(request["run_id"])
        if request["input_sha256"] != run["input_sha256"]:
            raise Conflict("Stale case checksum")
        if not all(
            isinstance(request[k], str) for k in ("kind", "time", "patch", "field")
        ):
            raise InputError("Invalid surface selection")
        catalogue = self.catalogue(run["run_id"])
        source = next(
            (s for s in catalogue["sources"] if s["kind"] == request["kind"]), None
        )
        time = (
            next((t for t in source["times"] if t["time"] == request["time"]), None)
            if source
            else None
        )
        if (
            not time
            or request["field"] not in time["fields"]
            or request["patch"] not in {p["name"] for p in source["patches"]}
            or request["attempt"] != source["attempt"]
            or (
                (source["kind"] in {"surfaces", "animation"} or "patch_fields" in time)
                and request["field"]
                not in time.get("patch_fields", {}).get(request["patch"], [])
            )
        ):
            raise InputError("Select an available patch, time and field")
        patch_faces = next(
            p["faces"] for p in source["patches"] if p["name"] == request["patch"]
        )
        if source["kind"] not in {"surfaces", "animation"} and patch_faces > MAX_PATCH_FACES:
            raise InputError(
                f"Patch {request['patch']} has {patch_faces:,} saved faces from "
                f"{source.get('mesh_source', 'the saved boundary mesh')}, above "
                f"the {MAX_PATCH_FACES:,}-face complete-view limit. "
                "Choose a smaller boundary patch or use an external mesh viewer. No faces were dropped; "
                "the saved mesh is unchanged."
            )
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Application is closing")
            self._run(request["run_id"])
            if self.blocked:
                raise Conflict(
                    "A previous display process has not confirmed termination. Further conversions are blocked; close the application to request cleanup before reopening it."
                )
            if self.thread and self.thread.is_alive():
                raise Conflict("A surface is already loading; wait or cancel that view")
            view_id = uuid.uuid4().hex
            self.cancel = threading.Event()
            # Close can arrive between the closing check and replacing this
            # attempt's event. Keep that cancellation even in this narrow race.
            if self.closing.is_set():
                self.cancel.set()
                raise Conflict("Application is closing")
            self.current = {
                "view_id": view_id,
                "status": "loading",
                "detail": "Reading the saved boundary surface. Large patches can take a few minutes (three-minute conversion limit).",
            }
            self.thread = threading.Thread(
                target=self._convert,
                args=(dict(request), view_id),
                name="shipcfd-viewer",
            )
            self.thread.start()
            return dict(self.current)

    def status(self, view_id, *, data=False):
        _identifier(view_id)
        with self.lock:
            if not self.current or self.current["view_id"] != view_id:
                raise InputError(
                    "This view is no longer current; load the surface again"
                )
            if data:
                if self.current["status"] != "ready":
                    raise Conflict("The surface is not ready")
                return self.current["data"]
            return {k: v for k, v in self.current.items() if k != "data"}

    def stop(self, request):
        if not isinstance(request, dict) or set(request) != {"view_id"}:
            raise InputError("Unsupported cancel-view request")
        _identifier(request["view_id"])
        with self.lock:
            if not self.current or self.current["view_id"] != request["view_id"]:
                raise InputError("This view is no longer current")
            if self.current["status"] != "loading":
                return {"cancelling": False}
            self.cancel.set()
            return {"cancelling": True}

    def _verified_tool(self, name, directory):
        executable = shutil.which(name, path=self.runtime.environment.get("PATH", ""))
        if not executable:
            raise InputError(
                f"OpenFOAM {name} is unavailable; run installation/repair after jobs finish"
            )
        executable = str(Path(executable).absolute())
        digest = _sha(Path(executable))
        verified = getattr(self.runtime, "executables", {}).get(name)
        expected = getattr(self.runtime, "hashes", {}).get(verified)
        if verified and (verified != executable or expected != digest):
            raise InputError(
                f"The verified {name} executable changed; restart and repeat runtime checks"
            )
        if self.verified_tools.get(name) == (executable, digest):
            return executable, digest
        check = directory / ("identity-" + name)
        check.mkdir()
        result = guarded(
            check,
            check,
            [{"argv": [executable, "-help"], "log": "command.log", "timeout": 8}],
            {executable: digest},
            self.runtime.environment,
            self.cancel,
        )
        self._require_stopped(result)
        if result["returncode"] != 0 or not VERSION.search(
            (check / "command.log").read_text(errors="replace")
        ):
            raise InputError(f"{name} could not verify OpenFOAM v2412 identity")
        self.verified_tools[name] = (executable, digest)
        return executable, digest

    def _private_mesh(self, case, directory, topology):
        """Copy bounded mesh inputs; reconstructing must never touch acceptance."""
        deadline = time.monotonic() + 180

        def pulse():
            if self.cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            if time.monotonic() > deadline:
                raise InputError(
                    "Private mesh copy exceeded the three-minute display limit; simulation files were kept"
                )

        pending = [case / "system"] + [
            case / f"processor{i}/constant/polyMesh"
            for i in range(topology["processor_count"])
        ]
        files, size, entries = [], 0, 0
        while pending:
            pulse()
            path = pending.pop()
            entries += 1
            if entries > MAX_VIEW_COPY_FILES * 2 or path.is_symlink():
                raise InputError(
                    "Private mesh copy has too many entries or linked files"
                )
            relative = path.relative_to(case).as_posix()
            checked = _owned(case, relative)
            if path.is_dir():
                for child in path.iterdir():
                    pending.append(child)
                    if len(pending) > MAX_VIEW_COPY_FILES * 2:
                        raise InputError("Private mesh copy has too many entries")
            elif path.is_file():
                length = checked.stat().st_size
                size += length
                if (
                    length > 1024 * 1024 * 1024
                    or size > MAX_VIEW_COPY_BYTES
                    or len(files) >= MAX_VIEW_COPY_FILES
                ):
                    raise InputError(
                        "Private mesh copy exceeds the 4 GiB / 32,768-file display limit. Use an external mesh viewer; the source case is unchanged."
                    )
                files.append((relative, length))
            else:
                raise InputError(
                    "Private mesh copy contains a missing or nonregular input"
                )
        if shutil.disk_usage(directory).free < size * 3 + MAX_FILE:
            raise InputError(
                "Insufficient free disk space for a private display mesh reconstruction; the source case is unchanged"
            )
        target, manifest = directory / "case", []
        target.mkdir()
        (target / "constant").mkdir()
        (target / "0").mkdir()
        for relative, length in sorted(files):
            pulse()
            source = _owned(case, relative)
            before = source.stat()
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            digest, copied = hashlib.sha256(), 0
            with source.open("rb") as reader, destination.open("xb") as writer:
                while chunk := reader.read(1024 * 1024):
                    pulse()
                    copied += len(chunk)
                    if copied > length:
                        raise Conflict(
                            "Saved mesh changed during its private display copy"
                        )
                    digest.update(chunk)
                    writer.write(chunk)
            after = source.stat()
            identity = lambda value: (
                value.st_dev,
                value.st_ino,
                value.st_size,
                value.st_mtime_ns,
                value.st_ctime_ns,
            )
            if copied != length or identity(before) != identity(after):
                raise Conflict("Saved mesh changed during its private display copy")
            manifest.append(
                {"path": relative, "size": length, "sha256": digest.hexdigest()}
            )
        _atomic_write(directory / "source-mesh.json", _json_bytes(manifest))
        return target, manifest

    def _verify_snapshot(self, case, manifest):
        for item in manifest:
            if self.cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            path = case / item["path"]
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size != item["size"]
                or _sha(path) != item["sha256"]
            ):
                raise Conflict(
                    "Saved mesh changed while it was being displayed; refresh before viewing"
                )

    def _convert(self, request, view_id):
        try:
            source = next(
                (
                    s
                    for s in self._sources(request["run_id"])
                    if s["kind"] == request["kind"]
                ),
                None,
            )
            if source is None or Path(source["case"]).parent.name != request["attempt"]:
                raise InputError(
                    "The selected saved attempt changed. Refresh saved surfaces and select it again."
                )
            case = _owned(self.workspace.path, source["case"])
            if source["kind"] in {"surfaces", "animation"}:
                self._read_written_surface(request, source, case, view_id)
                return
            if source["kind"] == "mesh" and not source["diagnostic"]:
                self.queue._verify_mesh(self.queue.get(request["run_id"]))
            if source["kind"] == "mesh" and self._read_mesh_surface(request, source, case, view_id):
                return
            if not self.runtime.info.get("preflight_passed"):
                raise InputError(
                    "OpenFOAM must pass runtime checks before converting saved surfaces"
                )
            if _sha(WORKER) != self.runtime.info["worker_sha256"]:
                raise InputError(
                    "The native process supervisor changed; restart the application"
                )
            directory = _owned(self.workspace.path, "views/" + view_id)
            directory.mkdir(parents=True, exist_ok=False)
            _atomic_write(directory / "request.json", _json_bytes(request))
            executable, digest = self._verified_tool("foamToVTK", directory)
            patches, topology = _mesh_boundaries(case)
            display_case, snapshot, reconstructed = case, [], False
            status = topology["reconstruction_status"]
            if topology["reconstruction_required"] and status == "failed":
                raise InputError(
                    RECONSTRUCTION_UNAVAILABLE
                    if source["kind"] == "mesh"
                    else FIELDS_UNAVAILABLE
                )
            if topology["reconstruction_required"] and (
                source["kind"] == "fields" or status == "succeeded"
            ):
                if sorted(
                    (p["name"], p["faces"], p["type"]) for p in patches
                ) != sorted((p["name"], p["faces"], p["type"]) for p in _patches(case)):
                    raise Conflict(
                        "The saved global mesh and processor boundaries disagree; refresh before viewing"
                    )
                topology = {
                    **topology,
                    "mesh_source": "constant/polyMesh",
                    "reconstruction_required": False,
                }
            if source["kind"] == "mesh" and topology["reconstruction_required"]:
                with self.lock:
                    self.current["detail"] = (
                        "Copying the saved processor mesh for private display reconstruction; the source case is unchanged."
                    )
                display_case, snapshot = self._private_mesh(case, directory, topology)
                reconstruct, reconstruct_digest = self._verified_tool(
                    "reconstructParMesh", directory
                )
                with self.lock:
                    self.current["detail"] = (
                        "Reconstructing the private display mesh (three-minute limit); the accepted mesh and simulation job are unchanged."
                    )
                receipt = directory / "reconstruction"
                receipt.mkdir()
                result = guarded(
                    receipt,
                    display_case,
                    [
                        {
                            "argv": [
                                reconstruct,
                                "-case",
                                str(display_case),
                                "-constant",
                                "-noFunctionObjects",
                                "-no-libs",
                            ],
                            "log": str(directory / "log.reconstructParMesh"),
                            "timeout": 180,
                            "require_end": True,
                        }
                    ],
                    {reconstruct: reconstruct_digest},
                    self.runtime.environment,
                    self.cancel,
                )
                self._require_stopped(result)
                if self.cancel.is_set():
                    raise InputError("View cancelled; simulation files were kept")
                if result["returncode"] != 0:
                    raise InputError(
                        "Private display mesh reconstruction failed. Its log is retained with the display files; the source case is unchanged."
                    )
                global_patches = _patches(display_case)
                if sorted(
                    (p["name"], p["faces"], p["type"]) for p in patches
                ) != sorted((p["name"], p["faces"], p["type"]) for p in global_patches):
                    raise InputError(
                        "Reconstructed display patches do not match the saved processor boundary inventory"
                    )
                reconstructed = True
            display = directory / "surface"
            display.mkdir()
            args = [
                executable,
                "-case",
                str(display_case),
                "-name",
                os.path.relpath(display, display_case),
                "-ascii",
                "-legacy",
                "-no-internal",
                "-no-point-data",
                "-no-finite-area",
                "-no-lagrangian",
                "-noFunctionObjects",
                "-no-libs",
                "-time",
                request["time"],
                "-patches",
                "(" + request["patch"] + ")",
            ]
            args += (
                ["-no-fields"]
                if request["field"] == "mesh"
                else ["-fields", "(" + request["field"] + ")"]
            )
            result = guarded(
                directory,
                display_case,
                [
                    {
                        "argv": args,
                        "log": str(directory / "log.foamToVTK"),
                        "timeout": 180,
                    }
                ],
                {executable: digest},
                self.runtime.environment,
                self.cancel,
            )
            self._require_stopped(result)
            if self.cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            if result["returncode"] != 0 or not result["processes_stopped"]:
                raise InputError(
                    "Surface conversion did not complete. Its log is retained with the display files; simulation files were kept."
                )
            patch = _owned(display, request["patch"])
            paths = list(patch.glob("*.vtk"))
            if len(paths) != 1:
                raise InputError(
                    "No single saved surface was produced for this selection"
                )
            path = _owned(display, paths[0].relative_to(display).as_posix())
            data = read_surface(path, request["field"], cancel=self.cancel)
            patch_info = next(p for p in patches if p["name"] == request["patch"])
            if data["saved_faces"] != patch_info["faces"]:
                raise InputError(
                    "Converted boundary face count does not match the saved mesh; no incomplete patch was displayed"
                )
            if self.cancel.is_set():
                raise InputError("View cancelled; simulation files were kept")
            self._verify_snapshot(case, snapshot)
            if source["kind"] == "mesh" and not source["diagnostic"]:
                self.queue._verify_mesh(self.queue.get(request["run_id"]))
            if not any(
                s["kind"] == source["kind"] and s["case"] == source["case"]
                for s in self._sources(request["run_id"])
            ):
                raise Conflict(
                    "The selected saved attempt changed while loading; refresh before viewing"
                )
            data.update(
                {
                    **request,
                    "attempt": case.parent.name,
                    "diagnostic": source["diagnostic"],
                    "outcome": source["outcome"],
                    "units": _units(case, request["time"], request["field"]),
                    "converter_sha256": digest,
                    "coordinates": "case frame, metres",
                    "association": "saved boundary-face values; " + (
                        "magnitude of the saved wall shear stress vector" if request["field"] == "wallShearStress"
                        else "velocity is magnitude") + "; no point interpolation",
                    "mesh_source": topology["mesh_source"],
                    "mesh_reconstructed": reconstructed,
                    "has_hull": any(p["name"] == "hull" for p in patches),
                    "patch_type": patch_info["type"],
                    "source_mesh_sha256": hashlib.sha256(
                        _json_bytes(snapshot)
                    ).hexdigest()
                    if snapshot
                    else None,
                }
            )
            data.update(self._quick_view(request, case, data["values"]))
            _atomic_write(directory / "display.json", _json_bytes(data))
            with self.lock:
                self.current.update(status="ready", detail="Surface ready", data=data)
        except Exception as exc:  # noqa: BLE001 — display failure must not affect solver ownership
            partial = self.workspace.path / "views" / view_id / "field-case"
            if not self.blocked and partial.is_dir() and not partial.is_symlink():
                shutil.rmtree(partial, ignore_errors=True)
            with self.lock:
                self.current.update(
                    status="recovery_required"
                    if self.blocked
                    else "cancelled"
                    if self.cancel.is_set()
                    else "error",
                    detail=str(exc),
                )

    def _quick_view(self, request, case, values=None):
        """The coefficients of a Quick estimate's saved values and the hull they belong to."""
        run = self._run(request["run_id"])
        if run.get("method") != QUICK_ESTIMATE:
            return {}
        # Below the waterline the hull and the waterplane are saved surfaces themselves; the
        # centreplane is shown with the whole hull in its cutout.
        shape = hull_shape(case, run.get("prepared_hull_sha256"),
                           above_waterline=request["patch"] != "midPlane", cancel=self.cancel)
        view = {"quick": True}
        if shape:
            view["hull_box"] = shape["box"]
            if values is not None and request["patch"] != "waterplane" and shape["faces"]:
                view["hull_shape"] = {"points": shape["points"], "faces": shape["faces"]}
        if values is not None:
            view["values"], view["units"] = coefficients(values, request["field"], run["U"])
            view["association"] = (
                "saved boundary-face values" + ("" if request["field"] == "yPlus" else
                {"p": " divided by half the square of the ship speed",
                 "U": ", magnitude divided by the ship speed",
                 "wallShearStress": ", magnitude divided by half the square of the ship speed, times 1000",
                 }[request["field"]]) + "; interpolated between the faces for display")
        return view

    def _read_mesh_surface(self, request, source, case, view_id):
        from shipcfd.gui.mesh_surface import read_boundary_mesh

        patches, topology = _mesh_boundaries(case)
        section = request["patch"] == "waterplane" and not any(p["name"] == "waterplane" for p in patches)
        if section:
            from shipcfd.gui.mesh_section import read_waterplane_mesh
            hull = read_boundary_mesh(case, "hull", topology, cancel=self.cancel,
                                      max_faces=MAX_FACES, max_vertices=MAX_VERTICES,
                                      max_triangles=MAX_TRIANGLES)
            if hull is None:
                raise InputError("The saved volume mesh is unavailable for a waterplane section")
            lo, hi = hull["bounds"]
            length = hi[0] - lo[0]
            if length <= 0:
                raise InputError("The saved hull has no usable length")
            width = max(abs(lo[1]), abs(hi[1]), length * .05)
            bounds = [[lo[0] - length * .25, -width * 3 if lo[1] < -length*1e-9 else 0.],
                      [hi[0] + length * .25, width * 3 if hi[1] > length*1e-9 else 0.]]
            data = read_waterplane_mesh(case, topology, cancel=self.cancel, bounds=bounds,
                                       max_segments=MAX_FACES)
            patch = {"type": "section at z=0"}
        else:
            data = read_boundary_mesh(case, request["patch"], topology, cancel=self.cancel,
                                  max_faces=MAX_FACES, max_vertices=MAX_VERTICES,
                                  max_triangles=MAX_TRIANGLES)
        if data is None:
            return False
        if not section:
            patch = next(p for p in patches if p["name"] == request["patch"])
        if not section and data["saved_faces"] != patch["faces"]:
            raise InputError("Saved boundary face count changed while loading")
        if self.cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")
        if not source["diagnostic"]:
            self.queue._verify_mesh(self.queue.get(request["run_id"]))
        if not any(s["kind"] == "mesh" and s["case"] == source["case"]
                   for s in self._sources(request["run_id"])):
            raise Conflict("The saved mesh attempt changed while loading")
        data.update({**request, "attempt": case.parent.name, "diagnostic": source["diagnostic"],
                     "outcome": source["outcome"], "units": "metres", "coordinates": "case frame, metres",
                     "association": "saved face intersections at z=0, clipped to the hull neighbourhood" if section else "complete saved boundary faces and coordinates; no volume cells loaded",
                     "mesh_source": "processor*/constant/polyMesh" if topology["processor_count"] else "constant/polyMesh",
                     "mesh_reconstructed": False, "has_hull": any(p["name"] == "hull" for p in patches),
                     "patch_type": patch["type"], **self._quick_view(request, case)})
        directory = _owned(self.workspace.path, "views/" + view_id)
        directory.mkdir(parents=True, exist_ok=False)
        _atomic_write(directory / "request.json", _json_bytes(request))
        _atomic_write(directory / "display.json", _json_bytes(data))
        with self.lock:
            self.current.update(status="ready", detail="Saved boundary mesh ready", data=data)
        return True

    def _derived_store(self, request, source):
        """The folder that keeps the surfaces generated from one saved write.

        It sits beside the display folders, so deleting the case deletes it
        (case_purge.case_views finds its request.json), and it survives a
        restart, so the same saved time is not copied and post-processed again.
        """
        text = "\0".join((request["run_id"], request["input_sha256"], str(source.get("case")), request["time"]))
        return _owned(self.workspace.path, "views/" + hashlib.sha256(text.encode()).hexdigest()[:32])

    def _stored_surface(self, store, request, source, current):
        """The stored surface for this request, or None if it must be generated again."""
        record = store / DERIVED_RECORD
        try:
            if store.is_symlink() or not store.is_dir() or record.is_symlink() or not record.is_file():
                return None
            value = json.loads(record.read_text())
        except (OSError, ValueError):
            return None
        if (
            not isinstance(value, dict)
            or value.get("schema") != DERIVED_SCHEMA
            or [value.get(k) for k in ("run_id", "input_sha256", "case", "time")]
            != [request["run_id"], request["input_sha256"], source.get("case"), request["time"]]
            or not isinstance(value.get("files"), dict)
            or _stable_stats(value.get("source_stats")) != _stable_stats(json.loads(json.dumps(current)))
        ):
            return None
        path = _owned(store, f"postProcessing/freeSurface/{request['time']}/{request['patch']}.vtp")
        expected = value["files"].get(request["patch"] + ".vtp")
        if expected is not None and (path.is_symlink() or not path.is_file() or _sha(path) != expected):
            return None
        try:
            os.utime(record)  # most recently used, for the size limit
        except OSError:
            pass
        return path

    def _keep_surfaces(self, generated, store, request, source, cache, digest):
        """Keep the generated surfaces only, then delete the private copy of mesh and fields."""
        produced = _owned(generated, f"postProcessing/freeSurface/{request['time']}")
        staging = _owned(self.workspace.path, "views/.derived-" + uuid.uuid4().hex)
        target = staging / f"postProcessing/freeSurface/{request['time']}"
        target.mkdir(parents=True)
        files = {}
        if produced.is_dir() and not produced.is_symlink():
            for path in sorted(produced.iterdir()):
                if path.suffix == ".vtp" and path.stem in SAVED_SURFACES and path.is_file() and not path.is_symlink():
                    os.replace(path, target / path.name)
                    files[path.name] = _sha(target / path.name)
        _atomic_write(staging / "request.json", _json_bytes({**request, "kind": "derived-surfaces"}))
        _atomic_write(staging / DERIVED_RECORD, _json_bytes({
            "schema": DERIVED_SCHEMA, "run_id": request["run_id"], "input_sha256": request["input_sha256"],
            "case": source.get("case"), "attempt": request["attempt"], "time": request["time"],
            "source_stats": cache["source_stats"], "files": files, "generator_sha256": digest,
        }))
        if store.exists() or store.is_symlink():
            if store.is_symlink() or not store.is_dir():
                raise Conflict("A stored display surface is linked or not a folder; it was not replaced")
            shutil.rmtree(store)
        os.replace(staging, store)
        shutil.rmtree(cache["case"], ignore_errors=True)
        try:
            self._prune_stored_surfaces(keep=store)
        except OSError:
            pass  # a concurrent case deletion; the next prune completes it
        return store

    def _prune_stored_surfaces(self, keep=None, limit=None):
        """Bound the stored surfaces and remove leftovers no session will use.

        Removes unfinished stores, private mesh-and-field copies left by earlier
        versions or interrupted generations, and stored surfaces whose saved
        attempt no longer exists; then the least recently used stores until
        they total at most DERIVED_LIMIT bytes. Solver cases are never touched.
        """
        limit = DERIVED_LIMIT if limit is None else limit
        views = self.workspace.path / "views"
        if views.is_symlink() or not views.is_dir():
            return
        stores = []
        for folder in views.iterdir():
            if folder.is_symlink() or not folder.is_dir() or folder == keep:
                continue
            if folder.name.startswith(".derived-"):
                shutil.rmtree(folder, ignore_errors=True)
                continue
            copy = folder / "field-case"
            if re.fullmatch(r"[0-9a-f]{32}", folder.name) and copy.is_dir() and not copy.is_symlink():
                shutil.rmtree(copy, ignore_errors=True)
            record = folder / DERIVED_RECORD
            if not record.is_file() or record.is_symlink():
                continue
            try:
                value = json.loads(record.read_text())
                case = _owned(self.workspace.path, value["case"])
            except (OSError, ValueError, KeyError, TypeError, RunRecordError):
                continue
            if not case.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
                continue
            size = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file() and not p.is_symlink())
            stores.append((record.stat().st_mtime_ns, size, folder))
        if keep is not None and keep.is_dir():
            stores.append((math.inf, sum(p.stat().st_size for p in keep.rglob("*") if p.is_file() and not p.is_symlink()), None))
        total = sum(size for _, size, _ in stores)
        for _, size, folder in sorted(stores, key=lambda item: item[0]):
            if total <= limit:
                break
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
                total -= size

    def _derived_surface(self, request, source, case, view_id):
        from shipcfd.gui.field_surfaces import fingerprint

        _, topology = _mesh_boundaries(case)
        cores = topology["processor_count"] or 1
        current = fingerprint(case, cores, request["time"])
        store = self._derived_store(request, source)
        stored = self._stored_surface(store, request, source, current)
        if stored is not None:
            self.queue._verify_mesh(self.queue.get(request["run_id"]))
            return stored
        if source.get("live_snapshot"):
            from shipcfd.native_worker import memory_snapshot

            size = sum(item.get("size", 0) for item in current)
            available = memory_snapshot().get("memory_available_bytes")
            required = max(1024**3, size * 6)
            if not isinstance(available, int) or available < required:
                raise InputError("Complete saved fields exist, but private contour generation during a solve has insufficient free memory for its conservative display estimate. Written contours can still be read. Stop the solve to generate these contours from the same saved time; a fresh run is not needed.")
            slot = self.queue.native_display_slot(solve_job=request["run_id"], solve_attempt=source["case"].removesuffix("/case"))
        else:
            slot = self.queue.native_display_slot()
        with slot as lease:
            try:
                return self._generate_surface(request, source, case, view_id, cores, store)
            finally:
                lease["processes_stopped"] = not self.blocked

    def _generate_surface(self, request, source, case, view_id, cores, store):
        from shipcfd.gui.field_surfaces import fingerprint, prepare

        if not self.runtime.info.get("preflight_passed") or _sha(WORKER) != self.runtime.info.get("worker_sha256"):
            raise InputError("Runtime checks must pass before generating saved-field surfaces; restart or repair the application")
        self.queue._verify_mesh(self.queue.get(request["run_id"]))
        directory = _owned(self.workspace.path, "views/" + view_id)
        directory.mkdir(parents=True, exist_ok=False)
        with self.lock:
            self.current["detail"] = "Verifying the selected complete saved write, then copying it for private 3D generation. The solver is not advanced."
        patches, _ = _mesh_boundaries(case)
        cache = prepare(case, directory, cores, request["time"], cancel=self.cancel,
                        centreplane=any(p["name"] == "midPlane" for p in patches))
        executable, digest = self._verified_tool("postProcess", directory)
        argv = [executable, "-case", str(cache["case"]), "-time", request["time"],
                "-fields", "(alpha.water p p_rgh U yPlus)", "-no-libs"]
        executables = {executable: digest}
        if cores > 1:
            mpi = getattr(self.runtime, "executables", {}).get("mpirun")
            expected = getattr(self.runtime, "hashes", {}).get(mpi)
            if not mpi or not expected or _sha(Path(mpi)) != expected:
                raise InputError("The verified MPI launcher is unavailable for this saved parallel case")
            argv = [mpi, "-np", str(cores), "--host", f"localhost:{cores}", *argv, "-parallel"]
            executables[mpi] = expected
        with self.lock:
            self.current["detail"] = "Generating the hull, centreplane and water-fraction 0.5 surfaces from the selected saved fields, once for this saved time. No simulation steps are run."
        result = guarded(directory, cache["case"], [{"argv": argv, "log": str(directory / "log.postProcess"),
                                                    "timeout": 180, "require_end": True}],
                         executables, self.runtime.environment, self.cancel)
        self._require_stopped(result)
        if self.cancel.is_set():
            raise InputError("View cancelled; original saved fields were kept")
        if result["returncode"] != 0:
            raise InputError("Saved-field surface generation did not complete. Its log is retained with the display files; select another complete time or review diagnostics")
        if not source.get("live_snapshot") and cache["source_stats"] != fingerprint(case, cores, request["time"]):
            raise Conflict("Saved fields changed during private surface generation")
        self.queue._verify_mesh(self.queue.get(request["run_id"]))
        store = self._keep_surfaces(cache["case"], store, request, source, cache, digest)
        return _owned(store, f"postProcessing/freeSurface/{request['time']}/{request['patch']}.vtp")

    def _read_written_surface(self, request, source, case, view_id):
        frame = source["kind"] == "animation"
        path = _owned(
            case,
            f"postProcessing/{'animation' if frame else 'freeSurface'}/{request['time']}/{request['patch']}.vtp",
        )
        # A frame is only ever read as the solver wrote it; it is never generated from fields.
        derived = not path.is_file() and not frame
        if derived:
            path = self._derived_surface(request, source, case, view_id)
        if not path.is_file():
            raise InputError("No surface exists at this time. The saved fields may contain no water-fraction 0.5 interface; select another time")
        before = _sha(path)
        data = read_saved_surface(
            path, request["field"], cancel=self.cancel, max_faces=ANIMATION_MAX_FACES if frame else MAX_FACES
        )
        if self.cancel.is_set():
            raise InputError("View cancelled; simulation files were kept")
        if _sha(path) != before:
            raise Conflict(
                "Saved surface changed while it was being read; refresh before viewing"
            )
        if not any(
            s["kind"] == source["kind"] and s["case"] == source["case"]
            for s in self._sources(request["run_id"])
        ):
            raise Conflict(
                "The selected saved attempt changed while loading; refresh before viewing"
            )
        data.update(
            {
                **request,
                "attempt": case.parent.name,
                "diagnostic": source["diagnostic"],
                "outcome": source["outcome"],
                "units": {
                    "z": "metres · elevation above z = 0",
                    "p": "Pa · saved interFoam pressure",
                    "p_rgh": "Pa · saved reduced pressure",
                    "U": "m/s · saved velocity magnitude",
                    "alpha.water": "dimensionless · saved water fraction",
                    "yPlus": "dimensionless",
                }[request["field"]],
                "coordinates": "case frame, metres",
                "source_sha256": before,
                "source": path.relative_to(self.workspace.path).as_posix() if derived else path.relative_to(case).as_posix(),
                "derived_from_saved_fields": derived,
                "live_snapshot": bool(source.get("live_snapshot")),
            }
        )
        # A frame of an animation leaves no record under views/: a dozen frames are read at each
        # load, and the record is written for no reader. Other views keep theirs.
        if not frame:
            directory = _owned(self.workspace.path, "views/" + view_id)
            directory.mkdir(parents=True, exist_ok=True)
            _atomic_write(directory / "request.json", _json_bytes(request))
            _atomic_write(directory / "display.json", _json_bytes(data))
        with self.lock:
            self.current.update(
                status="ready", detail="Saved solver surface ready", data=data
            )

    def _require_stopped(self, result):
        if result.get("processes_stopped") is not True:
            with self.lock:
                self.blocked = True
            raise InputError(
                "Display-process termination is unconfirmed. Further conversions are blocked. Close the application to request cleanup; no simulation case was removed."
            )

    def request_close(self):
        self.closing.set()
        self.cancel.set()

    def close(self):
        self.request_close()
        if self.thread:
            self.thread.join()
