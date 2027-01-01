# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Logical case updates retain frozen solver versions and shared mesh data.

All execution in these tests uses an explicitly synthetic stage runner.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import ClassVar

import numpy as np
import pytest

from shipcfd.execution_results import analyse_execution, capture_execution
from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.workspace import Conflict, InputError, PreparationWorkspace
from shipcfd.local_jobs import JobError, LocalJobs
from shipcfd.run_record import load_run_record
from tests._synth_post import write_force_dat
from tests.test_local_gui import request
from tests.test_local_jobs import FixtureRunner
from tests.test_project_recovery import NoExecution

pytest_plugins = ("tests.test_local_gui",)


class NoAutostart(NoExecution):
    info: ClassVar[dict] = {
        "preflight_passed": False,
        "detail": "synthetic queue driven by test",
    }


@pytest.fixture
def saved_mesh(form, workspace):
    # Updating the lower speed must preserve Fn_max and its mesh sizing, while
    # creating no unused solver versions for the other speed in the sweep.
    form["fn_sweep"] = [0.2, 0.22]
    runs = workspace.prepare(request(form))["runs"]
    run = runs[0]
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as jobs:
        jobs.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="mesh",
        )
        mesh = jobs.run_next()
    service = ExecutionService(workspace, NoAutostart())
    yield service, run, runs[1], mesh
    service.close()


def solver_request(service, run, *, mode="update_current", end_time=30):
    return {
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
        "expected_revision": service.workspace.current,
        "end_time": end_time,
        "write_interval": 2,
        "mode": mode,
    }


def case_request(run):
    return {
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
    }


def test_confirming_unchanged_defaults_preserves_sweep_and_reopens(saved_mesh):
    service, original, unrelated, mesh = saved_mesh
    workspace = service.workspace
    before = workspace.state()
    record_bytes = (workspace.path / original["record"]).read_bytes()
    queue_before = service.queue.snapshot()
    submitted = {
        **solver_request(service, original),
        **original["solver_settings"],
    }
    assert service.state()["jobs"][0]["solver_settings_defined"] is False
    confirmed = service.solver_settings(submitted)
    assert service.solver_settings(submitted) == confirmed
    assert confirmed["mesh_reused_run_id"] == original["run_id"]
    state = workspace.state()
    assert state["revision"] == before["revision"]
    assert len(state["runs"]) == len(state["retained_runs"]) == 2
    assert {r["run_id"] for r in state["runs"]} == {original["run_id"], unrelated["run_id"]}
    assert {r["revision"] for r in state["runs"]} == {before["revision"]}
    assert all(r["case_version"] == 1 for r in state["runs"])
    assert len(workspace._case_events) == 1
    assert service.queue.snapshot() == queue_before
    assert (workspace.path / original["record"]).read_bytes() == record_bytes
    service.close()
    workspace.close()
    reopened = PreparationWorkspace(workspace.path)
    reopened_service = ExecutionService(reopened, NoAutostart())
    try:
        job = reopened_service.state()["jobs"][0]
        assert job["solver_settings_defined"] is True
        assert job["accepted_mesh"] is True
        assert "solve" not in job["stage_details"]
        assert reopened_service.solver_settings(submitted) == confirmed
        assert reopened_service.queue.get(original["run_id"])["accepted_mesh"] == mesh["accepted_mesh"]
    finally:
        reopened_service.close()
        reopened.close()


def test_unchanged_settings_confirmation_rejects_a_stale_revision(saved_mesh):
    service, original, _, _ = saved_mesh
    submitted = {**solver_request(service, original), **original["solver_settings"], "expected_revision": "f" * 32}
    with pytest.raises(Conflict, match="Stale preparation revision"):
        service.solver_settings(submitted)
    assert not service.workspace._case_events
    assert service.state()["jobs"][0]["solver_settings_defined"] is False


def test_update_current_preserves_case_name_mesh_and_full_sweep(saved_mesh):
    service, original, unrelated, mesh = saved_mesh
    workspace = service.workspace
    original_record = (workspace.path / original["record"]).read_bytes()
    mesh_bytes = {
        entry["path"]: (workspace.path / entry["path"]).read_bytes()
        for entry in mesh["accepted_mesh"]["files"]
    }
    first_request = solver_request(service, original)
    first = service.solver_settings(first_request)
    assert service.solver_settings(first_request) == first
    adoption = service.queue.events(job_id=first["mesh_reused_run_id"])
    assert [event["state"]["status"] for event in adoption] == ["waiting"]
    second = service.solver_settings(
        solver_request(service, first["runs"][0], end_time=44)
    )
    replayed = service.solver_settings(first_request)
    assert replayed["revision"] == second["revision"]
    assert replayed["mesh_reused_run_id"] == first["mesh_reused_run_id"]
    state = workspace.state()
    assert len(state["runs"]) == 2
    current = next(r for r in state["runs"] if r["case_id"] == original["run_id"])
    assert current["run_id"] == second["mesh_reused_run_id"]
    assert current["display_name"] == original["display_name"]
    assert current["case_version"] == 3
    assert current["solver_settings"] == {"end_time": 44, "write_interval": 2}
    assert any(r["run_id"] == unrelated["run_id"] for r in state["runs"])
    versions = [r for r in state["retained_runs"] if r["case_id"] == original["run_id"]]
    assert [r["case_version"] for r in versions] == [1, 2, 3]
    assert [r["is_current"] for r in versions] == [False, False, True]
    for version in versions:
        assert load_run_record(workspace.path / version["record"]).spec.Fn_max == 0.22
    assert (workspace.path / original["record"]).read_bytes() == original_record
    assert all(
        (workspace.path / path).read_bytes() == value
        for path, value in mesh_bytes.items()
    )
    job = service.queue.get(current["run_id"])
    assert job["status"] == "waiting" and job["phase"] == "solve"
    assert job["accepted_mesh"] == mesh["accepted_mesh"]
    # A saved solver version is immediately eligible for an explicit solve.
    queued = service.queue.start_solve(
        current["run_id"],
        expected_sha256=current["input_sha256"],
        key="start-new-version",
    )
    assert queued["status"] == "queued" and queued["until"] == "solve"


def test_create_new_preserves_original_and_only_adds_selected_speed(saved_mesh):
    service, original, unrelated, mesh = saved_mesh
    response = service.solver_settings(
        solver_request(service, original, mode="create_new")
    )
    state = service.workspace.state()
    assert len(state["runs"]) == 3 and len(state["retained_runs"]) == 3
    fresh = response["runs"][0]
    assert fresh["case_id"] == fresh["run_id"] != original["run_id"]
    assert fresh["display_name"] != original["display_name"]
    assert fresh["derived_from_run_id"] == original["run_id"]
    assert fresh["Fn_max"] == original["Fn_max"]
    assert {r["run_id"] for r in state["runs"]} == {
        original["run_id"],
        unrelated["run_id"],
        fresh["run_id"],
    }
    assert service.queue.get(fresh["run_id"])["accepted_mesh"] == mesh["accepted_mesh"]


def test_update_remove_restore_and_idempotency_survive_reopen(form, tmp_path):
    form["fn_sweep"] = [0.2]
    workspace = PreparationWorkspace(tmp_path)
    run = workspace.prepare(request(form))["runs"][0]
    with LocalJobs(
        workspace.path, FixtureRunner(), runner_identity="synthetic"
    ) as jobs:
        jobs.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="mesh",
        )
        jobs.run_next()
    service = ExecutionService(workspace, NoAutostart())
    update = solver_request(service, run)
    response = service.solver_settings(update)
    fresh = response["runs"][0]
    removal = case_request(fresh)
    removed = service.delete_case(removal)
    assert removed == {
        "case_id": run["run_id"],
        "run_id": fresh["run_id"],
        "archived": True,
        "data_retained": True,
    }
    assert service.delete_case(removal) == removed
    assert workspace.state()["runs"] == []
    assert len(workspace.state()["retained_runs"]) == 2
    assert len(workspace.state()["archived_cases"]) == 1
    service.close()
    workspace.close()
    workspace = PreparationWorkspace(tmp_path)
    service = ExecutionService(workspace, NoAutostart())
    try:
        assert workspace.state()["runs"] == []
        assert service.delete_case(removal) == removed
        # Replaying a committed save cannot create a fourth version or revive
        # a case subsequently removed by a different request.
        assert service.solver_settings(update)["mesh_reused_run_id"] == fresh["run_id"]
        assert workspace.state()["runs"] == []
        restored = service.restore_case(case_request(fresh))
        assert restored["archived"] is False and restored["data_retained"] is True
        assert workspace.state()["runs"][0]["display_name"] == run["display_name"]
        assert len(workspace.state()["retained_runs"]) == 2
        with pytest.raises(Conflict, match="different case action"):
            service.restore_case(removal)
    finally:
        service.close()
        workspace.close()


@pytest.mark.parametrize(
    "status", ["running", "queued", "stop_requested", "recovery_required", "unknown"]
)
def test_remove_and_solver_update_guard_every_immutable_case_version(
    saved_mesh, status
):
    service, original, _, _ = saved_mesh
    fresh = service.solver_settings(solver_request(service, original))["runs"][0]
    old_state = service.queue.get(original["run_id"])
    changed = copy.deepcopy(old_state)
    changed["status"] = status
    service.queue._commit(changed, "synthetic old-version state for safety test")
    try:
        with pytest.raises(Conflict, match="Stop or recover"):
            service.delete_case(case_request(fresh))
        with pytest.raises(Conflict, match="Stop or recover"):
            service.solver_settings(solver_request(service, fresh, end_time=50))
        assert len(service.workspace.state()["runs"]) == 2
        assert len(service.workspace.state()["retained_runs"]) == 3
    finally:
        service.queue._commit(old_state, "synthetic test state restored")


def test_remove_source_retains_shared_mesh_and_prior_execution_catalogue(saved_mesh):
    service, original, _, mesh = saved_mesh
    # Stop the service loop before driving the injected queue ourselves.
    service.closing.set()
    service.thread.join(3)
    service.closing.clear()
    synthetic = FixtureRunner()

    def forces(context, cancel):
        result = synthetic(context, cancel)
        if context.phase == "solve":
            write_force_dat(
                context.case_dir, np.linspace(0.01, 10, 1001), np.full(1001, -50.0)
            )
        return result

    service.queue.runner = forces
    service.queue.start_solve(
        original["run_id"], expected_sha256=original["input_sha256"], key="solve"
    )
    terminal = service.queue.run_next()
    preserved = capture_execution(service.workspace.path, terminal)
    analysis = analyse_execution(
        service.workspace.path / original["record"], preserved.name
    )
    before = {p: p.read_bytes() for p in preserved.rglob("*") if p.is_file()}
    new = service.solver_settings(solver_request(service, original, mode="create_new"))[
        "runs"
    ][0]
    service.delete_case(case_request(original))
    assert all(path.read_bytes() == value for path, value in before.items())
    catalogue = service.state(service.workspace.state()["runs"])
    assert any(e["run_id"] == original["run_id"] for e in catalogue["executions"])
    assert any(e["analysis_id"] == analysis.name for e in catalogue["analyses"])
    assert service.results.result(original["run_id"], analysis.name)["summary"]["post"][
        "R_T"
    ] == pytest.approx(100)
    assert service.queue.get(new["run_id"])["accepted_mesh"] == mesh["accepted_mesh"]
    queued = service.queue.start_solve(
        new["run_id"], expected_sha256=new["input_sha256"], key="solve-derived"
    )
    assert queued["status"] == "queued"


def test_remove_is_scoped_and_refuses_stale_or_arbitrary_identity(saved_mesh):
    service, original, _, _ = saved_mesh
    stale = {**case_request(original), "input_sha256": "0" * 64}
    with pytest.raises(Conflict, match="Stale case checksum"):
        service.delete_case(stale)
    with pytest.raises(InputError):
        service.delete_case({**case_request(original), "run_id": "../../other"})
    with pytest.raises(InputError, match="published preparation"):
        service.delete_case({**case_request(original), "run_id": uuid.uuid4().hex})
    assert len(service.workspace.state()["runs"]) == 2
    assert not (service.workspace.path / "case-catalogue.json").exists()


def test_case_catalogue_write_failure_does_not_remove_case(saved_mesh, monkeypatch):
    service, original, _, _ = saved_mesh

    def fail(*args):
        raise OSError("synthetic catalogue disk failure")

    monkeypatch.setattr("shipcfd.gui.workspace._atomic_write", fail)
    with pytest.raises(OSError, match="catalogue disk failure"):
        service.delete_case(case_request(original))
    assert len(service.workspace.state()["runs"]) == 2
    assert not service.workspace._archived_cases


def test_failed_adoption_keeps_candidate_hidden_and_original_request_can_retry(
    saved_mesh, monkeypatch
):
    service, original, unrelated, _ = saved_mesh
    workspace = service.workspace
    update = solver_request(service, original)
    adopt = service.queue.adopt_mesh

    def fail(*args, **kwargs):
        raise JobError("synthetic mesh adoption failure")

    monkeypatch.setattr(service.queue, "adopt_mesh", fail)
    with pytest.raises(Conflict, match="adoption failure"):
        service.solver_settings(update)
    assert {r["run_id"] for r in workspace.state()["runs"]} == {
        original["run_id"],
        unrelated["run_id"],
    }
    assert len(workspace._pending_case_runs) == 1
    assert len(list(workspace.revisions.glob("*/revision.json"))) == 2
    # Re-reading durable history must also hide the incomplete update.
    workspace._reload()
    assert len(workspace.state()["runs"]) == 2
    with pytest.raises(Conflict, match="different case action"):
        service.solver_settings({**update, "mode": "create_new"})
    monkeypatch.setattr(service.queue, "adopt_mesh", adopt)
    result = service.solver_settings(update)
    assert len(workspace.state()["runs"]) == 2
    assert len(workspace.state()["retained_runs"]) == 3
    assert len(list(workspace.revisions.glob("*/revision.json"))) == 2
    assert not workspace._pending_case_runs
    assert result["runs"][0]["case_id"] == original["run_id"]


def test_changed_accepted_mesh_is_rejected_before_new_revision_is_published(saved_mesh):
    service, original, _, mesh = saved_mesh
    path = service.workspace.path / mesh["accepted_mesh"]["files"][0]["path"]
    before = path.read_bytes()
    path.write_bytes(before + b"\nchanged by test\n")
    try:
        with pytest.raises(Conflict, match="accepted mesh changed"):
            service.solver_settings(solver_request(service, original))
        assert len(list(service.workspace.revisions.glob("*/revision.json"))) == 1
        assert not (service.workspace.path / "case-catalogue.json").exists()
        assert len(service.workspace.state()["runs"]) == 2
    finally:
        path.write_bytes(before)


def test_remove_refuses_untracked_attempt_files_for_a_preparation(saved_mesh):
    service, _, unrelated, _ = saved_mesh
    path = service.workspace.path / unrelated["record"]
    (path.parent / "solve" / uuid.uuid4().hex).mkdir(parents=True)
    with pytest.raises(Conflict, match="Untracked execution"):
        service.delete_case(case_request(unrelated))
    assert len(service.workspace.state()["runs"]) == 2


def test_case_catalogue_changed_bytes_are_rejected_on_reopen(form, tmp_path):
    workspace = PreparationWorkspace(tmp_path)
    run = workspace.prepare(request(form))["runs"][0]
    service = ExecutionService(workspace, NoAutostart())
    service.delete_case(case_request(run))
    service.close()
    workspace.close()
    path = tmp_path / "case-catalogue.json"
    data = json.loads(path.read_text())
    data["events"][0]["action"] = "restore"
    path.write_text(json.dumps(data))
    with pytest.raises(InputError, match="checksum"):
        PreparationWorkspace(tmp_path)
