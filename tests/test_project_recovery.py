# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Persistent project stages and prompt shutdown; stage runner is synthetic."""

from __future__ import annotations

import copy
import hashlib
import json
import socket
import struct
import threading
import time
import uuid
from contextlib import closing
from typing import ClassVar

import pytest

from shipcfd.gui.__main__ import REQUEST_IO_TIMEOUT, Handler, Server
from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.projects import ProjectDocuments
from shipcfd.gui.workspace import Conflict, InputError, PreparationWorkspace
from shipcfd.local_jobs import JobError, LocalJobs
from tests.test_local_gui import authorized, http, request
from tests.test_local_jobs import FixtureRunner

pytest_plugins = ("tests.test_local_gui",)


def test_unprepared_stages_reopen_and_open_document_is_not_a_run(form, tmp_path):
    with_workspace = PreparationWorkspace(tmp_path)
    project = ProjectDocuments(with_workspace)
    initial = project.save({"stage": "setup", "input": form})
    changed = {**form, "end_time": 24, "mesh_preset": "fine-fs-coarse"}
    solver = project.save({"stage": "solver", "input": changed})
    assert solver["input"]["end_time"] == 24
    assert solver["input"]["mesh_preset"] == form["mesh_preset"]
    project.save({"stage": "mesh", "input": changed})
    with_workspace.close()
    with_workspace = PreparationWorkspace(tmp_path)
    try:
        reopened = ProjectDocuments(with_workspace)
        assert reopened.state()["input"]["mesh_preset"] == "fine-fs-coarse"
        assert reopened.state()["input"]["end_time"] == 24
        assert reopened.open(initial) == initial
        assert with_workspace.state()["runs"] == []
        bad = {**initial, "project_id": uuid.uuid4().hex}
        with pytest.raises(Conflict, match="another data folder"):
            reopened.open(bad)
        assert reopened.state() == initial
    finally:
        with_workspace.close()


def test_project_documents_validate_frozen_references_and_paths(form, workspace):
    prepared = workspace.prepare(request(form))
    project = ProjectDocuments(workspace)
    value = project.save({"stage": "all", "input": form})
    assert len(value["runs"]) == len(prepared["runs"])
    for change in (
        {"path": "/etc/passwd"},
        {"schema": "other"},
        {"revision": "../outside"},
        {"input": {"filename": "../hull.obj"}},
        {"saved_stages": {"solver": "invalid"}},
    ):
        with pytest.raises((InputError, ValueError)):
            project.open({**value, **change})
    bad = copy.deepcopy(value)
    bad["runs"][0]["input_sha256"] = "0" * 64
    with pytest.raises(InputError, match="missing or has changed"):
        project.open(bad)
    assert project.state() == value


def test_setup_save_replaces_direction_override_with_the_selected_hull(tmp_path):
    from tests._hull_matrix import input_form

    with closing(PreparationWorkspace(tmp_path)) as workspace:
        project = ProjectDocuments(workspace)
        pointed = input_form("pointed")[0]
        barge = input_form("barge")[0]
        project.save({"stage": "setup", "input": pointed})
        saved = project.save({"stage": "setup", "input": barge})
        assert saved["input"]["trust_declared_orientation"] is True
        assert saved["input"]["filename"] == barge["filename"]
        assert ProjectDocuments(workspace).state() == saved
        saved = project.save({"stage": "setup", "input": pointed})
        assert saved["input"]["trust_declared_orientation"] is False
        # An older form without this optional flag must not inherit an override.
        legacy = {k: v for k, v in pointed.items() if k != "trust_declared_orientation"}
        project.save({"stage": "setup", "input": barge})
        saved = project.save({"stage": "setup", "input": legacy})
        assert "trust_declared_orientation" not in saved["input"]


def test_mesh_save_retains_resource_mode_without_replacing_hull_settings(form, workspace):
    project = ProjectDocuments(workspace)
    original = {**form, "process_mode": "manual", "trust_declared_orientation": True}
    project.save({"stage": "all", "input": original})
    changed = {**form, "process_mode": "automatic", "n_cores": 2}
    saved = project.save({"stage": "mesh", "input": changed})
    assert saved["input"]["process_mode"] == "automatic"
    assert saved["input"]["n_cores"] == 2
    assert saved["input"]["trust_declared_orientation"] is True
    assert ProjectDocuments(workspace).state() == saved
    saved = project.save({"stage": "mesh", "input": original})
    assert saved["input"]["process_mode"] == "manual"


def test_failed_save_leaves_last_published_settings_unchanged(
    form, workspace, monkeypatch
):
    project = ProjectDocuments(workspace)
    saved = project.save({"stage": "all", "input": form})
    before = project.path.read_bytes()

    def fail(*args):
        raise OSError("synthetic disk failure")

    monkeypatch.setattr("shipcfd.gui.projects._atomic_write", fail)
    with pytest.raises(OSError):
        project.save({"stage": "solver", "input": {**form, "end_time": 30}})
    assert project.state() == saved and project.path.read_bytes() == before


def test_project_link_is_rejected_without_changing_other_file(workspace):
    valuable = workspace.path / "keep.json"
    valuable.write_text("valuable original bytes")
    (workspace.path / "project.json").symlink_to(valuable)
    with pytest.raises(InputError, match="symbolic link"):
        ProjectDocuments(workspace)
    assert valuable.read_text() == "valuable original bytes"


def test_older_document_keeps_selected_revision_and_never_erases_newer_runs(
    form, workspace
):
    first = workspace.prepare(request(form))
    project = ProjectDocuments(workspace)
    saved = project.save({"stage": "all", "input": form})
    newer = workspace.prepare(request({**form, "end_time": 20}, workspace.current))
    project.prepared({**form, "end_time": 20})
    project.open(saved)
    assert project.state()["revision"] == first["revision"]
    project.save({"stage": "run", "input": {**form, "mesh_preset": "fine-fs-coarse"}})
    assert project.state()["revision"] == first["revision"]
    assert project.state()["input"]["mesh_preset"] == form["mesh_preset"]
    assert workspace.state()["revision"] == newer["revision"]
    assert len(workspace.state()["runs"]) == len(first["runs"]) + len(newer["runs"])


@pytest.mark.parametrize(
    "other,expected",
    [("same", False), ("other", True), ("zombie", True), ("denied", False)],
)
def test_recovery_scans_account_without_signalling_stale_pids(
    form, workspace, monkeypatch, other, expected
):
    execution = ExecutionService(workspace, NoExecution())

    class Entry:
        name = "12345"

        def __truediv__(self, name):
            return self

        def read_text(self):
            if other == "denied":
                raise PermissionError("synthetic inaccessible procfs")
            return f"Uid:\t{555 if other == 'other' else 98765}\nState:\t{'Z' if other == 'zombie' else 'S'}\n"

    class Proc:
        def __init__(self, path):
            assert path == "/proc"

        def iterdir(self):
            return iter([Entry()])

    monkeypatch.setattr("shipcfd.gui.execution.os.getuid", lambda: 98765)
    monkeypatch.setattr("shipcfd.gui.execution.Path", Proc)
    try:
        if expected:
            execution._confirm_processes_absent()
        else:
            with pytest.raises(Conflict):
                execution._confirm_processes_absent()
    finally:
        execution.close()


def test_health_does_not_take_workspace_or_queue_lock(service):
    entered, release = threading.Event(), threading.Event()

    def hold():
        with service.workspace.lock, service.execution.queue._mutex:
            entered.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(2)
    try:
        started = time.monotonic()
        code, _, body = http(service, "/api/v1/health", headers=authorized(service))
        assert code == 200 and json.loads(body) == {
            "schema": "shipcfd.health/1",
            "closing": False,
        }
        assert time.monotonic() - started < 1
        assert http(service, "/api/v1/health")[0] == 401
    finally:
        release.set()
        thread.join(5)


def test_close_acknowledges_and_cancels_before_request_locks_drain(service):
    entered, release = threading.Event(), threading.Event()

    def hold():
        with (
            service.execution.lock,
            service.execution.queue._mutex,
            service.execution.viewer.lock,
        ):
            entered.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(2)
    try:
        started = time.monotonic()
        assert (
            http(
                service,
                "/api/v1/close",
                method="POST",
                body="{}",
                headers=authorized(service),
            )[0]
            == 200
        )
        assert (
            service.execution.closing.is_set()
            and service.execution.queue._cancel.is_set()
            and service.execution.viewer.closing.is_set()
            and service.execution.viewer.cancel.is_set()
        )
        assert time.monotonic() - started < 1
    finally:
        release.set()
        thread.join(5)


def test_idle_and_incomplete_browser_connections_cannot_hold_close_open(form, tmp_path):
    """Exercise real TCP sockets, including the browser's idle preconnection."""
    workspace = PreparationWorkspace(tmp_path)
    server = Server(workspace, runtime=NoExecution())
    saved = server.execution.projects.save({"stage": "all", "input": form})
    closed = threading.Event()

    def serve():
        try:
            server.serve_forever(poll_interval=0.01)
        finally:
            server.server_close()
            closed.set()

    thread = threading.Thread(target=serve)
    thread.start()
    connections = []
    try:
        for prefix in (
            b"",
            b"GET / HTTP/1.1\r\nHost: ",
            (
                f"POST /api/v1/project-save HTTP/1.1\r\n"
                f"Host: {server.authority}\r\nOrigin: {server.origin}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                "Content-Type: application/json\r\nContent-Length: 10\r\n\r\n{"
            ).encode(),
        ):
            connection = socket.create_connection(server.server_address, timeout=2)
            connections.append(connection)
            if prefix:
                connection.sendall(prefix)
        assert http(server, "/api/v1/health", headers=authorized(server))[0] == 200
        assert (
            http(
                server,
                "/api/v1/close",
                method="POST",
                body="{}",
                headers=authorized(server),
            )[0]
            == 200
        )
        assert closed.wait(REQUEST_IO_TIMEOUT + 3), "Idle HTTP reader prevented close"
        thread.join(1)
        assert not thread.is_alive()
        workspace.close()
        reopened = PreparationWorkspace(tmp_path)
        try:
            assert ProjectDocuments(reopened).state() == saved
        finally:
            reopened.close()
    finally:
        for connection in connections:
            connection.close()
        if thread.is_alive():
            server.shutdown()
            thread.join(10)
        workspace.close()


def test_disconnected_close_acknowledgement_still_releases_workspace(
    form, tmp_path, monkeypatch
):
    """A real TCP reset during the reply must not strand an accepted close."""
    workspace = PreparationWorkspace(tmp_path)
    server = Server(workspace, runtime=NoExecution())
    saved = server.execution.projects.save({"stage": "all", "input": form})
    ack_started, send_ack, failed_ack, closed = (
        threading.Event() for _ in range(4)
    )
    original_send = Handler._send
    errors = []
    monkeypatch.setattr(server, "handle_error", lambda *args: errors.append("traceback"))

    class ObserveWrite:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, data):
            try:
                return self.stream.write(data)
            except OSError:
                # Observe the real socket failure before _send handles an
                # ordinary disconnect; an escaping exception is no longer expected.
                failed_ack.set()
                raise

    def delayed_send(handler, code, data, **kwargs):
        if handler.command == "POST" and data == {"closing": True}:
            ack_started.set()
            assert send_ack.wait(3)
            handler.wfile = ObserveWrite(handler.wfile)
            return original_send(handler, code, data, **kwargs)
        return original_send(handler, code, data, **kwargs)

    monkeypatch.setattr(Handler, "_send", delayed_send)

    def serve():
        try:
            server.serve_forever(poll_interval=0.01)
        finally:
            server.server_close()
            closed.set()

    thread = threading.Thread(target=serve)
    thread.start()
    connection = socket.create_connection(server.server_address, timeout=2)
    try:
        connection.sendall(
            (
                "POST /api/v1/close HTTP/1.1\r\n"
                f"Host: {server.authority}\r\nOrigin: {server.origin}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
            ).encode()
        )
        assert ack_started.wait(3)
        assert server.execution.closing.is_set()
        connection.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
        connection.close()
        send_ack.set()
        assert failed_ack.wait(3), "The regression must exercise a failed reply"
        assert closed.wait(3), "A lost close acknowledgement stranded the service"
        thread.join(1)
        assert not thread.is_alive()
        assert errors == []
        workspace.close()
        reopened = PreparationWorkspace(tmp_path)
        try:
            assert ProjectDocuments(reopened).state() == saved
        finally:
            reopened.close()
    finally:
        connection.close()
        send_ack.set()
        if thread.is_alive():
            server.shutdown()
            thread.join(10)
        workspace.close()


def test_project_http_rejects_cross_origin_and_restores_saved_settings(service, form):
    headers = authorized(service)
    body = json.dumps({"stage": "solver", "input": form})
    assert http(service, "/api/v1/project-save", method="POST", body=body)[0] == 403
    code, _, saved = http(
        service, "/api/v1/project-save", method="POST", body=body, headers=headers
    )
    assert code == 200
    code, meta, downloaded = http(service, "/api/v1/project", headers=headers)
    assert code == 200 and ".hullcfd" in meta["Content-Disposition"]
    assert json.loads(saved) == json.loads(downloaded)
    assert (
        http(
            service,
            "/api/v1/project-open",
            method="POST",
            body=downloaded,
            headers=headers,
        )[0]
        == 200
    )
    assert json.loads(http(service, headers=headers)[2])["runs"] == []


def test_queue_pause_retry_preserves_attempt_and_accepted_mesh(form, workspace):
    run = workspace.prepare(request(form))["runs"][0]
    runner = FixtureRunner()
    queue = LocalJobs(workspace.path, runner, runner_identity="synthetic")
    state = queue.submit(
        workspace.path / run["record"], expected_sha256=run["input_sha256"], key="one"
    )
    queue.pause_pending()
    assert queue.get(state["job_id"])["status"] == "paused" and queue.run_next() is None
    queue.resume(state["job_id"], expected_sha256=run["input_sha256"], key="resume")
    mesh = queue.run_next()
    before = hashlib.sha256(
        (workspace.path / mesh["active_attempt"] / "result.json").read_bytes()
    ).hexdigest()
    queue.stop(state["job_id"])
    new = queue.retry(state["job_id"], expected_sha256=run["input_sha256"], key="retry")
    assert new["status"] == "waiting" and new["accepted_mesh"] == mesh["accepted_mesh"]
    assert (
        hashlib.sha256(
            (workspace.path / mesh["active_attempt"] / "result.json").read_bytes()
        ).hexdigest()
        == before
    )
    queue.close()


@pytest.mark.parametrize("mode", ["close", "stop"])
def test_cancellation_interrupts_case_copy_before_native_launch(
    form, workspace, monkeypatch, mode
):
    run = workspace.prepare(request(form))["runs"][0]
    runner = FixtureRunner()
    with LocalJobs(workspace.path, runner, runner_identity="synthetic") as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="copy",
        )
        original = queue._copy_case

        def interrupt(source, target):
            if mode == "close":
                queue.cancel_active()
            else:
                queue.stop(run["run_id"])
            return original(source, target)

        monkeypatch.setattr(queue, "_copy_case", interrupt)
        state = queue.run_next()
        assert state["status"] == "finished" and state["outcome"] == "cancelled"
        assert runner.calls == []
        assert (workspace.path / state["active_attempt"] / "result.json").is_file()
        assert (workspace.path / run["record"]).is_file()


class NoExecution:
    identity = "synthetic-no-autostart"
    info: ClassVar[dict] = {"preflight_passed": True, "detail": "test"}

    def __call__(self, context, cancel):
        raise AssertionError(
            "Opening a saved project must not start a queued native job"
        )


def test_service_reopen_pauses_queued_job_and_close_keeps_it(form, workspace):
    run = workspace.prepare(request(form))["runs"][0]
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="saved",
        )
    execution = ExecutionService(workspace, NoExecution())
    try:
        time.sleep(0.3)
        assert execution.queue.get(run["run_id"])["status"] == "paused"
    finally:
        execution.close()
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as queue:
        assert queue.get(run["run_id"])["status"] == "paused"


def test_separate_solver_settings_reuse_mesh_without_touching_original(form, workspace):
    form["fn_sweep"] = [0.2]
    run = workspace.prepare(request(form))["runs"][0]
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="one",
        )
        mesh = queue.run_next()
    original = {
        p: (workspace.path / p).read_bytes()
        for p in [f["path"] for f in mesh["accepted_mesh"]["files"]]
    }
    execution = ExecutionService(workspace, NoExecution())
    try:
        result = execution.solver_settings(
            {
                "run_id": run["run_id"],
                "input_sha256": run["input_sha256"],
                "request_id": uuid.uuid4().hex,
                "expected_revision": workspace.current,
                "end_time": 20,
                "write_interval": 2,
            }
        )
        new = execution.queue.get(result["mesh_reused_run_id"])
        assert (
            new["status"] == "waiting" and new["accepted_mesh"] == mesh["accepted_mesh"]
        )
        execution.closing.set()
        execution.thread.join(3)
        execution.queue.start_solve(
            new["job_id"], expected_sha256=new["input_sha256"], key="solve"
        )
        execution.queue.runner = FixtureRunner()
        solved = execution.queue.run_next()
        assert solved["outcome"] == "completed"
        context = execution.queue.runner.calls[-1]
        assert context.end_time == 20
        assert (
            "endTime         20"
            in (context.case_dir / "system/controlDict").read_text()
        )
        assert (
            "writeInterval   2" in (context.case_dir / "system/controlDict").read_text()
        )
        assert all(
            (workspace.path / path).read_bytes() == data
            for path, data in original.items()
        )
    finally:
        execution.close()


def test_reuse_rejects_a_changed_mesh_before_acceptance(form, workspace):
    run = workspace.prepare(request(form))["runs"][0]
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="one",
        )
        queue.run_next()
        other = workspace.prepare(request({**form, "n_cores": 2}, workspace.current))[
            "runs"
        ][0]
        with pytest.raises(JobError, match="Mesh-relevant"):
            queue.adopt_mesh(
                run["run_id"],
                workspace.path / other["record"],
                expected_sha256=other["input_sha256"],
                key="changed",
            )
        assert len(queue.snapshot()) == 1
