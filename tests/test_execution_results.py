# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Independent force arithmetic and preserved execution provenance."""

from __future__ import annotations

import hashlib
import io
import json
import math
import shutil
import uuid
import zipfile

import numpy as np
import pytest
import trimesh
import yaml

from shipcfd.execution_results import (
    analyse_execution,
    capture_execution,
    display_indices,
    load_analysis,
    load_execution,
    main,
    reproduction_bundle,
    verify_bundle,
)
from shipcfd.local_jobs import LocalJobs, StageResult
from shipcfd.run_record import RunRecordError, load_run_record, prepare_run
from tests._synth_post import write_force_dat

pytest_plugins = ("tests.test_run_record",)


@pytest.fixture
def executed(config_path, tmp_path):
    return execute_run(config_path, tmp_path)


def execute_run(config_path, tmp_path, edit_record=None, fn=2 / math.sqrt(9.81 * 2)):
    """A prepared and executed synthetic run; ``edit_record`` changes its input.json first (as an earlier version
    would have written it). The default speed, 2 m/s on the 2 m barge, is Fn 0.4515, above the compared range."""
    config = yaml.safe_load(config_path.read_text())
    # Rectangular barge: L=2, B=1, T=.5 => wetted S=LB+2LT+2BT=5 m².
    mesh = trimesh.creation.box(extents=(2, 1, 1))
    mesh.apply_translation((1, 0, 0.5))
    mesh.export(config_path.parent / "hull.stl")
    config["cases"][0]["scale_factor"] = 1.0
    config["cases"][0]["fn_sweep"] = [fn]
    config["cases"][0]["particulars"] = {"T": 0.5, "L_pp": 2, "S": 5.0}
    config_path.write_text(yaml.safe_dump(config))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    if edit_record is not None:
        from tests.test_run_record import rewrite

        rewrite(path, edit_record)

    def runner(context, cancel):
        (context.case_dir / "log.fixture").write_text("SYNTHETIC TEST\nEnd\n")
        if context.phase == "solve":
            write_force_dat(
                context.case_dir, np.linspace(0.01, 10, 1001), np.full(1001, -50.0)
            )
        return StageResult(0, True, mesh_checks_passed=True, normal_end_reached=True)

    with LocalJobs(
        tmp_path, runner, runner_identity="synthetic/force-arithmetic"
    ) as queue:
        queued = queue.submit(
            path,
            expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            key="execute",
            until="solve",
        )
        queue.run_next()
        state = queue.run_next()
        assert state["job_id"] == queued["job_id"] and state["outcome"] == "completed"
    return path, tmp_path, state


def test_captured_analysis_uses_execution_case_and_independent_full_body_arithmetic(
    executed,
):
    path, project, state = executed
    root = capture_execution(project, state)
    assert capture_execution(project, state) == root
    # Put conflicting data in the original preparation; it must never be read.
    record = load_run_record(path)
    write_force_dat(
        record.case_dir, np.linspace(0.01, 10, 1001), np.full(1001, -9999.0)
    )
    analysis = analyse_execution(path, root.name)
    summary = json.loads((analysis / "summary.json").read_text())
    assert summary["post"]["R_T"] == pytest.approx(100.0)
    assert summary["post"]["C_T"] == pytest.approx(0.01)
    assert summary["post"]["C_P"] == pytest.approx(0.006)
    assert summary["post"]["C_V"] == pytest.approx(0.004)
    assert summary["post"]["C_W"] is None
    html = (analysis / "report.html").read_text()
    assert (
        "Recorded execution" in html and "solver completion is not recorded" not in html
    )
    assert "numerical validation" in html
    assert "execution_outcome" in (analysis / "results.csv").read_text()


def test_changing_working_outputs_after_capture_does_not_rewrite_history(executed):
    path, project, state = executed
    root = capture_execution(project, state)
    source = project / state["active_attempt"] / "case/postProcessing"
    shutil.rmtree(source)
    assert (
        json.loads((analyse_execution(path, root.name) / "summary.json").read_text())[
            "post"
        ]["R_T"]
        == 100.0
    )


def test_averaging_creates_separate_idempotent_analysis_and_checks_conflicts(executed):
    path, project, state = executed
    root = capture_execution(project, state)
    key = uuid.uuid4().hex
    first = analyse_execution(path, root.name, request_id=key)
    assert analyse_execution(path, root.name, request_id=key) == first
    second = analyse_execution(path, root.name, t_start=6.0)
    assert first != second and first.is_dir()
    assert (
        json.loads((second / "summary.json").read_text())["post"][
            "averaging_window_start"
        ]
        >= 6
    )
    with pytest.raises(RunRecordError, match="different inputs"):
        analyse_execution(path, root.name, t_start=6, request_id=key)


def test_changed_preserved_history_blocks_analysis_and_export(executed):
    path, project, state = executed
    root = capture_execution(project, state)
    source = next((root / "outputs/postProcessing").rglob("force.dat"))
    source.write_text(source.read_text() + "# edited\n")
    with pytest.raises(RunRecordError, match="changed"):
        analyse_execution(path, root.name)
    with pytest.raises(RunRecordError, match="changed"):
        reproduction_bundle(path, root.name)


def test_finished_does_not_override_missing_termination_evidence(executed):
    _, project, state = executed
    state["result"]["processes_stopped"] = False
    with pytest.raises(RunRecordError, match="confirmed terminal"):
        capture_execution(project, state)


def test_cancelled_history_requires_explicit_diagnostic_analysis(executed):
    path, project, state = executed
    state["outcome"] = "cancelled"
    root = capture_execution(project, state)
    with pytest.raises(RunRecordError, match="diagnostic"):
        analyse_execution(path, root.name)
    out = analyse_execution(path, root.name, diagnostic=True)
    assert (
        "Diagnostic analysis of an incomplete/failed"
        in (out / "report.html").read_text()
    )
    assert json.loads((out / "summary.json").read_text())["diagnostic"] is True


def test_reproduction_bundle_contains_exact_frozen_inputs_raw_data_and_selected_analysis(
    executed,
):
    path, project, state = executed
    root = capture_execution(project, state)
    analysis = analyse_execution(path, root.name)
    archive_bytes = reproduction_bundle(path, root.name, analysis.name)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        names = set(archive.namelist())
        assert "input.json" in names and "inputs/config.yaml" in names
        assert f"analyses/{analysis.name}/report.html" in names
        manifest = json.loads(archive.read("bundle-manifest.json"))
        for file in manifest["files"]:
            assert (
                hashlib.sha256(archive.read(file["path"])).hexdigest() == file["sha256"]
            )
        assert not any(
            name.startswith("/") or ".." in name.split("/") for name in names
        )


def test_added_unlisted_preserved_output_is_rejected(executed):
    path, project, state = executed
    root = capture_execution(project, state)
    (root / "outputs/log.added").write_text("extra")
    with pytest.raises(RunRecordError, match="set changed"):
        load_execution(path, root.name)


def test_analysis_artifact_tampering_is_rejected(executed):
    path, project, state = executed
    root = capture_execution(project, state)
    analysis = analyse_execution(path, root.name)
    (analysis / "results.csv").write_text("changed")
    with pytest.raises(RunRecordError, match="changed"):
        load_analysis(path, analysis.name)


def test_decimation_keeps_peaks_and_does_not_change_full_data_analysis():
    values = np.zeros(10000)
    values[4321], values[6749] = 123, -456
    indices = display_indices(values, 1200)
    assert len(indices) <= 1200
    assert {0, 4321, 6749, 9999}.issubset(set(indices))


def test_display_keeps_component_extrema_when_total_force_is_constant():
    values = np.zeros((10000, 3))
    values[4311, 1], values[4311, 2] = 10, -10
    values[6781, 1], values[6781, 2] = -20, 20
    indices = display_indices(values, 1200)
    assert len(indices) <= 1200
    assert {0, 4311, 6781, 9999}.issubset(set(indices))


def test_extracted_bundle_verifies_restores_timestamps_and_reanalyses(
    executed, tmp_path
):
    path, project, state = executed
    root = capture_execution(project, state)
    first = analyse_execution(path, root.name)
    destination = tmp_path / "extracted bundle"
    with zipfile.ZipFile(
        io.BytesIO(reproduction_bundle(path, root.name, first.name))
    ) as archive:
        archive.extractall(destination)
    verify_bundle(destination)
    with pytest.raises(RunRecordError, match="timestamps changed"):
        analyse_execution(destination / "input.json", root.name)
    assert main(["verify-bundle", str(destination), "--restore-timestamps"]) == 0
    assert (
        main(["analyse", str(destination / "input.json"), root.name, "--start", "6"])
        == 0
    )
    assert len(list((destination / "analyses").glob("*/analysis.json"))) == 2
    assert main(["replay-bundle", str(destination), str(tmp_path / "fresh runs")]) == 0
    fresh = next((tmp_path / "fresh runs").glob("*/input.json"))
    assert fresh.parent.name != path.parent.name
    assert load_run_record(fresh).manifest.U_inlet == pytest.approx(2)


def test_bundle_hashes_are_checked_before_any_timestamp_changes(executed, tmp_path):
    path, project, state = executed
    root = capture_execution(project, state)
    destination = tmp_path / "corrupted bundle"
    with zipfile.ZipFile(io.BytesIO(reproduction_bundle(path, root.name))) as archive:
        archive.extractall(destination)
    config = destination / "inputs/config.yaml"
    original_mtime = config.stat().st_mtime_ns
    (destination / "inputs/original.yaml").write_text("changed")
    with pytest.raises(RunRecordError, match="changed"):
        verify_bundle(destination, restore_timestamps=True)
    assert config.stat().st_mtime_ns == original_mtime


def test_relocated_project_retains_exact_results(executed, tmp_path):
    path, project, state = executed
    root = capture_execution(project, state)
    destination = tmp_path / "relocated"
    shutil.copytree(path.parent, destination, copy_function=shutil.copy2)
    result = analyse_execution(destination / "input.json", root.name)
    assert json.loads((result / "summary.json").read_text())["post"][
        "C_T"
    ] == pytest.approx(0.01)


def test_capture_detects_an_added_output_during_copy(executed, monkeypatch):
    import shipcfd.execution_results as results

    path, project, state = executed
    copy = results._copy

    def alter(source, target):
        copy(source, target)
        if source.name == "force.dat":
            (project / state["active_attempt"] / "case/log.new").write_text("new")

    monkeypatch.setattr(results, "_copy", alter)
    with pytest.raises(RunRecordError, match="changed during capture"):
        capture_execution(project, state)
    assert not list((path.parent / "executions").glob("*/execution.json"))


def test_capture_rejects_changed_retry_input_snapshot(executed):
    _, project, state = executed
    mesh = project / state["accepted_mesh"]["case"]
    (mesh.parent / "inputs/system/snappyHexMeshDict").write_text("changed")
    with pytest.raises(RunRecordError, match="snapshot changed"):
        capture_execution(project, state)


def test_timestamp_changes_are_detected_before_reanalysis(executed):
    import os

    path, project, state = executed
    root = capture_execution(project, state)
    source = next((root / "outputs/postProcessing").rglob("force.dat"))
    os.utime(
        source,
        ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns + 10_000_000_000),
    )
    with pytest.raises(RunRecordError, match="timestamps changed"):
        analyse_execution(path, root.name)
