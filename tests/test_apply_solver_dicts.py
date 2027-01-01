# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Tests for shipcfd.apply_solver_dicts.

New time and step controls of an existing meshed+decomposed case regenerate
ONLY system/{fvSchemes,fvSolution,controlDict}, preserve the forces FO
CofR (and tolerate a legacy rhoInf without re-writing it), and never
touch constant/ or processor*/.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from shipcfd.apply_solver_dicts import (
    ApplyError,
    apply_solver_dicts,
    extract_forces_params,
    main,
)
from shipcfd.meshing import (
    _write_control,
    _write_dynamic_mesh,
    _write_fv_schemes,
    _write_fv_solution,
)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_time_accurate_case(root: Path) -> Path:
    """Build a case dir with time-accurate solver dicts + a mock mesh and
    3-way decomposition (as it would exist on the cluster)."""
    case = root / "kcs_Fn260"
    (case / "system").mkdir(parents=True)
    _write_fv_schemes(case)
    _write_fv_solution(case)
    _write_control(
        case,
        com_x=-0.1234,
        com_z=-0.2440,
        end_time=60.0,
        write_interval=1.0,
    )
    (case / "constant" / "polyMesh").mkdir(parents=True)
    (case / "constant" / "polyMesh" / "owner").write_text("MESH")
    for r in range(3):
        (case / f"processor{r}" / "0").mkdir(parents=True)
        (case / f"processor{r}" / "0" / "alpha.water").write_text("setfieldsd")
        (case / f"processor{r}" / "constant" / "polyMesh").mkdir(parents=True)
        (case / f"processor{r}" / "constant" / "polyMesh" / "owner").write_text("D")
        (case / f"processor{r}" / "1.56").mkdir()  # leftover killed-run time
    return case


# ---------------------- apply ---------------------------------------


def test_apply_rewrites_only_three_solver_dicts(tmp_path):
    case = _make_time_accurate_case(tmp_path)
    written, (com_x, com_z, rho) = apply_solver_dicts(case, 90.0, write_interval=0.5)

    assert {p.name for p in written} == {"fvSchemes", "fvSolution", "controlDict"}
    # A case built from the current template has no rhoInf → None.
    assert (com_x, com_z, rho) == (-0.1234, -0.244, None)

    ctl = (case / "system" / "controlDict").read_text()
    assert "endTime         90;" in ctl
    assert "writeInterval   0.5;" in ctl
    assert "forces" in ctl and "yPlus" in ctl
    # forces FO: CofR preserved; uses the rho field, no uniform rhoInf.
    assert "CofR            (-0.1234 0 -0.244);" in ctl
    assert "rho             rho;" in ctl
    assert extract_forces_params(ctl)[2] is None  # no rhoInf entry re-written


def test_apply_upgrades_legacy_rhoinf_case(tmp_path):
    """A legacy case whose forces FO still carries `rhoInf` applies
    successfully (backward compatible) and is UPGRADED to `rho rho;` — the
    stale uniform density is dropped, not preserved."""
    case = _make_time_accurate_case(tmp_path)
    ctl_path = case / "system" / "controlDict"
    # Simulate an old cluster case: hand-insert a legacy rhoInf entry.
    legacy = ctl_path.read_text().replace(
        "        rho             rho;\n",
        "        rho             rho;\n        rhoInf          999.1;\n",
    )
    ctl_path.write_text(legacy)
    assert extract_forces_params(legacy)[2] == 999.1  # legacy value is read

    _written, (_com_x, _com_z, rho) = apply_solver_dicts(case, 60.0)
    assert rho == 999.1  # reported for the summary log
    ctl = ctl_path.read_text()
    assert "rho             rho;" in ctl
    assert extract_forces_params(ctl)[2] is None  # rhoInf NOT re-written


def test_apply_does_not_touch_mesh_or_decomposition(tmp_path):
    case = _make_time_accurate_case(tmp_path)
    watched = [
        case / "constant" / "polyMesh" / "owner",
        case / "processor0" / "0" / "alpha.water",
        case / "processor2" / "constant" / "polyMesh" / "owner",
    ]
    before = {p: _sha(p) for p in watched}

    apply_solver_dicts(case, 90.0)

    assert all(_sha(p) == before[p] for p in watched)
    # The apply is NOT responsible for cleaning leftover time dirs (that is a
    # separate explicit step in the cluster sequence).
    assert (case / "processor1" / "1.56").is_dir()


# ---------------------- Guards / loud failures ---------------------


def test_apply_raises_without_existing_controldict(tmp_path):
    (tmp_path / "empty" / "system").mkdir(parents=True)
    with pytest.raises(ApplyError, match="no existing controlDict"):
        apply_solver_dicts(tmp_path / "empty", 60.0)


def _hashes(case: Path) -> dict[str, str]:
    return {str(p.relative_to(case)): _sha(p) for p in sorted(case.rglob("*")) if p.is_file()}


def test_a_fixed_hull_case_with_its_static_mesh_named_is_accepted(tmp_path):
    case = _make_time_accurate_case(tmp_path)
    _write_dynamic_mesh(case)
    apply_solver_dicts(case, 90.0)
    assert "endTime         90;" in (case / "system" / "controlDict").read_text()


@pytest.mark.parametrize(("file", "old", "new", "said"), [
    ("system/controlDict", "application     interFoam;", "application     simpleFoam;",
     "its solver is simpleFoam"),
    ("system/fvSchemes", "default         Euler;", "default         localEuler;",
     "its time scheme is localEuler"),
    ("system/fvSchemes", "default         Euler;", "default         steadyState;",
     "its time scheme is steadyState"),
    ("constant/dynamicMeshDict", "staticFvMesh;", "dynamicMotionSolverFvMesh;",
     "its mesh is dynamicMotionSolverFvMesh"),
])
def test_another_kind_of_case_is_refused_and_left_as_it_was(tmp_path, capsys, file, old, new, said):
    """These dictionaries belong to a fixed hull solved by interFoam in physical time."""
    case = _make_time_accurate_case(tmp_path)
    _write_dynamic_mesh(case)
    path = case / file
    text = path.read_text()
    assert text.count(old) == 1
    # The value is read from the entry, not from a comment.
    path.write_text(text.replace(old, f"// {old}\n/* {old} */\n{new}"))
    before = _hashes(case)
    with pytest.raises(ApplyError, match=said):
        apply_solver_dicts(case, 90.0)
    assert main(["--case-dir", str(case), "--end-time", "90"]) == 1
    assert said in capsys.readouterr().err
    assert _hashes(case) == before


def test_a_compressed_mesh_dictionary_is_refused(tmp_path):
    """OpenFOAM reads the compressed file where the plain one is absent."""
    import gzip

    case = _make_time_accurate_case(tmp_path)
    _write_dynamic_mesh(case)
    path = case / "constant" / "dynamicMeshDict"
    path.with_name("dynamicMeshDict.gz").write_bytes(gzip.compress(
        path.read_bytes().replace(b"staticFvMesh;", b"dynamicMotionSolverFvMesh;")))
    path.unlink()
    before = _hashes(case)
    with pytest.raises(ApplyError, match="compressed"):
        apply_solver_dicts(case, 90.0)
    assert _hashes(case) == before


def test_an_entry_given_twice_is_refused(tmp_path):
    """OpenFOAM takes the last of two entries of one name."""
    case = _make_time_accurate_case(tmp_path)
    _write_dynamic_mesh(case)
    with (case / "constant" / "dynamicMeshDict").open("a") as f:
        f.write("dynamicFvMesh dynamicMotionSolverFvMesh;\n")
    before = _hashes(case)
    with pytest.raises(ApplyError, match="staticFvMesh and dynamicMotionSolverFvMesh"):
        apply_solver_dicts(case, 90.0)
    assert _hashes(case) == before


def test_extract_forces_params_requires_cofr():
    with pytest.raises(ApplyError, match="CofR"):
        extract_forces_params("no forces block here\n")


def test_extract_forces_params_rhoinf_optional():
    """CofR present, rhoInf absent (new-style forces FO) → rho_water is None,
    no error."""
    txt = "        rho             rho;\n        CofR            (1 0 2);\n"
    assert extract_forces_params(txt) == (1.0, 2.0, None)


def test_extract_forces_params_reads_legacy_rhoinf():
    txt = "        rhoInf          998.8;\n        CofR            (-0.5 0 -0.24);\n"
    assert extract_forces_params(txt) == (-0.5, -0.24, 998.8)


# ---------------------- CLI ----------------------------------------


def test_cli_success_returns_zero(tmp_path, capsys):
    case = _make_time_accurate_case(tmp_path)
    rc = main(["--case-dir", str(case), "--end-time", "90"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "end_time=90" in out
    assert "processor*/ are not modified" in out


def test_cli_error_returns_one(tmp_path, capsys):
    (tmp_path / "nope" / "system").mkdir(parents=True)
    rc = main(["--case-dir", str(tmp_path / "nope"), "--end-time", "60"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err


# ---------------------- step controls ------------------------------


def test_overrides_land_in_dicts(tmp_path):
    case = _make_time_accurate_case(tmp_path)
    apply_solver_dicts(
        case,
        60.0,
        max_co=8.0,
        max_alpha_co=4.0,
        max_delta_t=0.01,
        n_alpha_subcycles=4,
    )
    ctl = (case / "system" / "controlDict").read_text()
    sol = (case / "system" / "fvSolution").read_text()
    assert "maxCo           8;" in ctl
    assert "maxAlphaCo      4;" in ctl
    assert "maxDeltaT       0.01;" in ctl
    assert "nAlphaSubCycles 4;" in sol


def test_no_overrides_leaves_template_values(tmp_path):
    """Omitted overrides re-write what run_case wrote: a no-op, byte for
    byte, leaving the validated settings in place."""
    case = _make_time_accurate_case(tmp_path)
    ctl_path = case / "system" / "controlDict"
    sol_path = case / "system" / "fvSolution"
    before = (_sha(ctl_path), _sha(sol_path))
    apply_solver_dicts(case, 60.0)
    assert (_sha(ctl_path), _sha(sol_path)) == before
    ctl, sol = ctl_path.read_text(), sol_path.read_text()
    assert "maxCo           5;" in ctl
    assert "maxAlphaCo      0.75;" in ctl
    assert "maxDeltaT       0.02;" in ctl
    assert "purgeWrite      5;" in ctl
    assert "nAlphaSubCycles 2;" in sol


# ---------------------- end_time / write_interval ------------------


def test_end_time_not_a_multiple_of_write_interval_raises(tmp_path):
    """Same rule as the config loader; nothing is written on rejection."""
    case = _make_time_accurate_case(tmp_path)
    before = _sha(case / "system" / "controlDict")
    with pytest.raises(
        ApplyError,
        match=r"end_time \(0\.3\) must be an integer multiple of "
        r"solver.write_interval \(1\)",
    ):
        apply_solver_dicts(case, 0.3)
    with pytest.raises(ApplyError, match=r"end_time \(0\.35\).*\(0\.1\)"):
        apply_solver_dicts(case, 0.35, write_interval=0.1)
    assert _sha(case / "system" / "controlDict") == before


def test_write_interval_flag_lands_in_controldict(tmp_path, capsys):
    case = _make_time_accurate_case(tmp_path)
    rc = main(
        ["--case-dir", str(case), "--end-time", "0.3", "--write-interval", "0.1"]
    )
    assert rc == 0
    text = (case / "system" / "controlDict").read_text()
    assert "endTime         0.3;" in text
    assert "writeInterval   0.1;" in text


def test_cli_rejects_non_multiple_end_time(tmp_path, capsys):
    case = _make_time_accurate_case(tmp_path)
    rc = main(["--case-dir", str(case), "--end-time", "0.3"])
    assert rc == 1
    assert "integer multiple" in capsys.readouterr().err
