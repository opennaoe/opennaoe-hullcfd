# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Private display copy selection and refusal, using structural field fixtures."""

import hashlib
import threading
from types import SimpleNamespace

import pytest

from shipcfd.gui import field_surfaces
from shipcfd.gui.field_surfaces import candidates, prepare
from shipcfd.solve_resume import inspect_checkpoint
from tests import test_stop_recovery as stopped_fixtures
from tests._foam_fields import saved_field_text


@pytest.fixture
def saved():
    fixture = stopped_fixtures.StoppedWriteTests()
    fixture.setUp()
    yield fixture
    fixture.tearDown()


def case_with_pressure(saved, cores):
    case, parents = saved.case(cores)
    for parent in parents:
        for name in ("0.2", "0.25"):
            (parent / name / "p").write_text(saved_field_text("p", name))
    return case, parents


def hashes(case):
    return {p.relative_to(case).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in case.rglob("*") if p.is_file()}


@pytest.mark.parametrize("cores", [1, 2])
def test_only_complete_selected_time_and_mesh_are_copied_and_inputs_unchanged(saved, tmp_path, cores):
    case, _ = case_with_pressure(saved, cores)
    before = hashes(case)
    assert candidates(case, cores) == ["0.2", "0.25"]
    result = prepare(case, tmp_path, cores, "0.2")
    target = result["case"]
    assert result["checkpoint"]["time"] == .2
    assert all(p.name != "0.25" and p.name != "0.256" for p in target.rglob("*"))
    for name, digest in hashes(target).items():
        if not name.startswith("system/"):
            assert before[name] == digest
    control = (target / "system/controlDict").read_text()
    assert "application postProcess;" in control and "type surfaces;" in control
    assert "interFoam" not in control and "forces" not in control
    assert not list(target.rglob("rAU")) and not list(target.rglob("uniform"))
    assert hashes(case) == before


def test_invalid_selected_time_never_silently_displays_an_earlier_save(saved, tmp_path):
    case, parents = case_with_pressure(saved, 2)
    (parents[1] / "0.25/U").write_text("interrupted")
    assert inspect_checkpoint(case, 2)["time"] == .2
    with pytest.raises(ValueError, match="incomplete or unsupported"):
        prepare(case, tmp_path, 2, "0.25")
    assert not (tmp_path / "field-case").exists()


def test_passive_native_boundary_only_and_original_control_is_never_executed(saved, tmp_path):
    case, parents = case_with_pressure(saved, 1)
    (case / "system/controlDict").write_text("functions { malicious { type coded; code #{ forbidden #}; } }")
    field = parents[0] / "0.25/U"
    field.write_text(field.read_text().replace("zeroGradient", "unreviewedUserBoundary"))
    assert inspect_checkpoint(case, 1)["time"] == .25
    before = hashes(case)
    with pytest.raises(ValueError, match="boundary condition is unsupported"):
        prepare(case, tmp_path, 1, "0.25")
    assert hashes(case) == before and not (tmp_path / "field-case").exists()


def test_missing_rank_time_is_not_offered(saved):
    case, parents = case_with_pressure(saved, 2)
    (parents[1] / "0.25/U").unlink()
    assert candidates(case, 2) == ["0.2"]


def test_disk_budget_and_cancellation_refuse_before_copy(saved, tmp_path, monkeypatch):
    case, _ = case_with_pressure(saved, 1)
    monkeypatch.setattr(field_surfaces.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    with pytest.raises(ValueError, match="disk space"):
        prepare(case, tmp_path, 1, "0.25")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ValueError, match="cancelled"):
        prepare(case, tmp_path, 1, "0.25", cancel=cancel)
    assert not (tmp_path / "field-case").exists()


def test_linked_source_is_not_imported(saved, tmp_path):
    case, parents = case_with_pressure(saved, 1)
    field = parents[0] / "0.25/p"
    field.unlink()
    field.symlink_to(parents[0] / "0.2/p")
    with pytest.raises(ValueError):
        prepare(case, tmp_path, 1, "0.25")


def test_active_private_generation_refuses_without_headroom_before_launch(tmp_path, monkeypatch):
    from shipcfd.gui.viewer import ViewerManager

    viewer = ViewerManager(SimpleNamespace(path=tmp_path), SimpleNamespace(), SimpleNamespace())
    monkeypatch.setattr("shipcfd.gui.viewer._mesh_boundaries", lambda _: ([], {"processor_count": 0}))
    monkeypatch.setattr(field_surfaces, "fingerprint", lambda *args: [{"size": 1024}])
    monkeypatch.setattr("shipcfd.native_worker.memory_snapshot", lambda: {"memory_available_bytes": 1024})
    request = {"run_id": "a" * 32, "input_sha256": "b" * 64, "attempt": "c" * 32,
               "time": "0.25", "patch": "hullSurface"}
    with pytest.raises(ValueError, match="insufficient free memory"):
        viewer._derived_surface(request, {"live_snapshot": True}, tmp_path, "d" * 32)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("cores", [1, 2])
def test_centreplane_uses_the_saved_symmetry_boundary_in_private_copy(saved, tmp_path, cores):
    case, _ = case_with_pressure(saved, cores)
    before = hashes(case)
    result = prepare(case, tmp_path, cores, "0.2", centreplane=True)
    control = (result["case"] / "system/controlDict").read_text()
    assert "centreplane {type patch; patches (midPlane); interpolate false;}" in control
    assert "hullSurface" in control and "interface" in control
    assert "interFoam" not in control
    assert hashes(case) == before


@pytest.mark.parametrize("anchor", ["missing hull entry", "type"])
def test_centreplane_refuses_a_missing_or_ambiguous_insertion_anchor(saved, tmp_path, monkeypatch, anchor):
    case, _ = case_with_pressure(saved, 1)
    before = hashes(case)
    monkeypatch.setattr("shipcfd.gui.field_surfaces.HULL_SURFACE_ANCHOR", anchor)
    with pytest.raises(ValueError, match="no unique hull anchor"):
        prepare(case, tmp_path, 1, "0.2", centreplane=True)
    assert not (tmp_path / "field-case/system/controlDict").exists()
    assert hashes(case) == before
