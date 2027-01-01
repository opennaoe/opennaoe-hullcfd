# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Original simple hulls for import/software checks, not CFD benchmarks."""

import base64

import numpy as np
import trimesh


def hull(name):
    if name == "barge":
        mesh = trimesh.creation.box(extents=(6, 2, 1.6))
        mesh.apply_translation((3, 0, .8))
        volume, area = 9.6, 24.8
    elif name == "pointed":
        points = [[0, 0, z] for z in (0, 1.6)]
        points += [[x, y, z] for x in (1, 6) for y in (-1, 1) for z in (0, 1.6)]
        mesh = trimesh.convex.convex_hull(points)
        for _ in range(2):
            mesh = mesh.subdivide()
        volume, area = 8.8, 11 + .8 * (12 + 2 * np.sqrt(2))
    elif name == "hard-chine":
        section = [(-.25, 0), (.25, 0), (1, .5), (1, 1.6), (-1, 1.6), (-1, .5)]
        mesh = trimesh.convex.convex_hull([[x, y, z] for x in (0, 6) for y, z in section])
        volume = 6 * (.5 * (.5 + 2) * .5 + 2 * .3)
        area = 6 * (.5 + 2 * np.hypot(.75, .5) + .6) + 2 * volume / 6
    elif name == "rounded":
        mesh = trimesh.creation.icosphere(subdivisions=2)
        mesh.apply_scale((3, 1, .8))
        mesh.apply_translation((3, 0, .8))
        # This triangulated ellipsoid is symmetric about its mid-depth plane.
        volume, area = mesh.volume / 2, None
    else:
        raise ValueError(name)
    return mesh, float(volume), None if area is None else float(area)


def input_form(name, *, suffix="obj", half=False, positive_bow=False, millimetres=False):
    mesh, volume, area = hull(name)
    if half:
        port = trimesh.intersections.slice_mesh_plane(mesh, [0, -1, 0], [0, 0, 0], cap=False)
        mesh = trimesh.convex.convex_hull(port.vertices)
    if positive_bow:
        transform = np.eye(4)
        transform[0, 0], transform[0, 3] = -1, 6
        mesh.apply_transform(transform)
    denominator = 2 if millimetres else 1
    if millimetres:
        mesh.apply_scale(1000)
    data = mesh.export(file_type=suffix)
    if isinstance(data, str):
        data = ("o customImportedSkin\n" + data).encode()
    return {
        "filename": name + " custom skin." + suffix,
        "hull_base64": base64.b64encode(data).decode(),
        "units_to_metres": .001 if millimetres else 1,
        "scale_denominator": denominator,
        "orientation": "bow_at_xLpp_fwd" if positive_bow else "bow_at_x0_aft",
        "trust_declared_orientation": name != "pointed",
        "draught": .8 / denominator, "length": None,
        "rho": 1000, "nu": 1e-6, "fn_sweep": [.17, .23],
        "mesh_preset": "coarse", "n_cores": 1,
        "end_time": 2, "write_interval": .05,
    }, volume / denominator**3, None if area is None else area / denominator**2
