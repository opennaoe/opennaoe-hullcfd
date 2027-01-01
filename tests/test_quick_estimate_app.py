# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The Quick estimate through the application's own path: a prepared run record, the
native command plan, the job queue with a synthetic runner, the captured execution, its
analysis and reopening it. No test runs OpenFOAM."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sys
import threading
from pathlib import Path, PureWindowsPath

import numpy as np
import pytest
import yaml

from shipcfd.execution_results import analyse_execution, capture_execution, load_analysis
from shipcfd.local_jobs import JobError, LocalJobs, StageContext, StageResult
from shipcfd.native_runtime import PROGRAMS, QUICK_PROGRAMS, NativeRuntime, command_plan
from shipcfd.native_worker import mesh_inventory
from shipcfd.quick_estimate.case import solver_controls
from shipcfd.quick_estimate.reading import (
    MESH_FILES,
    fingerprint_of_inventory,
    mesh_fingerprint,
)
from shipcfd.run_record import RunRecordError, load_run_record, prepare_run, solve_end
from tests._wigley import write_wigley_stl

FN = 0.2


@pytest.fixture
def config_path(tmp_path):
    write_wigley_stl(tmp_path / "hull.stl")
    data = {
        "schema_version": 2,
        "mode": "prediction",
        "mesh": {"preset": "fine-fs-coarse"},
        "solver": {"end_time": 10, "write_interval": 1, "n_cores": 1, "motion_mode": "fixed"},
        "environment": {"rho_water": 1000, "nu_water": 1e-6},
        "cases": [{
            "case_id": "wigley",
            "stl_path": "hull.stl",
            "scale_factor": 0.04,
            "particulars": {"T": 0.25, "L_pp": 4},
            "fn_sweep": [FN],
            "orientation_check": False,
        }],
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def quick_record(config_path, tmp_path):
    return prepare_run(config_path, "wigley", 0, tmp_path / "runs", method="quick_estimate")


def test_a_quick_record_is_prepared_and_loaded(quick_record):
    record = load_run_record(quick_record)
    assert record.method == "quick_estimate"
    assert record.quick["declared_iterations"] == 4000
    assert solve_end(record) == 4000.0
    assert record.manifest.domain.z_top == 0.0
    generated = quick_record.parent / "inputs/generated"
    assert "simpleFoam" in (generated / "system/controlDict").read_text()
    assert not (generated / "0.orig/alpha.water").exists()
    solver_controls(generated, iterations=4000)


def test_a_time_domain_record_names_no_method(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    data = json.loads(path.read_text())
    assert "method" not in data and "quick_estimate" not in data
    assert load_run_record(path).method == "time_domain"


def test_a_quick_record_leaves_out_the_time_domain_speed_note(config_path, tmp_path):
    config_path.write_text(config_path.read_text().replace(f"- {FN}", "- 0.316"))
    notes = {method: load_run_record(prepare_run(config_path, "wigley", 0, tmp_path / method, method=method)).manifest.notes
             for method in ("time_domain", "quick_estimate")}
    dropped = [n for n in notes["time_domain"] if n not in notes["quick_estimate"]]
    assert len(dropped) == 1 and "Fn 0.316 is above 0.282" in dropped[0]
    assert not any("0.282" in n for n in notes["quick_estimate"])


def test_a_quick_record_refuses_continuation_settings_and_other_methods(config_path, tmp_path):
    with pytest.raises(RunRecordError, match="from the start"):
        prepare_run(config_path, "wigley", 0, tmp_path / "a", method="quick_estimate",
                    animation=True)
    with pytest.raises(RunRecordError, match="unknown calculation method"):
        prepare_run(config_path, "wigley", 0, tmp_path / "b", method="steady")


def test_a_changed_quick_record_is_refused(quick_record):
    data = json.loads(quick_record.read_text())
    data["quick_estimate"]["recipe_id"] = "quick-estimate/0"
    encoded = json.dumps(data, sort_keys=True, indent=2).encode()
    quick_record.write_bytes(encoded)
    quick_record.with_suffix(".json.sha256").write_text(hashlib.sha256(encoded).hexdigest())
    with pytest.raises(RunRecordError, match="Quick estimate record"):
        load_run_record(quick_record)


def test_the_solve_plan_runs_simplefoam_on_the_restored_fields():
    executables = {name: name for name in ("mpirun", "interFoam", "simpleFoam", "topoSet",
                                           "setFields", "renumberMesh", "reconstructParMesh",
                                           "reconstructPar", "decomposePar", "checkMesh")}
    plan = command_plan(executables, phase="solve", n_cores=4, wave_damping=True,
                        method="quick_estimate")
    programs = [step["argv"][5] if step.get("argv", [""])[0] == "mpirun" else step["argv"][0]
                for step in plan if "argv" in step]
    assert "simpleFoam" in programs and "interFoam" not in programs
    assert not {"topoSet", "setFields", "renumberMesh"} & set(programs)
    time_domain = command_plan(executables, phase="solve", n_cores=4, wave_damping=True)
    assert any("interFoam" in step.get("argv", []) for step in time_domain)
    with pytest.raises(ValueError, match="from the start"):
        command_plan(executables, phase="solve", n_cores=4, wave_damping=True, resume=True,
                     method="quick_estimate")


def test_solver_controls_refuse_another_schedule(quick_record):
    generated = quick_record.parent / "inputs/generated"
    control = generated / "system/controlDict"
    control.write_text(control.read_text().replace("writeInterval   1000;",
                                                   "writeInterval   500;"))
    with pytest.raises(ValueError, match="writeInterval"):
        solver_controls(generated, iterations=4000)


def _write_double_body_outputs(case, n=4000, total=-2.0):
    """A settled history of the half hull, as the forces function object writes it."""
    folder = case / "postProcessing/forces/0"
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(3)
    lines = ["# Force", "# CofR : (0 0 0)", "#",
             "# Time total_x total_y total_z pressure_x pressure_y pressure_z viscous_x "
             "viscous_y viscous_z"]
    for i in range(1, n + 1):
        p = 0.05 * total + 1e-5 * rng.standard_normal()
        s = 0.95 * total + 1e-5 * rng.standard_normal()
        lines.append(f"{i} ({p + s!r} 0 0) ({p!r} 0 0) ({s!r} 0 0)")
    (folder / "force.dat").write_text("\n".join(lines) + "\n")
    yplus = case / "postProcessing/yPlus/4000"
    yplus.mkdir(parents=True, exist_ok=True)
    (yplus / "yPlus.dat").write_text("# y+ ()\n# Time patch min max average\n"
                                     "4000 hull 1.0 120.0 25.0\n")
    (case / "log.simpleFoam").write_text("Time = 4000\n\nEnd\n")


def _execute(path, project, *, solve_ok=True, seen=None):
    def runner(context, cancel):
        if context.phase == "solve":
            _write_double_body_outputs(context.case_dir)
            # as the native worker does before it starts the solver
            (context.attempt_dir / "native-mesh.json").write_text(json.dumps(
                {"schema": "shipcfd.initialized-mesh/1",
                 "files": mesh_inventory(context.case_dir)}))
            if seen is not None:
                seen["fingerprint"] = mesh_fingerprint(context.case_dir)
        else:
            (context.case_dir / "log.fixture").write_text("SYNTHETIC TEST\nEnd\n")
            for rank in (0, 1):
                mesh = context.case_dir / f"processor{rank}/constant/polyMesh"
                mesh.mkdir(parents=True, exist_ok=True)
                for name in MESH_FILES:
                    (mesh / name).write_text(f"{name} of rank {rank}\n")
        return StageResult(0, True, mesh_checks_passed=True, normal_end_reached=solve_ok)

    with LocalJobs(project, runner, runner_identity="synthetic/quick-estimate") as queue:
        queued = queue.submit(path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                              key="execute", until="solve")
        assert queued["method"] == "quick_estimate"
        queue.run_next()
        state = queue.run_next()
        assert state["job_id"] == queued["job_id"]
        if solve_ok:
            with pytest.raises(JobError, match="not continued"):
                queue.continue_solve(state["job_id"], expected_sha256=queued["input_sha256"],
                                     key="continue")
    return state


def test_a_quick_run_is_executed_captured_analysed_and_reopened(quick_record, tmp_path):
    seen = {}
    state = _execute(quick_record, tmp_path, seen=seen)
    assert state["outcome"] == "completed"
    root = capture_execution(tmp_path, state)
    analysis = analyse_execution(quick_record, root.name)
    summary = json.loads((analysis / "summary.json").read_text())
    result = summary["quick_estimate"]
    assert summary["method"] == "quick_estimate" and result["status"] == "estimate"
    record = load_run_record(quick_record)
    q = 0.5 * 1000.0 * record.S_used * record.manifest.U_inlet ** 2
    assert result["viscous"]["C_V"] == pytest.approx(2 * 2.0 / q, rel=1e-4)
    assert result["viscous"]["C_shear"] == pytest.approx(0.95 * result["viscous"]["C_V"],
                                                         rel=1e-3)
    e = result["empirical"]
    assert result["total"]["C_T"] == pytest.approx(
        result["viscous"]["C_V"] + e["C_W"] + e["C_B"] + e["C_TR"])
    assert "wall_yplus_outside_band" in [c["code"] for c in result["conditions"]]
    # the solved mesh keeps its identity through capture: the fingerprint taken of the live
    # mesh before capture is the one the saved result carries
    assert seen["fingerprint"]["sha256"] is not None
    assert result["mesh"]["fingerprint"]["sha256"] == seen["fingerprint"]["sha256"]
    assert result["mesh"]["fingerprint"]["domains"] == 2
    row = next(csv.DictReader(io.StringIO((analysis / "results.csv").read_text())))
    assert row["method"] == "quick_estimate" and float(row["C_T"]) == pytest.approx(
        result["total"]["C_T"])
    assert row["mesh_sha256"] == seen["fingerprint"]["sha256"]
    assert row["settled_at_iteration"] == "2000.0"
    # The report is made when it is exported; the analysis holds the numbers it states.
    assert not (analysis / "report.html").exists()
    trace = json.loads((analysis / "trace.json").read_text())
    assert trace["x"] == "iteration" and trace["raw_sample_count"] == 4000
    with pytest.raises(RunRecordError, match="takes no start"):
        analyse_execution(quick_record, root.name, t_start=1.0)
    # reopening verifies every artifact against its record
    reopened, data = load_analysis(quick_record, analysis.name)
    assert reopened == analysis and data["execution_id"] == root.name
    (analysis / "quick_estimate.json").write_text("{}")
    with pytest.raises(RunRecordError):
        load_analysis(quick_record, analysis.name)


def test_an_incomplete_quick_solve_states_no_estimate(quick_record, tmp_path):
    state = _execute(quick_record, tmp_path, solve_ok=False)
    assert state["outcome"] == "failed"
    root = capture_execution(tmp_path, state)
    analysis = analyse_execution(quick_record, root.name, diagnostic=True)
    result = json.loads((analysis / "summary.json").read_text())["quick_estimate"]
    assert result["total"] is None and result["status"] == "no_estimate"
    assert "solve_not_completed" in [c["code"] for c in result["conditions"]]


OTHER_VERSION = "print('Using: OpenFOAM-2506 (synthetic test runtime)')\n"
UNABLE_TO_START = "import sys\nprint('error while loading shared libraries')\nsys.exit(127)\n"


def _standins(folder, simplefoam=None):
    """Stand-ins of a v2412 installation, with ``simplefoam`` as the text of its simpleFoam."""
    from tests.test_native_runtime import STANDIN

    folder.mkdir()
    texts = {name: STANDIN for name in (*PROGRAMS, "mpirun")}
    if simplefoam is not None:
        texts["simpleFoam"] = simplefoam
    for name, text in texts.items():
        (folder / name).write_text(f"#!{sys.executable}\n" + text)
        (folder / name).chmod(0o755)
    return {**os.environ, "PATH": str(folder)}


def _context(record_path, attempt, *, phase="mesh", end_time=4000.0):
    record = load_run_record(record_path)
    attempt.mkdir()
    return StageContext(record.data["run_id"], phase, attempt, record.case_dir, record_path,
                        1, 40.0, end_time, 1)


@pytest.mark.parametrize("simplefoam, reason", [
    (None, "simpleFoam was not found"),
    (OTHER_VERSION, "simpleFoam is not the required OpenFOAM v2412 program"),
    (UNABLE_TO_START, "simpleFoam did not start"),
])
def test_the_time_domain_method_runs_without_a_usable_simplefoam(
        config_path, quick_record, tmp_path, simplefoam, reason):
    assert "simpleFoam" in QUICK_PROGRAMS and "simpleFoam" not in PROGRAMS
    runtime = NativeRuntime(enabled=True,
                            environment=_standins(tmp_path / "standin-bin", simplefoam))
    assert runtime.info["preflight_passed"], runtime.info["detail"]
    assert runtime.info["quick_estimate"]["available"] is False
    assert reason in runtime.info["quick_estimate"]["detail"]
    assert "simpleFoam" not in runtime.executables
    refused = runtime(_context(quick_record, tmp_path / "quick"), None)
    assert refused.returncode is None and refused.retry_allowed is False
    assert reason in refused.detail
    # the time-domain method reaches its own mesher and is not held up
    time_domain = prepare_run(config_path, "wigley", 0, tmp_path / "td")
    result = runtime(_context(time_domain, tmp_path / "time-domain", end_time=10.0),
                     threading.Event())
    assert result.returncode == 0, result.detail


def test_a_changed_simplefoam_holds_up_only_the_quick_estimate(
        config_path, quick_record, tmp_path):
    from tests.test_native_runtime import STANDIN

    environment = _standins(tmp_path / "standin-bin", STANDIN)
    runtime = NativeRuntime(enabled=True, environment=environment)
    assert runtime.info["quick_estimate"]["available"], runtime.info["quick_estimate"]
    assert runtime.info["sha256"][runtime.executables["simpleFoam"]]
    assert "2412" in runtime.info["banners"]["simpleFoam"]
    with open(runtime.executables["simpleFoam"], "a") as program:
        program.write("# updated during the session\n")
    quick = runtime(_context(quick_record, tmp_path / "quick"), threading.Event())
    assert "executable changed (simpleFoam)" in quick.detail and quick.retry_allowed is False
    time_domain = prepare_run(config_path, "wigley", 0, tmp_path / "td")
    result = runtime(_context(time_domain, tmp_path / "time-domain", end_time=10.0),
                     threading.Event())
    assert result.returncode == 0, result.detail


@pytest.mark.parametrize("what", ["removed", "changed", "unreadable"])
def test_a_quick_case_that_cannot_start_does_not_hold_up_the_queue(config_path, tmp_path, what):
    """Its program goes away between the startup check and the launch; the time-domain case
    queued behind it runs without a recovery."""
    from tests.test_native_runtime import STANDIN

    runtime = NativeRuntime(enabled=True, environment=_standins(tmp_path / "standin-bin", STANDIN))
    program = Path(runtime.executables["simpleFoam"])
    records = [prepare_run(config_path, "wigley", 0, tmp_path / name, **options) for name, options in
               (("quick", {"method": "quick_estimate"}), ("time-domain", {}))]
    with LocalJobs(tmp_path, runtime, runner_identity=runtime.identity) as queue:
        jobs = [queue.submit(path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                             key=str(i), until="mesh") for i, path in enumerate(records)]
        assert [queue.get(job["job_id"])["status"] for job in jobs] == ["queued", "queued"]
        if what == "changed":
            program.write_text(program.read_text() + "# updated\n")
        else:
            program.unlink()
        if what == "unreadable":
            program.mkdir()
        first, second = queue.run_next(), queue.run_next()
    assert (first["status"], first["outcome"]) == ("finished", "failed")
    assert first["mesh_attempts"] == 1
    assert "simpleFoam" in first["result"]["detail"]
    assert first["result"]["processes_stopped"] is True
    assert second["job_id"] == jobs[1]["job_id"] and second["accepted_mesh"]


def test_the_mesh_fingerprint_reads_the_topology_files_only(tmp_path):
    for rank in (0, 1, 10, 2):
        mesh = tmp_path / f"processor{rank}/constant/polyMesh"
        mesh.mkdir(parents=True)
        for name in MESH_FILES:
            (mesh / (name + (".gz" if rank == 1 else ""))).write_text(f"{name} of {rank}\n")
    plain = mesh_fingerprint(tmp_path)
    assert plain["domains"] == 4 and plain["files"] == 4 * len(MESH_FILES)
    assert fingerprint_of_inventory(mesh_inventory(tmp_path)) == plain
    # checkMesh and topoSet write sets below the mesh folder; a mesh may also be written at a
    # later time. The sealed inventory lists them, and neither is part of this mesh.
    for extra in ("processor0/constant/polyMesh/sets/badFaces",
                  "processor0/constant/polyMesh/sets/faces",
                  "processor1/constant/polyMesh/cellZones",
                  "processor2/0.5/polyMesh/points"):
        (tmp_path / extra).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / extra).write_text("extra\n")
    inventory = mesh_inventory(tmp_path)
    assert len(inventory) == plain["files"] + 4
    assert fingerprint_of_inventory(inventory) == plain == mesh_fingerprint(tmp_path)
    # one changed or missing topology file is seen
    changed = [{**f, "sha256": "0" * 64} if f["path"].endswith("processor10/constant/polyMesh/owner")
               else f for f in inventory]
    assert fingerprint_of_inventory(changed)["sha256"] != plain["sha256"]
    assert fingerprint_of_inventory(
        [f for f in inventory if f["path"] != "processor2/constant/polyMesh/owner"]) is None


def test_the_mesh_fingerprint_does_not_depend_on_the_reading_platform(tmp_path, monkeypatch):
    """The sealed paths are POSIX paths; a result is also read on Windows."""
    from shipcfd.quick_estimate import reading

    files = [{"path": f"processor{rank}/constant/polyMesh/{name}", "sha256": f"{rank}{name}"}
             for rank in (0, 1) for name in MESH_FILES]
    here = fingerprint_of_inventory(files)
    monkeypatch.setattr(reading, "Path", PureWindowsPath)
    assert here is not None and fingerprint_of_inventory(files) == here
