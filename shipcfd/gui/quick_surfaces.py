# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""What the viewer adds to the saved surfaces of a Quick estimate.

The calculation covers the water below the still waterline only, in a domain several hull
lengths long. The saved values are shown as coefficients of the ship's speed. The hull that
the case was prepared from places the view, and its shape outside the calculation is drawn in
grey.
"""

from __future__ import annotations

import hashlib
import math

import numpy as np

from shipcfd.gui.workspace import InputError
from shipcfd.run_record import RunRecordError, _owned

# The surfaces that show the flow. The outer boundaries of the domain do not.
FLOW_PATCHES = ("hull", "midPlane", "waterplane")
HULL = "constant/triSurface/hull.stl"
MAX_HULL_BYTES = 256 * 1024 * 1024
MAX_SHAPE_FACES = 40000
_TRIANGLE = np.dtype([("normal", "<f4", 3), ("points", "<f4", (3, 3)), ("attribute", "<u2")])


def coefficients(values, field, speed):
    """Saved kinematic values as coefficients of the ship's speed, with their unit.

    The solver saves p and the wall shear stress divided by the density, in m2/s2, and the
    speed in m/s. The pressure is relative to the undisturbed flow at the outlet and holds
    no hydrostatic part.
    """
    if field == "yPlus":
        return values, ""
    if not (isinstance(speed, (int, float)) and math.isfinite(speed) and speed > 0):
        raise InputError("The case has no usable speed for its flow coefficients")
    scale = {"p": 2 / speed**2, "U": 1 / speed, "wallShearStress": 2000 / speed**2}[field]
    return [v * scale for v in values], ""


def _above_waterline(triangles):
    """The part of each triangle at z >= 0, cut where it crosses z = 0."""
    z = triangles[:, :, 2]
    whole = triangles[(z >= 0).all(axis=1) & (z > 0).any(axis=1)]
    pieces = [whole]
    for triangle in triangles[(z > 0).any(axis=1) & (z < 0).any(axis=1)]:
        kept = []
        for p, q in zip(triangle, np.roll(triangle, -1, axis=0), strict=True):
            if p[2] >= 0:
                kept.append(p)
            if (p[2] > 0) != (q[2] > 0) and p[2] != 0 and q[2] != 0:
                cut = p + (q - p) * (p[2] / (p[2] - q[2]))
                cut[2] = 0
                kept.append(cut)
        pieces.append(np.array([[kept[0], kept[i], kept[i + 1]] for i in range(1, len(kept) - 1)]))
    return np.concatenate(pieces)


def hull_shape(case, sha256, *, above_waterline, cancel=None):
    """The extent of the prepared hull and its shape for display, or None.

    Only the hull file that the case was prepared from is used. A case without it, or with
    another file in its place, shows its saved surfaces without the grey shape.
    """
    try:
        path = _owned(case, HULL)
        if path.is_symlink() or not path.is_file() or not 84 < path.stat().st_size <= MAX_HULL_BYTES:
            return None
        raw = path.read_bytes()
    except (OSError, RunRecordError):
        return None
    count = int.from_bytes(raw[80:84], "little")
    if hashlib.sha256(raw).hexdigest() != sha256 or len(raw) != 84 + 50 * count:
        return None
    triangles = np.frombuffer(raw, _TRIANGLE, offset=84)["points"].astype(float)
    if not np.isfinite(triangles).all():
        return None
    low, high = triangles.min(axis=(0, 1)), triangles.max(axis=(0, 1))
    shape = {"box": [low.tolist(), high.tolist()], "points": [], "faces": []}
    if above_waterline:
        triangles = _above_waterline(triangles)
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    size = float(np.max(high - low))
    triangles = triangles[np.linalg.norm(np.cross(b - a, c - a), axis=1) > 1e-14 * size**2]
    if not len(triangles):
        return shape
    points, index = np.unique(triangles.reshape(-1, 3), axis=0, return_inverse=True)
    faces = index.reshape(-1, 3)
    faces = faces[(faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])]
    if len(faces) > MAX_SHAPE_FACES:
        from shipcfd.gui.viewer import _reduce_surface

        points, faces, _ = _reduce_surface(points, faces.tolist(), np.zeros(len(faces)),
                                           max_faces=MAX_SHAPE_FACES, cancel=cancel)
        faces = np.asarray(faces)
    return {**shape, "points": np.round(points, 7).reshape(-1).tolist(), "faces": faces.tolist()}
