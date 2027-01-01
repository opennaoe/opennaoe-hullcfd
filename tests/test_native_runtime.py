# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Real child processes and explicitly synthetic OpenFOAM utility stand-ins."""

from __future__ import annotations

import dataclasses
import inspect
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path

from unittest.mock import patch

import pytest

from shipcfd.execution_results import capture_execution, reproduction_bundle
from shipcfd.gui.__main__ import Server
from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.workspace import Conflict, InputError, PreparationWorkspace
from shipcfd.local_jobs import LocalJobs, StageContext
from shipcfd.native_runtime import (
    PROGRAMS,
    RECONSTRUCTION_STATUS,
    NativeRuntime,
    guarded,
    log_end,
)
from shipcfd.run_record import load_run_record, prepare_run
from tests._foam_fields import foam_header, saved_field_text, write_restart_mesh
from tests.test_local_gui import authorized, http, request

pytest_plugins = ("tests.test_run_record", "tests.test_local_gui")

STANDIN = """import os, pathlib, re, sys, time
name = pathlib.Path(sys.argv[0]).name
if "--version" in sys.argv or (name != "mpirun" and "-help" in sys.argv):
    print("Open MPI 4.1.6" if name == "mpirun" else "Using: OpenFOAM-" + os.environ.get("CFD_VERSION", "2412") + " (synthetic test runtime)")
    sys.exit(0)
if name == "mpirun":
    if os.environ.get("CFD_FAIL_MPI_LAUNCH"):
        print("synthetic MPI rank launch failed", flush=True)
        sys.exit(7)
    if os.environ.get("CFD_MPI_TEARDOWN") == pathlib.Path(sys.argv[5]).name:
        # Open MPI's report after the utility ended ,
        # printed as the test gives it; mpirun's exit code too.
        import subprocess
        subprocess.call(sys.argv[5:])
        print("Finalising parallel run", flush=True)
        print(os.environ["CFD_MPI_TEARDOWN_TEXT"], flush=True)
        sys.exit(int(os.environ.get("CFD_MPI_TEARDOWN_CODE", "1")))
    os.execv(sys.argv[5], sys.argv[5:])
print("SYNTHETIC TEST OUTPUT: " + name, flush=True)
if name == "snappyHexMesh" and os.environ.get("CFD_MEMORY_DIAGNOSTIC"):
    print("new cannot satisfy memory request.", flush=True)
    if os.environ["CFD_MEMORY_DIAGNOSTIC"] == "abort":
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.abort()
if name == os.environ.get("CFD_FAIL_COMMAND"):
    print("End", flush=True)
    sys.exit(7)
if name == "decomposePar":
    text = pathlib.Path("system/decomposeParDict").read_text()
    ranks = int(re.search(r"numberOfSubdomains\\s+(\\d+)", text)[1])
    for rank in range(ranks):
        write_restart_mesh(pathlib.Path(f"processor{rank}"))
if name == "blockMesh":
    write_restart_mesh(pathlib.Path('.'))
if name == "snappyHexMesh" and os.environ.get("CFD_SNAPPY_REWRITES"):
    # snappyHexMesh -overwrite rewrites every processor mesh.
    for parent in pathlib.Path('.').glob('processor*'):
        mesh = parent / "constant/polyMesh"
        mesh.mkdir(parents=True, exist_ok=True)
        for part in ("points", "faces", "owner", "neighbour", "boundary"):
            text = (mesh / part).read_text() if (mesh / part).exists() else foam_header(part, "faceList") + "0()\\n"
            (mesh / part).write_text(text + "// rewritten by the synthetic snappyHexMesh\\n")
if name == "snappyHexMesh":
    print("patch faces layers overall thickness\\n target mesh [m] [%]\\n----- ----- ----- ----- --- ---\\nhull 1000 5 5 0.01 100\\n")
if name == "snappyHexMesh" and os.environ.get("CFD_MPI_TEARDOWN"):
    print("Finished meshing without any errors\\nFinished meshing in = 1.0 s.", flush=True)
if name == "checkMesh" and not os.environ.get("CFD_NO_VERDICT"):
    print("Mesh OK.")
if name == "interFoam":
    if os.environ.get("CFD_KILLED_RANK"):
        print("mpirun noticed that process rank " + os.environ["CFD_KILLED_RANK"] + " with PID 0 exited on signal 9 (Killed).", flush=True)
        sys.exit(137)
    def write_checkpoint(checkpoint_time, stored=None):
        parents = list(pathlib.Path('.').glob('processor*')) or [pathlib.Path('.')]
        for parent in parents:
            folder = parent / checkpoint_time
            folder.mkdir(exist_ok=True)
            for field in pathlib.Path('0.orig').iterdir():
                if field.is_file():
                    cls = re.search(r'class\\s+(\\w+)', field.read_text())[1]
                    (folder / field.name).write_text(saved_field_text(field.name, checkpoint_time, cls))
            uniform = folder / 'uniform'
            uniform.mkdir(exist_ok=True)
            (uniform / 'time').write_text(foam_header('time', 'dictionary', checkpoint_time + '/uniform') + f'value {stored or checkpoint_time}; name "{checkpoint_time}"; index {int(float(checkpoint_time)*100)}; deltaT 0.01; deltaT0 0.01;')
    if os.environ.get("CFD_WRITE_CHECKPOINT"):
        write_checkpoint(os.environ.get('CFD_CHECKPOINT_TIME', '1'))
    if os.environ.get("CFD_WRITE_FORCES"):
        folder = pathlib.Path("postProcessing/forces/0")
        folder.mkdir(parents=True)
        with (folder / "force.dat").open("w") as stream:
            stream.write("# SYNTHETIC TEST FORCE HISTORY\\n")
            for i in range(1,1201):
                stream.write(f"{i/120} (-50 0 0) (-30 0 0) (-20 0 0)\\n")
    if os.environ.get("CFD_TIME_LOOP"):
        # OpenFOAM's time loop as far as a Stop needs it. The controls are read
        # again only when their file time is later than the one read by more than the skew
        # (fileMonitor::checkFiles), and "stopAt writeNow" makes the next step the last one,
        # which is written (Time::operator++). CFD_TIME_LOOP is the step in simulated time.
        control = pathlib.Path("system/controlDict")
        read_at, skew = control.stat().st_mtime, float(os.environ.get("CFD_SKEW", "10"))
        value, step, last = 0.0, float(os.environ["CFD_TIME_LOOP"]), False
        # CFD_SAVE_AT_STEPS: steps written as scheduled saves. CFD_NATURAL_END: the loop
        # also ends by itself, without writing its last step, once "end.naturally" exists.
        steps, natural, scheduled = 0, False, os.environ.get("CFD_SAVE_AT_STEPS", "").split(",")
        pathlib.Path("solver.starting").write_text(str(os.getpid()))
        pathlib.Path("solver.starting").replace("solver.started")
        while not (last or natural):
            modified = control.stat().st_mtime
            if not os.environ.get("CFD_IGNORE_CONTROLS") and modified > read_at + skew:
                read_at = modified
                last = bool(re.search(r"(?m)^stopAt\\s+writeNow\\s*;", control.read_text()))
            # As in OpenFOAM, a time is named with six significant digits, in the log and for
            # its directory, while uniform/time stores its value in full.
            value, steps = round(value + step, 10), steps + 1
            print(f"Time = {value:g}", flush=True)
            if str(steps) in scheduled:
                write_checkpoint(f"{value:g}", repr(value))
            time.sleep(float(os.environ.get("CFD_STEP_WALL", "0.05")))
            natural = bool(os.environ.get("CFD_NATURAL_END")) and pathlib.Path("end.naturally").exists()
        if last:
            write_checkpoint(f"{value:g}", repr(value))
    elif os.environ.get("CFD_HOLD"):
        pathlib.Path("solver.starting").write_text(str(os.getpid()))
        pathlib.Path("solver.starting").replace("solver.started")
        while True: time.sleep(.05)
    else:
        print("Time = " + os.environ.get("CFD_FINAL_TIME", "10"))
if name != os.environ.get("CFD_NO_END_COMMAND"):
    print("End", flush=True)
"""
STANDIN = (
    "import pathlib\n"
    + "\n".join(
        inspect.getsource(f)
        for f in (foam_header, write_restart_mesh, saved_field_text)
    )
    + "\n"
    + STANDIN
)


def eventually(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.025)
    assert predicate()


@pytest.fixture
def runtime_environment(tmp_path):
    binary = tmp_path / "standin-bin"
    binary.mkdir()
    for name in (*PROGRAMS, "mpirun"):
        path = binary / name
        path.write_text(f"#!{sys.executable}\n" + STANDIN)
        path.chmod(0o755)
    return {**os.environ, "PATH": str(binary)}


@pytest.fixture
def native(runtime_environment):
    runtime = NativeRuntime(enabled=True, environment=runtime_environment)
    assert runtime.info["preflight_passed"], runtime.info["detail"]
    # A Stop asks the solver to save its time step and waits for it to end.
    # The CFD_HOLD stand-in is a solver that never answers; the wait for it is kept
    # short here. The request itself is made as in the application.
    runtime.save_on_stop_s = 0.3
    return runtime


@pytest.fixture
def stage(config_path, tmp_path):
    record = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    loaded = load_run_record(record)
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    return StageContext(
        loaded.data["run_id"],
        "mesh",
        attempt,
        loaded.case_dir,
        record,
        1,
        120.0,
        10.0,
        1,
    )


def test_preflight_is_explicit_and_missing_runtime_disables_launch():
    assert NativeRuntime(environment={"PATH": ""}).info["preflight_passed"] is False
    runtime = NativeRuntime(enabled=True, environment={"PATH": ""})
    assert not runtime.info["preflight_passed"]
    assert "missing" in runtime.info["detail"]


def test_guarded_child_pwd_matches_case_instead_of_inherited_download_folder(tmp_path):
    directory = tmp_path / "receipt"
    directory.mkdir()
    case = tmp_path / "case"
    case.mkdir()
    environment = {**os.environ, "PWD": str(tmp_path / "download with spaces Δ")}
    result = guarded(
        directory,
        case,
        [
            {
                "argv": [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['PWD']); print(os.getcwd())",
                ],
                "log": "working-directory.log",
                "timeout": 5,
            }
        ],
        {},
        environment,
        threading.Event(),
    )
    assert result["returncode"] == 0 and result["processes_stopped"] is True
    assert (case / "working-directory.log").read_text().splitlines() == [
        str(case),
        str(case),
    ]
    assert environment["PWD"].endswith("download with spaces Δ")


def test_wrong_runtime_banner_is_not_accepted(runtime_environment):
    runtime_environment["CFD_VERSION"] = "2506"
    runtime = NativeRuntime(enabled=True, environment=runtime_environment)
    assert not runtime.info["preflight_passed"]
    assert "required OpenFOAM v2412" in runtime.info["detail"]


def test_mpi_version_alone_cannot_qualify_a_broken_rank_launcher(runtime_environment):
    runtime_environment["CFD_FAIL_MPI_LAUNCH"] = "1"
    runtime = NativeRuntime(enabled=True, environment=runtime_environment)
    assert runtime.info["preflight_passed"] is False
    assert "synthetic MPI rank launch failed" in runtime.info["detail"]


def test_preflight_requires_an_actual_guarded_mpi_utility_launch(native):
    assert native.info["mpi_launch_checked"] is True


@pytest.mark.parametrize("cores", [1, 2])
def test_native_commands_require_individual_success_and_explicit_mesh_evidence(
    native, stage, cores
):
    stage = dataclasses.replace(stage, n_cores=cores)
    decomposition = stage.case_dir / "system/decomposeParDict"
    decomposition.write_text(
        re.sub(
            r"numberOfSubdomains\s+\d+",
            f"numberOfSubdomains {cores}",
            decomposition.read_text(),
        )
    )
    result = native(stage, threading.Event())
    assert result.processes_stopped and result.returncode == 0
    assert result.mesh_checks_passed is True
    evidence = json.loads((stage.attempt_dir / "native-evidence.json").read_text())
    commands = evidence["process"]["commands"]
    assert len(commands) == (5 if cores > 1 else 4)
    reconstruction = evidence["mesh_reconstruction"]
    record = stage.case_dir / RECONSTRUCTION_STATUS
    if cores > 1:
        # Acceptance commands end with the parallel checkMesh; the serial
        # global copy ran afterwards in its own guardian and succeeded.
        assert [Path(entry["argv"][0]).name for entry in commands] == [
            "surfaceFeatureExtract",
            "blockMesh",
            "decomposePar",
            "mpirun",
            "mpirun",
        ]
        assert "checkMesh" in Path(commands[-1]["argv"][5]).name
        assert reconstruction["status"] == "succeeded"
        assert [
            (Path(entry["argv"][0]).name, entry["argv"][1:], entry["returncode"])
            for entry in reconstruction["process"]["commands"]
        ] == [("reconstructParMesh", ["-constant"], 0)]
        assert record.read_text() == "succeeded\n"
        assert "unavailable" not in result.detail
    else:
        assert reconstruction["status"] == "not_required" and not record.exists()
    assert any("-parallel" in entry["argv"] for entry in commands) == (cores > 1)
    if cores > 1:
        assert all(
            entry["argv"][entry["argv"].index("--host") + 1] == f"localhost:{cores}"
            for entry in commands
            if "--host" in entry["argv"]
        )
    assert evidence["mesh_gate"]["coverage_pct"] == 100
    assert evidence["runtime"]["supported_runtime_verified"] is False
    assert (stage.case_dir / ("processor0/0/U" if cores > 1 else "0/U")).is_file()
    assert all(x["sha256"] for x in evidence["logs"])
    assert (stage.attempt_dir / "native-owner.json").is_file()
    solve = stage.attempt_dir.parent / "solve-command-path"
    solve.mkdir()
    result = native(
        dataclasses.replace(stage, phase="solve", attempt_dir=solve), threading.Event()
    )
    assert result.returncode == 0 and result.normal_end_reached
    commands = json.loads((solve / "native-evidence.json").read_text())["process"][
        "commands"
    ]
    assert any("-parallel" in entry["argv"] for entry in commands) == (cores > 1)
    assert (stage.case_dir / "log.reconstructPar").exists() == (cores > 1)
    fields = json.loads((solve / "native-evidence.json").read_text())[
        "fields_reconstruction"
    ]
    assert fields["status"] == ("reconstructed" if cores > 1 else "not_required")
    assert "unavailable" not in result.detail


@pytest.mark.parametrize(
    "failed", ["surfaceFeatureExtract", "snappyHexMesh", "checkMesh"]
)
def test_nonzero_utility_cannot_be_overridden_by_end_log(native, stage, failed):
    native.environment["CFD_FAIL_COMMAND"] = failed
    result = native(stage, threading.Event())
    assert result.processes_stopped and result.returncode == 7
    assert result.mesh_checks_passed is not True
    assert not (stage.case_dir / "log.interFoam").exists()


def test_failed_mesh_reconstruction_after_acceptance_does_not_block_it(native, stage):
    """Acceptance comes from the parallel checkMesh and the gate only.

    Synthetic utility stand-ins; this tests orchestration, not OpenFOAM.
    """
    stage = dataclasses.replace(stage, n_cores=2)
    (stage.case_dir / "system/decomposeParDict").write_text("numberOfSubdomains 2;\n")
    native.environment["CFD_FAIL_COMMAND"] = "reconstructParMesh"
    result = native(stage, threading.Event())
    assert result.processes_stopped and result.returncode == 0
    assert result.mesh_checks_passed is True
    assert "Reconstructed mesh unavailable for display" in result.detail
    evidence = json.loads((stage.attempt_dir / "native-evidence.json").read_text())
    assert evidence["mesh_gate"]["passed"] is True
    assert evidence["mesh_reconstruction"]["status"] == "failed"
    assert evidence["mesh_reconstruction"]["process"]["returncode"] == 7
    assert "reconstructParMesh" not in json.dumps(evidence["process"]["commands"])
    assert (stage.case_dir / "log.checkMesh").is_file()
    assert (stage.case_dir / RECONSTRUCTION_STATUS).read_text() == "failed\n"

    # Display-only contract: the solve that ended normally stays
    # successful; reconstructPar is skipped and the fields are reported as
    # unavailable, apart from the outcome; processor results are kept.
    native.environment.pop("CFD_FAIL_COMMAND")
    solve = stage.attempt_dir.parent / "solve-after-failed-reconstruction"
    solve.mkdir()
    result = native(
        dataclasses.replace(stage, phase="solve", attempt_dir=solve), threading.Event()
    )
    assert result.processes_stopped and result.returncode == 0
    assert result.normal_end_reached is True
    assert "Reconstructed mesh and fields unavailable" in result.detail
    assert "reconstructParMesh -constant step did not succeed" in result.detail
    evidence = json.loads((solve / "native-evidence.json").read_text())
    assert evidence["fields_reconstruction"]["status"] == "unavailable"
    assert evidence["fields_reconstruction"]["mesh_record"] == "failed"
    assert evidence["process"]["skipped"][0]["log"] == "log.reconstructPar"
    assert (stage.case_dir / "log.interFoam").is_file()
    assert not (stage.case_dir / "log.reconstructPar").exists()
    assert (stage.case_dir / "processor0/constant/polyMesh").is_dir()
    # A recorded failure is not retried by the solve.
    assert "reconstructParMesh" not in solve_command_names(solve)
    assert (stage.case_dir / RECONSTRUCTION_STATUS).read_text() == "failed\n"


def test_rejected_mesh_is_not_reconstructed(native, stage):
    stage = dataclasses.replace(stage, n_cores=2)
    (stage.case_dir / "system/decomposeParDict").write_text("numberOfSubdomains 2;\n")
    native.environment["CFD_FAIL_COMMAND"] = "checkMesh"
    result = native(stage, threading.Event())
    assert result.returncode == 7 and result.mesh_checks_passed is not True
    evidence = json.loads((stage.attempt_dir / "native-evidence.json").read_text())
    assert evidence["mesh_reconstruction"]["status"] == "not_run"
    assert not (stage.case_dir / "log.reconstructParMesh").exists()
    assert not (stage.case_dir / RECONSTRUCTION_STATUS).exists()
    assert not (stage.attempt_dir / "mesh-reconstruction").exists()


def unrecorded_parallel_mesh(native, stage):
    """An accepted parallel mesh as an older version left it: no record.

    Its log.reconstructParMesh stays, as an attempt meshed before this record
    existed would have it; the stand-ins test orchestration, not OpenFOAM.
    """
    stage = dataclasses.replace(stage, n_cores=2)
    (stage.case_dir / "system/decomposeParDict").write_text("numberOfSubdomains 2;\n")
    assert native(stage, threading.Event()).mesh_checks_passed is True
    (stage.case_dir / RECONSTRUCTION_STATUS).unlink()
    earlier = (stage.case_dir / "log.reconstructParMesh").read_text()
    solve = stage.attempt_dir.parent / f"solve-{uuid.uuid4().hex}"
    solve.mkdir()
    return dataclasses.replace(stage, phase="solve", attempt_dir=solve), earlier


def solve_command_names(attempt):
    commands = json.loads((attempt / "native-evidence.json").read_text())["process"][
        "commands"
    ]
    return [
        Path(c["argv"][5] if Path(c["argv"][0]).name == "mpirun" else c["argv"][0]).name
        for c in commands
    ]


def test_unrecorded_mesh_gets_its_copy_once_then_reconstructpar_proceeds(native, stage):
    solve, earlier = unrecorded_parallel_mesh(native, stage)
    result = native(solve, threading.Event())
    assert result.processes_stopped and result.returncode == 0, result.detail
    assert result.normal_end_reached is True
    names = solve_command_names(solve.attempt_dir)
    assert names[0] == "reconstructParMesh"  # before initialization and the seal
    assert names.index("reconstructParMesh") < names.index("setFields")
    assert names[-1] == "reconstructPar"
    assert (solve.case_dir / RECONSTRUCTION_STATUS).read_text() == "succeeded\n"
    assert (solve.case_dir / "log.reconstructParMesh.earlier").read_text() == earlier
    evidence = json.loads((solve.attempt_dir / "native-evidence.json").read_text())
    assert evidence["fields_reconstruction"]["status"] == "reconstructed"
    mesh = json.loads((solve.attempt_dir / "native-mesh.json").read_text())
    first = mesh["initialization_commands"][0]
    assert Path(first["argv"][0]).name == "reconstructParMesh"


def test_unrecorded_mesh_whose_copy_fails_keeps_solve_success_fields_unavailable(
    native, stage
):
    solve, _ = unrecorded_parallel_mesh(native, stage)
    native.environment["CFD_FAIL_COMMAND"] = "reconstructParMesh"
    result = native(solve, threading.Event())
    assert result.processes_stopped and result.returncode == 0
    assert result.normal_end_reached is True
    assert "Reconstructed mesh and fields unavailable" in result.detail
    names = solve_command_names(solve.attempt_dir)
    assert names[0] == "reconstructParMesh" and "interFoam" in names
    assert "reconstructPar" not in names
    assert (solve.case_dir / RECONSTRUCTION_STATUS).read_text() == "failed\n"
    evidence = json.loads((solve.attempt_dir / "native-evidence.json").read_text())
    assert evidence["fields_reconstruction"]["status"] == "unavailable"


def test_queue_accepts_mesh_whose_reconstruction_failed_and_solve_completes(
    native, form, workspace
):
    """Through the queue: accepted, inventoried, solve completed, fields unavailable."""
    form.update(mesh_preset="fine-fs-coarse", n_cores=2, fn_sweep=[0.2])
    run = workspace.prepare(request(form))["runs"][0]
    native.environment["CFD_FAIL_COMMAND"] = "reconstructParMesh"
    with LocalJobs(workspace.path, native, runner_identity=native.identity) as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="reconstruction-check",
            until="solve",
        )
        state = queue.run_next()
        assert state["accepted_mesh"] is not None and state["mesh_attempts"] == 1
        assert state["phase"] == "solve" and state["status"] == "queued"
        assert state["result"]["mesh_checks_passed"] is True
        assert "Reconstructed mesh unavailable for display" in state["result"]["detail"]
        assert any(
            f["path"].endswith("/case/" + RECONSTRUCTION_STATUS)
            for f in state["accepted_mesh"]["files"]
        )
        native.environment.pop("CFD_FAIL_COMMAND")
        state = queue.run_next()
        assert state["status"] == "finished" and state["outcome"] == "completed"
        assert state["result"]["processes_stopped"] is True
        assert "Reconstructed mesh and fields unavailable" in state["result"]["detail"]
        # The execution record and its export say so apart from the outcome.
        root = capture_execution(workspace.path, state)
        execution = json.loads((root / "execution.json").read_text())
        assert execution["outcome"] == "completed"
        assert execution["fields_reconstruction"]["status"] == "unavailable"
        record = workspace.path / run["record"]
        with zipfile.ZipFile(
            io.BytesIO(reproduction_bundle(record, root.name))
        ) as bundle:
            manifest = json.loads(bundle.read("bundle-manifest.json"))
            assert manifest["fields_reconstruction"]["status"] == "unavailable"
            assert (
                "Reconstructed mesh and fields: unavailable"
                in bundle.read("REPRODUCE.txt").decode()
            )


@pytest.mark.parametrize("allocation", [True, False])
def test_allocation_abort_stops_mesh_retry_but_other_failure_keeps_fallback(
    native, form, workspace, allocation
):
    """Actual stand-in child exits exercise native evidence and durable queue."""
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.2])
    run = workspace.prepare(request(form))["runs"][0]
    if allocation:
        native.environment["CFD_MEMORY_DIAGNOSTIC"] = "abort"
    else:
        native.environment["CFD_FAIL_COMMAND"] = "snappyHexMesh"
    with LocalJobs(workspace.path, native, runner_identity=native.identity) as queue:
        queue.submit(
            workspace.path / run["record"],
            expected_sha256=run["input_sha256"],
            key="memory-check",
        )
        state = queue.run_next()
        assert state["result"]["retry_allowed"] is not allocation
        assert state["result"]["processes_stopped"] is True
        assert state["accepted_mesh"] is None
        if allocation:
            assert state["status"] == "finished" and state["outcome"] == "failed"
            assert state["result"]["returncode"] == -6
            assert "memory allocation failure" in state["result"]["detail"]
            assert queue.run_next() is None
        else:
            assert state["status"] == "queued"
            state = queue.run_next()
            assert state["mesh_attempts"] == 2
    with LocalJobs(workspace.path, native, runner_identity=native.identity) as queue:
        restored = queue.get(run["run_id"])
        assert restored["status"] == "finished" and restored["outcome"] == "failed"
        assert restored["mesh_attempts"] == (1 if allocation else 2)
        assert queue.run_next() is None


@pytest.mark.parametrize("later_failure", [False, True])
def test_successful_utility_memory_text_does_not_disable_a_later_retry(
    native, stage, later_failure
):
    native.environment["CFD_MEMORY_DIAGNOSTIC"] = "message-only"
    if later_failure:
        native.environment["CFD_FAIL_COMMAND"] = "checkMesh"
    result = native(stage, threading.Event())
    assert result.retry_allowed is True
    assert "memory allocation failure" not in result.detail
    assert result.returncode == (7 if later_failure else 0)


@pytest.mark.parametrize("scope", ["/proc/vmstat:oom_kill", "/parent/memory.events", "/parent/sibling/memory.events"])
@pytest.mark.parametrize("allocation", [False, True])
def test_shared_oom_activity_cannot_attribute_victim_or_change_mesh_retry(native, stage, monkeypatch, scope, allocation):
    import shipcfd.native_runtime as module

    original = module.guarded

    def with_unrelated_activity(*args, **kwargs):
        result = original(*args, **kwargs)
        failed = next(c for c in reversed(result["commands"]) if c.get("returncode") not in (None, 0))
        failed.update(kernel_oom_observed=True, kernel_oom_before={scope: 2}, kernel_oom_after={scope: 3})
        return result

    monkeypatch.setattr(module, "guarded", with_unrelated_activity)
    if allocation:
        native.environment["CFD_MEMORY_DIAGNOSTIC"] = "abort"
    else:
        native.environment["CFD_FAIL_COMMAND"] = "snappyHexMesh"
    result = native(stage, threading.Event())
    assert result.retry_allowed is not allocation
    assert "Linux recorded an out-of-memory kill while" not in result.detail
    assert ("memory allocation failure" in result.detail) is allocation


def test_missing_checkmesh_verdict_cannot_pass(native, stage):
    native.environment["CFD_NO_VERDICT"] = "1"
    result = native(stage, threading.Event())
    assert result.returncode == 0 and result.processes_stopped
    assert result.mesh_checks_passed is False
    assert "verdict" in result.detail


def test_missing_normal_utility_end_blocks_later_commands(native, stage):
    native.environment["CFD_NO_END_COMMAND"] = "blockMesh"
    result = native(stage, threading.Event())
    assert result.processes_stopped and result.returncode != 0
    assert "End marker" in result.detail
    assert not (stage.case_dir / "log.decomposePar").exists()


@pytest.mark.parametrize(
    "last,completed", [("10", True), ("9.5", False), ("nan", False)]
)
def test_solve_completion_requires_requested_time(
    native, stage, tmp_path, last, completed
):
    assert native(stage, threading.Event()).mesh_checks_passed
    target = tmp_path / "solve"
    target.mkdir()
    native.environment["CFD_FINAL_TIME"] = last
    result = native(
        dataclasses.replace(stage, phase="solve", attempt_dir=target), threading.Event()
    )
    assert result.returncode == 0 and result.processes_stopped
    assert result.normal_end_reached is completed
    assert result.checkpoint == "unverified"


def test_changed_executable_blocks_launch(native, stage):
    path = Path(native.executables["interFoam"])
    path.write_text(path.read_text() + "\n# modified\n")
    result = native(stage, threading.Event())
    assert result.processes_stopped and result.returncode is None
    assert "executable changed" in result.detail
    assert not (stage.case_dir / "log.surfaceFeatureExtract").exists()


def test_streamed_log_requires_end_after_last_time(tmp_path):
    path = tmp_path / "log"
    for text in (
        "Time = 10\n",
        "End\nTime = 10\n",
        "Time = 10\nFOAM FATAL ERROR\nEnd\n",
    ):
        path.write_text(text)
        assert log_end(path)[0] is False
    path.write_text("Time = 10\nTime = nan\nEnd\n")
    assert not __import__("math").isfinite(log_end(path)[1])


def test_guardian_kills_escaped_term_ignoring_descendant(tmp_path):
    child = tmp_path / "escaped.py"
    child.write_text(
        "import os,signal,time\nos.setsid()\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen('escaped.pid','w').write(str(os.getpid()))\nwhile True: time.sleep(.1)\n"
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess,sys,time\nsubprocess.Popen([sys.executable,'escaped.py'])\nwhile True: time.sleep(.1)\n"
    )
    cancel, results = threading.Event(), []
    commands = [{"argv": [sys.executable, str(parent)], "log": "log.parent"}]
    thread = threading.Thread(
        target=lambda: results.append(
            guarded(tmp_path, tmp_path, commands, {}, dict(os.environ), cancel)
        )
    )
    thread.start()
    try:
        eventually(lambda: (tmp_path / "escaped.pid").exists())
        pid = int((tmp_path / "escaped.pid").read_text())
        cancel.set()
    finally:
        cancel.set()
        thread.join(10)
    assert not thread.is_alive()
    assert results[0]["processes_stopped"] is True
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert results[0]["cancelled"]


def test_orphan_is_failure_even_when_leader_exits_zero(tmp_path):
    script = tmp_path / "orphan.py"
    script.write_text(
        "import subprocess,sys\nsubprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
    )
    result = guarded(
        tmp_path,
        tmp_path,
        [{"argv": [sys.executable, str(script)], "log": "log.orphan"}],
        {},
        dict(os.environ),
        threading.Event(),
    )
    assert result["processes_stopped"]
    assert result["returncode"] != 0
    assert "live descendants" in result["detail"]


def test_service_mesh_then_solve_and_reopen_without_duplicate_work(
    native, form, tmp_path
):
    with_workspace = PreparationWorkspace(tmp_path / "workspace")
    form["fn_sweep"] = [0.2181]
    form["mesh_preset"] = "fine-fs-coarse"
    run = with_workspace.prepare(request(form))["runs"][0]
    service = ExecutionService(with_workspace, native)

    def action(name):
        return {
            "action": name,
            "run_id": run["run_id"],
            "input_sha256": run["input_sha256"],
            "request_id": uuid.uuid4().hex,
        }

    try:
        submitted = action("mesh")
        service.operate(submitted)
        service.operate(submitted)
        eventually(
            lambda: (
                service.queue.get(run["run_id"])["status"] in {"waiting", "finished"}
            ),
            15,
        )
        state = service.queue.get(run["run_id"])
        assert state["status"] == "waiting", state
        service.operate(action("solve"))
        eventually(lambda: service.queue.get(run["run_id"])["status"] == "finished", 15)
        assert service.queue.get(run["run_id"])["outcome"] == "completed"
        assert (
            len(
                [
                    p
                    for p in with_workspace.path.rglob("native-evidence.json")
                    if p.parent.parent.name in {"mesh", "solve"}
                ]
            )
            == 2
        )
    finally:
        service.close()
    service = ExecutionService(with_workspace, native)
    try:
        assert service.queue.get(run["run_id"])["outcome"] == "completed"
        assert (
            len(
                [
                    p
                    for p in with_workspace.path.rglob("native-evidence.json")
                    if p.parent.parent.name in {"mesh", "solve"}
                ]
            )
            == 2
        )
    finally:
        service.close()
        with_workspace.close()


@pytest.mark.parametrize(
    "preset,cores,expected",
    [
        ("coarse", 1, 2853.575051338358),
        ("coarse", 6, 2853.575051338358),
    ],
)
def test_reported_water_case_blocks_doomed_full_run_but_keeps_geometry_trial(
    native, form, tmp_path, preset, cores, expected
):
    ws = PreparationWorkspace(tmp_path)
    form.update(mesh_preset=preset, n_cores=cores, fn_sweep=[0.18])
    run = ws.prepare(request(form))["runs"][0]
    original = (ws.path / run["record"]).read_bytes()
    service = ExecutionService(ws, native)
    try:
        state = service.state([run])
        assert state["mesh_estimates"][run["run_id"]][
            "yplus_estimate"
        ] == pytest.approx(expected)
        action = {
            "action": "run",
            "run_id": run["run_id"],
            "input_sha256": run["input_sha256"],
            "request_id": uuid.uuid4().hex,
        }
        with pytest.raises(
            InputError, match="Fine or Extra fine.*Prepare and mesh a new case"
        ):
            service.operate(action)
        assert service.queue.snapshot() == []
        assert (ws.path / run["record"]).read_bytes() == original
        action.update(action="mesh", request_id=uuid.uuid4().hex)
        service.operate(action)
        assert len(service.queue.snapshot()) == 1
    finally:
        service.close()
        ws.close()


def test_low_yplus_blocks_full_run_with_review_required_guidance(
    native, form, tmp_path
):
    ws = PreparationWorkspace(tmp_path)
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.005])
    with pytest.raises(InputError, match="Fine cannot be solved for this model"):   # not saved any more
        ws.prepare(request(form))
    # A case saved by an earlier version, which had no such check at saving, still meets the solve gate.
    with patch("shipcfd.gui.workspace.MESH_YPLUS_BAND", (0.0, 1e9)):
        run = ws.prepare(request(form))["runs"][0]
    original = (ws.path / run["record"]).read_bytes()
    service = ExecutionService(ws, native)
    try:
        estimate = service.state([run])["mesh_estimates"][run["run_id"]]
        assert estimate["yplus_estimate"] < 30 and not estimate["in_band"]
        with pytest.raises(InputError, match="reviewed near-wall mesh"):
            service.operate(
                {
                    "action": "run",
                    "run_id": run["run_id"],
                    "input_sha256": run["input_sha256"],
                    "request_id": uuid.uuid4().hex,
                }
            )
        assert service.queue.snapshot() == []
        assert (ws.path / run["record"]).read_bytes() == original
    finally:
        service.close()
        ws.close()


def test_validated_profile_retains_physical_inputs_and_can_queue_full_run(
    native, form, tmp_path
):
    ws = PreparationWorkspace(tmp_path)
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.18])
    run = ws.prepare(request(form))["runs"][0]
    record = load_run_record(ws.path / run["record"])
    assert record.spec.nu_water == 1e-6 and record.spec.Fn == 0.18
    service = ExecutionService(ws, native)
    try:
        estimate = service.state([run])["mesh_estimates"][run["run_id"]]
        assert estimate["in_band"]
        assert estimate["yplus_estimate"] == pytest.approx(77.06807682272131)
        # A newly saved case carries the present setting (no earlier-setting note).
        assert estimate["min_refinement_cells"] == 500
        service.operate(
            {
                "action": "run",
                "run_id": run["run_id"],
                "input_sha256": run["input_sha256"],
                "request_id": uuid.uuid4().hex,
            }
        )
        assert len(service.queue.snapshot()) == 1
    finally:
        service.close()
        ws.close()


def test_disabled_service_rejects_execution(form, tmp_path):
    ws = PreparationWorkspace(tmp_path)
    form["fn_sweep"] = [0.2]
    run = ws.prepare(request(form))["runs"][0]
    service = ExecutionService(ws)
    try:
        with pytest.raises(Conflict, match="off"):
            service.operate(
                {
                    "action": "mesh",
                    "run_id": run["run_id"],
                    "input_sha256": run["input_sha256"],
                    "request_id": uuid.uuid4().hex,
                }
            )
        assert service.queue.snapshot() == []
    finally:
        service.close()
        ws.close()


def test_cancel_before_guardian_launch_does_not_spawn(tmp_path):
    cancel = threading.Event()
    cancel.set()
    result = guarded(tmp_path, tmp_path, [], {}, dict(os.environ), cancel)
    assert result["processes_stopped"] and result["returncode"] is None
    assert not (tmp_path / "native-owner.json").exists()


@pytest.mark.parametrize("failure", ["returncode", "malformed_log"])
def test_display_field_reconstruction_failure_keeps_completed_parallel_solver(
    native, config_path, tmp_path, failure
):
    """Real utility stand-ins: a display copy cannot undo solver completion."""
    import yaml

    data = yaml.safe_load(config_path.read_text())
    data["solver"]["n_cores"] = 2
    data["mesh"]["preset"] = "fine-fs-coarse"
    config_path.write_text(yaml.safe_dump(data))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    with LocalJobs(tmp_path, native, runner_identity=native.identity) as queue:
        queue.submit(
            path,
            expected_sha256=__import__("hashlib").sha256(path.read_bytes()).hexdigest(),
            key="display-failure",
            until="solve",
        )
        assert queue.run_next()["status"] == "queued"
        native.environment[
            "CFD_FAIL_COMMAND" if failure == "returncode" else "CFD_NO_END_COMMAND"
        ] = "reconstructPar"
        done = queue.run_next()
        assert done["outcome"] == "completed"
        attempt = tmp_path / done["active_attempt"]
        evidence = json.loads((attempt / "native-evidence.json").read_text())
        assert evidence["normal_end_reached"] is True
        assert evidence["fields_reconstruction"]["status"] == "failed"
        assert evidence["process"]["returncode"] == 0
        assert evidence["process"]["commands"][-1]["display_failed"] is True


def test_guarded_command_timeout_cleans_children(tmp_path):
    result = guarded(
        tmp_path,
        tmp_path,
        [
            {
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "log": "log.timeout",
                "timeout": 0.05,
            }
        ],
        {},
        dict(os.environ),
        threading.Event(),
    )
    assert result["processes_stopped"] and result["returncode"] != 0
    assert "timed out" in result["detail"]


def test_parent_service_death_triggers_guardian_cleanup(tmp_path):
    child = tmp_path / "child.py"
    child.write_text(
        "import os,signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nwith open('child.pid.tmp','w') as f: f.write(str(os.getpid()))\nos.replace('child.pid.tmp','child.pid')\nwhile True: time.sleep(.1)\n"
    )
    source = (
        "import os,sys,threading\nfrom pathlib import Path\n"
        "from shipcfd.native_runtime import guarded\n"
        "p=Path(sys.argv[1])\n"
        "guarded(p,p,[{'argv':[sys.executable,str(p/'child.py')],'log':'log.child'}],{},dict(os.environ),threading.Event())\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", source, str(tmp_path)])
    try:
        eventually(lambda: (tmp_path / "child.pid").exists())
        pid = int((tmp_path / "child.pid").read_text())
        parent.kill()
        parent.wait(timeout=5)
        eventually(lambda: (tmp_path / "native-result.json").exists())
        result = json.loads((tmp_path / "native-result.json").read_text())
        assert result["processes_stopped"] and result["cancelled"]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)


def test_one_worker_stop_survives_changed_inputs_and_next_job_waits(
    native, form, tmp_path
):
    form["mesh_preset"] = "fine-fs-coarse"
    ws = PreparationWorkspace(tmp_path)
    runs = ws.prepare(request(form))["runs"]
    service = ExecutionService(ws, native)

    def action(name, run, revision=None):
        request = {
            "action": name,
            "run_id": run["run_id"],
            "input_sha256": run["input_sha256"],
            "request_id": uuid.uuid4().hex,
        }
        if name in {"stop", "cancel_queued"}:
            # As the page does: the revision of the job state the decision was made on.
            request["revision"] = (
                next(
                    j["revision"]
                    for j in service.state()["jobs"]
                    if j["job_id"] == run["run_id"]
                )
                if revision is None
                else revision
            )
        return request

    try:
        for run in runs:
            service.operate(action("mesh", run))
        eventually(
            lambda: all(j["status"] == "waiting" for j in service.queue.snapshot()), 15
        )
        native.environment["CFD_HOLD"] = "1"
        service.operate(action("solve", runs[0]))
        eventually(lambda: list(tmp_path.rglob("solver.started")))
        pid = int(next(tmp_path.rglob("solver.started")).read_text())
        service.operate(action("solve", runs[1]))
        assert service.queue.get(runs[1]["run_id"])["status"] == "queued"
        assert len(list(tmp_path.rglob("log.interFoam"))) == 1
        # Each request acts only on the state it was confirmed for. Cancelling
        # "a queued request" does not stop the running solve, and "stop" does not cancel
        # the request that is still queued.
        with pytest.raises(Conflict, match="already started.*still running"):
            service.operate(action("cancel_queued", runs[0]))
        assert service.queue.get(runs[0]["run_id"])["status"] == "running"
        os.kill(pid, 0)
        with pytest.raises(Conflict, match="not running any more"):
            service.operate(action("stop", runs[1]))
        assert service.queue.get(runs[1]["run_id"])["status"] == "queued"
        # A request that is still queued is cancelled, and can be made again as the
        # dialog says: the page retries the cancelled case, then requests the solve.
        # A stop or a cancellation that does not name the state it was decided on is
        # not accepted, and no other request carries one.
        for bad in (
            {k: v for k, v in action("stop", runs[0]).items() if k != "revision"},
            action("cancel_queued", runs[1], revision="1"),
            action("cancel_queued", runs[1], revision=0),
            action("cancel_queued", runs[1], revision=True),
            {**action("solve", runs[1]), "revision": 1},
        ):
            with pytest.raises(InputError, match="Unsupported job request"):
                service.operate(bad)
        first_request = action("cancel_queued", runs[1])
        assert first_request["revision"] == service.queue.revision(runs[1]["run_id"])
        cancelled = service.operate(first_request)
        assert (cancelled["status"], cancelled["outcome"]) == ("finished", "cancelled")
        with pytest.raises(Conflict, match="not queued any more"):
            service.operate(action("cancel_queued", runs[1]))
        service.operate(action("retry", runs[1]))
        service.operate(action("solve", runs[1]))
        assert service.queue.get(runs[1]["run_id"])["status"] == "queued"
        # The solve is queued again, as a later request. The answer given for the first
        # one does not cancel it.
        with pytest.raises(Conflict, match="changed after the question was asked.*nothing was cancelled"):
            service.operate(
                action("cancel_queued", runs[1], revision=first_request["revision"])
            )
        assert service.queue.get(runs[1]["run_id"])["status"] == "queued"
        # Nor does a stop that names another state than the running solve's present one.
        with pytest.raises(Conflict, match="changed after the question was asked.*nothing was stopped"):
            service.operate(
                action(
                    "stop",
                    runs[0],
                    revision=service.queue.revision(runs[0]["run_id"]) - 1,
                )
            )
        assert service.queue.get(runs[0]["run_id"])["status"] == "running"
        os.kill(pid, 0)
        assert len(list(tmp_path.rglob("log.interFoam"))) == 1
        record = tmp_path / runs[0]["record"]
        record.write_bytes(record.read_bytes() + b"\n")
        native.environment.pop("CFD_HOLD")
        assert service.operate(action("stop", runs[0]))["status"] == "stop_requested"
        eventually(lambda: service.queue.get(runs[0]["run_id"])["status"] == "finished")
        stopped = service.queue.get(runs[0]["run_id"])
        assert stopped["outcome"] == "cancelled"
        assert stopped["result"]["processes_stopped"] is True
        assert stopped["result"]["checkpoint"] == "unavailable"
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        eventually(lambda: service.queue.get(runs[1]["run_id"])["status"] == "finished")
        assert service.queue.get(runs[1]["run_id"])["outcome"] == "completed"
    finally:
        service.close()
        ws.close()


def test_shutdown_cancels_active_solver_and_preserves_unstarted_queue(
    native, form, tmp_path
):
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.2181])
    ws = PreparationWorkspace(tmp_path)
    run = ws.prepare(request(form))["runs"][0]
    service = ExecutionService(ws, native)
    base = {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
    try:
        service.operate({**base, "action": "mesh", "request_id": uuid.uuid4().hex})
        eventually(lambda: service.queue.get(run["run_id"])["status"] == "waiting", 15)
        native.environment["CFD_HOLD"] = "1"
        service.operate({**base, "action": "solve", "request_id": uuid.uuid4().hex})
        eventually(lambda: list(tmp_path.rglob("solver.started")))
        pid = int(next(tmp_path.rglob("solver.started")).read_text())
        service.close()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        reopened = ExecutionService(ws)
        try:
            assert reopened.queue.get(run["run_id"])["outcome"] == "cancelled"
        finally:
            reopened.close()
    finally:
        if service.thread.is_alive():
            service.close()
        ws.close()


def test_http_native_route_has_no_arbitrary_command_endpoint(native, form, tmp_path):
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.2181])
    ws = PreparationWorkspace(tmp_path)
    run = ws.prepare(request(form))["runs"][0]
    server = Server(ws, runtime=native)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    body = {
        "action": "mesh",
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
    }
    try:
        assert (
            http(server, "/api/v1/jobs", method="POST", body=json.dumps(body))[0] == 403
        )
        invalid = {**body, "command": "arbitrary"}
        assert (
            http(
                server,
                "/api/v1/jobs",
                method="POST",
                body=json.dumps(invalid),
                headers=authorized(server),
            )[0]
            == 422
        )
        assert (
            http(
                server,
                "/api/v1/jobs",
                method="POST",
                body=json.dumps(body),
                headers=authorized(server),
            )[0]
            == 200
        )
        eventually(
            lambda: server.execution.queue.get(run["run_id"])["status"] == "waiting", 15
        )
        code, _, raw = http(server, headers=authorized(server))
        state = json.loads(raw)
        assert code == 200 and state["jobs"][0]["status"] == "waiting"
        assert state["runtime"]["preflight_passed"] is True
        assert "banners" not in state["runtime"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        ws.close()



@pytest.mark.parametrize("case", ["recovered", "no_end", "not_rewritten", "abort_after", "code_137", "code_2", "code_110"])
def test_open_mpi_teardown_report_is_recovered_only_under_the_bounded_rule(native, form, workspace, case):
    """The bounded recovery: snappyHexMesh printed "Finished meshing without any
    errors", End and "Finalising parallel run"; mpirun then printed Open MPI's "exiting
    improperly" report and exited 1. The mesh goes on to checkMesh and the gate
    only when that report stands alone, mpirun exited 1 (the observed status) and every
    processor mesh was rewritten; mpirun's code is kept. Any other case is still a
    failure."""
    from tests.test_run_guards import TEARDOWN_TAIL

    form.update(mesh_preset="fine-fs-coarse", n_cores=2, fn_sweep=[0.2])
    run = workspace.prepare(request(form))["runs"][0]
    block = TEARDOWN_TAIL[TEARDOWN_TAIL.index("-" * 20):].rstrip()
    native.environment.update(CFD_MPI_TEARDOWN="snappyHexMesh", CFD_MPI_TEARDOWN_TEXT=block)
    if case != "not_rewritten":
        native.environment["CFD_SNAPPY_REWRITES"] = "1"
    if case == "no_end":
        native.environment["CFD_NO_END_COMMAND"] = "snappyHexMesh"
    if case == "abort_after":
        native.environment["CFD_MPI_TEARDOWN_TEXT"] = block + "\n" + "-" * 74 + "\nMPI_ABORT was invoked on rank 1 in communicator MPI_COMM_WORLD\nwith errorcode 17.\n" + "-" * 74
        native.environment["CFD_MPI_TEARDOWN_CODE"] = "17"
    if case.startswith("code_"):
        native.environment["CFD_MPI_TEARDOWN_CODE"] = case.removeprefix("code_")
    with LocalJobs(workspace.path, native, runner_identity=native.identity) as queue:
        queue.submit(workspace.path / run["record"], expected_sha256=run["input_sha256"], key="teardown")
        state = queue.run_next()
        progress = json.loads((workspace.path / state["active_attempt"] / "native-result.json").read_text())
        snappy = next(c for c in progress["commands"] if c["log"] == "log.snappyHexMesh")
        if case == "recovered":
            assert state["accepted_mesh"] is not None and state["mesh_attempts"] == 1
            assert snappy["returncode"] == 1, "mpirun's code is kept"
            assert snappy["teardown_recovered"]["mpirun_returncode"] == 1
            assert snappy["teardown_recovered"]["ranks"] == 2 and snappy["teardown_recovered"]["rewritten_files"] == 10
            assert progress["teardown_recovered"] == ["snappyHexMesh"] and progress["returncode"] == 0
            assert "recovered" in progress["detail"] and "exited zero" not in progress["detail"]
            assert any(c["log"] == "log.checkMesh" for c in progress["commands"])
        else:
            assert state["accepted_mesh"] is None
            assert "teardown_recovered" not in snappy and snappy["returncode"] not in (None, 0)
            assert "teardown_recovered" not in progress
        # Every command carries its boot-clock start and end.
        assert all(isinstance(c["boot_start_s"], float) and isinstance(c["boot_end_s"], float) for c in progress["commands"])
        assert progress["boot_id"]
