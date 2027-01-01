# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Actual v2412 solver-produced VTP bytes, not a mock VTK writer."""

import base64
import hashlib
import json
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest

from shipcfd.gui.viewer import read_saved_surface

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("name,field,count", [("hullSurface", "p", 144), ("hullSurface", "yPlus", 144), ("interface", "z", 210)])
def test_real_v2412_surface_keeps_every_polygon_coordinate_and_actual_scalar(name, field, count):
    path = FIXTURES / f"v2412-{name}.vtp"
    original = path.read_bytes()
    provenance = json.loads((FIXTURES / "v2412-surface-provenance.json").read_text())
    assert hashlib.sha256(original).hexdigest() == provenance["files"][path.name]["sha256"]
    root = ET.fromstring(original)
    point_node = root.find(".//Points/DataArray")
    expected = np.frombuffer(base64.b64decode(point_node.text)[8:], dtype="<f4")
    data = read_saved_surface(path, field)
    assert data["saved_faces"] == data["display_faces"] == count
    assert np.array_equal(data["points"], expected)
    assert len(data["values"]) == count and not data["decimated"]
    assert np.isfinite(data["values"]).all() and path.read_bytes() == original
    if field == "z":
        points = expected.reshape(-1, 3)
        assert np.array_equal(data["values"], [points[face, 2].astype(float).mean() for face in data["faces"]])
    else:
        node = root.find(f'.//CellData/DataArray[@Name="{field}"]')
        assert np.array_equal(data["values"], np.frombuffer(base64.b64decode(node.text)[8:], dtype="<f4"))


@pytest.mark.parametrize("defect", ["truncated", "wrong_factor", "out_of_bounds", "wrong_coordinates_header", "extra_bytes"])
def test_writer_compatibility_does_not_authorize_other_corruption(tmp_path, defect):
    root = ET.fromstring((FIXTURES / "v2412-hullSurface.vtp").read_bytes())
    node = root.find('.//Polys/DataArray[@Name="connectivity"]')
    raw = base64.b64decode(node.text)
    assert struct.unpack("<Q", raw[:8])[0] == 4 * (len(raw) - 8)
    if defect == "truncated":
        raw = raw[:-1]
    elif defect == "wrong_factor":
        raw = struct.pack("<Q", 3 * (len(raw) - 8)) + raw[8:]
    elif defect == "out_of_bounds":
        raw = raw[:8] + struct.pack("<i", 100000) + raw[12:]
    elif defect == "extra_bytes":
        raw += b"junk"
    else:
        node = root.find(".//Points/DataArray")
        raw = base64.b64decode(node.text)
        raw = struct.pack("<Q", 4 * (len(raw) - 8)) + raw[8:]
    node.text = base64.b64encode(raw).decode()
    path = tmp_path / "corrupt.vtp"
    path.write_bytes(ET.tostring(root))
    with pytest.raises(ValueError):
        read_saved_surface(path, "p")


def test_standard_compliant_inline_connectivity_is_still_supported(tmp_path):
    root = ET.fromstring((FIXTURES / "v2412-hullSurface.vtp").read_bytes())
    node = root.find('.//Polys/DataArray[@Name="connectivity"]')
    raw = base64.b64decode(node.text)
    node.text = base64.b64encode(struct.pack("<Q", len(raw) - 8) + raw[8:]).decode()
    path = tmp_path / "standard.vtp"
    path.write_bytes(ET.tostring(root))
    assert read_saved_surface(path, "p")["saved_faces"] == 144


def test_real_saved_cell_velocity_is_displayed_as_magnitude():
    path = FIXTURES / "v2412-hullSurface.vtp"
    node = ET.fromstring(path.read_bytes()).find('.//CellData/DataArray[@Name="U"]')
    vector = np.frombuffer(base64.b64decode(node.text)[8:], dtype="<f4").astype(float).reshape(-1, 3)
    assert np.array_equal(read_saved_surface(path, "U")["values"], np.linalg.norm(vector, axis=1))
