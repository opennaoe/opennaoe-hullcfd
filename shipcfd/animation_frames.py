# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Free-surface frames for an animation of a solve.

When the user ticks the choice in Solver settings, the solve's controlDict gets one more
``surfaces`` function object, ``animation``. It writes the water-fraction 0.5 iso-surface,
the free surface, to ``postProcessing/animation/<time>/interface.vtp`` over the last ten
seconds of the solve, about once a second; a solve shorter than ten seconds is covered in ten
equal intervals. The hull is fixed in attitude, so its surface is taken from the mesh and is
not written again.

When a ``runTime`` function object writes (OpenFOAM v2412, ``Foam::timeControl::execute``):
at each time step t of a run that started at t0 it forms the index
``label(((t - t0) + 0.5*deltaT)/interval)`` and writes when the index exceeds the last one it
wrote. A frame is therefore written at the first step within half a step of each point of the
grid t0 + k*interval, possibly up to half a step before it; a step that crosses several points
writes once; the count depends on the steps the solver takes. ``timeStart`` only holds the
output back while ``t < timeStart - 0.5*deltaT``
(``functionObjects::timeControl::active``); it does not move the grid. ``runTime`` output
does not adjust the time step (``timeControl::adjustTimeStep`` aligns steps only for
``adjustableRunTime``, and the sampling object does not ask for a step), so the frames cannot
change the solution.

The grid is therefore chosen from the run's own start and end times: its interval divides the
run's span, so that the last frame is at the end time, and is as near one second as that
allows (a tenth of the solve where the solve is shorter than ten seconds); ``timeStart`` is a
point of the grid, so that the first frame is not written off the grid. A continuation runs
from its checkpoint, so its grid starts there (``for_run``); the source's frames from the last
ten seconds before the checkpoint are copied into it (``copied``).

The block is recognized by its exact text, so that a controlDict written by this module is the
only one that has it; the rest of the controlDict is not changed.
"""

from __future__ import annotations

import math
import re

SPAN_S = 10.0  # simulated seconds at the end of the solve that the frames cover
INTERVAL_S = 1.0  # the interval wanted over that span
SHORT_FRAMES = 10  # a shorter solve is covered in this many equal intervals

_BLOCK = re.compile(
    r"(?m)^    // Free-surface frames for an animation(?: \([^()\n]+\))?, chosen in Solver settings:[^\n]*\n"
    r"(?:    //[^\n]*\n)*"
    r"    animation\n    \{\n(?:(?!    \}$)[^\n]*\n)*?    \}\n"
)
_FUNCTIONS = re.compile(r"(?m)^functions\n\{\n")
_START = re.compile(r"(?m)^(        timeStart\s+)([^;\n]+)(;)")
_INTERVAL = re.compile(r"(?m)^(        writeInterval\s+)([^;\n]+)(;)")
_RUN_START = re.compile(r"(?m)^startTime\s+([^;\n]+);")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def window(end_time: float, start_time: float = 0.0) -> tuple[float, float]:
    """``(timeStart, writeInterval)`` of the frames of a run from ``start_time`` to ``end_time`` s.

    The frames cover the last ``SPAN_S`` of the solve (all of a shorter solve) on the grid
    ``start_time + k*interval``, whose interval divides the run's span and is nearest to
    ``INTERVAL_S`` (``end_time / SHORT_FRAMES`` for a solve shorter than ``SPAN_S``).
    """
    if not (_number(end_time) and _number(start_time) and 0 <= start_time < end_time):
        raise ValueError("The animation frames need a run whose end time is after its start time")
    wanted = INTERVAL_S if end_time >= SPAN_S else end_time / SHORT_FRAMES
    span = end_time - start_time
    interval = span / max(1, round(span / wanted))
    first = math.ceil((max(0.0, end_time - SPAN_S) - start_time) / interval - 1e-9)
    return (start_time + first * interval if first > 0 else start_time), interval


def copied(time_name: str, checkpoint_time: float, checkpoint_names=()) -> bool:
    """Whether a source frame is copied into a continuation from a checkpoint.

    Only frames that can fall in the continuation's last ten seconds, those written in the ten
    seconds up to the checkpoint, are copied. A frame written at the checkpoint's own step has
    the checkpoint's time name (both are the solver's ``Time::timeName``) and is copied; any
    other frame must be strictly earlier than the checkpoint time. A later frame, even one whose
    name differs from the checkpoint's only in its seventh digit (2.0000004 after 2), belongs to
    output that the continuation does not use.
    """
    if time_name in checkpoint_names:
        return True
    try:
        time = float(time_name)
    except ValueError:
        return False
    lower = checkpoint_time - SPAN_S - max(1e-12, abs(checkpoint_time) * 5e-7)
    return math.isfinite(time) and lower <= time < checkpoint_time


def _value(number: float) -> str:
    return format(float(number), ".15g")


def block(end_time: float, start_time: float = 0.0) -> str:
    """The function object, indented as an entry of ``functions``."""
    start, interval = window(end_time, start_time)
    return (
        "    // Free-surface frames for an animation, chosen in Solver settings:\n"
        "    // the alpha.water = 0.5 iso-surface about once a second over the last 10 s\n"
        "    // of the solve (ten equal intervals for a shorter solve), at the steps nearest\n"
        "    // the grid of the run's start time, in postProcessing/animation/<time>/\n"
        "    // interface.vtp. runTime output does not change the time step. The hull is\n"
        "    // fixed and is taken from the mesh.\n"
        "    animation\n"
        "    {\n"
        "        type                surfaces;\n"
        "        libs                (sampling);\n"
        f"        timeStart           {_value(start)};\n"
        "        writeControl        runTime;\n"
        f"        writeInterval       {_value(interval)};\n"
        "        surfaceFormat       vtk;\n"
        "        fields              (alpha.water);\n"
        "        interpolationScheme cellPoint;\n"
        "\n"
        "        surfaces\n"
        "        {\n"
        "            interface\n"
        "            {\n"
        "                type        isoSurface;\n"
        "                isoField    alpha.water;\n"
        "                isoValue    0.5;\n"
        "                interpolate true;\n"
        "            }\n"
        "        }\n"
        "    }\n"
    )


def present(text: str) -> bool:
    """Whether a controlDict writes the frames (one block, as this module writes it)."""
    return len(_BLOCK.findall(text)) == 1


def add(text: str, end_time: float) -> str:
    """``text`` with the frames' block as the last entry of ``functions``.

    The run starts at the controlDict's ``startTime``, 0 for a new solve.
    """
    if _BLOCK.search(text):
        raise ValueError("The solver controls already write animation frames")
    opening = list(_FUNCTIONS.finditer(text))
    if len(opening) != 1:
        raise ValueError("The solver controls have no unique functions dictionary")
    # The functions dictionary ends at the first later line that is a closing brace alone in
    # column 0; its entries are indented. Braces inside comments are not counted.
    closing = re.compile(r"(?m)^\}\n").search(text, opening[0].end())
    if closing is None:
        raise ValueError("The functions dictionary of the solver controls is not closed")
    starts = _RUN_START.findall(text)
    try:
        start_time = float(starts[0]) if len(starts) == 1 else math.nan
    except ValueError:
        start_time = math.nan
    before = text[: closing.start()]
    result = before + ("" if before.endswith("\n\n") else "\n") + block(end_time, start_time) + text[closing.start():]
    if not present(result):
        raise ValueError("The animation frames could not be added to the solver controls")
    return result


def for_run(text: str, end_time: float, start_time: float) -> str:
    """``text`` with the frames' grid set for a run from ``start_time`` to ``end_time``.

    A continuation keeps its source's choice and controls, and runs from its checkpoint to its
    new end time; its frames are those of the continued solve's last ten seconds that fall in
    that run. Text without the block is returned unchanged.
    """
    if not present(text):
        return text
    start, interval = window(end_time, start_time)
    match = _BLOCK.search(text)
    part = match.group(0)
    part, starts = _START.subn(lambda m: m.group(1) + _value(start) + m.group(3), part)
    part, intervals = _INTERVAL.subn(lambda m: m.group(1) + _value(interval) + m.group(3), part)
    if starts != 1 or intervals != 1:
        raise ValueError("The animation frames' controls are not as written")
    return text[: match.start()] + part + text[match.end():]


def normalized(text: str) -> str:
    """``text`` with the frames' window replaced by placeholders, for comparing two versions."""
    if not present(text):
        return text
    match = _BLOCK.search(text)
    part = _START.sub(r"\g<1>__window__\g<3>", match.group(0))
    part = _INTERVAL.sub(r"\g<1>__window__\g<3>", part)
    return text[: match.start()] + part + text[match.end():]
