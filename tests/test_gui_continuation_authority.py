# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Public continuation has one versioned route; no legacy job-action bypass."""

from __future__ import annotations

import json
import threading

from shipcfd.gui.__main__ import Server
from tests.test_continuation_recovery import completed_service, continuation_request
from tests.test_gui_solver_duration import get_state, job_request, post
from tests.test_local_gui import authorized, http
from tests.test_native_runtime import eventually

pytest_plugins = ("tests.test_local_gui",)


def test_authenticated_jobs_cannot_bypass_versioned_continuation(tmp_path, form):
    workspace, prepared_service, source, _original, runtime = completed_service(
        tmp_path, form, partial=True
    )
    # Reopen the same saved workspace behind its actual authenticated HTTP
    # boundary. No synthetic execution is started by this construction.
    prepared_service.close()
    server = Server(workspace, runtime=runtime)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    queue = server.execution.queue
    try:
        source_job = queue.get(source["run_id"])
        assert source_job["outcome"] == "failed"
        assert source_job["resume_candidate"]["checkpoint"]["time"] == 1
        before_jobs = queue.snapshot()
        before_journal = queue.journal.read_bytes()
        before_cases = workspace.state()
        before_calls = len(runtime.calls)
        fields = workspace.path / source_job["active_attempt"] / "case"
        before_fields = {
            p.relative_to(fields): p.read_bytes()
            for p in fields.rglob("*")
            if p.is_file()
        }
        old_action = job_request(source, "continue_solve")
        unauth = {"Origin": server.origin, "Content-Type": "application/json"}
        assert (
            http(
                server,
                "/api/v1/jobs",
                method="POST",
                body=json.dumps(old_action),
                headers=unauth,
            )[0]
            == 401
        )
        code, _, raw = http(
            server,
            "/api/v1/jobs",
            method="POST",
            body=json.dumps(old_action),
            headers=authorized(server),
        )
        assert code == 422
        assert json.loads(raw)["error"] == "Unsupported job action"
        assert queue.snapshot() == before_jobs
        assert queue.journal.read_bytes() == before_journal
        assert workspace.state() == before_cases
        assert len(runtime.calls) == before_calls
        assert before_fields == {
            p.relative_to(fields): p.read_bytes()
            for p in fields.rglob("*")
            if p.is_file()
        }

        # The supported route still requires checkpoint selection, duration,
        # revision/nonce and rollback consent, and publishes another run version.
        preview = post(
            server,
            "continuation-preview",
            {"run_id": source["run_id"], "input_sha256": source["input_sha256"]},
        )
        assert preview["can_continue"] and preview["requires_rollback_confirmation"]
        continued = post(
            server,
            "continue-solve",
            continuation_request(
                server.execution, source, preview, additional=4, accept=True
            ),
        )
        run = continued["runs"][0]
        assert run["run_id"] != source["run_id"]
        assert run["case_id"] == source.get("case_id", source["run_id"])
        assert continued["checkpoint_time_s"] == 1 and continued["end_time_s"] == 5
        eventually(lambda: queue.get(run["run_id"])["status"] == "finished", 20)
        assert queue.get(run["run_id"])["outcome"] == "completed"
        selected = next(c for c in runtime.calls if c.job_id == run["run_id"])
        assert selected.resume_time == 1 and selected.end_time == 5
        assert all(c.phase == "solve" for c in runtime.calls[before_calls:])
        assert queue.get(source["run_id"]) == source_job
        assert before_fields == {
            p.relative_to(fields): p.read_bytes()
            for p in fields.rglob("*")
            if p.is_file()
        }
        assert get_state(server)["runs"][0]["run_id"] == run["run_id"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        workspace.close()
