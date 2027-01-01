# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Bounded, read-only stop advice using the actual post-processing window."""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path

import numpy as np

from shipcfd.post import (
    AVG_WINDOW_START_FRAC,
    FORCE_N_COLS,
    MIN_AVG_SAMPLES,
    PostProcessingError,
    _merge_restarts,
    _resolve_postproc_files,
    _window_bounds,
)

MAX_ADVICE_BYTES = 8 * 1024 * 1024


def _plain_path(root, relative):
    """The service supplies an owned case; reject links in its force subtree."""
    parts = Path(relative)
    if parts.is_absolute() or ".." in parts.parts:
        raise ValueError("Force-history path escapes the case")
    path = root
    if path.is_symlink():
        raise ValueError("Linked force histories cannot be checked")
    for part in parts.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Linked force histories cannot be checked")
    return path


def force_stop_advice(case: Path, *, t_start=None):
    """Count raw force samples, not field writes or downsampled plot points.

    Snapshot bounded force text only. The ordinary restart merger and averaging
    policy then see a stable prefix, including their normal partial-line rule.
    Large/ambiguous histories return unknown advice; they never prevent Stop.
    """
    result = {"status": "unavailable", "minimum_samples": MIN_AVG_SAMPLES}
    try:
        if t_start is not None and (
            type(t_start) not in (int, float) or not math.isfinite(t_start) or t_start < 0
        ):
            raise ValueError("Averaging start must be finite and nonnegative")
        case = Path(case)
        base = _plain_path(case, "postProcessing/forces")
        if any(p.is_symlink() for p in base.iterdir()):
            raise ValueError("Linked force histories cannot be checked")
        paths = _resolve_postproc_files(case, "postProcessing/forces", "force.dat")
        if len(paths) > 128:
            raise ValueError("Too many force-history segments for a quick stop check")
        remaining = MAX_ADVICE_BYTES
        with tempfile.TemporaryDirectory(prefix="shipcfd-stop-advice-") as folder:
            copied = []
            for path in paths:
                path = _plain_path(case, path.relative_to(case).as_posix())
                if not math.isfinite(float(path.parent.name)):
                    raise ValueError("Invalid force-history start time")
                before = path.stat()
                with path.open("rb") as stream:
                    data = stream.read(remaining + 1)
                if len(data) > remaining:
                    raise ValueError("Force histories exceed the quick stop-check limit")
                remaining -= len(data)
                target = Path(folder) / path.parent.name / path.name
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(data)
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                copied.append(target)
            forces, _ = _merge_restarts(copied, FORCE_N_COLS)
        if not np.isfinite(forces).all():
            raise ValueError("Force history contains nonfinite samples")
        start, _ = _window_bounds(forces[:, 0], window_start=AVG_WINDOW_START_FRAC, t_start=t_start)
        count = int(np.sum(forces[:, 0] >= start))
        return {
            **result,
            "status": "ready" if count >= MIN_AVG_SAMPLES else "insufficient",
            "sample_count": count,
            "window_start_s": start,
            "last_force_time_s": float(forces[-1, 0]),
            "window_basis": f"default final {100 * (1 - AVG_WINDOW_START_FRAC):g}%" if t_start is None else "selected averaging start",
            "source": "full-resolution force history; not saved field intervals",
        }
    except (OSError, ValueError, PostProcessingError) as exc:
        return {**result, "reason": str(exc)}
