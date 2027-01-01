# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Saved duration reaches controls, guarded utility, request and GUI progress.

The child utilities are synthetic. This checks orchestration, not CFD accuracy.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path

import pytest

from shipcfd.gui.__main__ import Server
from shipcfd.gui.workspace import PreparationWorkspace
from shipcfd.native_runtime import NativeRuntime
from shipcfd.run_record import load_run_record
from tests.test_local_gui import authorized, http, request
from tests.test_native_runtime import eventually

pytest_plugins = ("tests.test_local_gui", "tests.test_native_runtime")


def post(server, route, data):
    code, _, body = http(
        server,
        "/api/v1/" + route,
        method="POST",
        body=json.dumps(data),
        headers=authorized(server),
    )
    assert code == 200, body
    return json.loads(body)


def job_request(run, action):
    return {
        "action": action,
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
    }


def get_state(server):
    code, _, body = http(server, headers=authorized(server))
    assert code == 200, body
    return json.loads(body)


def solver_target(case):
    return float(
        re.search(
            r"(?m)^endTime\s+([^;\n]+);", (case / "system/controlDict").read_text()
        )[1]
    )


@pytest.mark.parametrize("processes", [1, 2])
def test_two_second_saved_version_controls_the_actual_utility_and_progress(
    tmp_path, form, runtime_environment, processes
):
    # The utility reads the actual execution-case controlDict, rather than
    # accepting a test environment value that could hide a 60 s control file.
    executable = Path(runtime_environment["PATH"]) / "interFoam"
    program = executable.read_text()
    old_line = 'print("Time = " + os.environ.get("CFD_FINAL_TIME", "10"))'
    assert program.count(old_line) == 1
    executable.write_text(
        program.replace(
            old_line,
            'print("Time = " + re.search(r"(?m)^endTime\\s+([^;\\n]+);", '
            'pathlib.Path("system/controlDict").read_text())[1])',
        )
    )
    native = NativeRuntime(enabled=True, environment=runtime_environment)
    assert native.info["preflight_passed"], native.info["detail"]
    workspace = PreparationWorkspace(tmp_path / "duration workspace")
    server = Server(workspace, runtime=native)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        form.update(
            end_time=60,
            write_interval=1,
            mesh_preset="fine-fs-coarse",
            fn_sweep=[0.2181],
            n_cores=processes,
        )
        original = post(server, "prepare", request(form))["runs"][0]
        post(server, "jobs", job_request(original, "run"))
        queue = server.execution.queue
        eventually(lambda: queue.get(original["run_id"])["status"] == "finished", 20)
        old_job = queue.get(original["run_id"])
        assert old_job["outcome"] == "completed", old_job["result"]
        old_attempt = workspace.path / old_job["active_attempt"]
        old_case = old_attempt / "case"
        old_files = {
            p.relative_to(old_case): p.read_bytes()
            for p in old_case.rglob("*")
            if p.is_file()
        }
        old_record = load_run_record(workspace.path / original["record"])
        assert solver_target(old_case) == old_record.spec.end_time == 60

        saved = post(
            server,
            "solver-settings",
            {
                "run_id": original["run_id"],
                "input_sha256": original["input_sha256"],
                "request_id": uuid.uuid4().hex,
                "expected_revision": workspace.current,
                "end_time": 2,
                "write_interval": 1,
                "mode": "update_current",
            },
        )
        selected = saved["runs"][0]
        assert selected["run_id"] != original["run_id"]
        assert selected["case_id"] == original.get("case_id", original["run_id"])
        assert selected["solver_settings"] == {"end_time": 2, "write_interval": 1}
        record = load_run_record(workspace.path / selected["record"])
        assert record.spec.end_time == 2 and record.spec.write_interval == 1
        assert solver_target(record.case_dir) == 2
        assert queue.get(selected["run_id"])["status"] == "waiting"

        # An old UI selection cannot accidentally launch the superseded 60 s
        # version after the user has published the 2 s settings for this case.
        code, _, body = http(
            server,
            "/api/v1/jobs",
            method="POST",
            body=json.dumps(job_request(original, "solve")),
            headers=authorized(server),
        )
        assert code == 422, body
        assert (
            queue.get(original["run_id"])["active_attempt"] == old_job["active_attempt"]
        )

        post(server, "jobs", job_request(selected, "solve"))
        eventually(lambda: queue.get(selected["run_id"])["status"] == "finished", 20)
        new_job = queue.get(selected["run_id"])
        assert new_job["outcome"] == "completed", new_job["result"]
        attempt = workspace.path / new_job["active_attempt"]
        launch = json.loads((attempt / "request.json").read_text())
        assert launch["end_time"] == 2
        assert launch["input_sha256"] == selected["input_sha256"]
        assert solver_target(attempt / "case") == 2
        assert re.search(r"(?m)^writeInterval\s+1\s*;", launch["control_dict"])
        assert "Time = 2" in (attempt / "case/log.interFoam").read_text()

        state = get_state(server)
        jobs = {j["job_id"]: j for j in state["jobs"]}
        progress = jobs[selected["run_id"]]["stage_details"]["solve"]
        assert progress["end_time_s"] == 2
        assert progress["simulation_time_s"] == 2
        assert progress["progress_fraction"] == 1
        assert jobs[selected["run_id"]]["end_time_s"] == 2
        assert jobs[original["run_id"]]["stage_details"]["solve"]["end_time_s"] == 60
        assert jobs[original["run_id"]]["simulation_time_s"] == 60
        assert old_record.spec.end_time == 60
        assert old_files == {
            p.relative_to(old_case): p.read_bytes()
            for p in old_case.rglob("*")
            if p.is_file()
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        workspace.close()
