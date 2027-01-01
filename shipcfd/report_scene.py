# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The pictures of the exported reports, drawn from the surfaces that a solve saved.

A report is made on the server side, without a browser, so it cannot take the pictures of
Visualization. It draws its own from the same files: the hull surface that a Quick estimate
saved last, and the hull and the water-fraction 0.5 surface that a Time-domain simulation saved
last. Only files that the execution's record lists are used. The application verifies the whole
execution before it exports a report (``load_analysis``); a listed file whose SHA-256 is another
one is an error here as well, not a missing picture. The solver is not run and no file is
written. The saved polygons are divided into triangles by the function that Visualization uses,
so that an opening of the surface stays open and a polygon that cannot be filled safely is left
out and counted.

Hidden surfaces are removed point by point with a depth buffer, so that a hull that stands in
its waves is drawn as it is. Views are parallel projections in true proportions.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np

SMOOTH = 2  # samples to a pixel along each side
GREY = np.array([0.80, 0.83, 0.87])
WATERLINE = np.array([0.66, 0.41, 0.08])


# ---- the saved files
def saved_surface(record, execution_id, folder, name):
    """The path of a surface that the solve wrote last, with the time or iteration in its folder; None where the
    execution lists none. ``folder`` is the function object's own below ``postProcessing``."""
    from shipcfd.run_record import RunRecordError

    root = Path(record.path).parent / "executions" / str(execution_id)
    if not (root / "execution.json").is_file():
        return None
    found = []
    for item in json.loads((root / "execution.json").read_text())["files"]:
        parts = item["path"].split("/")
        if parts[:3] == ["outputs", "postProcessing", folder] and parts[-1] == name and len(parts) == 5:
            found.append((float(parts[3]), item))
    if not found:
        return None
    at, item = max(found, key=lambda pair: pair[0])
    path = root / item["path"]
    if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
        raise RunRecordError("preserved output or artifact changed: " + item["path"])
    return path, at


class Surface:
    """Triangles of a saved surface: ``points``, ``faces``, the polygon each came from, and its fields.

    ``values(name)`` gives a field at the corners of each triangle: the saved value of the polygon at
    all three, or the saved values of the points. ``unfilled`` is the number of saved polygons, of
    ``polygons``, that could not be filled safely and have no triangle.
    """

    def __init__(self, points, faces, source, fields, polygons, unfilled=0):
        self.points, self.faces, self.source, self.fields = points, faces, source, fields
        self.polygons, self.unfilled = polygons, unfilled

    def values(self, name):
        kind, saved = self.fields[name]
        return saved[self.faces] if kind == "point" else np.repeat(saved[self.source][:, None], 3, axis=1)


def read_surface(path, fields=()):
    """A surface written by the solver (VTK XML polygons), as triangles. Raises ValueError where it is not whole."""
    from shipcfd.gui import viewer

    root, piece, appended = viewer._vtp_document(Path(path))
    n_points, n_faces = int(piece.get("NumberOfPoints", "0")), int(piece.get("NumberOfPolys", "0"))
    if not n_points or not n_faces:
        raise ValueError("no polygons")
    array = lambda node, count, **kw: viewer._vtp_array(node, root, appended, count, **kw)
    points = array(piece.find("./Points/DataArray"), n_points * 3).reshape(-1, 3).astype(float)
    offsets = array(piece.find('./Polys/DataArray[@Name="offsets"]'), n_faces).astype(np.int64)
    connectivity = array(piece.find('./Polys/DataArray[@Name="connectivity"]'), int(offsets[-1]), connectivity=True).astype(np.int64)
    sizes = np.diff(offsets, prepend=0)
    if sizes.min() < 3 or connectivity.min() < 0 or connectivity.max() >= n_points:
        raise ValueError("a polygon is not whole")
    unfilled = []
    faces, source = viewer._triangulate_polygons(points, connectivity, sizes, unfilled=unfilled)
    if not len(faces):
        raise ValueError("no polygon can be filled")
    out = {}
    for name in fields:
        for place, kind, count in (("CellData", "face", n_faces), ("PointData", "point", n_points)):
            node = piece.find(f'./{place}/DataArray[@Name="{name}"]')
            if node is not None:
                width = int(node.get("NumberOfComponents", "1"))
                values = array(node, count * width).astype(float)
                out[name] = (kind, np.linalg.norm(values.reshape(-1, width), axis=1) if width > 1 else values)
                break
    return Surface(points, faces, source, out, n_faces, len(unfilled))


# ---- triangles in general
def split(points, faces, axis, level):
    """The triangles above and those below a plane, cut where they cross it: two arrays of (n, 3, 3)."""
    triangles = np.asarray(points, float)[np.asarray(faces)]
    d = triangles[:, :, axis] - level
    crossing = (d > 0).any(axis=1) & (d < 0).any(axis=1)
    above, below = [triangles[~crossing & (d >= 0).all(axis=1)]], [triangles[~crossing & ~(d >= 0).all(axis=1)]]
    cut, side = triangles[crossing], d[crossing]
    for k in range(3):
        # One corner alone on its side: the triangle at it, and the quadrilateral left of the other two.
        i, j = (k + 1) % 3, (k + 2) % 3
        for sign, one, two in ((1, above, below), (-1, below, above)):
            lone = (sign * side[:, k] > 0) & (sign * side[:, i] <= 0) & (sign * side[:, j] <= 0)
            if not lone.any():
                continue
            a, b, c, da, db, dc = cut[lone, k], cut[lone, i], cut[lone, j], side[lone, k], side[lone, i], side[lone, j]
            p = a + (b - a) * (da / (da - db))[:, None]
            q = a + (c - a) * (da / (da - dc))[:, None]
            one.append(np.stack([a, p, q], axis=1))
            two += [np.stack([p, b, c], axis=1), np.stack([p, c, q], axis=1)]
    return np.concatenate(above), np.concatenate(below)


def shares(values, weight, low=0.01, high=0.99):
    """The values below which the shares ``low`` and ``high`` of the area lie."""
    order = np.argsort(values)
    total = np.cumsum(weight[order])
    at = lambda share: float(values[order][min(len(order) - 1, np.searchsorted(total, share * total[-1]))])
    return at(low), at(high)


def nice(value, up=True):
    """A round number next to ``value``, away from zero, or towards it."""
    if not value or not math.isfinite(value):
        return 0.0
    size = 10 ** math.floor(math.log10(abs(value)))
    steps = (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)
    part = abs(value) / size
    step = next(s for s in steps if s >= part - 1e-9) if up else [s for s in steps if s <= part + 1e-9][-1]
    return math.copysign(step * size, value)


# ---- the picture
class Scene:
    """A picture of triangles seen along one direction.

    ``right`` and ``up`` are the directions of the page in the case's coordinates; what lies further
    along ``right × up`` is nearer to the viewer.
    """

    def __init__(self, right, up):
        self.right, self.up = (np.asarray(v, float) / np.linalg.norm(v) for v in (right, up))
        self.near = np.cross(self.right, self.up)
        self.layers = []

    @classmethod
    def turned(cls, azimuth, elevation):
        """Seen from ``azimuth`` degrees, from +x towards +y, and ``elevation`` degrees above the horizon."""
        a, e = np.radians([azimuth, elevation])
        return cls((-math.sin(a), math.cos(a), 0), (-math.sin(e) * math.cos(a), -math.sin(e) * math.sin(a), math.cos(e)))

    def add(self, triangles, colours, *, light=0.0, clear=1.0):
        """Triangles (n, 3, 3) with one colour each or one for all, or a value to colour at each corner
        ``(values, function)``; ``light`` is how much of the colour depends on the slope to the light,
        ``clear`` below 1 lets through what lies behind."""
        self.layers.append((np.asarray(triangles, float), colours, light, clear))

    def box(self):
        """The extents on the page: left, right, bottom, top."""
        spots = np.concatenate([t.reshape(-1, 3) for t, *_ in self.layers])
        x, y = spots @ self.right, spots @ self.up
        return x.min(), x.max(), y.min(), y.max()

    def draw(self, width, height, box=None, background=1.0):
        """The picture as (height, width, 3) of 0 to 1, with ``box`` fitted in it and centred, and the scale
        (pixels to a metre) with the page coordinates of its left upper corner."""
        x0, x1, y0, y1 = box or self.box()
        w, h = width * SMOOTH, height * SMOOTH
        scale = min(w / max(x1 - x0, 1e-12), h / max(y1 - y0, 1e-12))
        left, top = (x0 + x1) / 2 - w / 2 / scale, (y0 + y1) / 2 + h / 2 / scale
        picture = np.full((h * w, 3), float(background))
        depth = np.full(h * w, -np.inf)
        for triangles, colours, light, clear in sorted(self.layers, key=lambda layer: layer[3] < 1):
            if not len(triangles):
                continue
            hit, at, weights, near = self._cover(triangles, scale, left, top, w, h)
            pixel, face, share = self._nearest(hit, at, weights, near, h * w)
            if not len(pixel):
                continue
            deep = near[pixel[1]]
            seen = deep > depth[pixel[0]] - 1e-9 * (x1 - x0)
            spots, face, share, deep = pixel[0][seen], face[seen], share[seen], deep[seen]
            if len(colours) == 2:  # values at the corners and their colours
                values, function = colours
                shade = np.asarray(function((values[face] * share).sum(axis=1)), float)[:, :3]
            else:
                shade = np.broadcast_to(np.asarray(colours, float), (len(triangles), 3))[face]
            if light:
                normal = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
                size = np.linalg.norm(normal, axis=1)
                normal /= np.where(size > 0, size, 1)[:, None]
                # The light stands at the viewer's left shoulder; a face counts the same from both sides.
                lamp = self.near + 0.55 * self.up - 0.45 * self.right
                shade = shade * (1 - light + light * 1.15 * np.abs(normal @ (lamp / np.linalg.norm(lamp))))[face, None]
            shade = np.clip(shade, 0, 1)
            if clear < 1:
                picture[spots] = (1 - clear) * picture[spots] + clear * shade
            else:
                picture[spots], depth[spots] = shade, deep
        picture = picture.reshape(height, SMOOTH, width, SMOOTH, 3).mean(axis=(1, 3))
        return picture, scale / SMOOTH, (left, top)

    def sample(self, width, height, box):
        """What the picture shows point by point: the layer (-1 where there is none) and, for a layer with values
        at its corners, the value, both (height, width); with the scale and the page coordinates of the corner."""
        x0, x1, y0, y1 = box
        scale = min(width / (x1 - x0), height / (y1 - y0))
        left, top = (x0 + x1) / 2 - width / 2 / scale, (y0 + y1) / 2 + height / 2 / scale
        layer, value, depth = np.full(height * width, -1), np.full(height * width, np.nan), np.full(height * width, -np.inf)
        for index, (triangles, colours, *_) in enumerate(self.layers):
            if not len(triangles):
                continue
            hit = self._cover(triangles, scale, left, top, width, height)
            (spots, chosen), face, share = self._nearest(*hit, height * width)
            deep = hit[3][chosen]
            seen = deep > depth[spots]
            spots, face, share = spots[seen], face[seen], share[seen]
            layer[spots], depth[spots] = index, deep[seen]
            value[spots] = (colours[0][face] * share).sum(axis=1) if len(colours) == 2 else np.nan
        return layer.reshape(height, width), value.reshape(height, width), scale, (left, top)

    def _cover(self, triangles, scale, left, top, w, h):
        """The points of the picture inside each triangle: point, triangle, the shares of its corners, nearness."""
        x = (triangles @ self.right - left) * scale - 0.5
        y = (top - triangles @ self.up) * scale - 0.5
        z = triangles @ self.near
        area = (x[:, 1] - x[:, 0]) * (y[:, 2] - y[:, 0]) - (x[:, 2] - x[:, 0]) * (y[:, 1] - y[:, 0])
        x_low, x_high = np.ceil(x.min(axis=1)).clip(0).astype(np.int64), np.floor(x.max(axis=1)).clip(max=w - 1).astype(np.int64)
        y_low, y_high = np.ceil(y.min(axis=1)).clip(0).astype(np.int64), np.floor(y.max(axis=1)).clip(max=h - 1).astype(np.int64)
        across, down = x_high - x_low + 1, y_high - y_low + 1
        usable = (across > 0) & (down > 0) & (np.abs(area) > 1e-9)
        spots, owners, weights, depths = [], [], [], []
        size = np.maximum(across, down)
        below = 0
        for block in (2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, math.inf):
            chosen = np.flatnonzero(usable & (size > below) & (size <= block))
            below, step = block, max(1, 3_000_000 // block**2) if block < math.inf else 1
            for start in range(0, len(chosen), step):
                k = chosen[start:start + step]
                wide, tall = int(across[k].max()), int(down[k].max())
                px = x_low[k, None, None] + np.arange(wide)[None, None, :]
                py = y_low[k, None, None] + np.arange(tall)[None, :, None]
                def at(values, corner, k=k):
                    return values[k, corner][:, None, None]

                over = area[k][:, None, None]
                b = ((px - at(x, 0)) * (at(y, 2) - at(y, 0)) - (at(x, 2) - at(x, 0)) * (py - at(y, 0))) / over
                c = ((at(x, 1) - at(x, 0)) * (py - at(y, 0)) - (px - at(x, 0)) * (at(y, 1) - at(y, 0))) / over
                a = 1 - b - c
                inside = (a >= -1e-6) & (b >= -1e-6) & (c >= -1e-6) & (px <= x_high[k, None, None]) & (py <= y_high[k, None, None])
                n, row, column = np.nonzero(inside)
                share = np.stack([a[inside], b[inside], c[inside]], axis=1)
                owner = k[n]
                spots.append((y_low[owner] + row) * w + x_low[owner] + column)
                owners.append(owner)
                weights.append(share)
                depths.append((z[owner] * share).sum(axis=1))
        if not spots:
            empty = np.empty(0, np.int64)
            return empty, empty, np.empty((0, 3)), np.empty(0)
        return np.concatenate(spots), np.concatenate(owners), np.concatenate(weights), np.concatenate(depths)

    @staticmethod
    def _nearest(spots, owners, weights, depths, count):
        """For each point of the picture that is covered, its nearest triangle."""
        order = np.lexsort((depths, spots))
        last = np.flatnonzero(np.diff(spots[order], append=count + 1))
        chosen = order[last]
        return (spots[chosen], chosen), owners[chosen], weights[chosen]


def colour(name, low, high):
    """A function from values to colours, with the ends of the map beyond ``low`` and ``high``."""
    from matplotlib import colormaps

    chart = colormaps[name]
    return lambda values: chart(np.clip((np.asarray(values) - low) / ((high - low) or 1), 0, 1))[..., :3]
