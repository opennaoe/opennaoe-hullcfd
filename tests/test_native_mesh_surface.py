# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Native mesh serialization and selected-patch bounds; constructed geometry."""

import gzip
import struct
import threading
import tracemalloc

import numpy as np
import pytest

from shipcfd.gui.mesh_surface import read_boundary_mesh
from shipcfd.gui.viewer import _mesh_boundaries

POINTS = [[0, 0, -1], [1, 0, -1], [1, -1, 0], [0, -1, 0], [.5, -.5, .5]]
FACES = [[0, 1, 4], [0, 1, 2, 3], [1, 4, 2], [0, 3, 4]]


def mesh(case, *, binary=True, endian="<", labels=32, scalars=64, compressed=False, extra_points=0, face_list=False):
    root = case / "constant/polyMesh"
    root.mkdir(parents=True)

    def header(name, cls):
        return (f'FoamFile {{version 2.0; format {"binary" if binary else "ascii"}; '
                f'arch "{"LSB" if endian == "<" else "MSB"};label={labels};scalar={scalars}"; '
                f'class {cls}; object {name}; location "constant/polyMesh";}}\n').encode()

    def save(name, data):
        if compressed:
            (root / (name + ".gz")).write_bytes(gzip.compress(data))
        else:
            (root / name).write_bytes(data)

    boundary = b"3( inlet {type patch;nFaces 1;startFace 0;} hull {type wall;nFaces 2;startFace 1;} outlet {type patch;nFaces 1;startFace 3;} )"
    save("boundary", header("boundary", "polyBoundaryMesh") + boundary)
    code = "i" if labels == 32 else "q"

    def raw(values):
        return str(len(values)).encode() + b"(" + struct.pack(endian + str(len(values)) + code, *values) + b")"

    if binary and not face_list:
        offsets = [0, 3, 7, 10, 13]
        data = header("faces", "faceCompactList") + raw(offsets) + b"\n" + raw([i for face in FACES for i in face])
    else:
        data = header("faces", "faceList") + b"4(\n"
        for face in FACES:
            data += raw(face) if binary else str(len(face)).encode() + b"(" + " ".join(map(str, face)).encode() + b")"
        data += b"\n)"
    save("faces", data)
    points = np.asarray(POINTS + [[999, 999, 999]] * extra_points, dtype=endian + ("f4" if scalars == 32 else "f8"))
    data = header("points", "vectorField") + str(len(points)).encode() + b"("
    data += points.tobytes() if binary else " ".join("(" + " ".join(map(str, p)) + ")" for p in points).encode()
    save("points", data + b")")
    return root


@pytest.mark.parametrize("kwargs", [{}, {"binary": False}, {"endian": ">"}, {"labels": 64, "scalars": 32}, {"compressed": True}, {"face_list": True}])
def test_complete_requested_boundary_is_read_in_saved_coordinates(tmp_path, kwargs):
    mesh(tmp_path, **kwargs)
    patches, topology = _mesh_boundaries(tmp_path)
    before = {p.name: p.read_bytes() for p in (tmp_path / "constant/polyMesh").iterdir()}
    result = read_boundary_mesh(tmp_path, "hull", topology)
    assert result["saved_faces"] == result["display_faces"] == 2
    points = np.asarray(result["points"]).reshape(-1, 3)
    assert [points[face].tolist() for face in result["faces"]] == [[POINTS[i] for i in face] for face in FACES[1:3]]
    assert result["values"] is None and not result["sampled"]
    assert {p.name: p.read_bytes() for p in (tmp_path / "constant/polyMesh").iterdir()} == before
    assert next(p for p in patches if p["name"] == "hull")["faces"] == 2


def test_processors_are_combined_without_reconstructing_or_dropping_faces(tmp_path):
    for i in range(2):
        mesh(tmp_path / f"processor{i}")
    (tmp_path / "system").mkdir()
    (tmp_path / "system/decomposeParDict").write_text("numberOfSubdomains 2;")
    _, topology = _mesh_boundaries(tmp_path)
    assert read_boundary_mesh(tmp_path, "hull", topology)["saved_faces"] == 4
    with pytest.raises(ValueError, match="face budget"):
        read_boundary_mesh(tmp_path, "hull", topology, max_faces=3)
    assert not (tmp_path / "constant").exists()


def test_imported_non_wigley_geometry_and_arbitrary_patch_name(tmp_path):
    root = mesh(tmp_path, binary=False)
    path = root / "boundary"
    path.write_bytes(path.read_bytes().replace(b"hull {", b"customBargeSkin {"))
    _, topology = _mesh_boundaries(tmp_path)
    result = read_boundary_mesh(tmp_path, "customBargeSkin", topology)
    points = np.asarray(result["points"]).reshape(-1, 3)
    assert [points[face].tolist() for face in result["faces"]] == [[POINTS[i] for i in face] for face in FACES[1:3]]


def test_unused_volume_points_are_not_materialized_in_python(tmp_path):
    mesh(tmp_path, extra_points=100000)
    _, topology = _mesh_boundaries(tmp_path)
    tracemalloc.start()
    try:
        data = read_boundary_mesh(tmp_path, "hull", topology)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(data["points"]) == 15 and peak < 512000
    assert data["bounds"][1][0] == 1


@pytest.mark.parametrize("name", ["faces", "points", "boundary"])
def test_truncated_or_invalid_saved_topology_cannot_be_displayed(tmp_path, name):
    root = mesh(tmp_path)
    _, topology = _mesh_boundaries(tmp_path)
    path = root / name
    path.write_bytes(path.read_bytes()[:-3])
    with pytest.raises(ValueError):
        read_boundary_mesh(tmp_path, "hull", topology)


def test_cancel_limits_and_linked_inputs_preserve_the_mesh(tmp_path):
    root = mesh(tmp_path)
    _, topology = _mesh_boundaries(tmp_path)
    stop = threading.Event()
    stop.set()
    with pytest.raises(ValueError, match="cancelled"):
        read_boundary_mesh(tmp_path, "hull", topology, cancel=stop)
    with pytest.raises(ValueError, match="polygon"):
        read_boundary_mesh(tmp_path, "hull", topology, max_vertices=5)
    file = root / "points"
    data = file.read_bytes()
    file.unlink()
    outside = tmp_path / "outside"
    outside.write_bytes(data)
    file.symlink_to(outside)
    with pytest.raises(ValueError):
        read_boundary_mesh(tmp_path, "hull", topology)
