# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Continuation and interrupted recovery; synthetic utilities, no CFD claims."""

from __future__ import annotations

import json
import os
import re
import signal
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from typing import ClassVar

import pytest

from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.workspace import Conflict, InputError, PreparationWorkspace
from shipcfd.local_jobs import JobError, LocalJobs, StageResult
from shipcfd.native_runtime import prove_process_absence
from shipcfd.run_record import _sha, load_run_record
from shipcfd.solve_resume import inspect_checkpoint
from tests._foam_fields import foam_header, saved_field_text, write_restart_mesh
from tests.test_local_gui import request
from tests.test_native_runtime import eventually
from tests.test_runtime_scripts import (
    synthetic_fields_proof,
    synthetic_mesh_proof,
    write_saved_time,
)

pytest_plugins = (
    "tests.test_local_gui",
    "tests.test_run_record",
    "tests.test_native_runtime",
)


class SyntheticContinuationRuntime:
    """Reusable integration fixture; every file and result is synthetic."""

    identity = "synthetic/continuation-readability"
    info: ClassVar[dict] = {
        "preflight_passed": True,
        "detail": "synthetic test utilities",
    }

    def __init__(self, *, partial=False, legacy=False):
        self.calls = []
        self.partial = partial
        self.legacy = legacy

    def __call__(self, context, stop):
        self.calls.append(context)
        if context.phase == "mesh":
            write_restart_mesh(context.case_dir)
            for index in range(context.n_cores if context.n_cores > 1 else 0):
                write_restart_mesh(context.case_dir / f"processor{index}")
            return StageResult(
                0, True, mesh_checks_passed=True, detail="synthetic accepted mesh"
            )
        mesh_sha = synthetic_mesh_proof(context)
        name = format(context.end_time, ".15g")
        if context.resume_time is None:
            write_saved_time(context.case_dir, "1", context.n_cores)
        if self.partial and context.resume_time is None:
            write_saved_time(context.case_dir, name, context.n_cores, complete=False)
        else:
            write_saved_time(context.case_dir, name, context.n_cores)
        force = (
            context.case_dir
            / "postProcessing/forces"
            / (
                format(context.resume_time, ".15g")
                if context.resume_time is not None
                else "0"
            )
            / "force.dat"
        )
        force.parent.mkdir(parents=True, exist_ok=True)
        force.write_text(
            f"# synthetic force history\n{context.end_time} (-50 0 0) (-30 0 0) (-20 0 0)\n"
        )
        (context.case_dir / "log.interFoam").write_text(
            f"Time = {context.end_time}\nEnd\n"
        )
        if self.legacy and context.resume_time is None:
            fields_sha = None
            (context.attempt_dir / "native-result.json").write_text(
                json.dumps(
                    {
                        "processes_stopped": True,
                        "mesh_proof_sha256": mesh_sha,
                        "returncode": 0,
                    }
                )
            )
        else:
            fields_sha = synthetic_fields_proof(context, mesh_sha)
        return StageResult(
            7 if self.partial and context.resume_time is None else 0,
            True,
            normal_end_reached=not (self.partial and context.resume_time is None),
            detail="synthetic saved outputs",
            mesh_proof_sha256=mesh_sha,
            fields_proof_sha256=fields_sha,
        )


def completed_service(root, form, *, partial=False, legacy=False):
    """Create a real workspace/service with a synthetic 2-second execution."""
    workspace = PreparationWorkspace(root)
    entered = {
        **form,
        "mesh_preset": "fine-fs-coarse",
        "fn_sweep": [0.2],
        "end_time": 2,
        "write_interval": 1,
    }
    run = workspace.prepare(request(entered))["runs"][0]
    runtime = SyntheticContinuationRuntime(partial=partial, legacy=legacy)
    with LocalJobs(root, runtime, runner_identity=runtime.identity) as queue:
        queue.submit(
            root / run["record"],
            expected_sha256=run["input_sha256"],
            key="begin",
            until="solve",
        )
        queue.run_next()
        state = queue.run_next()
    return workspace, ExecutionService(workspace, runtime), run, state, runtime


def continuation_request(
    service, run, preview, *, additional=3, accept=True, **updates
):
    return {
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "expected_revision": service.workspace.current,
        "request_id": uuid.uuid4().hex,
        "additional_time": additional,
        "checkpoint_sha256": preview["checkpoint_sha256"],
        "accept_rollback": accept,
        **updates,
    }


def test_old_completed_case_without_exit_field_proof_can_be_explicitly_reverified_and_extended(
    form, tmp_path
):
    workspace, service, run, original, runtime = completed_service(
        tmp_path, form, legacy=True
    )
    try:
        source = tmp_path / original["active_attempt"]
        original_field = (source / "case/2/U").read_bytes()
        assert not (source / "native-fields.json").exists()
        assert (
            original["outcome"] == "completed"
            and original["result"]["fields_proof_sha256"] is None
        )
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert preview["can_continue"] and preview["proof_kind"] == "legacy_reverified"
        assert "before this check is unverified" in preview["verification_note"]
        assert service.queue.get(run["run_id"])["outcome"] == "completed"
        response = service.continue_saved(continuation_request(service, run, preview))
        eventually(
            lambda: (
                service.queue.get(response["runs"][0]["run_id"])["status"] == "finished"
            ),
            30,
        )
        assert response["checkpoint_time_s"] == 2 and response["end_time_s"] == 5
        assert (source / "case/2/U").read_bytes() == original_field
        assert not (source / "native-fields.json").exists()
        assert (
            next(
                c for c in runtime.calls if c.job_id == response["runs"][0]["run_id"]
            ).resume_time
            == 2
        )
    finally:
        service.close()
        workspace.close()


def test_additional_time_can_choose_a_new_valid_write_interval(form, tmp_path):
    workspace, service, run, _original, runtime = completed_service(tmp_path, form)
    try:
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        action = continuation_request(
            service, run, preview, additional=0.5, write_interval=0.5
        )
        response = service.continue_saved(action)
        eventually(
            lambda: (
                service.queue.get(response["runs"][0]["run_id"])["status"] == "finished"
            ),
            30,
        )
        assert response["end_time_s"] == 2.5
        assert response["runs"][0]["solver_settings"]["write_interval"] == 0.5
        context = next(
            c for c in runtime.calls if c.job_id == response["runs"][0]["run_id"]
        )
        assert context.resume_time == 2
        assert re.search(
            r"writeInterval\s+0\.5;",
            (context.case_dir / "system/controlDict").read_text(),
        )
    finally:
        service.close()
        workspace.close()


def test_disk_space_guard_does_not_publish_or_launch_a_continuation(
    form, tmp_path, monkeypatch
):
    workspace, service, run, _original, runtime = completed_service(tmp_path, form)
    try:
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        from collections import namedtuple

        usage = namedtuple("usage", "total used free")
        monkeypatch.setattr(
            "shipcfd.gui.execution.shutil.disk_usage", lambda _: usage(100, 99, 1)
        )
        with pytest.raises(Conflict, match="free disk space"):
            service.continue_saved(continuation_request(service, run, preview))
        assert len(workspace.state()["runs"]) == 1
        assert len(runtime.calls) == 2
    finally:
        service.close()
        workspace.close()


@pytest.mark.parametrize("cores", [1, 2])
def test_completed_two_seconds_add_three_then_two_reuses_flow_and_immutable_versions(
    form, tmp_path, cores
):
    form["n_cores"] = cores
    workspace, service, run, original, runtime = completed_service(tmp_path, form)
    try:
        source = tmp_path / original["active_attempt"] / "case"
        original_files = {
            p.relative_to(source).as_posix(): p.read_bytes()
            for p in source.rglob("*")
            if p.is_file()
        }
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert preview["can_continue"] and preview["checkpoint_time_s"] == 2
        assert preview["proof_kind"] == "guarded_exit"
        first_request = continuation_request(service, run, preview)
        first = service.continue_saved(first_request)
        eventually(
            lambda: (
                service.queue.get(first["runs"][0]["run_id"])["status"] == "finished"
            ),
            30,
        )
        assert service.continue_saved(first_request) == first
        new = first["runs"][0]
        state = service.queue.get(new["run_id"])
        assert state["outcome"] == "completed"
        assert first["checkpoint_time_s"] == 2 and first["end_time_s"] == 5
        assert new["case_id"] == run["run_id"] and new["case_version"] == 2
        assert load_run_record(tmp_path / new["record"]).spec.end_time == 5
        continued = next(c for c in runtime.calls if c.job_id == new["run_id"])
        assert continued.resume_time == 2 and continued.end_time == 5
        assert not (continued.case_dir / "1").exists()
        assert (continued.case_dir / ("processor0/2" if cores > 1 else "2")).is_dir()
        assert not (continued.case_dir / "0").exists()
        assert not any(
            c.phase == "mesh" and c.job_id == new["run_id"] for c in runtime.calls
        )
        control = (continued.case_dir / "system/controlDict").read_text()
        assert re.search(r"startFrom\s+latestTime;", control)
        assert re.search(r"endTime\s+5;", control)
        assert {
            p.relative_to(source).as_posix(): p.read_bytes()
            for p in source.rglob("*")
            if p.is_file()
        } == original_files
        next_preview = service.continuation_preview(
            {"run_id": new["run_id"], "input_sha256": new["input_sha256"]}
        )
        second = service.continue_saved(
            continuation_request(service, new, next_preview, additional=2)
        )
        eventually(
            lambda: (
                service.queue.get(second["runs"][0]["run_id"])["status"] == "finished"
            ),
            30,
        )
        assert second["checkpoint_time_s"] == 5 and second["end_time_s"] == 7
        assert len(workspace.state()["retained_runs"]) == 3
        last = next(c for c in runtime.calls if c.job_id == second["runs"][0]["run_id"])
        assert last.resume_time == 5
        assert (
            last.case_dir / "postProcessing/forces/0/force.dat"
        ).read_bytes() == original_files["postProcessing/forces/0/force.dat"]
        assert (last.case_dir / "postProcessing/forces/2/force.dat").is_file()
    finally:
        service.close()
        workspace.close()


def test_partial_rollback_requires_ack_and_retains_source_bytes_and_absolute_time(
    form, tmp_path
):
    workspace, service, run, original, runtime = completed_service(
        tmp_path, form, partial=True
    )
    try:
        source = tmp_path / original["active_attempt"] / "case"
        before = {
            p.relative_to(source).as_posix(): p.read_bytes()
            for p in source.rglob("*")
            if p.is_file()
        }
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert preview["checkpoint_time_s"] == 1 and preview["partial_times"] == ["2"]
        assert preview["requires_rollback_confirmation"]
        with pytest.raises(
            InputError, match="original partial writes and outputs are kept"
        ):
            service.continue_saved(
                continuation_request(service, run, preview, accept=False)
            )
        response = service.continue_saved(
            continuation_request(service, run, preview, additional=4)
        )
        eventually(
            lambda: (
                service.queue.get(response["runs"][0]["run_id"])["status"] == "finished"
            )
        )
        target = next(
            c.case_dir
            for c in runtime.calls
            if c.job_id == response["runs"][0]["run_id"]
        )
        assert response["checkpoint_time_s"] == 1 and response["end_time_s"] == 5
        assert not (target / "2").exists()
        assert (
            b"2 (-50" not in (target / "postProcessing/forces/0/force.dat").read_bytes()
        )
        assert {
            p.relative_to(source).as_posix(): p.read_bytes()
            for p in source.rglob("*")
            if p.is_file()
        } == before
    finally:
        service.close()
        workspace.close()


@pytest.mark.parametrize("mutation", ["fields", "request", "checkpoint_nonce"])
def test_stale_or_changed_checkpoint_cannot_publish_or_launch_new_version(
    form, tmp_path, mutation
):
    workspace, service, run, original, runtime = completed_service(tmp_path, form)
    try:
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        action = continuation_request(service, run, preview)
        attempt = tmp_path / original["active_attempt"]
        if mutation == "fields":
            (attempt / "case/2/U").write_text(
                saved_field_text("U", "2").replace("(1 0 0)", "(2 0 0)")
            )
        elif mutation == "request":
            (attempt / "request.json").write_bytes(
                (attempt / "request.json").read_bytes() + b"\n"
            )
        else:
            action["checkpoint_sha256"] = "0" * 64
        before = len(runtime.calls)
        with pytest.raises(Conflict, match="changed|stale"):
            service.continue_saved(action)
        assert len(runtime.calls) == before
        state = workspace.state()
        assert len(state.get("retained_runs", state["runs"])) == 1
    finally:
        service.close()
        workspace.close()


def _checkpoint_case(tmp_path, cores=1):
    case = tmp_path / "case"
    (case / "0.orig").mkdir(parents=True)
    (case / "0.orig/U").write_text(saved_field_text("U", "0"))
    write_saved_time(case, "1", cores)
    write_saved_time(case, "2", cores)
    return case


def _binary_vector(time_name, values, *, count=2):
    return (
        foam_header("U", "volVectorField", time_name, binary=True).encode()
        + f"dimensions [0 1 -1 0 0 0 0];\ninternalField nonuniform List<vector>\n{count}\n(".encode()
        + struct.pack("<" + "d" * len(values), *values)
        + b");\nboundaryField { hull { type zeroGradient; } }\n// ************************************************************************* //\n"
    )


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "binary_short",
        "binary_count",
        "nonfinite",
        "footer_forgery",
        "dimensions",
        "boundary_count",
        "wrong_location",
    ],
)
def test_real_ascii_binary_read_checks_reject_partial_latest_and_keep_previous(
    tmp_path, defect
):
    case = _checkpoint_case(tmp_path)
    path = case / "2/U"
    data = _binary_vector("2", [1, 0, 0, 2, 0, 0])
    if defect == "binary_short":
        data = _binary_vector("2", [1, 0, 0])
    elif defect == "binary_count":
        data = _binary_vector("2", [1, 0, 0, 2, 0, 0], count=3)
    elif defect == "nonfinite":
        data = _binary_vector("2", [1, 0, 0, float("nan"), 0, 0])
    elif defect == "footer_forgery":
        data = saved_field_text("U", "2").replace("} }", "}").encode()
    elif defect == "dimensions":
        data = data.replace(b"[0 1 -1 0 0 0 0]", b"[0 1 -1]")
    elif defect == "boundary_count":
        data = (
            saved_field_text("U", "2")
            .replace(
                "type zeroGradient;",
                "type fixedValue; value nonuniform List<vector> 1((0 0 0));",
            )
            .encode()
        )
    elif defect == "wrong_location":
        data = _binary_vector("1", [1, 0, 0, 2, 0, 0])
    path.write_bytes(data)
    before = path.read_bytes()
    checkpoint = inspect_checkpoint(case, 1)
    assert checkpoint["time"] == (1 if defect else 2)
    assert checkpoint["validation"] == "parsed-openfoam-fields/2"
    assert path.read_bytes() == before
    if defect:
        assert checkpoint["quarantine"] == ["2"]


def test_rank_mismatch_no_checkpoint_and_cooperative_parser_budget(tmp_path):
    case = _checkpoint_case(tmp_path, 2)
    (case / "processor1/2").rename(case / "processor1/2.0")
    assert inspect_checkpoint(case, 2)["time"] == 1
    for rank in range(2):
        (case / f"processor{rank}/1/U").write_text("truncated\n***** //\n")
    assert inspect_checkpoint(case, 2) is None
    pulses = 0

    def deadline():
        nonlocal pulses
        pulses += 1
        if pulses == 10:
            raise TimeoutError("synthetic cooperative deadline")

    with pytest.raises(TimeoutError):
        inspect_checkpoint(case, 2, deadline)


@pytest.mark.parametrize("location", ["2/uniform", "uniform"])
def test_saved_time_metadata_is_required_and_readable_for_every_checkpoint(
    tmp_path, location
):
    case = _checkpoint_case(tmp_path)
    time_file = case / "2/uniform/time"
    time_file.write_text(
        foam_header("time", "dictionary", location)
        + 'value 2; name "2"; index 200; deltaT 0.01; deltaT0 0.01;\n'
    )
    assert inspect_checkpoint(case, 1)["time"] == 2
    time_file.unlink()
    assert inspect_checkpoint(case, 1)["time"] == 1
    assert (case / "2/U").is_file()


@pytest.mark.parametrize("changed_time", ["1", "2"])
def test_guarded_full_proof_cache_reuses_only_unchanged_kernel_identities(
    form, tmp_path, monkeypatch, changed_time
):
    workspace, service, run, original, _runtime = completed_service(tmp_path, form)
    try:
        import shipcfd.local_jobs as jobs_module

        actual = jobs_module.solver_fields_inventory
        full_hashes = []

        def counted(case, check=None, **options):
            if not options.get("stat_only") and options.get("selected_paths") is None:
                full_hashes.append(str(case))
            return actual(case, check, **options)

        monkeypatch.setattr(jobs_module, "solver_fields_inventory", counted)
        request_body = {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        assert service.continuation_preview(request_body)["can_continue"]
        assert len(full_hashes) == 1
        assert service.continuation_preview(request_body)["can_continue"]
        assert len(full_hashes) == 1
        path = tmp_path / original["active_attempt"] / "case" / changed_time / "U"
        original_stat = path.stat()
        path.write_bytes(path.read_bytes().replace(b"(1 0 0)", b"(2 0 0)"))
        # Restoring mtime cannot bypass the kernel's changed ctime. Both the
        # selected write and earlier writes remain covered by the full proof.
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert not service.continuation_preview(request_body)["can_continue"]
        assert len(full_hashes) == 2
    finally:
        service.close()
        workspace.close()


def _owner(attempt, *, pid, start_ticks, boot_id):
    attempt.mkdir(exist_ok=True)
    (attempt / "native-owner.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "parent_pid": os.getpid(),
                "start_ticks": start_ticks,
                "boot_id": boot_id,
                "subreaper": True,
            }
        )
    )


def test_boot_change_proves_former_execution_absence_without_signalling_reused_pid(
    tmp_path,
):
    boot = str(uuid.uuid4())
    attempt, proc = tmp_path / "attempt", tmp_path / "proc"
    _owner(attempt, pid=os.getpid(), start_ticks=1, boot_id=boot)
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text(str(uuid.uuid4()))
    evidence = prove_process_absence(attempt, proc=proc)
    assert evidence["method"] == "boot_changed" and evidence["former_execution_absent"]
    assert evidence["owner_sha256"] == _sha(attempt / "native-owner.json")
    os.kill(os.getpid(), 0)


def test_live_former_guardian_blocks_recovery_and_is_never_signalled(tmp_path):
    # procfs can be mounted from an ancestor PID namespace in CI.
    program = "from pathlib import Path; import time; Path('child-ticks').write_text(Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]); time.sleep(30)"
    child = subprocess.Popen([sys.executable, "-c", program], cwd=tmp_path)
    try:
        eventually(lambda: (tmp_path / "child-ticks").exists())
        ticks = int((tmp_path / "child-ticks").read_text())
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        attempt = tmp_path / "attempt"
        _owner(attempt, pid=child.pid, start_ticks=ticks, boot_id=boot)
        with pytest.raises(ValueError, match="former guardian is still active"):
            prove_process_absence(attempt)
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "no_checkpoint",
        "mesh",
        "recovery_hash",
        "exit_hash",
        "newer_complete",
        "new_partial",
    ],
)
def test_crash_without_final_guardian_receipt_recovery_stays_explicit_and_honest(
    config_path, tmp_path, defect
):
    from shipcfd.run_record import prepare_run

    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = _sha(path)
    context_saved = []

    def interrupted(context, stop):
        if context.phase == "mesh":
            write_restart_mesh(context.case_dir)
            return StageResult(0, True, mesh_checks_passed=True)
        mesh_sha = synthetic_mesh_proof(context)
        context_saved.append(context)
        if defect != "no_checkpoint":
            write_saved_time(context.case_dir, "1")
        write_saved_time(context.case_dir, "2", complete=False)
        if defect == "exit_hash":
            fields_sha = synthetic_fields_proof(context, mesh_sha)
            (context.attempt_dir / "native-result.json").write_text(
                json.dumps(
                    {
                        "processes_stopped": True,
                        "mesh_proof_sha256": mesh_sha,
                        "fields_proof_sha256": fields_sha,
                    }
                )
            )
            (context.case_dir / "1/U").write_text(
                saved_field_text("U", "1").replace("(1 0 0)", "(2 0 0)")
            )
        raise RuntimeError("synthetic abrupt service/guardian loss")

    with LocalJobs(tmp_path, interrupted, runner_identity="synthetic/crash") as queue:
        run = queue.submit(path, expected_sha256=digest, key="start", until="solve")
        queue.run_next()
        with pytest.raises(JobError, match="abrupt"):
            queue.run_next()
    context = context_saved[0]
    owner_path = context.attempt_dir / "native-owner.json"
    owner = json.loads(owner_path.read_text())
    evidence = {
        "schema": "shipcfd.process-absence/1",
        "former_execution_absent": True,
        "method": "boot_changed",
        "previous_boot_id": owner["boot_id"],
        "observed_boot_id": str(uuid.uuid4()),
        "owner_sha256": _sha(owner_path),
        "workspace_writer_lock_held": True,
    }
    if defect == "mesh":
        (context.case_dir / "constant/polyMesh/owner").write_text("changed mesh")
    with LocalJobs(tmp_path, interrupted, runner_identity="synthetic/crash") as queue:
        assert queue.get(run["job_id"])["status"] == "recovery_required"
        assert (
            queue.continuation_preview(run["job_id"], expected_sha256=digest)[
                "next_action"
            ]
            == "recover"
        )
        with pytest.raises(JobError, match="verified absence"):
            queue.resolve_interrupted(
                run["job_id"], processes_confirmed_absent=False, note="not proved"
            )
        assert not list(context.attempt_dir.glob("recovery-fields-*.json"))
        recovered = queue.resolve_interrupted(
            run["job_id"],
            processes_confirmed_absent=True,
            note="synthetic boot-change receipt",
            absence_evidence=evidence,
        )
        assert (
            recovered["status"] == "finished" and recovered["outcome"] == "interrupted"
        )
        assert queue.run_next() is None  # Recovery never automatically launches.
        assert (context.case_dir / "2/U").read_text() == "truncated"
        preview = queue.continuation_preview(run["job_id"], expected_sha256=digest)
        if defect in {"no_checkpoint", "mesh", "exit_hash"}:
            assert (
                recovered["result"]["checkpoint"] == "unavailable"
                and not preview["can_continue"]
            )
        else:
            assert preview["can_continue"] and preview["checkpoint_time_s"] == 1
            assert preview["proof_kind"] == "recovered_after_process_absence"
            assert "pre-crash" in preview["verification_note"]
            assert recovered["result"]["fields_proof_sha256"] is None
            proof_path = (
                context.attempt_dir
                / recovered["resume_candidate"]["recovery_proof_path"]
            )
            assert (
                json.loads(proof_path.read_text())["scope"] == "selected-checkpoint/1"
            )
            if defect == "recovery_hash":
                (context.case_dir / "1/U").write_text(
                    saved_field_text("U", "1").replace("(1 0 0)", "(2 0 0)")
                )
                assert not queue.continuation_preview(
                    run["job_id"], expected_sha256=digest
                )["can_continue"]
            elif defect in {"newer_complete", "new_partial"}:
                write_saved_time(
                    context.case_dir,
                    "2" if defect == "newer_complete" else "3",
                    complete=defect == "newer_complete",
                )
                assert not queue.continuation_preview(
                    run["job_id"], expected_sha256=digest
                )["can_continue"]


def test_real_service_guardian_loss_without_final_receipt_keeps_a_recoverable_write(
    native, runtime_environment, config_path, tmp_path
):
    """Real killed test-owned processes; utilities and reboot receipt synthetic."""
    import yaml

    from shipcfd.run_record import prepare_run

    configuration = yaml.safe_load(config_path.read_text())
    configuration["mesh"]["preset"] = "fine-fs-coarse"
    config_path.write_text(yaml.safe_dump(configuration))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = _sha(path)
    program = """import sys
from pathlib import Path
from shipcfd.local_jobs import LocalJobs
from shipcfd.native_runtime import NativeRuntime
runtime=NativeRuntime(enabled=True)
assert runtime.info['preflight_passed'], runtime.info
with LocalJobs(Path(sys.argv[1]),runtime,runner_identity=runtime.identity) as queue:
    queue.submit(Path(sys.argv[2]),expected_sha256=sys.argv[3],key='sudden-loss',until='solve')
    queue.run_next()
    queue.run_next()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", program, str(tmp_path), str(path), digest],
        env={**runtime_environment, "CFD_HOLD": "1", "CFD_WRITE_CHECKPOINT": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    guardian_pid = None
    guardian_stopped = False
    try:
        eventually(
            lambda: list((path.parent / "solve").glob("*/case/solver.started")), 30
        )
        attempt = next(
            (path.parent / "solve").glob("*/case/solver.started")
        ).parent.parent
        owner = json.loads((attempt / "native-owner.json").read_text())
        guardian_pid = owner["pid"]
        solver_pid = int((attempt / "case/solver.started").read_text())
        # Stop the still-owned guardian before killing its child, so neither
        # PID can be reused before our one signal to that process. Killing the
        # service and stopped guardian models losing both before a final seal.
        os.kill(guardian_pid, signal.SIGSTOP)
        guardian_stopped = True
        os.kill(solver_pid, signal.SIGKILL)
        child.kill()
        os.kill(guardian_pid, signal.SIGKILL)
        guardian_stopped = False
        guardian_pid = None
        child.communicate(timeout=10)
        assert not (attempt / "native-result.json").exists()
        assert not (attempt / "native-fields.json").exists()
        assert (attempt / "native-mesh-receipt.json").is_file()
        # The runtime boot-change receipt is injected because a unit test must
        # not reboot its host. Every CFD-related process above was test-owned.
        evidence = {
            "schema": "shipcfd.process-absence/1",
            "former_execution_absent": True,
            "method": "boot_changed",
            "previous_boot_id": owner["boot_id"],
            "observed_boot_id": str(uuid.uuid4()),
            "owner_sha256": _sha(attempt / "native-owner.json"),
            "workspace_writer_lock_held": True,
        }
        with LocalJobs(tmp_path, native, runner_identity=native.identity) as queue:
            state = queue.snapshot()[0]
            assert state["status"] == "recovery_required"
            recovered = queue.resolve_interrupted(
                state["job_id"],
                processes_confirmed_absent=True,
                note="test-owned processes killed; simulated reboot absence receipt",
                absence_evidence=evidence,
            )
            assert recovered["outcome"] == "interrupted"
            assert recovered["resume_candidate"]["checkpoint"]["time"] == 1
            assert (
                recovered["resume_candidate"]["proof_kind"]
                == "recovered_after_process_absence"
            )
            assert queue.run_next() is None
            queue.continue_solve(
                state["job_id"], expected_sha256=digest, key="explicit-continue"
            )
            done = queue.run_next()
            assert done["outcome"] == "completed"
            request_record = json.loads(
                (tmp_path / done["active_attempt"] / "request.json").read_text()
            )
            assert request_record["restart_controls"]["checkpoint_time"] == 1
            assert [
                c["log"]
                for c in json.loads(
                    (
                        tmp_path / done["active_attempt"] / "native-result.json"
                    ).read_text()
                )["commands"]
            ] == ["log.interFoam"]
    finally:
        if guardian_stopped and guardian_pid is not None:
            os.kill(guardian_pid, signal.SIGCONT)
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)
