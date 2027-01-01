# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Exit-time field provenance regressions; synthetic fields, no CFD validation."""

import hashlib
import json
import os

import pytest

from shipcfd.local_jobs import JobError, LocalJobs, StageResult
from shipcfd.native_worker import seal_solver_fields, solver_fields_inventory
from shipcfd.run_record import prepare_run
from tests.test_runtime_scripts import (
    synthetic_fields_proof,
    synthetic_mesh_proof,
    write_saved_time,
)

pytest_plugins = ("tests.test_run_record",)


@pytest.mark.parametrize("change", [None, "field", "delete_field", "add_field", "add_time", "add_empty", "delete_empty", "missing_proof", "changed_proof", "request", "missing_owner", "changed_owner"])
def test_deferred_verification_uses_guardian_exit_fields_not_current_contents(config_path, tmp_path, change):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == "mesh":
            return StageResult(0, True, mesh_checks_passed=True)
        mesh = synthetic_mesh_proof(context)
        write_saved_time(context.case_dir, "1")
        (context.case_dir / "2").mkdir()
        fields = synthetic_fields_proof(context, mesh)
        queue.cancel_active()
        return StageResult(7, True, mesh_proof_sha256=mesh, fields_proof_sha256=fields)

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/exit-proof") as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        queue.run_next()
        state = queue.run_next()
        assert state["result"]["checkpoint"] == "unverified"
    attempt = tmp_path / state["active_attempt"]
    case = attempt / "case"
    if change == "field":
        (case / "1/U").write_text("edited but complete field\n***** //\n")
    elif change == "delete_field":
        (case / "1/U").unlink()
    elif change == "add_field":
        (case / "1/new").write_text("added complete field\n***** //\n")
    elif change == "add_time":
        write_saved_time(case, "3")
    elif change == "add_empty":
        (case / "3").mkdir()
    elif change == "delete_empty":
        (case / "2").rmdir()
    elif change == "missing_proof":
        (attempt / "native-fields.json").unlink()
    elif change == "changed_proof":
        (attempt / "native-fields.json").write_text("{}")
    elif change == "request":
        native = attempt / "native-request.json"
        native.write_bytes(native.read_bytes() + b"\n")
    elif change == "missing_owner":
        (attempt / "native-owner.json").unlink()
    elif change == "changed_owner":
        owner = attempt / "native-owner.json"
        owner.write_bytes(owner.read_bytes() + b"\n")
    with LocalJobs(tmp_path, runner, runner_identity="synthetic/exit-proof") as queue:
        if change:
            with pytest.raises((JobError, OSError), match="proof|changed|No verified|No such"):
                queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")
            assert not queue.get(job["job_id"]).get("resume_candidate")
        else:
            queued = queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")
            assert queued["resume_source"]["checkpoint"]["time"] == 1
            assert queued["resume_source"]["fields_proof_sha256"] == state["result"]["fields_proof_sha256"]
            queue.pause_pending()


def test_field_inventory_records_empty_directories_and_detects_links(tmp_path):
    case = tmp_path / "case"
    (case / "processor0/1/uniform").mkdir(parents=True)
    (case / "processor0/2").mkdir()
    (case / "processor0/1/U").write_text("field")
    inventory = solver_fields_inventory(case)
    assert {x['path'] for x in inventory if x['type'] == 'directory'} == {
        'processor0', 'processor0/1', 'processor0/1/uniform', 'processor0/2',
    }
    (case / "processor0/2/linked").symlink_to(case / "processor0/1/U")
    with pytest.raises(ValueError, match="Linked"):
        solver_fields_inventory(case)


def test_field_inventory_rejects_hardlinks_and_special_files(tmp_path):
    case = tmp_path / "case"
    (case / "1").mkdir(parents=True)
    outside = tmp_path / "original"
    outside.write_text("field")
    os.link(outside, case / "1/U")
    with pytest.raises(ValueError, match="linked"):
        solver_fields_inventory(case)
    (case / "1/U").unlink()
    os.mkfifo(case / "1/U")
    with pytest.raises(ValueError, match="Nonregular"):
        solver_fields_inventory(case)


def test_exit_proof_time_budget_never_writes_partial_proof(tmp_path):
    directory = tmp_path / "attempt"
    case = directory / "case"
    (case / "1").mkdir(parents=True)
    (case / "1/U").write_bytes(b"x" * (2 * 1024 * 1024))
    request = directory / "native-request.json"
    request.write_text(json.dumps({"case": str(case)}))
    (directory / "native-mesh.json").write_text("{}")
    (directory / "native-owner.json").write_text("{}")
    pulses = 0

    def deadline():
        nonlocal pulses
        pulses += 1
        if pulses >= 5:
            raise TimeoutError("cooperative deadline")

    with pytest.raises(TimeoutError):
        seal_solver_fields(request, {"processes_stopped": True, "mesh_proof_sha256": "a" * 64}, deadline)
    assert not (directory / "native-fields.json").exists()
    assert (case / "1/U").stat().st_size == 2 * 1024 * 1024


@pytest.mark.parametrize('changed', ['native-request.json', 'native-owner.json', 'native-mesh-receipt.json'])
def test_exit_proof_cannot_rebind_a_changed_native_launch(config_path, tmp_path, changed):
    path = prepare_run(config_path, 'wigley', 0, tmp_path / 'runs')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == 'mesh':
            return StageResult(0, True, mesh_checks_passed=True)
        mesh = synthetic_mesh_proof(context)
        write_saved_time(context.case_dir, '1')
        target = context.attempt_dir / changed
        if changed == 'native-mesh-receipt.json':
            receipt = json.loads(target.read_text())
            receipt['owner_sha256'] = '0' * 64
            target.write_text(json.dumps(receipt))
        else:
            # Even a semantically equivalent rewritten native request/owner is
            # different from the exact pre-solver receipt; do not rebind it.
            target.write_bytes(target.read_bytes() + b'\n')
        fields = synthetic_fields_proof(context, mesh)
        return StageResult(7, True, mesh_proof_sha256=mesh, fields_proof_sha256=fields)

    with LocalJobs(tmp_path, runner, runner_identity='synthetic/changed-owner') as queue:
        job = queue.submit(path, expected_sha256=digest, key='begin', until='solve')
        queue.run_next()
        stopped = queue.run_next()
        assert stopped['result']['checkpoint'] == 'unavailable'
        with pytest.raises(JobError, match='No verified complete saved write'):
            queue.continue_solve(job['job_id'], expected_sha256=digest, key='continue')
