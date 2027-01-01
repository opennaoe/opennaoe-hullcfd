# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Mesh progress, silent logs, collapsed time steps and failure messages;
elapsed time that survives the wall clock being set back.

Synthetic logs in the format of OpenFOAM v2412 snappyHexMesh and interFoam
output; no OpenFOAM run.
"""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from shipcfd.failure_diagnostics import command_diagnostics
from shipcfd.gui.execution import (
    BOOT_ID,
    attempt_boot_times,
    ExecutionService,
    initial_delta_t,
    mesh_progress,
    readable_result_detail,
    snappy_controls,
    solver_progress,
)


def shell_pass(n, determine=1.2, refine=7.0, balance=37.0):
    return (
        f"\nShell refinement iteration {n}\n----------------------------\n\n"
        "Marked for refinement due to refinement shells             : 0 cells.\n"
        f"Determined cells to refine in = {determine} s\n"
        "Selected for internal refinement : 56 cells (out of 9763637)\n"
        f"Refined mesh in = {refine} s\n"
        "Balancing since max unbalance 0.008 is larger than allowable 0\n"
        f"Balanced mesh in = {balance} s\n"
    )


def test_shell_refinement_reports_its_pass_selection_and_time_per_pass():
    log = "".join(shell_pass(n) for n in range(6, 33)) + "\nShell refinement iteration 33\n"
    progress = mesh_progress(log)
    assert progress["loop"] == "region refinement" and progress["pass"] == 34 and progress["max_passes"] == 100
    assert progress["seconds_per_pass"] == pytest.approx(45.2)
    # Iteration 33 has not printed its selection yet: the previous pass's is shown.
    assert (progress["selected_cells"], progress["selected_pass"]) == (56, 33)
    assert "end" not in progress and "max_remaining_s" not in progress
    # The mean follows the last five complete passes.
    faster = log + "".join(shell_pass(n, balance=0.0) for n in range(33, 40)) + "\nShell refinement iteration 40\n"
    assert mesh_progress(faster)["seconds_per_pass"] == pytest.approx(8.2)
    printed = log + "Determined cells to refine in = 1.1 s\nSelected for internal refinement : 61 cells (out of 9765331)\n"
    assert (mesh_progress(printed)["selected_cells"], mesh_progress(printed)["selected_pass"]) == (61, 34)


def test_the_end_of_a_refinement_loop_follows_the_case_dictionary():
    # minRefinementCells 500 ends the loop much earlier than its limit of 100 passes.
    log = "".join(shell_pass(n) for n in range(0, 2)) + "\nShell refinement iteration 2\n"
    new = mesh_progress(log, {"min_refinement_cells": 500, "surface_level": 5, "region_level": 4})
    assert new["end"] == {"from_pass": 5, "max_cells": 500} and "max_remaining_s" not in new
    # A case saved before 1.0.15 (0) can run to the pass limit: the bound counts the current pass.
    old = mesh_progress(log, {"min_refinement_cells": 0, "region_level": 4})
    assert old["end"] == {"max_cells": 0} and old["max_remaining_s"] == pytest.approx(45.2 * 98)
    surface = mesh_progress("Surface refinement iteration 0\n", {"min_refinement_cells": 500, "surface_level": 5})
    assert surface["end"] == {"from_pass": 6, "max_cells": 500}
    for header in ("Dangling coarse cells refinement iteration 0\n", "Refinement transition refinement iteration 0\n"):
        assert mesh_progress(header, {"min_refinement_cells": 500})["end"] == {"from_pass": 2, "max_cells": 500}
    # doRefine gives the transition loop 10 passes, not 100.
    assert mesh_progress("Refinement transition refinement iteration 3\n")["max_passes"] == 10
    # doRefine gives the feature loop 0 cells whatever the dictionary says.
    feature = "Feature refinement iteration 1\n----\nSelected for feature refinement : 1234 cells (out of 5000)\n"
    progress = mesh_progress(feature, {"min_refinement_cells": 500})
    assert progress["end"] == {"max_cells": 0} and progress["selected_cells"] == 1234 and "max_remaining_s" not in progress
    # Unknown settings give no rule.
    assert "end" not in mesh_progress(log, {"min_refinement_cells": 500})
    assert "end" not in mesh_progress(log, {"region_level": 4})


def morph_pass(n, smooth=29.51, move=8.42):
    # The timed lines of a snapping pass.
    return (
        f"\nMorph iteration {n}\n-----------------\n"
        "--> FOAM Warning : \n    No bounding box for zero-sized pointField\n"
        f"Displacement smoothed in = {smooth} s\n\nMoving mesh ...\nSuccessfully moved mesh\nMoved mesh in = {move} s\n"
    )


def test_snapping_reports_its_fixed_number_of_passes_and_time_per_pass(tmp_path):
    # doSnap runs nFeatureSnapIter passes (10 in the case dictionary).
    log = "".join(morph_pass(n) for n in range(0, 8)) + "\nMorph iteration 8\n"
    progress = mesh_progress(log, {"snap_passes": 10})
    assert progress == {"loop": "snapping", "pass": 9, "max_passes": 10, "seconds_per_pass": pytest.approx(37.93)}
    assert "max_passes" not in mesh_progress(log)
    path = tmp_path / "snappyHexMeshDict"
    path.write_text("snapControls\n{\n    nSmoothPatch 3;\n    nFeatureSnapIter 10;\n}\n")
    assert snappy_controls(path) == {"snap_passes": 10}
    path.write_text("snapControls\n{\n    nFeatureSnapIter 0;\n}\n")
    assert snappy_controls(path) == {"snap_passes": 1}


def test_other_phases_and_logs_without_passes():
    assert mesh_progress("Morphing phase\n--------------\n\nMorph iteration 3\n") == {"loop": "snapping", "pass": 4}
    assert mesh_progress("Layer addition iteration 1\n")["loop"] == "layer addition"
    first = mesh_progress("Surface refinement iteration 0\n")
    assert first == {"loop": "surface refinement", "pass": 1, "max_passes": 100}
    assert mesh_progress("Creating block mesh topology\nEnd\n") is None


def test_a_collapsed_time_step_is_flagged_only_against_the_starting_step(tmp_path):
    steps = "".join(f"Courant Number mean: 0.1 max: 0.9\ndeltaT = {dt}\nTime = {t}\n\n" for t, dt in ((1.0, 2e-3), (1.0001, 9e-9)))
    assert solver_progress(steps, 10, 1e-4)["time_step_collapse"] == {"delta_t_s": 9e-9, "initial_delta_t_s": 1e-4}
    assert "time_step_collapse" not in solver_progress(steps.replace("9e-09", "5e-5").replace("9e-9", "5e-5"), 10, 1e-4)
    assert "time_step_collapse" not in solver_progress(steps, 10, None)
    control = tmp_path / "controlDict"
    control.write_text("startTime 0;\ndeltaT          0.0001;\nmaxDeltaT 0.02;\n")
    assert initial_delta_t(control) == pytest.approx(1e-4)
    control.write_text("deltaT nan;\n")
    assert initial_delta_t(control) is None and initial_delta_t(tmp_path / "missing") is None


FPE = """Time = 12.3456

deltaT = 3.2e-07
#0  Foam::error::printStack(Foam::Ostream&) at ??:?
#1  Foam::sigFpe::sigHandler(int) at ??:?
"""
MPI_FPE = "mpirun noticed that process rank 3 with PID 4242 on node pc exited on signal 8 (Floating point exception).\n"
FATAL = """

--> FOAM FATAL ERROR: (openfoam-2412)
Location in mesh (-1 0.2 -0.5) is inside the surface hull.
Please choose a point outside.

    From void Foam::meshRefinement::findRegions(...)
    in file meshRefinement/meshRefinement.C at line 3125.

FOAM parallel run exiting
"""


@pytest.mark.parametrize("tail", [FPE, MPI_FPE])
def test_a_floating_point_exception_is_reported_as_divergence(tail):
    entry = {"log": "log.interFoam", "returncode": 136}
    diagnosis = command_diagnostics(entry, tail, phase="solve")
    assert diagnosis["kind"] == "diverged" and diagnosis["title"] == "The solution diverged"
    assert diagnosis["memory"] is None and "oom_status" not in diagnosis
    if tail is FPE:
        assert "at simulated time 12.3456 s, last time step 3.2e-07 s" in diagnosis["explanation"]


BANNERS = (
    "trapFpe: Floating point exception trapping enabled (FOAM_SIGFPE).\n",
    "sigFpe : Enabling floating point exception trapping (FOAM_SIGFPE).\n",
)


@pytest.mark.parametrize("banner", BANNERS)
def test_the_trapping_banner_is_not_a_floating_point_exception(banner):
    # OpenFOAM prints these at every start; they are not an exception.
    entry = {"log": "log.interFoam", "returncode": 1}
    assert command_diagnostics(entry, banner + "Time = 1\n\nunrelated failure\n", phase="solve") is None
    assert command_diagnostics(entry, banner + FATAL, phase="solve")["kind"] == "openfoam_error"
    # The shell's own termination line still counts.
    assert command_diagnostics({**entry, "returncode": 136}, banner + "Floating point exception (core dumped)\n", phase="solve")["kind"] == "diverged"


MESSAGE = "Location in mesh (-1 0.2 -0.5) is inside the surface hull.\nPlease choose a point outside."


def ranked(text, rank):
    return "".join(f"[{rank}] {line}\n" if line else "\n" for line in text.splitlines())


@pytest.mark.parametrize("io", [False, True])
def test_an_openfoam_fatal_error_shows_its_message(io):
    tail = FATAL.replace("FATAL ERROR", "FATAL IO ERROR") if io else FATAL
    diagnosis = command_diagnostics({"log": "log.snappyHexMesh", "returncode": 1}, "Refinement phase\n" + tail, phase="mesh")
    assert diagnosis["kind"] == "openfoam_error" and diagnosis["command"] == "snappyHexMesh"
    assert diagnosis["message"] == MESSAGE


@pytest.mark.parametrize("io", [False, True])
def test_a_parallel_fatal_error_is_read_without_rank_markers(io):
    # In parallel each error line carries "[rank] ". Ranks 3 and 0 report
    # the same error with their lines interleaved, and mpirun adds its own lines.
    tail = FATAL.replace("FATAL ERROR", "FATAL IO ERROR") if io else FATAL
    three, zero = ranked(tail, 3).splitlines(), ranked(tail, 0).splitlines()
    interleaved = "\n".join(line for pair in zip(three, zero) for line in pair)
    interleaved += "\n--------------------------------------------------------------------------\nMPI_ABORT was invoked on rank 3\n"
    diagnosis = command_diagnostics({"log": "log.snappyHexMesh", "returncode": 1}, "Refinement phase\n" + interleaved, phase="mesh")
    assert diagnosis["kind"] == "openfoam_error"
    assert diagnosis["message"] == MESSAGE
    assert "[" not in diagnosis["message"]


def test_a_full_disk_is_named():
    tail = "--> FOAM FATAL IO ERROR: (openfoam-2412)\nerror in IOstream \"processor0/12.5/U\" for operation operator<<\nwrite failed: No space left on device\n"
    diagnosis = command_diagnostics({"log": "log.interFoam", "returncode": 1}, tail, phase="solve")
    assert diagnosis["kind"] == "disk_full" and diagnosis["title"] == "The disk is full"


def test_memory_failures_keep_precedence_and_success_or_stop_is_not_a_failure():
    killed = "process rank 1 with PID 1 on node pc exited on signal 9 (Killed).\n" + FATAL
    assert command_diagnostics({"log": "log.interFoam", "returncode": 137}, killed, phase="solve")["kind"] == "sigkill"
    assert command_diagnostics({"log": "log.interFoam", "returncode": 0}, FPE, phase="solve") is None
    assert command_diagnostics({"log": "log.interFoam", "returncode": 1, "supervisor_stop_reason": "stop_requested"}, FPE, phase="solve") is None
    assert command_diagnostics({"log": "log.interFoam", "returncode": 1}, "Time = 1\n", phase="solve") is None


def running_attempt(tmp_path, log_name, text):
    attempt = tmp_path / "case-run/mesh/attempt"
    (attempt / "case").mkdir(parents=True)
    state = {"phase": "mesh", "active_attempt": str(attempt.relative_to(tmp_path)), "status": "running", "input_sha256": "abc"}
    (attempt / "request.json").write_text(json.dumps({"phase": "mesh", "input_sha256": "abc"}))
    (attempt / "native-progress.json").write_text(json.dumps({"commands": [{"log": log_name, "returncode": None}]}))
    log = attempt / "case" / log_name
    log.write_text(text)
    service = ExecutionService.__new__(ExecutionService)
    service.workspace = SimpleNamespace(path=tmp_path)
    return service, state, log


def test_a_running_mesh_reports_progress_and_how_long_its_log_has_been_silent(tmp_path):
    text = "".join(shell_pass(n) for n in range(6, 40)) + "\nShell refinement iteration 40\n"
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", text)
    stale = time.time() - 2400
    os.utime(log, (stale, stale))
    detail = service._attempt_detail(state, "mesh")
    assert detail["mesh_progress"]["pass"] == 41 and detail["log_idle_s"] >= 2399
    assert detail["log_tail"] == text[-8192:]
    # A finished stage reports neither.
    (log.parent.parent / "result.json").write_text(json.dumps({"returncode": 0, "mesh_checks_passed": True}))
    state["status"] = "finished"
    done = service._attempt_detail(state, "mesh")
    assert "mesh_progress" not in done and "log_idle_s" not in done


def worker_started(attempt, seconds_ago, boot_id=None):
    ticks = int((time.clock_gettime(time.CLOCK_BOOTTIME) - seconds_ago) * os.sysconf("SC_CLK_TCK"))
    owner = {"pid": 1, "start_ticks": ticks, "boot_id": boot_id or BOOT_ID.read_text().strip()}
    (attempt / "native-owner.json").write_text(json.dumps(owner))


@pytest.mark.skipif(not BOOT_ID.is_file(), reason="needs the Linux boot id")
def test_elapsed_time_keeps_counting_when_the_wall_clock_is_set_back(tmp_path):
    # With the wall clock set back after the launch, "now" minus the request's
    # file time is negative.
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", shell_pass(1))
    attempt = log.parent.parent
    ahead = time.time() + 3600
    os.utime(attempt / "request.json", (ahead, ahead))
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == 0
    # The computer may have started less than 15 min ago: start the worker
    # within this boot.
    ago = min(900.0, time.clock_gettime(time.CLOCK_BOOTTIME) / 2)
    worker_started(attempt, ago)
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(ago, abs=2)
    # A record from an earlier boot says nothing about this boot's clock.
    worker_started(attempt, ago, boot_id="00000000-0000-0000-0000-000000000000")
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == 0


@pytest.mark.skipif(not BOOT_ID.is_file(), reason="needs the Linux boot id")
def test_records_without_boot_times_fall_back_to_the_worker_start_then_file_times(tmp_path):
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", shell_pass(1))
    attempt = log.parent.parent
    launched = time.time() - 1234
    os.utime(attempt / "request.json", (launched, launched))
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(1234, abs=2)
    ago = min(1200.0, time.clock_gettime(time.CLOCK_BOOTTIME) / 2)
    worker_started(attempt, ago)  # boot clock wins over the wall clock once known
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(ago, abs=2)
    (attempt / "result.json").write_text(json.dumps({"returncode": 0, "mesh_checks_passed": True}))
    finished = launched + 600
    os.utime(attempt / "result.json", (finished, finished))
    state["status"] = "finished"
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(600)


def recorded_commands(attempt, spans, folder="", boot_id=None, done=True):
    """Worker records with boot-clock command times; spans are (start_ago, end_ago) in s."""
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    commands = [
        {"log": "log.snappyHexMesh", "returncode": 0 if (done or end is not None) else None,
         "boot_start_s": now - start, **({"boot_end_s": now - end} if end is not None else {})}
        for start, end in spans
    ]
    (attempt / folder).mkdir(exist_ok=True)
    value = {"commands": commands, "boot_id": boot_id or BOOT_ID.read_text().strip()}
    (attempt / folder / "native-progress.json").write_text(json.dumps(value))
    if done:
        (attempt / folder / "native-result.json").write_text(json.dumps(value))


@pytest.mark.skipif(not BOOT_ID.is_file(), reason="needs the Linux boot id")
def test_elapsed_follows_the_recorded_boot_clock_whatever_the_wall_clock_does(tmp_path):
    uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
    start = min(700.0, uptime / 2)
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", shell_pass(1))
    attempt = log.parent.parent
    for shift in (-3 * 3600, 3 * 3600):  # the request's file time is far off either way
        os.utime(attempt / "request.json", (time.time() + shift,) * 2)
        recorded_commands(attempt, [(start, None)], done=False)
        assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(start, abs=2)
    # Finished: end minus start on the boot clock, display copy included.
    recorded_commands(attempt, [(start, start / 2)])
    recorded_commands(attempt, [(start / 2, start / 4)], folder="mesh-reconstruction")
    (attempt / "result.json").write_text(json.dumps({"returncode": 0, "mesh_checks_passed": True}))
    os.utime(attempt / "result.json", (time.time() - 5 * 3600,) * 2)
    state["status"] = "finished"
    assert service._attempt_detail(state, "mesh")["elapsed_wall_s"] == pytest.approx(start * 3 / 4, abs=0.01)
    # Records from another boot cannot be combined with this one.
    recorded_commands(attempt, [(start / 2, start / 4)], folder="mesh-reconstruction", boot_id="other")
    assert attempt_boot_times(attempt) is None


def test_the_refinement_controls_are_read_from_a_dictionary(tmp_path):
    path = tmp_path / "snappyHexMeshDict"
    path.write_text(
        "castellatedMeshControls\n{\n    minRefinementCells 0;\n    nCellsBetweenLevels 3;\n"
        "    features\n    (\n        { file \"hull.eMesh\"; level 7; }\n    );\n"
        "    refinementSurfaces\n    {\n        hull\n        {\n            level (4 6);\n        }\n    }\n"
        "    refinementRegions\n    {\n        fsOuter\n        {\n            mode inside;\n            levels ((1E15 2));\n        }\n"
        "        fsInner\n        {\n            mode inside;\n            levels ((1E15 5));\n        }\n    }\n}\n"
    )
    assert snappy_controls(path) == {"min_refinement_cells": 0, "surface_level": 6, "region_level": 5}
    path.write_text("// minRefinementCells 0;\n")
    assert snappy_controls(path) == {} and snappy_controls(tmp_path / "missing") == {}


def test_a_running_mesh_takes_the_rule_from_its_own_dictionary(tmp_path):
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", shell_pass(0) + "\nShell refinement iteration 1\n")
    system = log.parent / "system"
    system.mkdir()
    (system / "snappyHexMeshDict").write_text(
        "minRefinementCells 500;\nrefinementSurfaces\n{\n    hull { level (3 5); }\n}\n"
        "refinementRegions\n{\n    fsInner { mode inside; levels ((1E15 4)); }\n}\n"
    )
    detail = service._attempt_detail(state, "mesh")
    assert detail["mesh_progress"]["end"] == {"from_pass": 5, "max_cells": 500}


def test_the_mesh_gate_verdict_is_said_in_words(tmp_path):
    assert readable_result_detail("pass") == "Mesh checks passed."
    noted = "pass; checkMesh flagged 2 failed check(s) [maxNonOrtho=71.2] but no negative volumes — non-fatal"
    assert readable_result_detail(noted) == "Mesh checks passed. Notes: " + noted[6:] + "."
    assert readable_result_detail("Layer coverage 41% is below 60%") == "Layer coverage 41% is below 60%"
    assert readable_result_detail(None) == ""
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", "End\n")
    (log.parent.parent / "result.json").write_text(json.dumps({"returncode": 0, "mesh_checks_passed": True, "detail": "pass"}))
    state["status"] = "finished"
    assert service._attempt_detail(state, "mesh")["detail"] == "Mesh checks passed."


def test_a_failed_display_copy_is_diagnosed_from_its_own_log(tmp_path):
    # The stage shows checkMesh's log after the copy, but a failure of the copy
    # is still read from log.reconstructParMesh, as the copy's own outcome and
    # never as a failure of the accepted mesh.
    service, state, log = running_attempt(tmp_path, "log.checkMesh", "Mesh OK.\n\nEnd\n")
    attempt = log.parent.parent
    (attempt / "mesh-reconstruction").mkdir()
    (attempt / "mesh-reconstruction/native-progress.json").write_text(
        json.dumps({"commands": [{"log": "log.reconstructParMesh", "returncode": 1, "argv": ["reconstructParMesh"]}]})
    )
    (log.parent / "log.reconstructParMesh").write_text(
        "Not well tested & use at your own risk!\n\n--> FOAM FATAL ERROR: (openfoam-2412)\nCannot find processor0\n\n    From main\n"
    )
    detail = service._attempt_detail(state, "mesh")
    assert detail["command"] == "reconstructParMesh" and detail["log_name"] == "checkMesh"
    assert detail["log_tail"] == "Mesh OK.\n\nEnd\n"
    assert "failure_diagnostics" not in detail
    assert detail["display_copy"] == {"status": "failed", "cause": "Cannot find processor0"}
    # While it runs without a record it is "running"; a recorded success is "succeeded".
    progress = attempt / "mesh-reconstruction/native-progress.json"
    progress.write_text(json.dumps({"commands": [{"log": "log.reconstructParMesh", "returncode": None}]}))
    assert service._attempt_detail(state, "mesh")["display_copy"] == {"status": "running"}
    (log.parent / ".shipcfd_mesh_reconstruction").write_text("succeeded\n")
    assert service._attempt_detail(state, "mesh")["display_copy"] == {"status": "succeeded"}


# The end of a failed mesh log, from OpenFOAM v2412
# and Open MPI.
TEARDOWN_TAIL = """    faces on cells with determinant < 0.001                : 0
Finished meshing without any errors
Finished meshing in = 670.54 s.
End

Finalising parallel run
--------------------------------------------------------------------------
mpirun has exited due to process rank 0 with PID 0 on
node pc exiting improperly. There are three reasons this could occur:

1. this process did not call "init" before exiting, but others in
the job did. This can cause a job to hang indefinitely while it waits
for all processes to call "init". By rule, if one process calls "init",
then ALL processes must call "init" prior to termination.

2. this process called "init", but exited without calling "finalize".
By rule, all processes that call "init" MUST call "finalize" prior to
exiting or it will be considered an "abnormal termination"

3. this process called "MPI_Abort" or "orte_abort" and the mca parameter
orte_create_session_dirs is set to false. In this case, the run-time cannot
detect that the abort call was an abnormal termination. Hence, the only
error message you will receive is this one.

This may have caused other processes in the application to be
terminated by signals sent by mpirun (as reported here).

You can avoid this message by specifying -quiet on the mpirun command line.
--------------------------------------------------------------------------
"""


def test_only_the_open_mpi_teardown_report_alone_after_a_normal_end_is_recognized(tmp_path):
    from shipcfd.native_worker import teardown_report_only

    log = tmp_path / "log.snappyHexMesh"
    log.write_text("Shell refinement iteration 0\n" + TEARDOWN_TAIL)
    assert teardown_report_only(log)
    block = TEARDOWN_TAIL[TEARDOWN_TAIL.index("-" * 20):]
    abort = "-" * 74 + "\nMPI_ABORT was invoked on rank 1 in communicator MPI_COMM_WORLD\nwith errorcode 17.\n" + "-" * 74 + "\n"
    for broken in (
        TEARDOWN_TAIL.replace("End\n", ""),  # no normal end
        TEARDOWN_TAIL.replace("Finished meshing without any errors\n", ""),  # snappy did not finish
        TEARDOWN_TAIL.replace("Finalising parallel run\n", ""),  # not the parallel teardown
        TEARDOWN_TAIL.replace("exiting improperly", "exiting badly"),  # another report
        TEARDOWN_TAIL.replace("This may have caused", "This caused"),  # another version's wording
        "--> FOAM FATAL ERROR: (openfoam-2412)\n" + TEARDOWN_TAIL,
        "mpirun noticed that process rank 3 with PID 0 on node pc exited on signal 9 (Killed).\n" + TEARDOWN_TAIL,
        TEARDOWN_TAIL + "mpirun noticed that process rank 3 with PID 0 on node pc exited on signal 11 (Segmentation fault).\n",
        TEARDOWN_TAIL + abort,  # an MPI_ABORT diagnostic after the report
        TEARDOWN_TAIL.replace(block, abort + block),  # and before it
        # The report must follow the end, not precede it.
        TEARDOWN_TAIL.split("Finalising")[0].replace("End\n", "") + "Finalising parallel run\n" + block + "End\n",
    ):
        log.write_text(broken)
        assert not teardown_report_only(log), broken[-160:]
    assert not teardown_report_only(tmp_path / "missing")


def recovery_case(tmp_path, *, ranks=2, rewrite=True, tail=TEARDOWN_TAIL):
    from shipcfd.native_worker import polymesh_state

    case = tmp_path / "case"
    for rank in range(ranks):
        mesh = case / f"processor{rank}" / "constant" / "polyMesh"
        mesh.mkdir(parents=True)
        for name in ("points", "faces", "owner", "neighbour", "boundary"):
            (mesh / name).write_text("decomposed\n")
    before = polymesh_state(case, ranks)
    if rewrite:
        for path in case.glob("processor*/constant/polyMesh/*"):
            path.unlink()
            path.write_text("snapped mesh\n")
    (case / "log.snappyHexMesh").write_text(tail)
    command = {"argv": ["/usr/bin/mpirun", "-np", str(ranks), "--host", f"localhost:{ranks}", "/opt/snappyHexMesh", "-overwrite", "-parallel"],
               "log": "log.snappyHexMesh", "require_end": True, "teardown_recovery": "snappyHexMesh"}
    return case, command, before


@pytest.mark.parametrize("returncode, oom, flag, rewrite, extra, recovered", [
    (1, False, True, True, "", True),  # the case that is recovered: recorded beside mpirun's code
    (17, False, True, True, "-" * 74 + "\nMPI_ABORT was invoked on rank 1 in communicator MPI_COMM_WORLD\nwith errorcode 17.\n" + "-" * 74 + "\n", False),
    (-9, True, True, True, "", False),  # SIGKILL with the kernel's OOM killer seen
    (-9, False, True, True, "", False),  # any signal
    (137, False, True, True, "", False),  # 128 + SIGKILL as an exit status
    # The exact accepted tail and rewritten meshes with any status but the observed 1.
    (2, False, True, True, "", False),
    (17, False, True, True, "", False),
    (110, False, True, True, "", False),  # mpirun's timeout status
    (1, True, True, True, "", False),  # OOM seen during the command
    (1, None, True, True, "", False),  # OOM evidence missing
    (1, False, False, True, "", False),  # another utility, such as a solve
    (1, False, True, False, "", False),  # no processor mesh rewritten
])
def test_teardown_recovery_needs_every_condition(tmp_path, returncode, oom, flag, rewrite, extra, recovered):
    from shipcfd.native_worker import teardown_recovery

    case, command, before = recovery_case(tmp_path, rewrite=rewrite, tail=TEARDOWN_TAIL + extra)
    if not flag:
        command.pop("teardown_recovery")
    counters = {"vmstat:oom_kill": 0}
    entry = {"returncode": returncode, "kernel_oom_observed": oom, "kernel_oom_before": counters, "kernel_oom_after": counters}
    evidence = teardown_recovery(command, entry, case, before)
    if recovered:
        assert evidence == {"utility": "snappyHexMesh", "mpirun_returncode": 1, "ranks": 2, "rewritten_files": 10,
                            "report_sha256": evidence["report_sha256"], "rule": "completed_meshing_with_verified_output"}
    else:
        assert evidence is None
    assert entry["returncode"] == returncode, "the command's own code is never changed"


def test_teardown_recovery_needs_every_rank_and_file_and_readable_oom_counters(tmp_path):
    from shipcfd.native_worker import teardown_recovery

    case, command, before = recovery_case(tmp_path, ranks=3)
    counters = {"vmstat:oom_kill": 4}
    entry = {"returncode": 1, "kernel_oom_observed": False, "kernel_oom_before": counters, "kernel_oom_after": counters}
    assert teardown_recovery(command, entry, case, before)["ranks"] == 3
    assert teardown_recovery(command, {**entry, "kernel_oom_before": {}, "kernel_oom_after": {}}, case, before) is None
    (case / "processor2/constant/polyMesh/faces").unlink()
    assert teardown_recovery(command, entry, case, before) is None
    (case / "processor2/constant/polyMesh/faces.gz").write_bytes(b"\x1f\x8b compressed")
    assert teardown_recovery(command, entry, case, before)["ranks"] == 3
    (case / "processor1/constant/polyMesh/owner").write_text("")
    assert teardown_recovery(command, entry, case, before) is None


def test_the_time_left_ignores_clock_steps_between_solver_steps():
    # ClockTime follows the wall clock; a step back or a jump must not skew the rate.
    def log(clocks):
        return "".join(f"Time = {i * 0.01:.2f}\nExecutionTime = {i} s  ClockTime = {c} s\n" for i, c in enumerate(clocks, 1))

    steady = solver_progress(log([10, 12, 14, 16, 18]), 1.0)
    assert steady["remaining_wall_s"] == pytest.approx((1.0 - 0.05) * 200)
    back = solver_progress(log([10, 12, -3590, -3588, -3586]), 1.0)  # clock set back 1 h
    jump = solver_progress(log([10, 12, 3614, 3616, 3618]), 1.0)  # clock set forward 1 h
    assert back["remaining_wall_s"] == pytest.approx(steady["remaining_wall_s"])
    assert jump["remaining_wall_s"] == pytest.approx(steady["remaining_wall_s"])


def test_a_recovered_mpi_teardown_is_shown_and_not_diagnosed_as_the_failure(tmp_path):
    service, state, log = running_attempt(tmp_path, "log.checkMesh", "Mesh OK.\nEnd\n")
    attempt = log.parent.parent
    (attempt / "native-progress.json").write_text(json.dumps({"commands": [
        {"log": "log.snappyHexMesh", "returncode": 1, "teardown_recovered": {"utility": "snappyHexMesh", "mpirun_returncode": 1}},
        {"log": "log.checkMesh", "returncode": None},
    ]}))
    detail = service._attempt_detail(state, "mesh")
    assert detail["teardown_recovered"] == [{"utility": "snappyHexMesh", "returncode": 1}]
    assert "failure_diagnostics" not in detail
    # Control: the same exit code without a recorded recovery is diagnosed as the failure.
    (attempt / "native-progress.json").write_text(json.dumps({"commands": [
        {"log": "log.snappyHexMesh", "returncode": 1, "kernel_oom_observed": True},
        {"log": "log.checkMesh", "returncode": None},
    ]}))
    detail = service._attempt_detail(state, "mesh")
    assert "teardown_recovered" not in detail and detail["failure_diagnostics"]



def test_a_clock_set_forward_does_not_make_a_live_log_look_silent(tmp_path, monkeypatch):
    text = "".join(shell_pass(n) for n in range(0, 3)) + "\nShell refinement iteration 3\n"
    service, state, log = running_attempt(tmp_path, "log.snappyHexMesh", text)
    assert service._attempt_detail(state, "mesh")["log_idle_s"] < 5
    real = time.time
    monkeypatch.setattr("shipcfd.gui.execution.time.time", lambda: real() + 3 * 3600)
    assert service._attempt_detail(state, "mesh")["log_idle_s"] < 5
    # A log that really stops is still measured, on the boot clock.
    boot = time.clock_gettime(time.CLOCK_BOOTTIME)
    monkeypatch.setattr("shipcfd.gui.execution._boot_now", lambda: boot + 2400)
    assert service._attempt_detail(state, "mesh")["log_idle_s"] >= 2399


def test_a_stage_is_not_started_without_enough_free_disk(tmp_path, monkeypatch):
    import shipcfd.native_runtime as native_runtime

    runtime = native_runtime.NativeRuntime.__new__(native_runtime.NativeRuntime)
    runtime.info = {"preflight_passed": True, "resources": {}}
    runtime.environment = {}
    monkeypatch.setattr(native_runtime, "load_run_record", lambda path: SimpleNamespace(spec=SimpleNamespace(motion_mode="fixed", solver_mode="time_accurate")))
    monkeypatch.setattr(native_runtime, "refresh_resources", lambda *a, **k: {"execution_block": None})
    monkeypatch.setattr(native_runtime, "MIN_FREE_BYTES", 1 << 62)
    context = SimpleNamespace(input_record=tmp_path, phase="mesh", case_dir=tmp_path)
    result = runtime(context, None)
    assert result.returncode == 125 and result.retry_allowed is False
    assert "GiB of disk space is free" in result.detail and "Nothing was run" in result.detail


def test_single_machine_mpi_defaults_keep_a_value_already_set():
    from shipcfd.native_runtime import MPI_DEFAULTS, NativeRuntime

    runtime = NativeRuntime(enabled=False, environment={"OMPI_MCA_btl_tcp_if_include": "eth0"})
    assert runtime.environment["OMPI_MCA_btl_tcp_if_include"] == "eth0"
    assert runtime.environment["OMPI_MCA_oob_tcp_if_include"] == "lo"
    assert runtime.environment["OMPI_MCA_btl_vader_single_copy_mechanism"] == "none"
    assert set(MPI_DEFAULTS) == {"OMPI_MCA_btl_tcp_if_include", "OMPI_MCA_oob_tcp_if_include", "OMPI_MCA_btl_vader_single_copy_mechanism"}
