# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The report of a saved analysis, as a PDF file and as a web page.

The report is made when it is exported, from what the analysis already holds
(``summary.json``, ``history.csv``, ``analysis.json``), from the case's frozen hull surface
and from the surfaces that the solve saved. The results are the ones the analysis saved, and
the curves are the saved histories; only the force of a part (its coefficient at the scale of
the saved total) and its share of the total are worked out here. The analysis folder, its
record and its ``report.html`` are unchanged, so an analysis saved by an earlier version gives
a report as well.

Both methods have the same parts: the main results with a picture; the contents; 1 the case
and its model; 2 the results; 3 the numerical checks; 4 the method, definitions and scope; and
appendices, the last of which is the record of the analysis. :mod:`shipcfd.report_layout` holds
the format and writes both files; :mod:`shipcfd.report_scene` draws the pictures.
:func:`compose` writes the report of a Time-domain simulation, and
:mod:`shipcfd.quick_estimate.report_pdf` that of a Quick estimate with the parts given here.
"""

from __future__ import annotations

import csv
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from shipcfd import report_scene as scene
from shipcfd.methods import QUICK_ESTIMATE
from shipcfd.report import tool_version
from shipcfd.report_layout import (
    AXIS,
    BLUE,
    DASHES,
    LEFT,
    MUTED,
    NAVY,
    RIGHT,
    ROOM,
    SERIES,
    SUPERSCRIPT,
    WARM,
    Document,
)
from shipcfd.scope import FULL_NAME, NAME, NOT_RECORDED, SCOPE

__all__ = ["WARM", "compose", "render_html", "render_pdf"]

LABEL = "Resistance report"
SITE = "opennaoe.org/tools/ship-resistance"
RED = "#a72627"     # the average of a history
SHADE = "#e3ecf6"   # the averaged interval of a history
#: The axis of a force history reaches at least this share of the value to either side of it,
#: so that a settled force is a level line and not its last digits.
LEAST_AXIS_SHARE = 0.005
#: Mesh resolutions by the names the application gives them, where a saved name is another.
MESH_NAME = {"coarse": "Coarse", "fine-fs-coarse": "Fine", "extra-fine": "Extra fine"}
#: How the log lines begin that an analysis saves among its notes and that repeat, in the program's
#: own terms, what the tables and page 1 say. They stay in the files of the analysis.
LOG_LINES = ("motion file absent", "forces files:", "Averaging estimator:", "batch-means CI: ",
             "force: converged=", "avg window", "C_T normalized by", "Recorded execution", "Pre-solve estimated hull y+",
             "Measured hull y+", "Accepted mesh prism-layer coverage", "External cluster results:", "DIAGNOSTIC ONLY:")
SAMPLE_COUNT = re.compile(r"forces: \d+ samples after concat/dedup")


def _powers(text):
    """1.404e+07 as 1.404 × 10⁷."""
    number, _, power = text.partition("e")
    return f"{number} × 10{str(int(power)).translate(SUPERSCRIPT)}" if power else text


def _num(value, digits=4, unit=""):
    # Saved values are Python numbers; geometry read from the hull surface is NumPy's.
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)) or not math.isfinite(value):
        return "not available"
    text = _signed(f"{float(value) + 0.0:.{digits}g}")
    return f"{_powers(text)} {unit}".strip()


def column(values):
    """The numbers of one column of a table with one number of decimals, four digits for the largest."""
    found = [abs(float(v)) for v in values if isinstance(v, (int, float, np.floating)) and math.isfinite(v)]
    largest = max(found, default=0)
    decimals = min(6, max(0, 3 - math.floor(math.log10(largest)))) if largest else 0
    return [v if isinstance(v, str) else _signed(f"{float(v) + 0.0:.{decimals}f}") for v in values]


def _signed(text):
    """A negative number with a minus sign, not a hyphen; none before a zero."""
    return ("−" if text.startswith("-") and float(text) else "") + text.lstrip("-")


def _e3(value):
    """A coefficient × 10³ to four significant digits, as the Results page shows it (3.490, not 3.49)."""
    if type(value) not in (int, float) or not math.isfinite(value):
        return "not available"
    return _powers(_signed(f"{value * 1000:#.4g}".rstrip(".")))


def _history(path):
    """Time and the three coefficients of the saved full history."""
    with Path(path).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    return tuple(np.array([float(row[name]) for row in rows]) for name in ("time_s", "C_T", "C_P", "C_V"))


def _hull(path):
    """The case's hull surface as vertices and faces, or None where it cannot be read."""
    try:
        import trimesh

        surface = trimesh.load(path, force="mesh", process=False)
        vertices, faces = np.asarray(surface.vertices, float), np.asarray(surface.faces, int)
        if not len(faces) or not np.isfinite(vertices).all():
            return None
        return vertices, faces
    except Exception:  # the report is still made, and says that the hull is not drawn
        return None


def _segments(vertices, faces, axis, value):
    """Where the plane (coordinate ``axis`` = ``value``) cuts the triangles: pairs of points."""
    d = vertices[faces][:, :, axis] - value
    out = []
    for a, b, c in ((0, 1, 2), (1, 2, 0), (2, 0, 1)):
        # One corner on one side and two on the other: the two edges from that corner are cut.
        lone = (np.sign(d[:, a]) != np.sign(d[:, b])) & (np.sign(d[:, a]) != np.sign(d[:, c])) & (d[:, a] != 0)
        if not lone.any():
            continue
        tri, da = vertices[faces[lone]], d[lone]
        p = tri[:, a] + (tri[:, b] - tri[:, a]) * (da[:, a] / (da[:, a] - da[:, b]))[:, None]
        q = tri[:, a] + (tri[:, c] - tri[:, a]) * (da[:, a] / (da[:, a] - da[:, c]))[:, None]
        out.append(np.stack([p, q], axis=1))
    return np.concatenate(out) if out else np.empty((0, 2, 3))


def _half_breadth(cut, z):
    """The greatest |y| where a section's segments cross the level z, or None."""
    a, b = cut[:, 0], cut[:, 1]
    crossing = (a[:, 2] - z) * (b[:, 2] - z) <= 0
    crossing &= a[:, 2] != b[:, 2]
    if not crossing.any():
        return None
    a, b = a[crossing], b[crossing]
    t = (z - a[:, 2]) / (b[:, 2] - a[:, 2])
    return float(np.abs(a[:, 1] + t * (b[:, 1] - a[:, 1])).max())


def _hull_numbers(vertices, faces, draught):
    """The surface's extents and waterline, and each station's half-breadths and depth."""
    lo, hi = vertices.min(axis=0), vertices.max(axis=0)
    length = hi[0] - lo[0]
    # A centreplane a rounding error away from y = 0 is at 0.
    lo, hi = (np.where(np.abs(end) < 1e-9 * length, 0.0, end) for end in (lo, hi))
    rows = [
        ("Extent in x", f"{_num(lo[0])} to {_num(hi[0])} m (length {_num(length)} m)"),
        ("Extent in y (the simulated half)", f"{_num(lo[1])} to {_num(hi[1])} m"),
        ("Extent in z", f"{_num(lo[2])} to {_num(hi[2])} m; the waterline is at z = 0"),
    ]
    waterline = _segments(vertices, faces, 2, 0.0)
    if len(waterline):
        points = waterline.reshape(-1, 3)
        rows.append(("Waterline z = 0", f"x from {_num(points[:, 0].min())} to {_num(points[:, 0].max())} m (length {_num(np.ptp(points[:, 0]))} m); greatest half-breadth {_num(np.abs(points[:, 1]).max())} m"))
    else:
        rows.append(("Waterline z = 0", "the surface does not reach z = 0"))
    rows.append(("Surface", f"{len(faces)} triangles"))
    stations = []
    for k in range(11):
        x = lo[0] + length * (0.02 + 0.96 * k / 10)
        cut = _segments(vertices, faces, 0, x)
        if not len(cut):
            stations.append((str(k), x, *["not cut"] * 4))
            continue
        levels = [_half_breadth(cut, z) for z in (0.0, -0.5 * draught)]
        stations.append((str(k), x, *("not reached" if value is None else value for value in levels), cut[:, :, 2].min(), cut[:, :, 2].max()))
    return rows, list(zip(*(column(values) for values in zip(*stations))))


RESTART = re.compile(r"restart at t=(\S+) \([^()]*, dropped (\d+) samples\)")
_TIME = r"-?[\d.]+(?:e[+-]?\d+)?"
LEFT_OUT = re.compile(rf"skipped stale restart stub \S+ \(t ({_TIME})-({_TIME}), older than the run it would truncate\)")
APPLIED = re.compile(r"\S+ is newer than the data it truncates: applied as a restart from t=\S+")


def reader_note(note):
    """A saved note as the report gives it: what a restart did to the force history, in sentences.

    post._merge_restarts writes which files it joined, from which time each restart replaced the samples of the
    run before it, and which older file it left out. Each of its events is told; one in another form, and any
    other note, is given as it is saved.
    """
    if not note.startswith("forces: merged "):
        return note
    _, *events = note.split("; ")
    restarts, others = [], []
    for event in events:
        if found := RESTART.fullmatch(event):
            time, count = found.groups()
            restarts.append(f"from {_powers(time)} s ({count} earlier sample{'' if count == '1' else 's'} replaced)")
        elif found := LEFT_OUT.fullmatch(event):
            start, end = map(_powers, found.groups())
            others.append(f"An older force file, from {start} to {end} s, was left out.")
        elif event and not APPLIED.fullmatch(event):  # that one is followed by its restart
            others.append(event)
    if restarts:
        others.insert(0, "The force history joins a run and its restart" + ("s" if len(restarts) > 1 else "") + ": " + ", ".join(restarts) + ".")
    return " ".join(others) or note


UNCHECKED_BOW = "WARNING: orientation auto-check disabled"
BOW_SENTENCE = "The bow direction was set by the user and was not checked against the shape of the hull."


def bow_unchecked(record):
    """Whether the case was made with the check of the bow direction turned off.

    The Wigley example is the exception: its bow and stern are alike, so there is nothing to check.
    """
    if not any(str(note).startswith(UNCHECKED_BOW) for note in getattr(record.manifest, "notes", None) or []):
        return False
    from shipcfd.gui.numerical_guidance import preparation_notes

    try:
        return any(note.startswith(UNCHECKED_BOW) for note in preparation_notes(record))
    except OSError:  # the hull file cannot be read: the saved warning stands
        return True


def _utc(text):
    """A saved time to the minute, in UTC."""
    try:
        return datetime.fromisoformat(str(text)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return str(text)


# ---- the parts that the reports of both methods share
def start(case, method, summary, analysis, kind):
    """The report with its title, its method and what it was made from."""
    report = Document(NAME, LABEL, case, f"{NAME}  ·  Version {tool_version()}")
    report.subject = f"{kind}; {method}; recorded solve outcome: {summary.get('execution_outcome')}"
    report.title(case)
    report.lead(f"{method} · Fixed hull in calm water")
    created = analysis.get("created_utc")
    version = _version(analysis)
    report.paragraph(f"{kind} · Analysis {str(summary['analysis_id'])[:12]}" + (f" · {_utc(created)}" if created else "") + (f" · Version {version}" if version else ""))
    return report


def _version(analysis):
    return ((analysis.get("software") or {}).get("application") or {}).get("version")


class Hull:
    """The prepared hull surface of the case: the calculated half, and both sides above and below z = 0."""

    def __init__(self, vertices, faces, draught):
        self.vertices, self.faces, self.draught = vertices, faces, draught
        self.lo, self.hi = vertices.min(axis=0), vertices.max(axis=0)
        self.length = float(self.hi[0] - self.lo[0])
        self.above, self.below = (both_sides(part) for part in scene.split(vertices, faces, 2, 0.0))


def read_hull(path, draught):
    """The hull for the drawings, or None where the file cannot be read."""
    surface = _hull(path) if path is not None else None
    if surface is None:
        return None
    vertices, faces = surface
    try:
        return Hull(vertices, faces, draught or float(-vertices[:, 2].min()))
    except (ValueError, IndexError):
        return None


def both_sides(triangles):
    """The calculated half and its reflection in the centreplane y = 0."""
    return np.concatenate([triangles, triangles * [1, -1, 1]])


def views(report, panels, caption, description, *, bar=None, most=215, keep=None):
    """Pictures side by side: ``panels`` are (note, scene). With ``keep``, only where the page has room for them.

    All panels have the same height. ``bar`` is (colour map, low, high, title). Returns whether they were drawn.
    """
    gap, count = 22, len(panels)
    wide = (ROOM - gap * (count - 1)) / count
    boxes = [view.box() for _, view in panels]
    tall = max(wide * (b[3] - b[2]) / (b[1] - b[0]) for b in boxes) + 8
    below = 36 if bar else 2
    if keep is not None:
        most = min(most, report.left_on_page() - report.caption_height(caption) - below - 15)
        if most < keep:
            return False
    tall = min(tall, most)

    def draw(page, top):
        for index, ((note, view), box) in enumerate(zip(panels, boxes)):
            x = LEFT + index * (wide + gap)
            page.panel(x, top + 9, f"({chr(97 + index)})" if count > 1 else "", note)
            dots = lambda points: max(8, round(points / 72 * 220))
            pixels, scale, corner = view.draw(dots(wide), dots(tall), box)
            page.picture(x, top + 14, wide, tall, (pixels * 255).round().astype(np.uint8))
        if bar:
            page.bar(LEFT + ROOM / 2 - 120, top + 14 + tall + 3, 240, *bar)

    report.drawing(14 + tall + below, draw, caption, description)
    return True


def hull_shape(report, hull, *, keep=None):
    """The shape of the hull from above and from below: the picture of a report whose solve saved no surface."""
    panels = []
    for note, azimuth, elevation in (("Bow, seen from above", 58, 24), ("Stern, seen from below", 122, -20)):
        view = scene.Scene.turned(azimuth, elevation)
        view.add(hull.above, scene.GREY, light=0.5)
        view.add(hull.below, scene.WATERLINE, light=0.5)
        panels.append((note, view))
    return views(report, panels, "Shape of the hull as prepared for the case, in true proportions. The part below the still waterline is brown.",
                 "Two shaded pictures of the whole hull with the bow on the left: the bow seen obliquely from above, and the stern seen obliquely from below. "
                 "The part below the still waterline is brown and the part above it grey.", keep=keep)


def _map(report, x, y, width, view, span, low, high, flip):
    """Axes in true proportions for what ``view`` shows: x from ``span[0]`` on the left, ``low`` to ``high`` upwards.

    ``flip`` is -1 where the coordinate upwards is the negative of the case's. Returns the axes, the layers and the
    values drawn, and the height of the box.
    """
    scale = width / (span[0] - span[1])
    height = (high - low) * scale
    dots = lambda points: max(4, round(points / 72 * 300))
    layer, value, *_ = view.sample(dots(width), dots(height), (-span[0], -span[1], low, high))
    axes = report.axes(x, y, width, height)
    extent = (span[0], span[1], flip * low, flip * high)
    axes.set_xlim(*extent[:2])
    axes.set_ylim(*extent[2:])
    return axes, layer, value, extent, height


def _tint(axes, mask, colour, extent):
    """One colour over the points of ``mask``."""
    if mask.any():
        pixels = np.zeros((*mask.shape, 4))
        pixels[mask] = (*colour, 1)
        axes.imshow(pixels, extent=extent, aspect="auto", interpolation="nearest", zorder=1)


SIDE, ABOVE, UNDER = ((-1, 0, 0), (0, 0, 1)), ((-1, 0, 0), (0, -1, 0)), ((-1, 0, 0), (0, 1, 0))


def hull_maps(report, hull, triangles, quantities, caption, description, *, dry=None):
    """Values on the hull from the side and from below, one pair of maps for each quantity.

    ``quantities`` are (words, values at the corners, colour map, low, high, title); ``dry`` marks the triangles
    that stand out of the water. The bow, at the greater x, is on the left.
    """
    if not quantities:
        report.paragraph("No surface values are available for these hull maps.")
        return
    wet = np.ones(len(triangles), bool) if dry is None else ~dry
    lo, hi = triangles.reshape(-1, 3).min(axis=0), triangles.reshape(-1, 3).max(axis=0)
    margin = 0.02 * (hi[0] - lo[0])
    side, width = 42, ROOM - 49
    span = (hi[0] + margin, lo[0] - margin)
    beam = float(np.abs(triangles[:, :, 1]).max())
    limits = {SIDE: (lo[2] - margin / 2, hi[2] + margin / 2), UNDER: (-beam - margin / 2, beam + margin / 2)}
    # Broad and deep hulls can overrun the footer even on a fresh page. Fit all views
    # at one true scale. The lettering, axes and colour bars keep their size.
    count = len(quantities)
    fixed = count * (2 * 13 + 8 + 24 + 34) + 6 * (count - 1)
    extent = count * sum(b - a for a, b in limits.values())
    length = span[0] - span[1]
    scale = min(width / length, (report.drawing_room(caption) - fixed) / extent)
    side += (width - scale * length) / 2
    width = scale * length
    height = fixed + extent * scale

    def draw(page, top):
        y, letter = top, 97
        for words, values, chart, low, high, title in quantities:
            for index, (view, note, ylabel) in enumerate(((SIDE, "side", "z (m)"), (UNDER, "from below", "y (m)"))):
                look = scene.Scene(*view)
                for sign in (1, -1):
                    look.add(triangles[wet] * [1, sign, 1], (values[wet], None))
                    if dry is not None and dry.any():
                        look.add(triangles[dry] * [1, sign, 1], scene.GREY)
                axes, layer, value, extent, box = _map(page, LEFT + side, y + 13, width, look, span, *limits[view], 1)
                _tint(axes, (layer >= 0) & np.isnan(value), scene.GREY, extent)
                axes.imshow(np.ma.masked_invalid(value), extent=extent, aspect="auto", interpolation="nearest", cmap=chart, vmin=low, vmax=high, zorder=2)
                axes.set_xlim(*extent[:2])
                axes.set_ylim(*extent[2:])
                page.ticks(axes, max(3, min(9, int(width / 45))), 3)
                page.panel(LEFT + side, y + 9, f"({chr(letter)})", f"{words}, {note}")
                letter += 1
                last = index == 1
                if not last:
                    axes.tick_params(labelbottom=False)
                page.titles(axes, LEFT + side, y + 13, width, box, "x (m)" if last else "", ylabel)
                y += 13 + box + (24 if last else 8)
            page.bar(LEFT + side + width / 2 - 120, y + 2, 240, chart, low, high, title)
            y += 34 + 6

    report.drawing(height, draw, caption, description)


def hull_lines(report, hull):
    """Profile, waterlines, body plan and a view of the hull in the case's coordinates.

    The bow, at the greater x, is drawn on the left, as in the application's views: the
    profile has x increasing to the left, and the waterlines, seen from above, x to the left and y
    downward (a view of the right-handed frame, not a reflection).
    """
    from matplotlib.collections import LineCollection

    vertices, faces, draught, lo, hi = hull.vertices, hull.faces, hull.draught, hull.lo, hull.hi
    length, depth, half = hull.length, float(hi[2] - lo[2]), float(np.abs(vertices[:, 1]).max())
    side, width = 42, ROOM - 49
    span = (hi[0] + 0.02 * length, lo[0] - 0.02 * length)
    room = ROOM / 2 - 6
    body = min(150.0, (room - 49) * depth / (2 * half)) if half else 120.0
    body_width = min(room - 49, body * 2.16 * half / (depth * 1.1)) if depth else room - 49
    caption = "Hull as prepared for the case, in its coordinates. The bow is on the left in (a), (b) and (d); (a) and (b) have one scale."
    fixed = 13 + 8 + 13 + 30 + 13 + body + 28
    available = report.drawing_room(caption) - fixed
    scale = width / (span[0] - span[1])
    # Leave each strip at least 40 pt, including when one dimension is very small.
    if depth + half > 0:
        scale = min(scale, available / (1.16 * (depth + half)), (available - 40) / (1.16 * max(depth, half)))
    first, second = (max(40.0, extent * 1.16 * scale) for extent in (depth, half))
    height = fixed + first + second
    stations = [lo[0] + length * (0.02 + 0.96 * k / 10) for k in range(11)]
    lines = lambda axes, segments, a, b, **style: axes.add_collection(LineCollection(segments[:, :, [a, b]], **style))

    def box(page, x, y, wide, tall, centre, per_point, letter, note, xlabel, ylabel, *, left=1, up=1, count=(9, 3)):
        axes = page.axes(x, y, wide, tall)
        u, v = wide / per_point / 2, tall / per_point / 2
        axes.set_xlim(centre[0] + left * u, centre[0] - left * u)
        axes.set_ylim(centre[1] - up * v, centre[1] + up * v)
        page.ticks(axes, *count)
        page.panel(x, y - 4, letter, note)
        page.titles(axes, x, y, wide, tall, xlabel, ylabel)
        return axes

    def draw(page, top):
        middle = (span[0] + span[1]) / 2
        y = top + 13
        axes = box(page, LEFT + side, y, width, first, (middle, (lo[2] + hi[2]) / 2), scale, "(a)", "Profile, with the still waterline dashed", "", "z (m)")
        axes.tick_params(labelbottom=False)
        for fraction, line in ((0.02, 1.0), (0.25, 0.45), (0.5, 0.45), (0.75, 0.45)):
            lines(axes, _segments(vertices, faces, 1, lo[1] + (hi[1] - lo[1]) * (1 - fraction)), 0, 2, colors=NAVY, linewidths=line)
        axes.axhline(0, color=BLUE, linewidth=0.7, linestyle=(0, (4, 2.5)))
        y += first + 8 + 13
        axes = box(page, LEFT + side, y, width, second, (middle, (lo[1] + hi[1]) / 2), scale, "(b)", "Waterlines at the draught (bold) and at 75%, 50% and 25% of it", "x (m)", "y (m)", up=-1)
        for z, line in ((0.0, 1.0), (-0.25 * draught, 0.45), (-0.5 * draught, 0.45), (-0.75 * draught, 0.45)):
            lines(axes, _segments(vertices, faces, 2, z), 0, 1, colors=NAVY, linewidths=line)
        axes.axhline(0, color=MUTED, linewidth=0.5, linestyle=(0, (1.6, 2)))
        y += second + 30 + 13
        per = body / (depth * 1.1) if depth else scale
        axes = box(page, LEFT + side, y, body_width, body, (0, (lo[2] + hi[2]) / 2), per, "(c)", "Body plan, bow half on the right", "y (m)", "z (m)", left=-1, count=(5, 4))
        for k, x in enumerate(stations):
            cut = _segments(vertices, faces, 0, x)
            if len(cut):
                cut = cut.copy()
                cut[:, :, 1] = np.abs(cut[:, :, 1]) * (1 if k >= 5 else -1)
                lines(axes, cut, 1, 2, colors=NAVY, linewidths=0.6)
        axes.axhline(0, color=BLUE, linewidth=0.7, linestyle=(0, (4, 2.5)))
        axes.axvline(0, color=MUTED, linewidth=0.5, linestyle=(0, (1.6, 2)))
        view = scene.Scene.turned(58, 22)
        view.add(hull.above, scene.GREY, light=0.5)
        view.add(hull.below, scene.WATERLINE, light=0.5)
        x = LEFT + ROOM / 2 + 12
        wide = RIGHT - x
        dots = lambda points: max(8, round(points / 72 * 220))
        pixels, *_ = view.draw(dots(wide), dots(body), view.box())
        page.picture(x, y, wide, body, (pixels * 255).round().astype(np.uint8))
        page.panel(x, y - 4, "(d)", "Shape, seen from above the bow")

    report.drawing(height, draw, caption, (
        f"Four drawings of the hull. (a) Side view, x from {_num(lo[0])} to {_num(hi[0])} m and z from {_num(lo[2])} to {_num(hi[2])} m: buttock lines, and the waterline z = 0 dashed. "
        f"(b) Waterlines at z = 0, {_num(-0.25 * draught, 3)}, {_num(-0.5 * draught, 3)} and {_num(-0.75 * draught, 3)} m, seen from above; y increases downward. "
        f"(c) Body plan: sections at eleven stations from x = {_num(stations[0])} to {_num(stations[-1])} m, the bow half to the right of the centreline. "
        "(d) Shaded view of the whole hull from above the bow. The dimensions and half-breadths are in tables of this report."))


def hull_section(report, hull, drawn):
    """1.1: the drawings and the dimensions of the hull; returns the rows of the table of stations."""
    report.heading("Hull geometry")
    if hull is None:
        report.cautions([("Hull not drawn.", "The hull surface of this case could not be read. The results are not affected.")])
        return None
    report.intro("Case coordinates, in metres at the simulated scale: the bow points towards +x, the waterline is at z = 0 and the centreplane at y = 0. " + drawn)
    hull_lines(report, hull)
    numbers, stations = _hull_numbers(hull.vertices, hull.faces, hull.draught)
    report.table(("Quantity", "Value"), numbers, "Dimensions of the hull surface", widths=(3, 7))
    return stations


def stations_appendix(report, hull, stations):
    report.appendix("Stations of the hull")
    report.intro("Half-breadths at the still waterline (z = 0) and at half the draught, and the lowest and highest points, at the eleven stations of the body plan. Station 0 is near the stern.")
    report.table(("Station", "x (m)", "Half-breadth at the waterline (m)", "Half-breadth at half the draught (m)", "Lowest z (m)", "Highest z (m)"),
                 stations, "Half-breadths at the eleven stations", widths=(1.1, 1.5, 2.2, 2.2, 1.7, 1.7), numeric=(0, 1, 2, 3, 4, 5))


def history_plots(report, x, totals, parts, window, averages, across, words):
    """The force history: the whole of it, then the averaged interval of the total and of its two parts.

    ``totals`` and each of ``parts`` are (symbol with ×10³, name, coefficient); ``averages`` their saved averages.
    """
    start, end = window or (float(x.min()), float(x.max()))
    inside = (x >= start) & (x <= end)
    later = x >= x.min() + 0.1 * (x.max() - x.min())  # the start-up would set the axis alone

    def level(axes, values, chosen, share=LEAST_AXIS_SHARE):
        kept = values[chosen] * 1000
        if len(kept) and np.isfinite(kept).all():
            pad = max((kept.max() - kept.min()) * 0.6, share * np.abs(kept).max()) or 1
            axes.set_ylim(kept.min() - pad, kept.max() + pad)

    def whole(axes):
        if window:
            axes.axvspan(start, end, color=SHADE, zorder=0, linewidth=0)
        axes.plot(x, totals[2] * 1000, color=SERIES[0], linewidth=0.9)
        axes.set_xlim(float(x.min()), float(x.max()))
        level(axes, totals[2], later if later.any() else inside)

    def close(series, average, index):
        def draw(axes):
            axes.plot(x, series * 1000, color=SERIES[index], linewidth=0.9)
            if window and isinstance(average, (int, float)) and math.isfinite(average):
                axes.plot([start, end], [average * 1000] * 2, color=RED, linewidth=1.1, linestyle=DASHES[1], zorder=3)
            axes.set_xlim(start, end)
            level(axes, series, inside)
        return draw

    rows = [totals, *parts]
    panels = [{"draw": whole, "x": across, "y": totals[0], "note": "Whole history"}]
    panels += [{"draw": close(series, average, index), "x": across, "y": symbol, "note": name + (", averaged interval" if index == 0 else "")}
               for index, ((symbol, name, series), average) in enumerate(zip(rows, averages))]
    report.plots(panels, words[0], words[1], height=158, key=[("Averaged interval", SHADE, "box", 0), ("Average", RED, DASHES[1], 1.1)] if window else ())


def composition(report, parts):
    """One bar: the shares of the parts in the total. ``parts`` are (name, share from 0 to 1)."""
    parts = [(name, share) for name, share in parts if share]
    if not parts or any(not math.isfinite(share) or share < 0 for _, share in parts):
        return
    tones = (SERIES[0], "#6f9fd0", SERIES[1], "#e0b96a", SERIES[2])

    def draw(page, top):
        page.y = top
        page.key([(f"{name} {100 * share:.1f}%", tone, "box", 0) for tone, (name, share) in zip(tones, parts)])
        x, total = LEFT, sum(share for _, share in parts)
        for tone, (_, share) in zip(tones, parts):
            wide = ROOM * share / total
            page.rect(x, top + 19, max(wide - 0.8, 0.4), 18, tone)
            x += wide

    report.drawing(39, draw, "Shares of the parts in the total resistance.",
                   "One bar divided by the shares of the total resistance: " + ", ".join(f"{name.lower()} {100 * share:.1f}%" for name, share in parts) + ".")


def closing(report, method, definitions, summary, analysis, annexes, extra=(), recipe=None):
    """4: the method, the definitions and the scope; then the appendices, the record last."""
    report.section("Method, definitions and scope")
    report.minor("Method")
    for text in method:
        report.paragraph(text)
    report.minor("Definitions")
    for text in definitions:
        report.paragraph(text)
    report.minor("Scope")
    report.paragraph(SCOPE)
    saved_scope = analysis.get("run_scope")
    if saved_scope is None:
        report.paragraph(NOT_RECORDED, size=8.5, color=MUTED)
    elif saved_scope != SCOPE:
        report.paragraph("Scope recorded with this run: " + saved_scope, size=8.5, color=MUTED)
    for annex in annexes:
        annex()
    record_appendix(report, summary, analysis, extra, recipe)


def record_appendix(report, summary, analysis, extra=(), recipe=None):
    """What ties the report to the saved analysis, in small type.

    The identifiers are those of ``results.csv``. Checksums, package versions and the settings
    of the solve stay in the files of the analysis and of its case.
    """
    created, version = analysis.get("created_utc"), _version(analysis)
    report.appendix("Record")
    report.table(("Item", "Recorded"), [
        ("Analysis", str(summary["analysis_id"]) + (f", {_utc(created)}" if created else "") + (f", version {version}" if version else "") + (f", recipe {recipe}" if recipe else "")),
        ("Execution", str(summary["execution_id"])),
        ("Case record", str(summary["run_id"])),
        *extra,
        ("Report", f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, version {tool_version()}, {SITE}"),
    ], widths=(2, 8), size=8)
    report.paragraph("The report is made from the files of the analysis, which keep their checksums, and does not change them. The PDF is not tagged for screen readers. "
                     "The web page (HTML) in Results has the same content, with each figure described in words.", size=8, color=MUTED)


# ---- the two files
def render_pdf(analysis_root, record, *, case_name=None, hull_path=None, hull_name=None):
    """The report of the analysis in ``analysis_root`` as the bytes of a PDF file.

    ``record`` is the loaded run record of its case. ``case_name`` is the name the case has in
    the workspace; ``hull_path`` the frozen hull surface in the case's coordinates;
    ``hull_name`` the name of the file it was entered with.
    """
    report = compose(analysis_root, record, case_name=case_name, hull_path=hull_path, hull_name=hull_name)
    return report.pdf(FULL_NAME, f"{FULL_NAME} {tool_version()}")


def render_html(analysis_root, record, *, case_name=None, hull_path=None, hull_name=None):
    """The same report as a web page that a screen reader can follow.

    It is written from the record of the composed pages, so it says what the PDF says, in the
    same order: headings, paragraphs and tables as text, and each figure as a picture with a
    text description.
    """
    report = compose(analysis_root, record, case_name=case_name, hull_path=hull_path, hull_name=hull_name)
    return report.web(f"{FULL_NAME} {tool_version()} · {SITE}")


# ---- the report of a Time-domain simulation
def _wave_data(record, summary):
    """The free surface and the hull that the solve saved last: {name: (surface, time)}, with None for the
    surface where the file is there and could not be read."""
    found = {}
    for key, name, fields in (("water", "interface.vtp", ()), ("hull", "hullSurface.vtp", ("p_rgh", "yPlus", "alpha.water"))):
        where = scene.saved_surface(record, summary.get("execution_id"), "freeSurface", name)
        if where is not None:
            try:
                found[key] = (scene.read_surface(where[0], fields), where[1])
            except (ValueError, IndexError, MemoryError):  # a surface that is not whole is not drawn
                found[key] = (None, where[1])
    return found


def _stamp(value):
    """Shortest decimal that identifies this saved time or iteration without rounding it to a different one."""
    return _powers(_signed(str(float(value)).removesuffix(".0")))


def instant(words, at, last, unit=""):
    """Where in the solve a surface was saved. A solve can go on after its last saved surface, so the end of
    the force history is named beside it, and the two are called the same only where they are."""
    label = f"{words} {_stamp(at)}{unit}"
    if last is None:
        return label
    if at == last:
        return label + ", where the force history ends"
    return f"{label}; the force history ends at {_stamp(last)}{unit}"



def left_out(surface):
    """A sentence on the saved polygons that have no colour in the pictures, or nothing."""
    n = surface.unfilled
    return "" if not n else f" {n} of the {surface.polygons} saved polygons {'is' if n == 1 else 'are'} left open, because filling {'it' if n == 1 else 'them'} safely was not possible."


class Waves:
    """The saved free surface around the hull: its triangles on both sides, and the scale of its colours."""

    def __init__(self, surface, hull):
        length, bow, stern = hull.length, hull.hi[0], hull.lo[0]
        points = surface.points
        self.x = (min(bow + 0.35 * length, float(points[:, 0].max())), max(stern - 1.15 * length, float(points[:, 0].min())))
        self.y = min(0.6 * length, float(np.abs(points[:, 1]).max()))
        triangles = points[surface.faces]
        middle = triangles.mean(axis=1)
        region = (middle[:, 0] <= self.x[0]) & (middle[:, 0] >= self.x[1]) & (np.abs(middle[:, 1]) <= self.y)
        self.half = triangles[region]
        if not len(self.half):
            raise ValueError("no free surface around the hull")
        a, b, c = self.half[:, 0], self.half[:, 1], self.half[:, 2]
        weight = 0.5 * np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1]))
        level = self.half[:, :, 2].mean(axis=1)
        self.low, self.high = float(self.half[:, :, 2].min()), float(self.half[:, :, 2].max())
        # The ends of the colours hold 99% of the area to either side: a splash does not set the scale.
        low, high = scene.shares(level, weight) if weight.sum() > 0 else (self.low, self.high)
        self.limit = scene.nice(max(abs(low), abs(high))) or 1e-3

    def both(self):
        return both_sides(self.half)


def wave_view(report, waves, hull, time, *, keep):
    """The hull in its computed waves, seen obliquely: the picture of the first page."""
    view = scene.Scene.turned(57, 24)
    triangles = waves.both()
    for axis, low, high in ((0, waves.x[1], waves.x[0]), (1, -waves.y, waves.y)):  # straight edges
        flat = np.arange(len(triangles) * 3).reshape(-1, 3)
        triangles = scene.split(triangles.reshape(-1, 3), flat, axis, low)[0]
        flat = np.arange(len(triangles) * 3).reshape(-1, 3)
        triangles = scene.split(triangles.reshape(-1, 3), flat, axis, high)[1]
    view.add(hull.above, scene.GREY, light=0.5)
    view.add(hull.below, scene.WATERLINE, light=0.5)
    view.add(triangles, (triangles[:, :, 2], scene.colour("RdBu_r", -waves.limit, waves.limit)), light=0.35, clear=0.9)
    return views(report, [("", view)], f"Computed waves around the hull at {_stamp(time)} s, in true proportions. The bow is on the left.",
                 f"Oblique picture of the hull in its computed waves at {_stamp(time)} s, seen from ahead of the bow and above, coloured by the elevation of the water.",
                 bar=("RdBu_r", -waves.limit, waves.limit, "Water elevation z (m)"), keep=keep)


def wave_maps(report, waves, hull, time):
    """The wave pattern from above, and cuts along it."""
    from matplotlib.collections import LineCollection

    side, width = 42, ROOM - 49
    limit = waves.limit
    view = scene.Scene(*ABOVE)
    both = waves.both()
    view.add(both, (both[:, :, 2], None))
    view.add(hull.above, scene.GREY)
    tall = 2 * waves.y * width / (waves.x[0] - waves.x[1])
    head = 13  # the mark of the project stands above the frame

    def draw(page, top):
        axes, layer, value, extent, box = _map(page, LEFT + side, top + head, width, view, waves.x, -waves.y, waves.y, -1)
        axes.imshow(np.ma.masked_invalid(value), extent=extent, aspect="auto", interpolation="nearest", cmap="RdBu_r", vmin=-limit, vmax=limit, zorder=1)
        _tint(axes, layer == 1, scene.GREY, extent)
        coarse = np.ma.masked_invalid(value[::3, ::3])
        u = np.linspace(extent[0], extent[1], value.shape[1])[::3]
        v = np.linspace(extent[3], extent[2], value.shape[0])[::3]
        levels = [limit * k / 5 for k in range(-5, 6) if k]
        axes.contour(u, v, coarse, levels=levels, colors=[AXIS], linewidths=0.25, alpha=0.55, linestyles="solid", zorder=3)
        axes.set_xlim(*extent[:2])
        axes.set_ylim(*extent[2:])
        page.ticks(axes, 9, 6)
        page.titles(axes, LEFT + side, top + head, width, box, "x (m)", "y (m)")
        page.bar(LEFT + side + width / 2 - 120, top + head + box + 28, 240, "RdBu_r", -limit, limit, "Water elevation z (m)")

    report.drawing(head + tall + 62, draw,
                   f"Wave pattern at {_stamp(time)} s, from above. Lines every {_num(limit / 5)} m, without the zero level. The colours end at ±{_num(limit)} m; the saved elevations here reach from {_num(waves.low)} to {_num(waves.high)} m.",
                   f"Map of the water elevation around the hull at {_stamp(time)} s, x from {_num(waves.x[0])} m ahead of the bow on the left to {_num(waves.x[1])} m astern, and y to {_num(waves.y)} m on both sides. "
                   f"Crests are red and troughs blue, up to ±{_num(limit)} m; the hull is grey.")

    corners = waves.half.reshape(-1, 3)
    faces = np.arange(len(corners)).reshape(-1, 3)
    cuts = [(share, _segments(corners, faces, 1, -share * hull.length)) for share in (0.1, 0.2, 0.4) if share * hull.length < waves.y]
    cuts = [(share, cut) for share, cut in cuts if len(cut)]
    if not cuts:
        return

    def curves(axes):
        for index, (_, cut) in enumerate(cuts):
            # A dash pattern would start again on each short piece, so the cuts differ in colour and weight.
            axes.add_collection(LineCollection(cut[:, :, [0, 2]], colors=SERIES[index], linewidths=(1.5, 1.0, 0.6)[index]))
        heights = np.concatenate([cut[:, :, 2].ravel() for _, cut in cuts])
        reach = max(float(np.abs(np.percentile(heights, [0.5, 99.5])).max()) * 1.35, 1e-4)
        axes.axvspan(hull.lo[0], hull.hi[0], color=SHADE, zorder=0, linewidth=0)
        axes.axhline(0, color="#8d99a6", linewidth=0.45, zorder=1)
        axes.set_xlim(*waves.x)
        axes.set_ylim(-reach, reach)

    key = [(f"|y| = {share:g} L", SERIES[index], "-", (1.5, 1.0, 0.6)[index]) for index, (share, _) in enumerate(cuts)]
    report.plots([{"draw": curves, "x": "x (m)", "y": "Elevation z (m)"}],
                 f"Cuts along the wave pattern at {_stamp(time)} s. The bow is on the left; the shaded part is the length of the hull.",
                 f"Line plot of the water elevation along x at {' and '.join(f'{share:g}' for share, _ in cuts)} hull lengths from the centreplane, at {_stamp(time)} s.",
                 height=165, key=[*key, ("Length of the hull", SHADE, "box", 0)])


def _wave_sections(report, data, waves, hull, last, rho, speed):
    """2.3 and 2.4: the wave pattern and the flow on the hull, each at the time of its own file. ``last`` is the
    time of the last force sample."""
    report.heading("Wave pattern")
    if waves is None:
        report.paragraph(("The last saved free surface could not be read" if "water" in data else "The saved output has no free surface") + ", so the waves are not drawn. The results are not affected.")
    else:
        surface, time = data["water"]
        report.intro(instant("Surface of water fraction 0.5 saved at", time, last, " s") + ". Half the water is calculated (y ≤ 0); it is drawn on both sides. It shows one instant, not an average." + left_out(surface))
        wave_maps(report, waves, hull, time)
    report.heading("Flow on the hull")
    surface, time = data.get("hull", (None, None))
    quantities, dry = [], None
    if surface is not None and rho and speed:
        triangles = surface.points[surface.faces]
        dry = surface.values("alpha.water").mean(axis=1) < 0.5 if "alpha.water" in surface.fields else None
        quantities = flow_quantities(triangles if dry is None else triangles[~dry], surface, None if dry is None else ~dry, "p_rgh", 2 / (rho * speed**2))
    if not quantities:
        if dry is not None and dry.all():
            report.paragraph(f"At {_stamp(time)} s every saved hull triangle has a mean water fraction below 0.5. No wetted hull is shown.")
            return
        report.paragraph(("The last saved flow on the hull could not be read" if "hull" in data and surface is None else "The saved output has no flow on the hull") + ", so it is not drawn. The results are not affected.")
        return
    shown = flow_names(quantities)
    report.intro(instant("Values saved at", time, last, " s") + "."
                 + (" The part of the hull that is dry at that instant, with a water fraction below 0.5, is grey." if dry is not None else " The water fraction was not saved with them, so the values cover the whole hull and its dry part is not marked.")
                 + (" The reduced pressure p_rgh = p + ρgz is the pressure without the hydrostatic part of the water at rest; its coefficient is 2 p_rgh / (ρU²)." if any(q[0] == REDUCED for q in quantities) else "")
                 + left_out(surface))
    hull_maps(report, None, triangles, quantities, f"{opening(shown)} on the hull at {_stamp(time)} s, as saved for each cell face. The bow is on the left. Values beyond the ends of a colour bar have its end colour.",
              f"Maps of the {shown} on the {'hull' if dry is None else 'wetted hull'} at {_stamp(time)} s, {'each ' if len(quantities) > 1 else ''}from the side and from below, with the bow on the left.", dry=dry)


REDUCED = "Coefficient of the reduced pressure"


def flow_names(quantities):
    """The quantities that are drawn, for a caption."""
    return " and ".join("y+" if words == "y+" else words.removesuffix(" C_p").replace("Pressure", "pressure").replace("Coefficient", "coefficient") for words, *_ in quantities)


def opening(words):
    """Words at the start of a sentence; y+ keeps its small letter."""
    return words if words.startswith("y+") else words[0].upper() + words[1:]


def flow_quantities(wet, surface, chosen, pressure, scale):
    """What :func:`hull_maps` shows: the pressure coefficient and y+, with colours that hold 98% of the area.

    simpleFoam saves the kinematic pressure p (m²/s²) and interFoam the reduced pressure p_rgh in Pa; ``scale``
    makes a coefficient of either.
    """
    title_ = "Pressure coefficient C_p" if pressure == "p" else REDUCED
    weight = np.linalg.norm(np.cross(wet[:, 1] - wet[:, 0], wet[:, 2] - wet[:, 0]), axis=1)
    out = []
    for words, name, factor, chart, title in ((title_, pressure, scale, "RdBu_r", title_), ("y+", "yPlus", 1.0, "YlGnBu_r", "y+")):
        if name not in surface.fields:
            continue
        values = surface.values(name) * factor
        mean = values.mean(axis=1) if chosen is None else values.mean(axis=1)[chosen]
        if not len(mean) or not weight.sum() > 0:
            continue
        low, high = scene.shares(mean, weight)
        if name == pressure:
            high = scene.nice(max(abs(low), abs(high))) or 0.01
            low = -high
        else:
            low, high = 0.0, scene.nice(high) or 1.0
        out.append((words, values, chart, low, high, title))
    return out


def compose(analysis_root, record, *, case_name=None, hull_path=None, hull_name=None):
    """The report, before it is written to a file."""
    root = Path(analysis_root)
    summary = json.loads((root / "summary.json").read_text())
    analysis = json.loads((root / "analysis.json").read_text())
    if summary.get("method") == QUICK_ESTIMATE:
        from shipcfd.quick_estimate.report_pdf import compose as compose_quick

        return compose_quick(root, record, summary, analysis, case_name=case_name, hull_name=hull_name, hull_path=hull_path)
    post, norm, manifest, spec = summary["post"], summary["normalization"], record.manifest, record.spec
    case = case_name or f"{manifest.case_id} Fn {summary['Fn']:g}"
    external = summary.get("execution_origin") == "cluster_import"
    provisional = bool(summary.get("diagnostic"))
    kind = "External result" if external else "Provisional result" if provisional else "Saved result"
    number = lambda value: type(value) in (int, float) and math.isfinite(value)
    hull = read_hull(hull_path, float(getattr(manifest, "T_computed", 0) or 0))
    data = _wave_data(record, summary)
    try:
        waves = Waves(data["water"][0], hull) if hull is not None and data.get("water", (None,))[0] is not None else None
    except ValueError:
        waves = None

    # ---- the first page
    report = start(case, "Time-domain simulation", summary, analysis, kind)
    k, ci = norm.get("form_factor"), post.get("C_T_ci95")
    yplus = summary.get("actual_yplus")
    total = _e3(post.get("C_T")) + (f"  (95% CI ± {_e3(ci)})" if number(ci) else "  (95% CI not available)")
    stationary = f"{'met' if post.get('converged_force') else 'not met'} (std/mean {_num(post.get('force_std_over_mean_pct'))}%, drift {_num(post.get('force_drift_pct'))}%)"
    outside = bool(yplus) and (yplus["minimum"] < 30 or yplus["maximum"] > 300)
    measured = (f"mean {_num(yplus['mean'])}, range {_num(yplus['minimum'])} to {_num(yplus['maximum'])} at {_num(yplus['time'])} s" + ("; some values are outside 30 to 300" if outside else "")
                if yplus else "not available in the saved output")
    speed_row = ("Speed, Froude and Reynolds numbers", f"{_num(summary['U'], unit='m/s')}, Fn {_num(summary['Fn'])}, Re {_num(getattr(manifest, 'Re', None), 3)}")
    interval = f"{_num(post.get('averaging_window_start'))} to {_num(post.get('averaging_window_end'))} s, {post.get('n_samples_force')} force samples"
    report.table(("Quantity", "Result"), [
        ("Total resistance R_T (full hull)", _num(post.get("R_T"), unit="N")),
        ("Total coefficient C_T × 10³", total),
        ("Pressure part C_P × 10³", _e3(post.get("C_P"))),
        ("Wall-shear part C_Fv × 10³", _e3(post.get("C_V"))),
        speed_row,
        ("Averaged interval", interval),
        ("Force stationarity", stationary),
        ("Statistical precision", "met" if post.get("converged_stat") else "not established"),
        ("Hull y+ measured in the flow", measured),
    ], widths=(4, 6))
    # The warnings saved with the case, once each: a speed above those compared with measurements
    # (config.speed_range_note), word for word, and a bow direction set by hand, which stl_io records
    # in the terms of the configuration file.
    saved = list(dict.fromkeys(str(note) for note in getattr(manifest, "notes", None) or [] if str(note).startswith("WARNING:")))
    limits = []
    if external:
        limits.append(("External result:", "imported cluster output; completion, the actual mesh, the initial or continued fields and the configuration used on the cluster are "
                       f"not verified by this computer (recorded outcome: {summary['execution_outcome']})."))
    if provisional:
        limits.append(("Provisional result:", ("" if external else f"from a {summary['execution_outcome']} solve. ") + "An unfinished or thinly sampled run does not establish a converged resistance; "
                       "do not report this as a completed resistance prediction."))
    limits += [("Warning:", warning.removeprefix("WARNING:").strip()) for warning in saved if not warning.startswith(UNCHECKED_BOW)]
    limits += [("Warning:", BOW_SENTENCE)] if bow_unchecked(record) else []
    report.cautions(limits)
    if hull is not None:
        wave_view(report, waves, hull, data["water"][1], keep=120) if waves is not None else hull_shape(report, hull, keep=90)

    # ---- 1: the case
    report.section("Case and model")
    stations = hull_section(report, hull, "The half hull that is simulated is drawn in (a) and (b) (y ≤ 0).")
    report.heading("Inputs")
    gate = summary.get("mesh_gate") or {}
    report.table(("Quantity", "Value"), [
        ("Hull file", hull_name or (spec.stl_path.name if spec.stl_path is not None else "not recorded")),
        ("Reference length", f"{_num(norm.get('length'), unit='m')} ({norm.get('length_basis')})"),
        ("Wetted area S", f"{_num(norm.get('area'), unit='m²')} ({norm.get('area_basis')})"),
        ("Draught, beam at the waterline", f"{_num(getattr(manifest, 'T_computed', None), unit='m')}, {_num(getattr(manifest, 'B_computed', None), unit='m')}"),
        ("Displaced volume", _num(getattr(manifest, "nabla", None), unit="m³")),
        speed_row,
        ("Water density, kinematic viscosity", f"{_num(norm.get('rho'), unit='kg/m³')}, {_num(norm.get('nu'), 4, 'm²/s')}"),
        ("Form factor k", _num(k)),
        ("Sinkage and trim", "fixed at 0 m and 0°"),
    ], "Inputs of the case", widths=(4, 6))
    report.heading("Mesh and averaging")
    report.table(("Quantity", "Value"), [
        ("Mesh resolution", MESH_NAME.get(preset := str(getattr(spec, "mesh_preset", "not recorded")), preset)),
        ("Prism-layer coverage", f"{_num(gate['coverage_pct'])}%" if gate.get("coverage_pct") is not None else "not recorded"),
        ("Hull y+ estimated before meshing", _num(summary.get("mesh_yplus_estimate"))),
        ("Averaged interval", interval),
    ], "Mesh and averaged interval", widths=(4, 6))

    # ---- 2: the results
    report.section("Results")
    report.heading("Resistance")
    c_t, r_t = post.get("C_T"), post.get("R_T")
    force = lambda c: _num(c / c_t * r_t) if number(c) and number(c_t) and number(r_t) and c_t else "not available"
    share = lambda c: f"{100 * c / c_t:.1f}" if number(c) and number(c_t) and c_t else "not available"
    report.table(("Part", "Coefficient × 10³", "Resistance (N)", "Share (%)"), [
        ("Pressure part C_P", _e3(post.get("C_P")), force(post.get("C_P")), share(post.get("C_P"))),
        ("Wall-shear part C_Fv", _e3(post.get("C_V")), force(post.get("C_V")), share(post.get("C_V"))),
        ("Total C_T", _e3(c_t), _num(r_t), share(c_t)),
    ], "Calculated resistance of the full hull", widths=(4, 2, 2, 2), numeric=(1, 2, 3))
    if number(c_t) and c_t > 0:
        composition(report, [("Pressure part", (post.get("C_P") or 0) / c_t), ("Wall-shear part", (post.get("C_V") or 0) / c_t)])
    residual = (
        "C_R × 10³, residuary: C_T − C_F" if k == 0
        else "C_W × 10³, ITTC-1978 estimate: C_T − (1 + k) C_F" if number(k) and k > 0
        else "C_T − (1 + k) C_F × 10³"
    )
    report.table(("Quantity", "Value"), [
        ("Half-width of the 95% confidence interval of C_T × 10³", _e3(ci)),
        ("Friction line C_F × 10³ (ITTC-57)", _e3(post.get("C_F"))),
        (residual, _e3(post.get("C_R"))),
        ("Wave resistance from the CFD solution", "not separated by the solver"),
    ], "Quantities derived from the total", widths=(6, 4))
    report.heading("Force history")
    time, h_t, h_p, h_v = _history(root / "history.csv")
    start_, end = post.get("averaging_window_start"), post.get("averaging_window_end")
    window = (start_, end) if number(start_) and number(end) and end > start_ else None
    history_plots(report, time, ("C_T × 10³", "Total", h_t), (("C_P × 10³", "Pressure part", h_p), ("C_Fv × 10³", "Wall-shear part", h_v)),
                  window, (c_t, post.get("C_P"), post.get("C_V")), "Time (s)", (
        "Force coefficients over time. The upright axis of (a) is fitted to the history after its first tenth, so start-up values can lie outside it. "
        + ("(b) to (d) show the averaged interval; the averages are the values of Table " + str(report.tables - 1) + "." if window else "No averaged interval is recorded."),
        f"Four line plots against simulation time, from {len(time)} saved force samples between {_num(float(time.min()) if len(time) else None)} and {_num(float(time.max()) if len(time) else None)} s: "
        "the total coefficient over the whole history, and the total, its pressure part and its wall-shear part "
        + (f"over the averaged interval, {_num(start_)} to {_num(end)} s, with their averages {_e3(c_t)}, {_e3(post.get('C_P'))} and {_e3(post.get('C_V'))}." if window else "again; no averaged interval is recorded.")))
    _wave_sections(report, data, waves, hull, float(time.max()) if len(time) else None, norm.get("rho"), summary.get("U"))

    # ---- 3: the checks
    report.section("Numerical checks")
    report.table(("Check", "Result"), [
        ("Solve", f"{summary['execution_outcome']}" + (" on a cluster, as recorded there" if external else "")),
        ("Force stationarity", stationary),
        ("Statistical precision", "met" if post.get("converged_stat") else "not established"),
        ("Hull y+ measured in the flow", measured),
        ("Hull y+ estimated before meshing", _num(summary.get("mesh_yplus_estimate"))),
        ("Numerical uncertainty", "not evaluated: no study of mesh or time step"),
        ("Comparison with a measurement", "not part of this result"),
    ], "Checks before the numbers are used", widths=(4, 6))
    report.paragraph("A completed solve, an accepted mesh, stationary forces and a narrow confidence interval are separate facts. None of them establishes the accuracy of the resistance: "
                     "mesh and time-step sensitivity and comparison with measurements remain necessary.")
    notes = [reader_note(note) for note in dict.fromkeys(str(note) for note in post.get("notes") or [])
             if note not in saved and not note.startswith(LOG_LINES) and not SAMPLE_COUNT.match(note)]
    if notes:
        report.heading("Notes recorded with the analysis")
        for note in notes:
            report.paragraph("• " + note, size=9)

    # ---- 4 and the appendices
    closing(report, (
        "Time-accurate calm-water resistance of a hull at fixed attitude, with interFoam and the k-omega SST model (OpenFOAM). Half the hull is simulated; the full-hull resistance R_T is twice the "
        "absolute mean x-force on it over the averaged interval.",
    ), (
        "C_T = R_T / (½ ρ S U²), with the density, wetted area and speed of Inputs. C_P and C_Fv are the pressure and wall-shear parts of the same force, so C_T = C_P + C_Fv. The force of a part is its "
        "coefficient on the same scale.",
        "C_F is the ITTC-57 friction line at the Reynolds number of Inputs. C_T − (1 + k) C_F is the residuary coefficient C_R when k = 0, and the ITTC-1978 form-factor estimate of the wave-resistance "
        "coefficient when k is the hull's form factor. The solver does not separate wave resistance.",
        "95% CI: half-width of the 95% confidence interval on the mean, by batch means over the averaged interval. Force stationarity compares the standard deviation and the drift between the two halves "
        "of the interval with the tool's limits; it needs at least 100 samples.",
    ), summary, analysis, [lambda: stations_appendix(report, hull, stations)] if stations else [])
    return report
