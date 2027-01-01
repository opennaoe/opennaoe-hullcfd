# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The hull surface and the y+ that a Quick estimate states belong to the last iteration of its
solve, and a part that sums to zero over the surface leaves the rest of the result standing."""

from __future__ import annotations

import json
import math

import pytest

from shipcfd.quick_estimate import reading as qr
from shipcfd.quick_estimate.report import render_html
from shipcfd.quick_estimate.result import build_result
from tests.test_quick_estimate import _half_wigley


def _vtp(path, *, p, shear, yplus, connectivity="0 1 2 3 1 4 5 2", offsets="4 8", yplus_width=1, at_points=False,
         index_type="Int32"):
    """Two unit faces with their normals along +x, as text."""
    points = "1 0 0 1 1 0 1 1 1 1 0 1 1 2 0 1 2 1"

    def cells(name, values, width=1):
        return (f'<DataArray type="Float64" Name="{name}" NumberOfComponents="{width}">'
                + " ".join(str(v) for v in values) + "</DataArray>")

    path.parent.mkdir(parents=True)
    path.write_text(
        '<VTKFile type="PolyData"><PolyData><Piece NumberOfPoints="6" NumberOfPolys="2"><Points>'
        f'<DataArray type="Float64" NumberOfComponents="3">{points}</DataArray></Points><Polys>'
        f'<DataArray Name="connectivity" type="{index_type}">' + connectivity + "</DataArray>"
        f'<DataArray Name="offsets" type="{index_type}">' + offsets + "</DataArray></Polys><CellData>"
        + cells("p", [p, p]) + cells("wallShearStress", [shear, 0, 0, shear, 0, 0], 3)
        + ("</CellData><PointData>" if at_points else "") + cells("yPlus", yplus, yplus_width)
        + ("</PointData>" if at_points else "</CellData>") + "</Piece></PolyData></VTKFile>")


@pytest.fixture
def case(tmp_path):
    """A settled solve of 4000 iterations: 0.2 N of pressure and 3.8 N of shear on the half hull."""
    folder = tmp_path / "case"
    (folder / "constant/triSurface").mkdir(parents=True)
    _half_wigley(tmp_path).export(folder / "constant/triSurface/hull.stl")
    (folder / "postProcessing/forces/0").mkdir(parents=True)
    (folder / "postProcessing/forces/0/force.dat").write_text("# Time total pressure viscous\n" + "".join(
        f"{i} (-4.0 0 0) (-0.2 0 0) (-3.8 0 0)\n" for i in range(1, 4001)))
    return folder


def _final_yplus(case, iteration=4000):
    (case / "postProcessing/yPlus/0").mkdir(parents=True)
    (case / "postProcessing/yPlus/0/yPlus.dat").write_text(
        f"# y+ ()\n# Time patch min max average\n3000 hull 1 500 200\n{iteration} hull 12.0 80.0 25.0\n")


def _result(case):
    U = 0.25 * math.sqrt(9.81 * 4.0)
    identity = {"case_id": "wigley", "Fn": 0.25, "U": U, "L_pp": 4.0, "length_basis": "L_pp", "B": 0.4,
                "T": 0.25, "S": 2.38, "S_source": "computed", "rho_water": 1000.0, "nu_water": 1e-6,
                "Re": U * 4.0 / 1e-6, "mesh_preset": "fine-fs-coarse"}
    result = build_result(case, identity, declared_iterations=4000)
    json.dumps(result, allow_nan=False)
    assert "Quick estimate" in render_html(result, qr.force_history(case))
    return result, [c["code"] for c in result["conditions"]]


def _surface(case, iteration, **values):
    _vtp(case / f"postProcessing/hullSurface/{iteration}/hullSurface.vtp", **values)


def test_the_surface_of_the_last_iteration_gives_the_wall_and_the_distribution(case):
    _surface(case, 4000, p=-0.0001, shear=-0.0019, yplus=[100.0, 140.0])
    _final_yplus(case)
    result, codes = _result(case)
    assert result["wall"]["source"].startswith("hull surface") and result["wall"]["area_mean"] == 120
    assert result["distribution"]["iteration"] == 4000 and result["distribution"]["consistent"] is True
    assert result["distribution"]["scale_over_density"] == pytest.approx({"pressure": 1.0, "shear": 1.0})
    assert not {"wall_yplus_unavailable", "hull_surface_mismatch", "hull_distribution_unavailable"} & set(codes)


def test_an_earlier_surface_is_not_taken_for_the_end_of_the_solve(case):
    _surface(case, 3000, p=-0.0001, shear=-0.0019, yplus=[120.0, 120.0])
    _final_yplus(case)
    result, codes = _result(case)
    assert result["wall"]["source"] == "yPlus function object" and result["wall"]["face_mean"] == 25.0
    assert "wall_yplus_outside_band" in codes and result["distribution"] is None
    assert "iteration 3000" in result["diagnostics"]["hull_surface_error"]


def test_without_any_wall_data_of_the_last_iteration_none_is_stated(case):
    _surface(case, 3000, p=-0.0001, shear=-0.0019, yplus=[120.0, 120.0])
    _final_yplus(case, iteration=3500)
    result, codes = _result(case)
    assert "wall_yplus_unavailable" in codes and result["wall"]["source"] == "not available"


def test_a_surface_or_a_line_with_a_value_that_is_not_a_number_is_not_used(case):
    _surface(case, 4000, p=float("nan"), shear=-0.0019, yplus=[100.0, 140.0])
    _final_yplus(case)
    result, _codes = _result(case)
    assert result["distribution"] is None and result["wall"]["face_mean"] == 25.0
    line = case / "postProcessing/yPlus/0/yPlus.dat"
    line.write_text(line.read_text().replace("25.0", "nan"))
    result, codes = _result(case)
    assert result["status"] == "estimate" and "wall_yplus_unavailable" in codes


def test_a_part_that_sums_to_zero_over_the_surface_has_no_distribution(case):
    _surface(case, 4000, p=0.0, shear=-0.0019, yplus=[100.0, 140.0])
    result, codes = _result(case)
    d = result["distribution"]
    assert result["status"] == "estimate" and result["wall"]["area_mean"] == 120
    assert d["scale_over_density"]["pressure"] is None and d["C_pressure_by_station"] is None
    assert d["scale_over_density"]["shear"] == pytest.approx(1.0) and len(d["C_shear_by_station"]) == 20
    assert "hull_distribution_unavailable" in codes and "hull_surface_mismatch" not in codes
    (text,) = [c["text"] for c in result["conditions"] if c["code"] == "hull_distribution_unavailable"]
    assert text.startswith("The pressure summed over")


def test_each_part_is_compared_with_its_own_force(case):
    """The pressure sums to zero, and the shear is a tenth of the recorded force."""
    _surface(case, 4000, p=0.0, shear=-0.00019, yplus=[100.0, 140.0])
    result, codes = _result(case)
    assert result["distribution"]["scale_over_density"]["shear"] == pytest.approx(10.0)
    assert {"hull_distribution_unavailable", "hull_surface_mismatch"} <= set(codes)
    (text,) = [c["text"] for c in result["conditions"] if c["code"] == "hull_surface_mismatch"]
    assert text.startswith("The shear force summed over")


def test_an_unreadable_yplus_line_stops_nothing(case):
    _final_yplus(case)
    line = case / "postProcessing/yPlus/0/yPlus.dat"
    line.write_text(line.read_text() + "4000 hull 12.0 80.0 unavailable\n4000 hull\n")
    assert _result(case)[0]["wall"]["face_mean"] == 25.0          # the readable line of 4000
    line.write_text("4000 hull 12.0 80.0 unavailable\n")
    assert "wall_yplus_unavailable" in _result(case)[1]
    _surface(case, 4000, p=-0.0001, shear=-0.0019, yplus=[100.0, 140.0])
    assert _result(case)[0]["wall"]["area_mean"] == 120


@pytest.mark.parametrize("values", ["100 140 250", "-5 80 -1", "12 80 11", "0 inf 25"])
def test_a_yplus_line_that_contradicts_itself_is_not_used(case, values):
    _final_yplus(case)
    line = case / "postProcessing/yPlus/0/yPlus.dat"
    line.write_text(f"4000 hull {values}\n")
    result, codes = _result(case)
    assert "wall_yplus_unavailable" in codes and result["wall"]["source"] == "not available"


def test_a_surface_with_a_negative_yplus_keeps_its_forces_only(case):
    _surface(case, 4000, p=-0.0001, shear=-0.0019, yplus=[-100.0, 140.0])
    _final_yplus(case)
    result, _codes = _result(case)
    assert result["distribution"]["y_plus"] is None and result["distribution"]["consistent"] is True
    assert result["wall"]["source"] == "yPlus function object" and result["wall"]["face_mean"] == 25.0
    assert "negative" in result["diagnostics"]["hull_surface_yplus"]


def test_the_surface_of_the_last_iteration_is_found_beside_a_later_one(case):
    _surface(case, 4000, p=-0.0001, shear=-0.0019, yplus=[100.0, 140.0])
    _surface(case, 4100, p=-0.0001, shear=-0.0019, yplus=[1.0, 1.0])
    result, _codes = _result(case)
    assert result["wall"]["area_mean"] == 120 and result["distribution"]["iteration"] == 4000
    assert result["diagnostics"]["hull_surface_other_iterations"] == [4100.0]


GOOD = {"p": -0.0001, "shear": -0.0019, "yplus": [100.0, 140.0]}


@pytest.mark.parametrize("change, reason", [
    ({"connectivity": "0 1 2 3 1 4 6 2"}, "a point that does not exist"),
    ({"connectivity": "0 1 2 3 1 4 -1 2"}, ""),
    ({"offsets": "2 8"}, "fewer than three points"),
    ({"offsets": "8 4"}, "fewer than three points"),
    ({"connectivity": "0 0 0 0 1 1 1 1"}, "no area"),
    ({"connectivity": "0 1 2 3 1 4 5.9 2", "index_type": "Float64"}, "not integers"),
    ({"offsets": "4.9 8", "index_type": "Float64"}, "not integers"),
    ({"yplus": [1.0, 2.0, 3.0, 4.0], "yplus_width": 2}, "yPlus has 2 components"),
], ids=str)
def test_a_damaged_surface_leaves_the_result_and_the_face_mean(case, change, reason):
    _surface(case, 4000, **{**GOOD, **change})
    _final_yplus(case)
    result, _codes = _result(case)
    assert result["status"] == "estimate" and result["distribution"] is None
    assert result["wall"]["source"] == "yPlus function object" and result["wall"]["face_mean"] == 25.0
    assert reason in result["diagnostics"]["hull_surface_error"]


def test_a_face_without_area_is_counted_and_carries_no_weight(case):
    _surface(case, 4000, **{**GOOD, "connectivity": "0 1 2 3 1 1 1 1"})
    result, _codes = _result(case)
    assert result["distribution"]["faces_without_area"] == 1 and result["wall"]["area_mean"] == 100


def test_a_negative_yplus_at_a_point_is_not_hidden_by_its_neighbours(case):
    _surface(case, 4000, **{**GOOD, "yplus": [-100.0, *[140.0] * 5], "at_points": True})
    _final_yplus(case)
    result, _codes = _result(case)
    assert result["wall"]["face_mean"] == 25.0 and result["distribution"]["y_plus"] is None
