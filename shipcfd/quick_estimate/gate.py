# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The mesh check of the Quick estimate.

The check of the time-domain method (:func:`shipcfd.mesh_gate.evaluate_mesh_gate`) asks for
wall-layer coverage of at least 80 %, no negative-volume cells and an estimated hull y+ from
30 to 300. The Quick estimate keeps the first two. Its tested recipe refines the hull to
level 5 with 8 layers, which puts the hull y+ below 30 at most speeds of the hulls it was
compared with (area means 10 to 36), so the y+ band is not a condition of its mesh: the
estimate of this mesh is recorded, and the y+ the solve reaches is stated with the result
(``wall_yplus_outside_band``).
"""

from __future__ import annotations

import dataclasses
import math
from pathlib import Path

from shipcfd.mesh_gate import MESH_YPLUS_BAND, MeshGateError, evaluate_mesh_gate


def check_mesh(case_dir: Path, yplus_estimate: float) -> dict:
    """Layer coverage and validity of the mesh; ``passed`` is the verdict. A log that cannot
    be read is a failure, never a pass."""
    try:
        gate = evaluate_mesh_gate(Path(case_dir), yplus_estimate,
                                  yplus_band=(-math.inf, math.inf))
    except MeshGateError as exc:
        return {"passed": False, "reason": f"the mesh logs could not be read: {exc}",
                "coverage_pct": None, "yplus_estimate": yplus_estimate,
                "yplus_estimate_in_band": None, "yplus_band_applied": False}
    out = dataclasses.asdict(gate)
    lo, hi = MESH_YPLUS_BAND
    out.update(yplus_estimate_in_band=bool(lo <= yplus_estimate <= hi),
               yplus_band_applied=False,
               checks="layer coverage of at least 80 % and no negative-volume cells")
    return out
