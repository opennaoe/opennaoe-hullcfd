# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Small structurally readable OpenFOAM fixtures; no numerical CFD claim."""


def foam_header(name, cls, location=None, *, binary=False):
    return (
        "FoamFile\n{\nversion 2.0;\nformat "
        + ("binary" if binary else "ascii")
        + ';\narch "LSB;label=32;scalar=64";\nclass '
        + cls
        + ";\nobject "
        + name
        + ";\n"
        + ('location "' + str(location) + '";\n' if location is not None else "")
        + "}\n"
    )


def write_restart_mesh(parent):
    mesh = parent / "constant/polyMesh"
    mesh.mkdir(parents=True, exist_ok=True)
    for name, body in {"owner": "5(0 0 1 1 1)", "neighbour": "1(1)"}.items():
        if not (mesh / name).exists():
            (mesh / name).write_text(
                foam_header(name, "labelList")
                + body
                + "\n// ************************************************************************* //\n"
            )
    if not (mesh / "points").exists():
        (mesh / "points").write_text(
            foam_header("points", "vectorField")
            + "2((0 0 0) (1 0 0))\n// ************************************************************************* //\n"
        )
    if not (mesh / "boundary").exists():
        (mesh / "boundary").write_text(
            foam_header("boundary", "polyBoundaryMesh")
            + "1(hull { type wall; nFaces 4; startFace 1; })\n"
        )


def saved_field_text(name, time_name, cls=None):
    cls = cls or ("volVectorField" if name == "U" else "volScalarField")
    value = "(1 0 0)" if "Vector" in cls else "0"
    dimensions = {
        "U": "0 1 -1 0 0 0 0",
        "p": "1 -1 -2 0 0 0 0",
        "p_rgh": "1 -1 -2 0 0 0 0",
        "k": "0 2 -2 0 0 0 0",
        "omega": "0 0 -1 0 0 0 0",
        "nut": "0 2 -1 0 0 0 0",
        "rho": "1 -3 0 0 0 0 0",
        "phi": "0 3 -1 0 0 0 0",
        "rhoPhi": "1 0 -1 0 0 0 0",
        "alphaPhi0.water": "0 3 -1 0 0 0 0",
        "pointDisplacement": "0 1 0 0 0 0 0",
    }.get(name, "0 0 0 0 0 0 0")
    return (
        foam_header(name, cls, time_name)
        + "dimensions ["
        + dimensions
        + "];\ninternalField uniform "
        + value
        + ";\n"
        + "boundaryField { hull { type zeroGradient; } }\n"
        + "// ************************************************************************* //\n"
    )
