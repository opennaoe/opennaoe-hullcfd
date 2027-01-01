# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The packaged runtime and its scripts, with synthetic cases; no OpenFOAM run."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader

from shipcfd.clean_case import MESH_RECONSTRUCTION_RECORD
from shipcfd.gui.execution import solver_progress
from shipcfd.local_jobs import JobError, LocalJobs, StageResult
from shipcfd.mesh_gate import MeshGateResult, read_measured_yplus_summary
from shipcfd.native_runtime import PROGRAMS, command_plan
from shipcfd.resources import available_resources
from shipcfd.run_record import load_run_record, prepare_run
from shipcfd.solve_resume import ResumeError, inspect_checkpoint

pytest_plugins = (
    "tests.test_run_record",
    "tests.test_execution_results",
    "tests.test_native_runtime",
)


SCRIPTS = {"mesh": "Allmesh", "reconstruct": "Allreconstruct", "solve": "Allsolve"}


def run_rendered_script(tmp_path, phase, cores, damping=False, *, fail=None):
    """Run a rendered script with recording RunFunctions; return (process, trace).

    All three scripts are rendered beside each other, as case_builder writes
    them. Each recorded utility writes a log ending in End, as OpenFOAM does,
    unless it is ``fail``, which leaves a log without End and exits 1.
    """
    root = Path(__file__).resolve().parents[1]
    case = tmp_path / "case"
    case.mkdir(exist_ok=True)
    env = Environment(loader=FileSystemLoader(root / "templates"))
    for name in SCRIPTS.values():
        (case / name).write_text(
            env.get_template(name + ".j2").render(
                parallel=cores > 1, wave_damping=damping
            )
        )
        (case / name).chmod(0o755)
    script = case / SCRIPTS[phase]
    functions = tmp_path / "foam/bin/tools/RunFunctions"
    functions.parent.mkdir(parents=True, exist_ok=True)
    functions.write_text(
        'record() { printf "%s:%s\\n" "$1" "$2" >> "$TRACE"; name=${2%% *};'
        ' case " $FAIL " in *" $name "*) echo partial > "log.$name"; return 1;; esac;'
        ' echo End > "log.$name"; }\n'
        'runApplication() { record serial "$*"; }\n'
        'runParallel() { record parallel "$*"; }\n'
        'restore0Dir() { printf "restore:%s\\n" "$*" >> "$TRACE"; }\n'
        'getApplication() { printf "interFoam\\n"; }\n'
    )
    trace = tmp_path / "trace"
    trace.write_text("")
    process = subprocess.run(
        ["/bin/sh", str(script)],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "WM_PROJECT_DIR": str(tmp_path / "foam"),
            "TRACE": str(trace),
            "FAIL": fail or "",
        },
    )
    return process, trace.read_text().splitlines()


@pytest.mark.parametrize("cores", [1, 4])
@pytest.mark.parametrize("damping", [False, True])
@pytest.mark.parametrize("phase", ["mesh", "reconstruct", "solve"])
def test_command_plan_matches_rendered_validated_script(
    tmp_path, cores, damping, phase
):
    """Execute the actual rendered shell control flow with recording functions."""
    if phase == "solve":
        # The record Allreconstruct leaves after a successful global copy.
        (tmp_path / "case").mkdir()
        (tmp_path / "case" / MESH_RECONSTRUCTION_RECORD).write_text("succeeded\n")
    process, trace = run_rendered_script(tmp_path, phase, cores, damping)
    assert process.returncode == 0, process.stderr
    executables = {n: "/bin/" + n for n in (*PROGRAMS, "mpirun")}
    plan = command_plan(executables, phase=phase, n_cores=cores, wave_damping=damping)
    observed = []
    for command in plan:
        if "seal_mesh" in command or "record" in command:
            # Read-only bookkeeping is not an OpenFOAM executable, and the
            # copy for an unrecorded mesh is skipped once a record exists (as
            # here); both have their own tests below.
            assert phase == "solve"
            continue
        if "restore" in command:
            observed.append("restore:" + ("-processor" if cores > 1 else ""))
        else:
            argv = command["argv"]
            parallel = Path(argv[0]).name == "mpirun"
            actual = argv[5:-1] if parallel else argv
            observed.append(
                ("parallel:" if parallel else "serial:")
                + " ".join([Path(actual[0]).name, *actual[1:]])
            )
    assert observed == trace


def test_mesh_acceptance_commands_end_with_parallel_checkmesh_before_reconstruction():
    """Order: the acceptance logs come first; the serial copy is separate."""
    executables = {n: "/bin/" + n for n in (*PROGRAMS, "mpirun")}
    mesh = command_plan(executables, phase="mesh", n_cores=4, wave_damping=False)
    names = [Path(c["argv"][0]).name for c in mesh if "argv" in c]
    assert "reconstructParMesh" not in names
    assert mesh[-1]["log"] == "log.checkMesh" and "-parallel" in mesh[-1]["argv"]
    assert command_plan(
        executables, phase="reconstruct", n_cores=4, wave_damping=False
    ) == [
        {
            "argv": ["/bin/reconstructParMesh", "-constant"],
            "log": "log.reconstructParMesh",
            "require_end": True,
        }
    ]
    assert (
        command_plan(executables, phase="reconstruct", n_cores=1, wave_damping=False)
        == []
    )
    solve = command_plan(executables, phase="solve", n_cores=4, wave_damping=True)
    assert solve[-2]["log"] == "log.interFoam"
    assert solve[-1] == {
        "argv": ["/bin/reconstructPar"],
        "log": "log.reconstructPar",
        "require_end": True,
        "requires_record": MESH_RECONSTRUCTION_RECORD,
    }
    # The copy for an unrecorded (older) mesh comes before any initialization
    # and before the mesh seal, and never in a continuation or a serial solve.
    assert solve[0] == {
        "argv": ["/bin/reconstructParMesh", "-constant"],
        "log": "log.reconstructParMesh",
        "require_end": True,
        "record": MESH_RECONSTRUCTION_RECORD,
    }
    assert solve[1]["log"] == "log.topoSet"
    assert next(i for i, c in enumerate(solve) if "seal_mesh" in c) > 0
    resumed = command_plan(
        executables, phase="solve", n_cores=4, wave_damping=False, resume=True
    )
    assert not any("record" in c for c in resumed)
    assert resumed[-1]["requires_record"] == MESH_RECONSTRUCTION_RECORD
    serial = command_plan(executables, phase="solve", n_cores=1, wave_damping=False)
    assert not any("requires_record" in c or "record" in c for c in serial)


def test_rendered_allreconstruct_records_success_and_failure(tmp_path):
    record = tmp_path / "case" / MESH_RECONSTRUCTION_RECORD
    process, trace = run_rendered_script(tmp_path, "reconstruct", 4)
    assert process.returncode == 0 and trace == ["serial:reconstructParMesh -constant"]
    assert record.read_text() == "succeeded\n"
    (tmp_path / "case/log.reconstructParMesh").unlink()
    process, trace = run_rendered_script(
        tmp_path, "reconstruct", 4, fail="reconstructParMesh"
    )
    assert process.returncode == 1 and record.read_text() == "failed\n"
    assert "reconstructed mesh is unavailable for display" in process.stderr
    assert "mesh acceptance is unchanged" in process.stderr
    # Re-meshing invalidates the record of the earlier mesh's global copy.
    process, _ = run_rendered_script(tmp_path, "mesh", 4)
    assert process.returncode == 0 and not record.exists()


@pytest.mark.parametrize("solver_fails", [False, True])
def test_rendered_allsolve_skips_reconstructpar_after_recorded_failure_without_retry(
    tmp_path, solver_fails
):
    """Display-only contract: the exit status is the solver's."""
    case = tmp_path / "case"
    case.mkdir()
    (case / MESH_RECONSTRUCTION_RECORD).write_text("failed\n")
    process, trace = run_rendered_script(
        tmp_path, "solve", 4, fail="interFoam" if solver_fails else None
    )
    assert process.returncode == (1 if solver_fails else 0)
    assert trace[-1] == "parallel:interFoam"
    assert not any("reconstruct" in line for line in trace)  # no retry
    assert (case / MESH_RECONSTRUCTION_RECORD).read_text() == "failed\n"
    if solver_fails:
        assert "solver failed" in process.stderr
    else:
        assert (
            "reconstructPar skipped; reconstructed mesh and fields unavailable"
            in process.stderr
        )
        assert "reconstructParMesh -constant" in process.stderr
        assert "outcome is unaffected" in process.stderr


@pytest.mark.parametrize("solver_fails", [False, True])
@pytest.mark.parametrize("display_fails", [False, True])
def test_rendered_allsolve_preserves_solver_status_with_successful_mesh_record(
    tmp_path, solver_fails, display_fails
):
    """A display utility can neither mask nor create solver failure."""
    case = tmp_path / "case"
    case.mkdir()
    (case / MESH_RECONSTRUCTION_RECORD).write_text("succeeded\n")
    failures = " ".join(
        name
        for name, fails in (
            ("interFoam", solver_fails),
            ("reconstructPar", display_fails),
        )
        if fails
    )
    process, trace = run_rendered_script(tmp_path, "solve", 4, fail=failures)
    assert process.returncode == (1 if solver_fails else 0)
    if solver_fails:
        assert trace[-1] == "parallel:interFoam"
        assert "serial:reconstructPar" not in trace
        assert "solver failed" in process.stderr
    else:
        assert trace[-1] == "serial:reconstructPar"
        if display_fails:
            assert "solver completed" in process.stderr
            assert "display fields are unavailable" in process.stderr


@pytest.mark.parametrize("utility", ["topoSet", "setFields", "renumberMesh"])
@pytest.mark.parametrize("cores", [1, 4])
def test_rendered_solve_does_not_start_after_failed_initialization(
    tmp_path, utility, cores
):
    case = tmp_path / "case"
    case.mkdir()
    (case / MESH_RECONSTRUCTION_RECORD).write_text("succeeded\n")
    result, trace = run_rendered_script(tmp_path, "solve", cores, True, fail=utility)
    assert result.returncode == 1
    assert not any("interFoam" in line for line in trace)


def test_rendered_allsolve_makes_the_copy_once_for_an_unrecorded_mesh(tmp_path):
    """A mesh accepted before the record existed: copy first, then reconstructPar."""
    case = tmp_path / "case"
    case.mkdir()
    (case / "log.reconstructParMesh").write_text("earlier unrecorded run\n")
    process, trace = run_rendered_script(tmp_path, "solve", 4)
    assert process.returncode == 0, process.stderr
    assert trace[0] == "serial:reconstructParMesh -constant"
    assert trace[-2:] == ["parallel:interFoam", "serial:reconstructPar"]
    assert (case / MESH_RECONSTRUCTION_RECORD).read_text() == "succeeded\n"
    assert (case / "log.reconstructParMesh.earlier").read_text() == (
        "earlier unrecorded run\n"
    )


def test_rendered_allsolve_keeps_success_when_the_unrecorded_copy_fails(tmp_path):
    case = tmp_path / "case"
    case.mkdir()
    process, trace = run_rendered_script(
        tmp_path, "solve", 4, fail="reconstructParMesh"
    )
    assert process.returncode == 0
    assert trace[0] == "serial:reconstructParMesh -constant"
    assert trace[-1] == "parallel:interFoam"
    assert "serial:reconstructPar" not in trace
    assert (case / MESH_RECONSTRUCTION_RECORD).read_text() == "failed\n"
    assert "reconstructPar skipped" in process.stderr


def test_available_physical_cores_respects_affinity_and_quota(tmp_path):
    proc, cpu, group = (tmp_path / n for n in ("proc", "cpu", "cgroup"))
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/work\n")
    (proc / "meminfo").write_text("MemAvailable: 8192 kB\n")
    for index, core in enumerate((0, 0, 1, 1, 2, 2, 3, 3)):
        topology = cpu / f"cpu{index}/topology"
        topology.mkdir(parents=True)
        (topology / "core_id").write_text(str(core))
        (topology / "physical_package_id").write_text("0")
    (group / "work").mkdir(parents=True)
    (group / "cpu.max").write_text("250000 100000\n")
    (group / "work/cpu.max").write_text("max 100000\n")
    (group / "work/memory.max").write_text("6000000")
    (group / "work/memory.current").write_text("1000000")
    info = available_resources(
        proc=proc, sys_cpu=cpu, cgroup=group, affinity={0, 1, 2, 3, 4, 5}
    )
    assert info["physical_cores_available"] == 2
    assert info["default_processes"] == 1  # Five MB headroom cannot fund two workers.
    assert info["logical_cpus_available"] == 6
    assert info["memory_available_bytes"] == 5000000
    assert "quota" in info["detection"]
    (group / "work/memory.stat").write_text("inactive_file 600000\n")   # reclaimable cache is not in use
    info = available_resources(proc=proc, sys_cpu=cpu, cgroup=group, affinity={0, 1, 2, 3, 4, 5})
    assert info["memory_available_bytes"] == 5600000
    (group / "work/memory.stat").unlink()
    info = available_resources(
        proc=proc, sys_cpu=tmp_path / "absent", cgroup=group, affinity={0, 1}
    )
    assert info["default_processes"] == 1
    assert "fallback" in info["detection"]


def test_progress_never_invents_eta_before_two_completed_observed_steps():
    first = "deltaT = 0.001\nTime = 1\nExecutionTime = 10 s  ClockTime = 12 s\n"
    assert "remaining_wall_s" not in solver_progress(first, 10)
    result = solver_progress(
        first + "deltaT = 0.002\nTime = 2\nExecutionTime = 14 s ClockTime = 18 s\n", 10
    )
    assert result["simulation_time_s"] == 2
    assert result["end_time_s"] == 10
    assert result["delta_t_s"] == 0.002
    assert result["progress_fraction"] == 0.2
    assert result["remaining_wall_s"] == 48
    assert "remaining_wall_s" not in solver_progress(
        first + "Time = 2\nExecutionTime = 1 s ClockTime = 1 s\n", 10
    )
    assert "simulation_time_s" not in solver_progress(
        "Time = 1e999\ndeltaT = 1e999\n", 10
    )


def write_saved_time(case, name, cores=1, *, complete=True):
    from tests._foam_fields import foam_header, saved_field_text, write_restart_mesh

    parents = [case / f"processor{i}" for i in range(cores)] if cores > 1 else [case]
    for parent in parents:
        write_restart_mesh(parent)
        folder = parent / name
        folder.mkdir(parents=True, exist_ok=True)
        for field in (case / "0.orig").iterdir():
            if field.is_file():
                (folder / field.name).write_text(
                    saved_field_text(
                        field.name,
                        name,
                        re.search(r"class\s+(\w+)", field.read_text())[1],
                    )
                    if complete
                    else "truncated"
                )
        uniform = folder / "uniform"
        uniform.mkdir(exist_ok=True)
        (uniform / "time").write_text(
            foam_header("time", "dictionary", str(name) + "/uniform")
            + f'value {name}; name "{name}"; index {int(float(name) * 100)}; deltaT 0.01; deltaT0 0.01;\n'
            if complete
            else "truncated"
        )


def synthetic_mesh_proof(context):
    """Explicit synthetic runner attestation; never a real mesh/CFD claim."""
    from shipcfd.native_worker import mesh_inventory
    from tests._foam_fields import write_restart_mesh

    write_restart_mesh(context.case_dir)
    for parent in context.case_dir.glob("processor*"):
        if parent.is_dir():
            write_restart_mesh(parent)
    proof = {
        "schema": "shipcfd.initialized-mesh/1",
        "files": mesh_inventory(context.case_dir),
        "accepted_mesh_sha256": context.accepted_mesh_sha256,
        "input_request_sha256": context.launch_request_sha256,
        "input_mesh_files": [
            {**f, "path": f["path"].removeprefix("case/")}
            for f in json.loads((context.attempt_dir / "request.json").read_text())[
                "case_files"
            ]
            if "polyMesh" in Path(f["path"]).parts
        ],
        "transformation": "explicit synthetic runner fixture",
    }
    path = context.attempt_dir / "native-mesh.json"
    path.write_text(json.dumps(proof))
    mesh_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    request = context.attempt_dir / "native-request.json"
    request.write_text(
        json.dumps({"case": str(context.case_dir), "parent_pid": os.getpid()})
    )
    owner = context.attempt_dir / "native-owner.json"
    owner.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "parent_pid": os.getpid(),
                "start_ticks": 1,
                "boot_id": str(uuid.uuid4()),
                "subreaper": True,
            }
        )
    )
    from shipcfd import native_worker

    (context.attempt_dir / "native-mesh-receipt.json").write_text(
        json.dumps(
            {
                "schema": "shipcfd.initialized-mesh-receipt/1",
                "mesh_proof_sha256": mesh_sha,
                "input_request_sha256": context.launch_request_sha256,
                "accepted_mesh_sha256": context.accepted_mesh_sha256,
                "guardian_sha256": hashlib.sha256(
                    Path(native_worker.__file__).read_bytes()
                ).hexdigest(),
                "native_request_sha256": hashlib.sha256(
                    request.read_bytes()
                ).hexdigest(),
                "owner_sha256": hashlib.sha256(owner.read_bytes()).hexdigest(),
            }
        )
    )
    return mesh_sha


def synthetic_fields_proof(context, mesh_sha):
    """Explicit fixture attestation at synthetic solver exit; never native proof."""
    from shipcfd.native_worker import seal_solver_fields

    request = context.attempt_dir / "native-request.json"
    return seal_solver_fields(
        request, {"processes_stopped": True, "mesh_proof_sha256": mesh_sha}
    )


@pytest.mark.parametrize("cores", [1, 2])
def test_continue_copies_only_complete_write_and_keeps_source_partial_outputs(
    config_path, tmp_path, cores
):
    data = yaml.safe_load(config_path.read_text())
    data["solver"]["n_cores"] = cores
    config_path.write_text(yaml.safe_dump(data))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    calls = []

    def runner(context, stop):
        calls.append(context)
        if context.phase == "mesh":
            if cores > 1:
                for rank in range(cores):
                    (context.case_dir / f"processor{rank}/constant/polyMesh").mkdir(
                        parents=True
                    )
            return StageResult(0, True, mesh_checks_passed=True)
        mesh_proof = synthetic_mesh_proof(context)
        if context.resume_time is None:
            write_saved_time(context.case_dir, "1", cores)
            write_saved_time(context.case_dir, "2", cores, complete=False)
            (context.case_dir / "log.interFoam").write_text(
                "Time = 2\nsynthetic interruption\n"
            )
            force = context.case_dir / "postProcessing/forces/0/force.dat"
            force.parent.mkdir(parents=True)
            force.write_text("earlier synthetic force history\n")
            return StageResult(
                7,
                True,
                normal_end_reached=False,
                mesh_proof_sha256=mesh_proof,
                fields_proof_sha256=synthetic_fields_proof(context, mesh_proof),
            )
        assert context.resume_time == 1
        assert (
            context.case_dir / "postProcessing/forces/0/force.dat"
        ).read_text() == "earlier synthetic force history\n"
        assert not (context.case_dir / "log.interFoam").exists()
        assert not list(context.case_dir.rglob("2.incomplete_*"))
        original = calls[1].case_dir
        assert (original / "log.interFoam").exists()
        assert len([p for p in original.rglob("2") if p.is_dir()]) == cores
        assert inspect_checkpoint(context.case_dir, cores)["time"] == 1
        plan = command_plan(
            {n: n for n in (*PROGRAMS, "mpirun")},
            phase="solve",
            n_cores=cores,
            wave_damping=True,
            resume=True,
        )
        assert [p["log"] for p in plan if "log" in p] == ["log.interFoam"] + (
            ["log.reconstructPar"] if cores > 1 else []
        )
        return StageResult(0, True, normal_end_reached=True)

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/resume") as queue:
        job = queue.submit(path, expected_sha256=digest, key="mesh", until="solve")
        queue.run_next()
        stopped = queue.run_next()
        assert stopped["result"]["checkpoint"] == "available"
        before = stopped["resume_candidate"]
        queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")
        complete = queue.run_next()
        assert complete["outcome"] == "completed"
        assert complete["accepted_mesh"] == stopped["accepted_mesh"]
        from shipcfd.solve_resume import continuation_paths

        assert before["files"] == queue._case_inventory(
            tmp_path, continuation_paths(calls[1].case_dir, before["checkpoint"])
        )
        request = json.loads((calls[2].attempt_dir / "request.json").read_text())
        assert request["resume"]["attempt"] == stopped["active_attempt"]
        assert request["resume"]["checkpoint"]["quarantine"]
        assert calls[2].attempt_dir != calls[1].attempt_dir


def test_resume_rejects_changed_saved_fields_and_missing_complete_write(
    config_path, tmp_path
):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == "solve":
            proof = synthetic_mesh_proof(context)
            write_saved_time(context.case_dir, "1")
            return StageResult(
                7,
                True,
                mesh_proof_sha256=proof,
                fields_proof_sha256=synthetic_fields_proof(context, proof),
            )
        return StageResult(0, True, mesh_checks_passed=True)

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/resume") as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        queue.run_next()
        state = queue.run_next()
        case = tmp_path / state["active_attempt"] / "case"
        (case / "1/U").write_text("changed")
        with pytest.raises(JobError, match="changed"):
            queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")
        assert inspect_checkpoint(case, 1) is None
        (case / "1/U").unlink()
        (case / "1/U").symlink_to(case / "0.orig/U")
        with pytest.raises(ResumeError, match="Linked"):
            inspect_checkpoint(case, 1)


@pytest.mark.parametrize(
    "defect", ["missing_rank", "empty_field", "extra_field", "different_time_spelling"]
)
def test_incomplete_parallel_write_never_displaces_last_complete_checkpoint(
    config_path, tmp_path, defect
):
    record = load_run_record(prepare_run(config_path, "wigley", 0, tmp_path / "runs"))
    case = record.case_dir
    write_saved_time(case, "1", 2)
    write_saved_time(case, "2", 2)
    if defect == "missing_rank":
        shutil.rmtree(case / "processor1/2")
    elif defect == "empty_field":
        (case / "processor1/2/U").write_bytes(b"")
    elif defect == "extra_field":
        (case / "processor1/2/extra").write_text("synthetic\n***** //\n")
    else:
        (case / "processor1/2").rename(case / "processor1/2.0")
    checkpoint = inspect_checkpoint(case, 2)
    assert checkpoint["time"] == 1
    assert "processor0/2" in checkpoint["quarantine"]
    assert (case / "processor0/2").exists()  # Inspection is read-only.


def test_local_mesh_retry_matches_cli_dictionary_and_estimate(
    config_path, tmp_path, monkeypatch
):
    from shipcfd import run_case

    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    record = load_run_record(path)
    cli = tmp_path / "cli"
    shutil.copytree(record.path.parent / "inputs/generated", cli)
    dictionaries = []
    gates = []

    def invoke(case, *args):
        dictionaries.append((case / "system/snappyHexMeshDict").read_bytes())
        return 0.1, 0

    def gate(case, estimate, rc):
        gates.append(estimate)
        return MeshGateResult(100, estimate, len(gates) > 1, "synthetic gate")

    monkeypatch.setattr(run_case, "_invoke_script", invoke)
    monkeypatch.setattr(run_case, "_gate_after_mesher", gate)
    run_case._mesh_and_gate(cli, record.manifest)
    local = []

    def runner(context, stop):
        local.append(
            (
                (context.case_dir / "system/snappyHexMeshDict").read_bytes(),
                context.yplus_estimate,
            )
        )
        return StageResult(0, True, mesh_checks_passed=len(local) > 1)

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/retry") as queue:
        queue.submit(
            path,
            expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            key="mesh",
        )
        queue.run_next()
        assert queue.run_next()["status"] == "waiting"
        assert queue.run_next() is None
    assert [pair[0] for pair in local] == dictionaries
    assert [pair[1] for pair in local] == gates


def test_actual_hull_yplus_has_finite_range_source_and_post_notes(executed):
    from shipcfd.execution_results import analyse_execution, capture_execution

    path, project, state = executed
    case = project / state["active_attempt"] / "case"
    file = case / "postProcessing/yPlus/0/yPlus.dat"
    file.parent.mkdir(parents=True)
    file.write_text(
        "# time patch min max average\n9 hull 40 250 110\n10 hull 35 260 120\n11 hull 30 90 100\n"
    )
    measured = read_measured_yplus_summary(case)
    assert measured["time"] == 10
    assert (measured["minimum"], measured["maximum"], measured["mean"]) == (
        35,
        260,
        120,
    )
    captured = capture_execution(project, state)
    analysis = analyse_execution(path, captured.name)
    summary = json.loads((analysis / "summary.json").read_text())
    assert summary["actual_yplus"] == measured
    assert any("Measured hull y+" in note for note in summary["post"]["notes"])
    assert summary["post"]["R_T"] == pytest.approx(100)


def test_measured_yplus_uses_newest_numeric_restart_segment(tmp_path):
    from shipcfd.mesh_gate import read_measured_yplus

    for start, time, mean in [(0, 60, 100), (2, 60, 200), (10, 59, 150)]:
        folder = tmp_path / "postProcessing/yPlus" / str(start)
        folder.mkdir(parents=True)
        (folder / "yPlus.dat").write_text(f"{time} hull 30 300 {mean}\n")
    summary = read_measured_yplus_summary(tmp_path)
    assert summary["time"] == 59
    assert summary["source"] == "postProcessing/yPlus/10/yPlus.dat"
    assert summary["mean"] == read_measured_yplus(tmp_path) == 150


def test_guarded_native_stop_and_continue_runs_only_solver_in_new_segment(
    native, config_path, tmp_path
):
    from tests.test_native_runtime import eventually

    data = yaml.safe_load(config_path.read_text())
    data["mesh"]["preset"] = "fine-fs-coarse"
    config_path.write_text(yaml.safe_dump(data))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with LocalJobs(tmp_path, native, runner_identity=native.identity) as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        assert queue.run_next()["status"] == "queued"
        native.environment.update(CFD_HOLD="1", CFD_WRITE_CHECKPOINT="1")
        worker = threading.Thread(target=queue.run_next)
        worker.start()
        try:
            eventually(lambda: list(tmp_path.rglob("solver.started")))
            queue.stop(job["job_id"])
        finally:
            queue.stop(job["job_id"])
            worker.join(timeout=15)
        assert not worker.is_alive()
        stopped = queue.get(job["job_id"])
        assert stopped["status"] == "finished" and stopped["outcome"] == "cancelled"
        assert stopped["result"]["checkpoint"] == "available"
        native.environment.pop("CFD_HOLD")
        native.environment.pop("CFD_WRITE_CHECKPOINT")
        queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")
        done = queue.run_next()
        assert done["outcome"] == "completed"
        evidence = json.loads(
            (tmp_path / done["active_attempt"] / "native-evidence.json").read_text()
        )
        assert evidence["resume_time"] == 1
        assert [entry["log"] for entry in evidence["process"]["commands"]] == [
            "log.interFoam"
        ]
        assert evidence["process"]["processes_stopped"] is True


@pytest.mark.parametrize(
    "defect", ["nested_empty", "nested_truncated", "rank_extra_field"]
)
def test_first_write_requires_complete_recursive_metadata_and_matching_ranks(
    config_path, tmp_path, defect
):
    record = load_run_record(prepare_run(config_path, "wigley", 0, tmp_path / "runs"))
    case = record.case_dir
    write_saved_time(case, "1", 2)
    for rank in range(2):
        uniform = case / f"processor{rank}/1/uniform"
        uniform.mkdir(exist_ok=True)
        from tests._foam_fields import foam_header

        (uniform / "time").write_text(
            foam_header("time", "dictionary", "1/uniform")
            + 'value 1; name "1"; index 100; deltaT 0.01; deltaT0 0.01;\n'
        )
    assert inspect_checkpoint(case, 2)["time"] == 1
    if defect == "rank_extra_field":
        (case / "processor1/1/extra").write_text("synthetic field\n***** //\n")
    else:
        (case / "processor1/1/uniform/time").write_text(
            "" if defect == "nested_empty" else "truncated"
        )
    assert inspect_checkpoint(case, 2) is None


def test_each_solve_segment_is_captured_and_analysed_once(executed):
    from shipcfd.gui.results import ResultsManager

    path, project, state = executed
    workspace = SimpleNamespace(
        path=project,
        _tombstones={},
        runs=[
            {"run_id": state["job_id"], "record": path.relative_to(project).as_posix()}
        ],
    )
    manager = ResultsManager(workspace, None)
    manager.finalize(state)
    manager.finalize(state)
    second = path.parent / "solve" / uuid.uuid4().hex
    shutil.copytree(project / state["active_attempt"], second)
    manager.errors[state["job_id"]] = "earlier segment error"
    manager.finalize(
        {**state, "active_attempt": second.relative_to(project).as_posix()}
    )
    assert len(manager.finalized) == 2
    assert len(list((path.parent / "executions").glob("*/execution.json"))) == 2
    assert len(list((path.parent / "analyses").glob("*/analysis.json"))) == 2
    assert state["job_id"] not in manager.errors


def test_close_can_defer_checkpoint_hashing_until_explicit_continue(
    config_path, tmp_path
):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == "mesh":
            return StageResult(0, True, mesh_checks_passed=True)
        proof = synthetic_mesh_proof(context)
        write_saved_time(context.case_dir, "1")
        queue.cancel_active()
        return StageResult(
            7,
            True,
            mesh_proof_sha256=proof,
            fields_proof_sha256=synthetic_fields_proof(context, proof),
        )

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/close") as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        queue.run_next()
        stopped = queue.run_next()
        assert stopped["outcome"] == "cancelled"
        assert stopped["result"]["checkpoint"] == "unverified"
    with LocalJobs(tmp_path, runner, runner_identity="synthetic/close") as queue:
        assert queue.run_next() is None
        queued = queue.continue_solve(
            job["job_id"], expected_sha256=digest, key="continue"
        )
        assert queued["resume_source"]["checkpoint"]["time"] == 1
        queue.pause_pending()


def test_preparation_records_app_gsw_and_unavailable_engine_image(
    config_path, tmp_path
):
    import tomllib

    from shipcfd.native_runtime import NativeRuntime

    source = Path(__file__).resolve().parents[1]
    declared = tomllib.loads((source / "pyproject.toml").read_text())["project"][
        "version"
    ]
    metadata = {
        "schema": "shipcfd.water-properties/1",
        "method": "synthetic-provenance-fixture",
    }
    record = load_run_record(
        prepare_run(
            config_path, "wigley", 0, tmp_path / "runs", water_properties=metadata
        )
    )
    identity = record.data["software"]
    assert (
        identity["application"]["version"]
        == identity["packages"]["shipcfd"]
        == declared
    )
    assert "gsw" in identity["packages"]
    assert identity["engine_digest"] is None
    assert "unavailable" in identity["engine_digest_status"]
    assert NativeRuntime().info["engine_digest"] is None
    assert (
        json.loads((record.path.parent / "inputs/water-properties.json").read_text())
        == metadata
    )
    assert any(
        item["path"] == "inputs/water-properties.json" for item in record.data["inputs"]
    )


@pytest.mark.parametrize(
    "changed",
    [
        "constant/transportProperties",
        "system/fvSchemes",
        "system/controlDict",
        "0.orig/U",
        "constant/polyMesh/points",
        "proof",
        "missing_proof",
    ],
)
def test_checkpoint_never_relabels_changed_physics_or_mesh_as_original_inputs(
    config_path, tmp_path, changed
):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == "mesh":
            return StageResult(0, True, mesh_checks_passed=True)
        proof = synthetic_mesh_proof(context)
        write_saved_time(context.case_dir, "1")
        fields = synthetic_fields_proof(context, proof)
        if changed == "proof":
            (context.attempt_dir / "native-mesh.json").write_text("{}")
        elif changed == "missing_proof":
            proof = None
        else:
            target = context.case_dir / changed
            target.write_bytes(
                target.read_bytes() + b"\nmutated after guarded initialization\n"
            )
        return StageResult(7, True, mesh_proof_sha256=proof, fields_proof_sha256=fields)

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/changed") as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        queue.run_next()
        state = queue.run_next()
        assert state["result"]["checkpoint"] == "unavailable"
        assert state["status"] == "finished" and state["outcome"] == "failed"
        with pytest.raises(JobError, match="No verified complete saved write"):
            queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")


def test_graceful_stop_control_is_only_allowed_dictionary_change(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def runner(context, stop):
        if context.phase == "mesh":
            return StageResult(0, True, mesh_checks_passed=True)
        proof = synthetic_mesh_proof(context)
        write_saved_time(context.case_dir, "1")
        control = context.case_dir / "system/controlDict"
        control.write_text(
            control.read_text().replace(
                "stopAt          endTime;", "stopAt          writeNow;"
            )
        )
        return StageResult(
            7,
            True,
            mesh_proof_sha256=proof,
            fields_proof_sha256=synthetic_fields_proof(context, proof),
        )

    with LocalJobs(tmp_path, runner, runner_identity="synthetic/graceful") as queue:
        job = queue.submit(path, expected_sha256=digest, key="begin", until="solve")
        queue.run_next()
        state = queue.run_next()
        assert state["result"]["checkpoint"] == "available"
        assert (
            queue.continue_solve(job["job_id"], expected_sha256=digest, key="continue")[
                "status"
            ]
            == "queued"
        )
        queue.pause_pending()
