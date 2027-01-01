# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Tests of the Quick estimate (shipcfd.quick_estimate). None runs OpenFOAM: they check the
case it writes, the reading of a force history, the hull form and the empirical terms, the
result and its report."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
from pathlib import Path

import numpy as np
import pytest
import trimesh
import yaml

from shipcfd.case_builder import build_case
from shipcfd.config import load_batch_config
from shipcfd.post import _ittc57
from shipcfd.quick_estimate import case as qc
from shipcfd.quick_estimate import reading as qr
from shipcfd.quick_estimate.estimate import estimate
from shipcfd.quick_estimate.hull_form import bulb_rule, hull_form
from shipcfd.quick_estimate.report import render_html
from shipcfd.quick_estimate.result import build_result
from shipcfd.run_case import resolve_case
from tests._wigley import write_wigley_stl

FN = 0.25


def _config(tmp_path: Path, preset: str = "fine-fs-coarse") -> Path:
    write_wigley_stl(tmp_path / "hull.stl")
    data = {
        "schema_version": 2,
        "mode": "prediction",
        "mesh": {"preset": preset},
        "solver": {"end_time": 60, "write_interval": 1, "n_cores": 4},
        "environment": {"rho_water": 1000, "nu_water": 1e-6},
        "cases": [{
            "case_id": "wigley",
            "stl_path": "hull.stl",
            "scale_factor": 0.04,
            "particulars": {"T": 0.25, "L_pp": 4},
            "fn_sweep": [FN],
            "orientation_check": False,
        }],
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _double_body(tmp_path: Path, **kw):
    cfg = load_batch_config(_config(tmp_path, **kw))
    spec, _e, _k = resolve_case(cfg, "wigley", FN, case_dir=tmp_path / "case")
    manifest = build_case(spec)
    domain, record, files = qc.make_double_body(
        spec.case_dir, manifest, mesh_preset=spec.mesh_preset)
    return spec, manifest, domain, record, files


# ---------------------- the case ----------------------------------------------------------

def test_the_double_body_is_the_free_surface_domain_cut_at_the_waterplane(tmp_path):
    spec, manifest, domain, record, files = _double_body(tmp_path)
    fs = manifest.domain
    assert domain.z_top == 0.0 and domain.z_bottom == fs.z_bottom
    assert (domain.x_inlet, domain.x_outlet, domain.y_side) == (fs.x_inlet, fs.x_outlet,
                                                               fs.y_side)
    assert (domain.nx, domain.ny, domain.h0) == (fs.nx, fs.ny, fs.h0)
    assert domain.nz == round(-fs.z_bottom / ((fs.z_top - fs.z_bottom) / fs.nz))
    block = (spec.case_dir / "system/blockMeshDict").read_text()
    assert "atmosphere" not in block
    assert "waterplane" in block and "symmetry;" in block


def test_the_refinement_is_the_tested_recipe(tmp_path):
    spec, manifest, domain, record, files = _double_body(tmp_path)
    L, B = manifest.L_pp_used, manifest.B_computed
    T = manifest.T_used or manifest.T_computed
    inner, outer = qc.near_hull_boxes(L, B, T)
    assert domain.fs_inner_box == inner and domain.fs_outer_box == outer
    assert inner.x_min == pytest.approx(-1.5 * L) and inner.x_max == pytest.approx(0.75 * L)
    assert outer.z_min == pytest.approx(-3.0 * T) and outer.y_min == pytest.approx(-2.0 * B)
    assert domain.wl_collar_box is None
    assert domain.hull_level_min == 5 and domain.boundary_layers == 8
    snappy = (spec.case_dir / "system/snappyHexMeshDict").read_text()
    assert "nSurfaceLayers 8;" in snappy
    assert "minRefinementCells 0;" in snappy
    assert record["recipe"]["min_refinement_cells"] == 0
    assert record["mesh"]["yplus_estimate"] < manifest.domain.yplus_estimate


def test_the_case_is_single_phase_with_the_tested_numerics(tmp_path):
    spec, manifest, domain, record, files = _double_body(tmp_path)
    case = spec.case_dir
    for rel in qc.TWO_PHASE_ONLY:
        assert not (case / rel).exists(), rel
    control = (case / "system/controlDict").read_text()
    assert "application     simpleFoam;" in control
    assert "endTime         4000;" in control and "writeInterval   1000;" in control
    assert f"rhoInf          {manifest.rho_water:g};" in control
    solution = (case / "system/fvSolution").read_text()
    assert "consistent      yes;" in solution
    for entry in ("U               0.9;", "k               0.7;", "omega           0.7;"):
        assert entry in solution
    assert "steadyState" in (case / "system/fvSchemes").read_text()
    assert f"uniform ({-manifest.U_inlet:.6g} 0 0)" in (case / "0.orig/U").read_text()
    # every listed file exists and every file of the case is listed (hull and features aside)
    listed = {p.relative_to(case).as_posix() for p in files}
    assert all((case / rel).is_file() for rel in listed)
    for name in ("0.orig/p", "0.orig/U", "system/controlDict", "constant/transportProperties"):
        assert name in listed


def test_the_rendered_dictionaries_are_frozen(tmp_path):
    """The tested recipe is frozen: a change to any dictionary of the double body, or to the
    free-surface case it is made from, changes these digests and needs a new recipe id."""
    spec, manifest, domain, record, files = _double_body(tmp_path)

    def text(name):
        data = (spec.case_dir / name).read_text()
        # The reference point of the forces comes from the hull's hydrostatics: it is the
        # free-surface case's own (checked below) and its last digits follow the numerical
        # libraries, so it is left out of the digest.
        return re.sub(r"(?m)^(\s*CofR\s+).*$", r"\1<reference point>;", data)

    digests = {name: hashlib.sha256(text(name).encode()).hexdigest()[:16] for name in FROZEN}
    assert digests == FROZEN, json.dumps(digests, indent=1)
    cofr = re.search(r"CofR\s+\(([^)]*)\)", (spec.case_dir / "system/controlDict").read_text())
    x, _y, z = (float(v) for v in cofr.group(1).split())
    assert [x, 0.0, z] == pytest.approx(record["forces_reference_point"])


# The dictionaries of the recipe that was compared with measurements.
FROZEN = {
    "system/blockMeshDict": "7b0ce9a8fdb5b1ab",
    "system/snappyHexMeshDict": "2847ffaf5622ca87",
    "system/controlDict": "6ffcfeef4f1ce041",   # with the CofR line masked
    "system/fvSchemes": "f87188b3dea7c1de",
    "system/fvSolution": "3117f3a0b280bf03",
    "0.orig/U": "14c170c4da1f89db",
    "0.orig/p": "6fce042a3e8a7afb",
    "0.orig/k": "b9628532c7f7b3d6",
    "0.orig/omega": "bf93ab4b840c8407",
    "0.orig/nut": "1ece32a9dfb66cb8",
    "constant/transportProperties": "6b218c8b0a1e51de",
}


@pytest.mark.parametrize("kw, message", [
    ({"preset": "coarse"}, "fine-fs-coarse"),
])
def test_other_settings_are_refused(tmp_path, kw, message):
    cfg = load_batch_config(_config(tmp_path, **kw))
    spec, _e, _k = resolve_case(cfg, "wigley", FN, case_dir=tmp_path / "case")
    manifest = build_case(spec)
    with pytest.raises(qc.QuickCaseError, match=message):
        qc.make_double_body(spec.case_dir, manifest, mesh_preset=spec.mesh_preset)


# ---------------------- the reading -------------------------------------------------------

@pytest.mark.parametrize("control", ["as written", "compressed", "without its solver", "absent"])
def test_the_time_domain_editors_refuse_the_case_and_change_nothing(tmp_path, capsys, control):
    """Both editors, on the command line and from Python."""
    from shipcfd import apply_solver_dicts, wave_damping

    _double_body(tmp_path)
    case = next(tmp_path.rglob("controlDict")).parents[1]
    path = case / "system" / "controlDict"
    if control == "compressed":
        path.with_name("controlDict.gz").write_bytes(gzip.compress(path.read_bytes()))
    if control in ("compressed", "absent"):
        path.unlink()
    if control == "without its solver":
        path.write_text(path.read_text().replace("simpleFoam;", ";"))
    before = {p: p.read_bytes() for p in case.rglob("*") if p.is_file()}
    assert wave_damping.main(["--case-dir", str(case), "--fn", "0.26", "--u-inlet", "1.5"]) == 1
    assert apply_solver_dicts.main(["--case-dir", str(case), "--end-time", "60"]) == 1
    if control == "as written":
        assert capsys.readouterr().err.count("simpleFoam") == 2
    with pytest.raises(wave_damping.WaveDampingError):
        wave_damping.write_wave_damping_dicts(case, 0.26, 1.5)
    with pytest.raises(apply_solver_dicts.ApplyError):
        apply_solver_dicts.apply_solver_dicts(case, 60.0)
    assert {p: p.read_bytes() for p in case.rglob("*") if p.is_file()} == before


def _forces(n: int, total: float = -10.0, *, drift_pressure: float = 0.0, start: int = 1,
            noise: float = 0.0, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    it = np.arange(start, start + n, dtype=float)
    f = np.zeros((n, 10))
    f[:, 0] = it
    pressure = 0.3 * total + drift_pressure * (it / n) + noise * rng.standard_normal(n)
    shear = 0.7 * total + noise * rng.standard_normal(n)
    f[:, 4], f[:, 7] = pressure, shear
    f[:, 1] = pressure + shear
    return f


def test_a_settled_complete_history_gives_c_v_and_its_parts():
    f = _forces(4000, noise=1e-4)
    U, S, rho, Re = 2.0, 3.0, 1000.0, 8e6
    r = qr.read_forces(f, U=U, S=S, rho=rho, Re=Re)
    q = 0.5 * rho * S * U * U
    assert r["C_V"] == pytest.approx(2 * 10.0 / q, rel=1e-4)
    assert r["C_shear"] == pytest.approx(0.7 * r["C_V"], rel=1e-3)
    assert r["C_viscous_pressure"] == pytest.approx(0.3 * r["C_V"], rel=1e-3)
    assert r["C_F_ITTC57"] == pytest.approx(_ittc57(Re))
    assert r["one_plus_k"] == pytest.approx(r["C_V"] / r["C_F_ITTC57"])
    assert r["usable_for_estimate"] and r["eligible"]
    assert r["averaging"]["first_iteration"] == 3001 and r["averaging"]["last_iteration"] == 4000
    assert r["settlement"]["settled_at_samples"] == 2000
    assert r["settlement"]["settled_at_iteration"] == 2000.0


def test_a_drifting_part_does_not_settle_although_the_total_does():
    f = _forces(4000)
    # the pressure part moves by 1 % of the total per window, the shear compensates
    drift = 0.4 * (f[:, 0] / 4000)
    f[:, 4] += drift
    f[:, 7] -= drift
    r = qr.read_forces(f, U=2.0, S=3.0, rho=1000.0, Re=8e6)
    assert r["settlement"]["settled_at_total_iteration"] == 2000.0
    assert r["settlement"]["settled_at_end"] is False
    assert not r["usable_for_estimate"]


@pytest.mark.parametrize("n, start, word", [(3000, 1, "ends at iteration 3000"),
                                            (4500, 1, "past the declared")])
def test_an_incomplete_or_overrun_history_is_not_eligible(n, start, word):
    r = qr.read_forces(_forces(n, start=start), U=2.0, S=3.0, rho=1000.0, Re=8e6)
    assert not r["eligible"] and word in r["completeness"]["note"]


def test_a_history_without_its_first_iterations_names_no_first_settlement():
    """A constant drag over iterations 2001 to 4000: the end is complete and settled, but no
    iteration of a first settlement can be named."""
    r = qr.read_forces(_forces(2000, start=2001), U=2.0, S=3.0, rho=1000.0, Re=8e6)
    s = r["settlement"]
    assert s["settled_at_end"] is True and r["usable_for_estimate"]
    assert s["settled_at_iteration"] is None and s["settled_at_samples"] == 2000
    assert "unknown" in s["first_settlement"]


def test_a_thrust_is_not_eligible():
    r = qr.read_forces(_forces(4000, total=10.0), U=2.0, S=3.0, rho=1000.0, Re=8e6)
    assert r["C_V"] < 0 and not r["is_a_drag"] and not r["eligible"]


# ---------------------- the hull form and the empirical terms ----------------------------

def _half_wigley(tmp_path: Path, L=4.0, B=0.4, T=0.25) -> trimesh.Trimesh:
    """The prepared half hull of the case frame: midship at x = 0, bow at +x, y <= 0, still
    waterplane at z = 0."""
    write_wigley_stl(tmp_path / "w.stl", L=L, B=B, T=T, D=1.6 * T)
    m = trimesh.load(tmp_path / "w.stl", force="mesh")
    v = m.vertices.copy()
    v[:, 0] = L / 2 - v[:, 0]
    v[:, 2] -= T
    m = trimesh.Trimesh(v, m.faces, process=True)
    return trimesh.intersections.slice_mesh_plane(m, [0, -1, 0], [0, 0, 0], cap=False)


def test_the_hull_form_of_a_wigley_hull_is_exact(tmp_path):
    L, B, T = 4.0, 0.4, 0.25
    form = hull_form(_half_wigley(tmp_path, L, B, T), L, T)
    assert form["L_WL"] == pytest.approx(L, rel=1e-3)
    assert form["B_WL"] == pytest.approx(B, rel=1e-3)
    assert form["volume"] / (L * B * T) == pytest.approx(4 / 9, rel=5e-3)
    assert form["C_M"] == pytest.approx(2 / 3, rel=5e-3)
    assert form["C_WP"] == pytest.approx(2 / 3, rel=5e-3)
    assert form["LCB_pct_fwd_mid_WL"] == pytest.approx(0.0, abs=0.05)
    assert form["A_T"] == 0.0
    assert bulb_rule(form, L)["present"] is False


def test_a_high_bulb_is_capped_at_holtrops_limit():
    form = {"x_submerged_forward_end": 1.03, "x_forward_perpendicular": 1.0, "A_BT": 0.02,
            "h_B": 0.7, "T": 1.0}
    rule = bulb_rule(form, 1.0)
    assert rule["present"] and rule["h_B_capped"] and rule["h_B"] == pytest.approx(0.6)
    assert bulb_rule(dict(form, h_B=0.5), 1.0)["h_B_capped"] is False
    assert bulb_rule(dict(form, x_submerged_forward_end=1.004), 1.0)["present"] is False


def _reading(c_v=3.4e-3, complete=True, settled=True):
    return {"completeness": {"complete": complete, "final_two_windows_contiguous": complete,
                             "note": None if complete else "the history ends early"},
            "settlement": {"settled_at_end": settled}, "is_a_drag": True,
            "C_V": c_v, "C_shear": 0.97 * c_v, "C_viscous_pressure": 0.03 * c_v,
            "C_F_ITTC57": c_v / 1.05, "one_plus_k": 1.05, "R_V_N": 1.0}


def _save_half(tmp_path, mesh) -> Path:
    path = tmp_path / "half.stl"
    mesh.export(path)
    return path


def test_the_estimate_adds_the_empirical_terms(tmp_path):
    hull = _save_half(tmp_path, _half_wigley(tmp_path))
    U = 0.25 * math.sqrt(9.81 * 4.0)
    out = estimate(_reading(), hull, Fn=0.25, U=U, rho=1000.0, nu=1e-6, S=2.38, L_pp=4.0,
                   T=0.25, measured=4.2e-3)
    e = out["empirical"]
    assert out["status"] == "estimate"
    assert out["total"]["C_T"] == pytest.approx(3.4e-3 + e["C_W"] + e["C_B"] + e["C_TR"])
    assert e["C_W"] > 0 and e["C_B"] == 0 and e["C_TR"] == 0
    assert out["comparison"]["difference"] == pytest.approx(out["total"]["C_T"] / 4.2e-3 - 1)


@pytest.mark.parametrize("kw, code", [({"complete": False}, "force_history_incomplete"),
                                      ({"settled": False}, "force_not_settled")])
def test_an_unsettled_or_incomplete_solve_states_no_estimate(tmp_path, kw, code):
    hull = _save_half(tmp_path, _half_wigley(tmp_path))
    out = estimate(_reading(**kw), hull, Fn=0.25, U=1.5, rho=1000.0, nu=1e-6, S=2.38,
                   L_pp=4.0, T=0.25, measured=4.2e-3)
    assert out["total"] is None and out["status"] == "no_estimate"
    assert code in [c["code"] for c in out["conditions"]]
    assert out["comparison"]["difference"] is None


def test_a_box_is_refused_by_the_empirical_method(tmp_path):
    box = trimesh.creation.box(extents=[4.0, 0.4, 0.5])
    box.apply_translation([0, -0.2, 0.0])
    hull = _save_half(tmp_path, box)
    out = estimate(_reading(), hull, Fn=0.2, U=1.25, rho=1000.0, nu=1e-6, S=2.8, L_pp=4.0,
                   T=0.25)
    codes = [c["code"] for c in out["conditions"]]
    assert "empirical_method_refused" in codes and "immersed_transom" in codes
    assert out["total"] is None and out["empirical"] is None
    # No term is said to be included where the method gives none.
    text = out["conditions"][codes.index("immersed_transom")]["text"]
    assert "is not available for this hull form." in text and "is included" not in text


@pytest.mark.parametrize("fn, code", [(0.09, "speed_below_compared"),
                                      (0.28, "speed_above_judged")])
def test_speeds_outside_the_comparisons_are_marked(tmp_path, fn, code):
    hull = _save_half(tmp_path, _half_wigley(tmp_path))
    U = fn * math.sqrt(9.81 * 4.0)
    out = estimate(_reading(), hull, Fn=fn, U=U, rho=1000.0, nu=1e-6, S=2.38, L_pp=4.0,
                   T=0.25)
    assert code in [c["code"] for c in out["conditions"]]
    assert out["total"] is not None


@pytest.mark.parametrize("fn, speed_code, guidance", [
    (0.10749, "speed_below_compared", "below"),
    (0.1075, None, None),
    (0.2600002, None, None),
    (0.26005, None, None),
    (0.2605, "speed_above_judged", "accuracy"),
    (0.31649, "speed_above_judged", "accuracy"),
    (0.3165, "speed_above_judged", "exceeds"),
])
def test_quick_speed_advice_uses_the_published_precision(tmp_path, fn, speed_code, guidance):
    from shipcfd.gui.numerical_guidance import _quick_speed_warning

    hull = _save_half(tmp_path, _half_wigley(tmp_path))
    speed = fn * math.sqrt(9.81 * 4.0)
    result = estimate(_reading(), hull, Fn=fn, U=speed, rho=1000.0, nu=1e-6, S=2.38,
                      L_pp=4.0, T=0.25)
    codes = [c["code"] for c in result["conditions"] if c["code"].startswith("speed_")]
    assert codes == ([speed_code] if speed_code else [])
    warning = _quick_speed_warning(fn)
    if guidance:
        assert guidance in warning
    else:
        assert warning is None
    assert result["total"]["R_T_N"] == pytest.approx(
        0.5 * 1000.0 * speed ** 2 * 2.38 * result["total"]["C_T"], rel=1e-12)


def _wall(tmp_path, **kw):
    hull = _save_half(tmp_path, _half_wigley(tmp_path))
    out = estimate(_reading(), hull, Fn=0.2, U=1.25, rho=1000.0, nu=1e-6, S=2.38, L_pp=4.0,
                   T=0.25, **kw)
    return [c for c in out["conditions"] if c["code"].startswith("wall_")], out["wall"]


def _surface(mean, below, above):
    return {"y_plus": {"area_mean": mean, "min": 1.0, "max": 400.0,
                       "area_share_below_band": below, "area_share_above_band": above,
                       "band": [30.0, 300.0]}, "consistent": True}


def test_a_face_mean_below_the_band_is_stated_as_a_face_mean(tmp_path):
    found, wall = _wall(tmp_path, yplus={"face_mean": 14.0, "min": 1.0, "max": 300.0,
                                         "iteration": 4000.0, "band": [30.0, 300.0]})
    assert [c["code"] for c in found] == ["wall_yplus_outside_band"]
    text = found[0]["text"]
    assert "face mean" in text and "area mean" not in text and "is not known" in text
    assert wall["basis"].startswith("face mean")


def test_a_mean_inside_the_band_with_much_area_outside_it_is_stated(tmp_path):
    found, _ = _wall(tmp_path, surface=_surface(60.0, 0.30, 0.05))
    assert [c["code"] for c in found] == ["wall_yplus_outside_band"]
    assert "30% of the area below 30 and 5% above 300" in found[0]["text"]
    found, _ = _wall(tmp_path, surface=_surface(60.0, 0.05, 0.02))
    assert found == []


def test_values_outside_the_band_are_stated_where_the_area_shares_are_not_known(tmp_path):
    """A mean inside the band does not hide a range that reaches far outside it."""
    found, _ = _wall(tmp_path, yplus={"face_mean": 33.0, "min": 2.48, "max": 686.0, "band": [30.0, 300.0]})
    assert [c["code"] for c in found] == ["wall_yplus_outside_band"]
    assert ": 33; range 2.48 to 686; the share of the area outside the band is not known). The shear part is less certain there." in found[0]["text"]
    found, _ = _wall(tmp_path, yplus={"face_mean": 60.0, "min": 31.0, "max": 290.0, "band": [30.0, 300.0]})
    assert found == []


def test_an_immersed_transom_names_the_overlap_or_that_its_term_is_zero():
    from shipcfd.quick_estimate.estimate import transom_condition

    text = transom_condition(0.0123, 2e-5)["text"]
    assert "is included. It may overlap with the pressure part of the calculated viscous resistance." in text and "0.0123 m²" in text
    text = transom_condition(0.0123, 0.0)["text"]
    assert "is zero at this speed." in text and "overlap" not in text and "had an immersed transom." in text


def test_a_small_share_outside_the_band_is_not_rounded_away(tmp_path):
    """A share of 0.06 % is written as such, not as 0 %."""
    found, _ = _wall(tmp_path, surface=_surface(33.0, 0.251, 0.0005913))
    assert "area mean over the hull faces: 33; 25.1% of the area below 30 and 0.0591% above 300" in found[0]["text"]
    found, _ = _wall(tmp_path, surface=_surface(10.0, 0.99997, 0.0))
    assert "over 99.9% of the area below 30 and 0% above 300" in found[0]["text"]


def test_missing_wall_evidence_is_stated(tmp_path):
    found, wall = _wall(tmp_path)
    assert [c["code"] for c in found] == ["wall_yplus_unavailable"]
    assert wall["source"] == "not available"



# ---------------------- the result and its report ----------------------------------------

def test_the_result_of_a_case_folder_and_its_report(tmp_path):
    case = tmp_path / "case"
    hull_path = case / "constant/triSurface/hull.stl"
    hull_path.parent.mkdir(parents=True)
    _half_wigley(tmp_path).export(hull_path)
    f = _forces(4000, noise=1e-4)
    folder = case / "postProcessing/forces/0"
    folder.mkdir(parents=True)
    folder.joinpath("force.dat").write_text(
        "# Forces\n# CofR : (0 0 0)\n#\n# Time total_x total_y total_z pressure_x pressure_y "
        "pressure_z viscous_x viscous_y viscous_z\n"
        + "".join(f"{r[0]:g} ({float(r[1])!r} 0 0) ({float(r[4])!r} 0 0) ({float(r[7])!r} 0 0)\n" for r in f))
    U = 0.25 * math.sqrt(9.81 * 4.0)
    identity = {"case_id": "wigley", "Fn": 0.25, "U": U, "L_pp": 4.0, "length_basis": "L_pp",
                "B": 0.4, "T": 0.25, "S": 2.38, "S_source": "computed", "rho_water": 1000.0,
                "nu_water": 1e-6, "Re": U * 4.0 / 1e-6, "mesh_preset": "fine-fs-coarse"}
    result = build_result(case, identity, declared_iterations=4000, measured=4.2e-3)
    assert result["status"] == "estimate"
    for key in ("C_V", "C_shear", "C_viscous_pressure", "C_F_ITTC57", "one_plus_k"):
        assert isinstance(result["viscous"][key], float)
    for key in ("C_W", "C_B", "C_TR", "entrance_half_angle_deg", "Fn_WL"):
        assert isinstance(result["empirical"][key], float)
    assert result["solve"]["averaging"]["iterations"] == 1000
    json.dumps(result, allow_nan=False)
    with pytest.raises(ValueError, match="not the one recorded"):
        build_result(case, identity, declared_iterations=4000, hull_sha256="0" * 64)
    page = render_html(result, qr.force_history(case))
    assert "Quick estimate" in page and "<script" not in page
    assert f"{1e3 * result['total']['C_T']:.4f}" in page
    # A hull with a bulb: its rows hold numbers and no markup shown as text.
    bulb = {"present": True, "A_BT": 0.02767, "h_B": 0.1641, "h_B_capped": True}
    page = render_html({**result, "bulb": bulb}, qr.force_history(case))
    assert "&lt;" not in page
    assert "A<sub>BT</sub></th><td class='num'>0.02767 m²</td>" in page
    assert "h<sub>B</sub></th><td class='num'>0.1641 m (capped)</td>" in page


def test_a_settled_force_is_drawn_as_a_level_line(monkeypatch):
    """The axis does not follow the last digits of a settled force."""
    from shipcfd.quick_estimate import report

    drawn = []
    monkeypatch.setattr(report, "_png_data_uri", lambda fig: drawn.append(fig) or "")
    result = {"identity": {"rho_water": 1000.0, "S": 2.0, "U": 1.0},
              "solve": {"averaging": {"first_iteration": 3001, "last_iteration": 4000}}}
    settled = _forces(4000, noise=1e-7)
    report._fig_history(settled, result)
    axis = drawn[0].axes[0]
    low, high = axis.get_ylim()
    middle = (low + high) / 2
    assert 0.009 < (high - low) / middle < 0.011
    assert axis.yaxis.get_major_formatter().get_useOffset() is False
    # A force that still moves keeps the axis that shows it.
    report._fig_history(_forces(4000, noise=2e-2), result)
    low, high = drawn[1].axes[0].get_ylim()
    assert (high - low) / ((low + high) / 2) > 0.02
