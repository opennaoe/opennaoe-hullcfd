# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The Quick estimate solve through the service that the page polls."""

from __future__ import annotations

import json
import threading
import time
import uuid

import pytest

from shipcfd import methods
from shipcfd.cluster import ClusterManager
from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.numerical_guidance import numerical_guidance, preparation_notes
from shipcfd.gui.storage import WorkspaceStorage
from shipcfd.gui.workspace import Conflict, InputError
from shipcfd.local_jobs import StageResult
from shipcfd.native_worker import mesh_inventory
from shipcfd.quick_estimate.reading import MESH_FILES
from shipcfd.run_record import RunRecordError, load_run_record
from tests.test_local_gui import request
from tests.test_quick_estimate_app import _write_double_body_outputs

pytest_plugins = ("tests.test_local_gui",)


class SyntheticQuick:
    """Preserve the worker's file layout. Make no solver call or physical claim."""

    identity = "synthetic/quick-service"
    info = {"preflight_passed": True, "detail": "Synthetic service check"}

    def __init__(self):
        self.info = {**self.info, "quick_estimate": {"available": True}}
        self.started = threading.Event()
        self.finish = threading.Event()
        self.calls = []

    def __call__(self, context, cancel):
        self.calls.append(context.phase)
        case, attempt = context.case_dir, context.attempt_dir
        if context.phase == "mesh":
            mesh = case / "processor0/constant/polyMesh"
            mesh.mkdir(parents=True)
            for name in MESH_FILES:
                (mesh / name).write_text(name)
            (mesh / "sets").mkdir()
            (mesh / "sets" / "faces").write_text("auxiliary set")
            (case / "log.checkMesh").write_text("Synthetic mesh\nEnd\n")
        else:
            (attempt / "native-mesh.json").write_text(json.dumps({
                "schema": "shipcfd.initialized-mesh/1", "files": mesh_inventory(case),
            }))
            (case / "log.simpleFoam").write_text(
                "Time = 1999\nExecutionTime = 31 s  ClockTime = 63 s\n"
                "Time = 2000\nExecutionTime = 32 s  ClockTime = 64 s\n"
            )
            (attempt / "native-progress.json").write_text(json.dumps({
                "commands": [{"log": "log.simpleFoam"}],
            }))
            self.started.set()
            deadline = time.monotonic() + 60
            while not self.finish.wait(0.05):
                if cancel.is_set():
                    return StageResult(0, True, normal_end_reached=False,
                                       detail="stop requested; checkpoint not verified",
                                       save_on_stop={"status": "solver_ended", "final_time_name": "2000",
                                                     "controls_restored": True})
                if time.monotonic() >= deadline:
                    raise RuntimeError("Test did not release the synthetic solver")
            _write_double_body_outputs(case)
        return StageResult(0, True, mesh_checks_passed=True, normal_end_reached=True)


def test_quick_speed_guidance_after_reopening(workspace, form):
    checks = {
        0.095: "below",
        0.108: None,
        0.260: None,
        0.262: "assessed",
        0.282: "assessed",
        0.289: "assessed",
        0.316: "assessed",
        0.320: "highest",
    }
    form.update(method=methods.QUICK_ESTIMATE, fn_sweep=list(checks), mesh_preset="fine-fs-coarse")
    runs = workspace.prepare(request(form))["runs"]
    assert [row["Fn"] for row in runs] == list(checks)
    for row in runs:
        path = workspace.path / row["record"]
        original = path.read_bytes()
        record = load_run_record(path)
        frozen_notes = record.manifest.notes.copy()
        visible = preparation_notes(record)
        guidance = numerical_guidance(record)
        assert not any("above 0.282" in line for line in visible)
        assert record.manifest.notes == frozen_notes and path.read_bytes() == original
        assert guidance["mesh_solve_allowed"]
        expected = checks[row["Fn"]]
        for stage in ("mesh_warnings", "solve_warnings", "warnings"):
            warnings = [s for s in guidance[stage] if "Quick estimate" in s]
            if expected is None:
                assert not warnings
            else:
                (text,) = warnings
                assert expected in text and f"Fn {row['Fn']:g}" in text
                assert "0.282" not in text or row["Fn"] == 0.282


def test_separate_mesh_solve_and_live_state(workspace, form, monkeypatch):
    runtime = SyntheticQuick()
    service = ExecutionService(workspace, runtime)
    try:
        form.update(method=methods.QUICK_ESTIMATE, fn_sweep=[0.15], mesh_preset="fine-fs-coarse")
        (run,) = workspace.prepare(request(form))["runs"]
        assert run == workspace.state()["runs"][0]
        assert run["solver_settings"] == {
            "method": "quick_estimate", "recipe_id": "quick-estimate/1",
            "iterations": 4000, "write_interval_iterations": 1000,
        }
        ids = {k: run[k] for k in ("run_id", "input_sha256")}

        def operate(action):
            return service.operate(dict(ids, action=action, request_id=uuid.uuid4().hex))

        def wait_for(status):
            deadline = time.monotonic() + 20
            while service.queue.get(run["run_id"])["status"] != status:
                assert not service.error and time.monotonic() < deadline, service.error
                time.sleep(0.02)
            return service.state([run])["jobs"][0]

        with monkeypatch.context() as before:  # a version that does not have the method
            before.setattr(methods, "METHODS", (methods.TIME_DOMAIN,))
            with pytest.raises(InputError, match="cannot run"):
                operate("mesh")
        with pytest.raises(RunRecordError, match="Time-domain"):
            ClusterManager(service).export(ids)
        runtime.info["quick_estimate"] = {"available": False, "detail": "simpleFoam was not found"}
        with pytest.raises(Conflict, match="simpleFoam was not found"):
            operate("mesh")
        assert not runtime.calls
        runtime.info["quick_estimate"] = {"available": True}
        operate("mesh")
        job = wait_for("waiting")
        assert job["accepted_mesh"] and job["solver_settings_defined"]
        guidance = service.state([run])["mesh_estimates"][run["run_id"]]["numerical_guidance"]
        assert guidance["averaging_iterations"] == 1000 and not guidance["solve_warnings"]
        assert "planned_averaging_start_s" not in guidance
        with pytest.raises(InputError, match="fixed iterations"):
            service.solver_settings(dict(
                ids, mode="update_current", expected_revision=workspace.current,
                end_time=10, write_interval=1, request_id=uuid.uuid4().hex,
            ))
        operate("solve")
        assert runtime.started.wait(15), service.error
        job = wait_for("running")
        assert job["command"] == "simpleFoam"
        assert (job["iteration"], job["declared_iterations"]) == (2000, 4000)
        assert job["progress_fraction"] == 0.5 and job["remaining_wall_s"] == 2000
        assert not {"simulation_time_s", "end_time_s", "delta_t_s"} & job.keys()
        service.operate(dict(ids, action="stop", revision=job["revision"], request_id=uuid.uuid4().hex))
        stopped = wait_for("finished")
        assert stopped["outcome"] == "cancelled" and not stopped["can_continue_solve"]
        assert "2000 s" not in stopped["detail"] and "2000 s" not in stopped["stage_details"]["solve"]["detail"]
        assert not service.state([run])["analyses"]
        runtime.started.clear()
        operate("retry")
        operate("solve")
        assert runtime.started.wait(15), service.error
        runtime.finish.set()
        job = wait_for("finished")
        assert job["outcome"] == "completed" and not job["can_continue_solve"]
        assert job["stage_details"]["solve"]["iteration"] == 4000
        assert "remaining_wall_s" not in job
        monkeypatch.setenv("SHIPCFD_FOLDER_BRIDGE", "off")
        message = WorkspaceStorage(service).open(dict(ids, kind="solve"))["message"]
        assert "iterations" in message and "alpha.water" not in message
        assert runtime.calls == ["mesh", "solve", "solve"]
    finally:
        runtime.finish.set()
        service.close()
