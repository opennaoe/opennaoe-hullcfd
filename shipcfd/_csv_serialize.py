# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""CSV serialization helpers: the float format and the joining of notes.

The %.6g format is that of :func:`shipcfd.meshing._format_float`.
"""

from __future__ import annotations

import math
from typing import Any

FLOAT_FMT = "%.6g"
NAN_LITERAL = "NaN"
NOTES_SEP = "; "
NOTES_INTERNAL_SEMI_REPLACEMENT = ","


def format_float(value: Any) -> str:
    """Format a numeric value for CSV output.

    Float values use ``%.6g`` (6 significant figures, trailing zeros
    stripped). ``NaN`` is serialized as the literal string ``"NaN"`` so
    downstream readers (pandas, numpy.genfromtxt) can detect it.

    Bool is a subclass of ``int`` in Python; we coerce it to its str
    representation (``"True"`` / ``"False"``) rather than letting it
    fall through to the float branch (which would yield ``"1"`` /
    ``"0"`` and lose the type).
    """
    if isinstance(value, bool):
        return str(value)
    f = float(value)
    if math.isnan(f):
        return NAN_LITERAL
    return FLOAT_FMT % f


def join_notes(notes: list[str]) -> str:
    """Join free-text notes into a single CSV cell.

    Separator is ``"; "``. Any ``";"`` already inside a note is
    replaced with ``","`` so downstream readers can split on the
    separator without ambiguity. Empty / falsy notes are skipped.
    """
    return NOTES_SEP.join(
        n.replace(";", NOTES_INTERNAL_SEMI_REPLACEMENT)
        for n in notes
        if n
    )
