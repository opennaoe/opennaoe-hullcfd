# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""One service-owned worker across every preparation in one GUI workspace."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import trimesh

from shipcfd.domain import estimate_cell_count
from shipcfd.resource_policy import stage_resources
from shipcfd.mesh_gate import MeshGateError, parse_checkmesh
from shipcfd.failure_diagnostics import command_diagnostics
from shipcfd.gui.geometry import hull_sections
from shipcfd.gui.numerical_guidance import numerical_guidance, preparation_notes
from shipcfd.gui.projects import ProjectDocuments
from shipcfd.gui.results import ResultsManager
from shipcfd.gui.viewer import ViewerManager, surface_outline
from shipcfd.gui.workspace import SOLVE_MESH_PRESETS, Conflict, InputError, _identifier
from shipcfd.local_jobs import (
    JobBusy,
    JobError,
    JobStateChanged,
    LocalJobs,
    StageResult,
    _unstarted_continuation,
)
from shipcfd.mesh_gate import MESH_YPLUS_BAND
from shipcfd.native_runtime import PROGRAMS, QUICK_PROGRAMS, RECONSTRUCTION_STATUS, NativeRuntime, prove_process_absence
from shipcfd.native_worker import memory_snapshot
from shipcfd.resources import refresh_resources
from shipcfd import animation_frames, methods
from shipcfd.run_record import _owned, load_run_record, solve_end, surfaces_every_save


# snappyHexMesh v2412 log headers and the pass limit snappyRefineDriver::doRefine gives each refinement loop
# (v2412 source: 100, but 10 for the transition loop).
SNAPPY_LOOPS = {
    "Feature refinement iteration": "feature refinement",
    "Surface refinement iteration": "surface refinement",
    "Shell refinement iteration": "region refinement",
    "Dangling coarse cells refinement iteration": "dangling-cell refinement",
    "Refinement transition refinement iteration": "transition refinement",
    "Morph iteration": "snapping",
    "Layer addition iteration": "layer addition",
}
SNAPPY_MAX_PASSES = {
    "feature refinement": 100,
    "surface refinement": 100,
    "region refinement": 100,
    "dangling-cell refinement": 100,
    "transition refinement": 10,
}
SNAPPY_PASS = re.compile(r"(?m)^(" + "|".join(map(re.escape, SNAPPY_LOOPS)) + r") (\d+)\s*$")
SNAPPY_SECONDS = re.compile(
    r"(?m)^(?:Determined cells to refine in|Refined mesh in|Balanced mesh in) = ([0-9.eE+-]+) s"
)
SNAPPY_SELECTED = re.compile(r"(?m)^Selected for (?:feature |internal )?refinement : (\d+) cells")
# The two timed steps of a snapping (morph) pass.
SNAPPY_SNAP_SECONDS = re.compile(r"(?m)^(?:Displacement smoothed in|Moved mesh in) = ([0-9.eE+-]+) s")
# interFoam shortens deltaT to respect the Courant limits; one hundredth of the
# starting step marks a collapse.
TIME_STEP_COLLAPSE_FRACTION = 0.01
# Longest credible wall time between two printed solver steps for the time-left
# estimate; a larger jump in ClockTime is a clock step, not solver work.
ETA_MAX_STEP_S = 600


# The logs a stage may name: those of the programs the native command plans run, and of the
# steps that divide an accepted mesh again between fewer or more processes before a solve.
STAGE_LOGS = {f"log.{name}" for name in (
    *PROGRAMS, *QUICK_PROGRAMS, "globalMeshForSolve", "solveDecompose", "checkSolveLayout")}


def _boot_now():
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None


def _boot_id():
    try:
        return BOOT_ID.read_text().strip()
    except OSError:
        return None


def attempt_boot_times(attempt):
    """Start and end of an attempt's commands on the boot clock, from its own records.

    The worker records boot_start_s and boot_end_s for every command, with its
    boot id; the display copy has its own guardian. None for records
    written before that, or when the guardians disagree on the boot.
    """
    starts, ends, boots = [], [], set()
    for folder in ("", "mesh-reconstruction/"):
        record = _owned(attempt, folder + "native-result.json")
        if not record.is_file():
            record = _owned(attempt, folder + "native-progress.json")
        if not record.is_file():
            continue
        try:
            value = json.loads(record.read_text())
        except (OSError, ValueError):
            return None
        commands = value.get("commands") if isinstance(value, dict) else None
        if not isinstance(commands, list):
            continue
        times = [
            (entry.get("boot_start_s"), entry.get("boot_end_s"))
            for entry in commands
            if isinstance(entry, dict)
        ]
        found = [t for t in times if isinstance(t[0], (int, float)) and math.isfinite(t[0])]
        if not found:
            continue
        boots.add(value.get("boot_id"))
        starts.extend(t[0] for t in found)
        ends.extend(t[1] for t in found if isinstance(t[1], (int, float)) and math.isfinite(t[1]))
    if not starts or len(boots) != 1 or None in boots:
        return None
    return {"boot_id": boots.pop(), "start": min(starts), "end": max(ends) if ends else None}


def attempt_elapsed_s(attempt, *, live, request_mtime, finish_mtime):
    """Seconds an attempt has run (live) or ran (finished).

    On the boot clock from the worker's records wherever they exist, so a
    wall clock set back or forward during the run neither stalls nor jumps it;
    file times only for records written before that.
    """
    times = attempt_boot_times(attempt)
    if live:
        now = _boot_now()
        if times and now is not None and times["boot_id"] == _boot_id():
            return max(0.0, now - times["start"])
        owner = worker_elapsed_s(attempt)
        if owner is not None:
            return owner
        return max(0.0, datetime.now(timezone.utc).timestamp() - request_mtime)
    if times and times["end"] is not None:
        return max(0.0, times["end"] - times["start"])
    if finish_mtime is None:
        return None
    return max(0.0, finish_mtime - request_mtime)


def snappy_end_rule(loop, controls):
    """When OpenFOAM v2412 ends a refinement loop, from the attempt's snappyHexMeshDict.

    A loop ends when a pass selects no cells or, from iteration L on, when it
    selects at most minRefinementCells (snappyRefineDriver): L is the highest
    surface level (surface loop), the highest refinement-region level (region
    loop) or 1 (dangling-cell and transition loops). The feature loop is given
    0 cells by doRefine whatever the dictionary says. Passes count from 1, so
    iteration L is pass L + 1.
    """
    if loop == "feature refinement":
        return {"max_cells": 0}
    minimum = controls.get("min_refinement_cells")
    level = {
        "surface refinement": controls.get("surface_level"),
        "region refinement": controls.get("region_level"),
        "dangling-cell refinement": 1,
        "transition refinement": 1,
    }.get(loop)
    if minimum is None or level is None:
        return None
    return {"max_cells": 0} if minimum == 0 else {"from_pass": level + 1, "max_cells": minimum}


def mesh_progress(text, controls=None):
    """The latest snappyHexMesh loop and pass in a log tail.

    Refinement loops add the cells the last reported pass selected, the mean
    time of the last complete passes and the rule that ends the loop. Only a
    loop that ends when no cell is selected (an earlier saved case) gets an
    upper bound on the time left, at OpenFOAM's pass limit. Snapping adds its
    fixed number of passes (nFeatureSnapIter) and its mean time per pass.
    """
    passes = list(SNAPPY_PASS.finditer(text))
    if not passes:
        return None
    last = passes[-1]
    loop, number = SNAPPY_LOOPS[last[1]], int(last[2])
    result = {"loop": loop, "pass": number + 1}
    same = [m for m in passes if m[1] == last[1]]

    def mean_seconds(pattern):
        times = []
        for start, end in zip(same, same[1:]):
            seconds = [float(x) for x in pattern.findall(text, start.end(), end.start())]
            if seconds and all(math.isfinite(x) and x >= 0 for x in seconds):
                times.append(sum(seconds))
        return sum(times[-5:]) / len(times[-5:]) if times else None

    if loop == "snapping":
        # snappySnapDriver::doSnap runs nFeatureSnapIter morph passes (v2412).
        if (controls or {}).get("snap_passes"):
            result["max_passes"] = controls["snap_passes"]
        if (seconds := mean_seconds(SNAPPY_SNAP_SECONDS)) is not None:
            result["seconds_per_pass"] = seconds
    if loop in SNAPPY_MAX_PASSES:
        cap = SNAPPY_MAX_PASSES[loop]
        result["max_passes"] = cap
        if (seconds := mean_seconds(SNAPPY_SECONDS)) is not None:
            result["seconds_per_pass"] = seconds
        # The current pass's selection, or the previous pass's if not yet printed.
        current = SNAPPY_SELECTED.findall(text, same[-1].end())
        previous = SNAPPY_SELECTED.findall(text, same[-2].end(), same[-1].start()) if len(same) > 1 else []
        if current:
            result["selected_cells"], result["selected_pass"] = int(current[-1]), number + 1
        elif previous:
            result["selected_cells"], result["selected_pass"] = int(previous[-1]), int(same[-2][2]) + 1
        rule = snappy_end_rule(loop, controls or {})
        if rule:
            result["end"] = rule
            if rule["max_cells"] == 0 and loop != "feature refinement" and "seconds_per_pass" in result:
                # The current pass may have just begun, so it counts in full.
                result["max_remaining_s"] = result["seconds_per_pass"] * max(0, cap - number)
    return result


def _block(text, name):
    """The body of the first `name { ... }` dictionary in OpenFOAM text, or ""."""
    match = re.search(r"(?m)^\s*" + re.escape(name) + r"\s*\{", text)
    if not match:
        return ""
    depth, index = 1, match.end()
    while depth and index < len(text):
        depth += {"{": 1, "}": -1}.get(text[index], 0)
        index += 1
    return text[match.end():index - 1] if depth == 0 else ""


def snappy_controls(path):
    """minRefinementCells, the highest surface and region levels and the snapping passes of a snappyHexMeshDict.

    Missing or unreadable entries are left out.
    """
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {}
    controls = {}
    minimum = re.search(r"(?m)^\s*minRefinementCells\s+(\d+)\s*;", text)
    if minimum:
        controls["min_refinement_cells"] = int(minimum[1])
    surface = [int(m) for m in re.findall(r"\blevel\s*\(\s*\d+\s+(\d+)\s*\)", _block(text, "refinementSurfaces"))]
    region = [int(m) for m in re.findall(r"\blevels\s*\(\s*\(\s*[-+0-9.eE]+\s+(\d+)\s*\)", _block(text, "refinementRegions"))]
    if surface:
        controls["surface_level"] = max(surface)
    if region:
        controls["region_level"] = max(region)
    snap = re.search(r"(?m)^\s*nFeatureSnapIter\s+(\d+)\s*;", _block(text, "snapControls"))
    if snap:
        # doSnap runs one morph pass without feature snapping (v2412).
        controls["snap_passes"] = max(1, int(snap[1]))
    return controls


def _solver_detail(text, quick):
    """Say the end of a Quick solve in iterations, without editing the saved evidence."""
    if quick and text == "requested end time reached":
        return "all iterations completed"
    if quick and isinstance(text, str) and text.startswith("stop requested; the save of the last time step is not confirmed:"):
        text = re.sub(
            r"^stop requested; the save of the last time step is not confirmed: the log ends at ([0-9]+) s and no complete saved time was verified",
            r"stop requested; the log ends at iteration \1. A new Quick solve starts from a uniform stream",
            text,
        )
    return text


def readable_result_detail(text):
    """The mesh gate records "pass" or "pass; <notes>" (mesh_gate.py); say it in words."""
    if not isinstance(text, str):
        return ""
    if text == "pass":
        return "Mesh checks passed."
    if text.startswith("pass; "):
        notes = text[len("pass; "):]
        return f"Mesh checks passed. Notes: {notes}{'' if notes.endswith('.') else '.'}"
    return text


def solver_progress(text, end_time, initial_delta_t=None):
    """Read observed solver steps. ETA needs two completed wall-clock samples."""
    number = r"[-+0-9.eE]+"
    detail = {"end_time_s": end_time}
    current = None
    samples = []
    for line in text.splitlines():
        match = re.fullmatch(rf"Time\s*=\s*({number})\s*", line.strip())
        if match:
            try:
                current = float(match[1])
            except ValueError:
                current = None
            if current is not None and math.isfinite(current):
                detail["simulation_time_s"] = current
        match = re.fullmatch(rf"deltaT\s*=\s*({number})\s*", line.strip())
        if match:
            try:
                dt = float(match[1])
                if math.isfinite(dt) and dt > 0:
                    detail["delta_t_s"] = dt
            except ValueError:
                pass
        match = re.search(
            rf"ExecutionTime\s*=\s*{number}\s+s\s+ClockTime\s*=\s*({number})\s+s", line
        )
        if match and current is not None:
            try:
                clock = float(match[1])
                if math.isfinite(clock) and math.isfinite(current):
                    samples.append((current, clock))
            except ValueError:
                pass
    if (
        isinstance(initial_delta_t, float) and initial_delta_t > 0
        and detail.get("delta_t_s", math.inf) < TIME_STEP_COLLAPSE_FRACTION * initial_delta_t
    ):
        detail["time_step_collapse"] = {"delta_t_s": detail["delta_t_s"], "initial_delta_t_s": initial_delta_t}
    value = detail.get("simulation_time_s")
    if value is not None and end_time > 0:
        detail["progress_fraction"] = max(0.0, min(1.0, value / end_time))
    if len(samples) >= 2:
        # OpenFOAM's ClockTime follows the wall clock, which a
        # computer can set back and forward during a run. Steps between
        # consecutive samples that go backwards, or jump by more than
        # ETA_MAX_STEP_S, are left out of the rate instead of distorting it.
        recent = samples[-200:]
        dt = wall = 0.0
        for (t0, c0), (t1, c1) in zip(recent, recent[1:]):
            if t1 > t0 and 0 <= c1 - c0 <= ETA_MAX_STEP_S:
                dt, wall = dt + (t1 - t0), wall + (c1 - c0)
        if dt > 0 and wall > 0:
            detail["remaining_wall_s"] = max(0.0, (end_time - recent[-1][0]) * wall / dt)
            detail["eta_basis"] = (
                "Observed completed solver steps; remaining time is an estimate"
            )
    return detail


BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def worker_elapsed_s(attempt):
    """Seconds since this attempt's native worker started, on the kernel's boot clock.

    The worker records its start in clock ticks since boot, with the boot id
    (native-owner.json). Setting the wall clock back does not move this clock, so
    a running stage's elapsed time cannot stay at zero while the stage runs.
    None when the record is missing or from an earlier boot.
    """
    try:
        owner = json.loads(_owned(attempt, "native-owner.json").read_text())
        ticks = owner["start_ticks"]
        if type(ticks) is not int or ticks < 0 or owner.get("boot_id") != BOOT_ID.read_text().strip():
            return None
        value = time.clock_gettime(time.CLOCK_BOOTTIME) - ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def initial_delta_t(path):
    """The starting deltaT of a frozen controlDict, or None if it cannot be read."""
    try:
        match = re.search(r"(?m)^deltaT\s+([0-9.eE+-]+)\s*;", path.read_text(errors="replace"))
        value = float(match[1]) if match else None
    except (OSError, ValueError):
        return None
    return value if value is not None and math.isfinite(value) and value > 0 else None


class ExecutionService:
    def __init__(self, workspace, runtime=None):
        self.workspace = workspace
        self.runtime = runtime if runtime is not None else NativeRuntime()
        self.wake, self.closing = threading.Event(), threading.Event()
        self.queue = LocalJobs(
            workspace.path, self._run, runner_identity=self.runtime.identity
        )
        try:
            self.queue.pause_pending()
            self.projects = ProjectDocuments(workspace)
        except Exception:
            self.queue.close()
            raise
        self.lock = threading.Lock()
        self.error = None
        if "resources" in self.runtime.info:
            self.workspace.resource_provider = lambda: refresh_resources(self.runtime.info["resources"], environment=getattr(self.runtime, "environment", None))
            self.queue.resource_provider = self.workspace.resource_provider
            self.queue.automatic_resources = self.workspace.automatic_resources
        self.estimates = {}
        self._accepted_cell_counts = {}
        self._history_lock = threading.Lock()
        self._stage_event_cursor = 0
        self._stage_records = {}
        self._stage_attempts = {}
        self.results = ResultsManager(workspace, self.queue)
        self.viewer = ViewerManager(workspace, self.queue, self.runtime)
        self.thread = threading.Thread(target=self._work, name="shipcfd-worker")
        self.thread.start()

    def _run(self, context, cancel):
        if self.closing.is_set():
            return StageResult(
                None, True, detail="service closing before native launch"
            )
        return self.runtime(context, cancel)

    def _require_execution_resources(self):
        if "resources" in self.runtime.info:
            info = refresh_resources(self.runtime.info["resources"], environment=getattr(self.runtime, "environment", None))
            if info["execution_block"]:
                raise Conflict(info["execution_block"])

    def state(self, runs=()):
        snapshot, revisions = self.queue.snapshot(revisions=True)
        states = [
            s for s in snapshot if s["job_id"] not in self.workspace._tombstones
        ]
        jobs = []
        history = self._stage_history()
        confirmed_settings = {
            event["target_run_id"]
            for event in self.workspace._case_events
            if event["action"] == "update_current"
        }
        for state in states:
            quick = state.get("method") == methods.QUICK_ESTIMATE
            summary = {
                k: state[k]
                for k in ("job_id", "phase", "status", "outcome", "mesh_attempts")
            }
            # Which state of the job this is. A stop or a cancellation returns
            # it, so that it acts only on the state it was confirmed for.
            summary["revision"] = revisions[state["job_id"]]
            if quick:
                summary["method"] = methods.QUICK_ESTIMATE
            summary["detail"] = _solver_detail(
                state["result"]["detail"] if state["result"] else "", quick and state["phase"] == "solve"
            )
            summary["accepted_mesh"] = bool(state.get("accepted_mesh"))
            summary["automatic_retry"] = bool(state.get("automatic_retry"))
            summary["no_saved_fields"] = (state.get("outcome") == "failed"
                and (state.get("result") or {}).get("checkpoint") == "unavailable"
                and "No complete saved solution was found" in summary["detail"])
            # Visualization lists an ended solve by the files it has.
            if not quick and state["phase"] == "solve" and state["status"] == "finished":
                summary["fields_saved"] = self.viewer.fields_saved(state)
                summary["animation_saved"] = self.viewer.animation_saved(state)
            summary["can_recover"] = state["status"] == "recovery_required"
            summary["continuation_pending"] = bool(state.get("resume_source")) and (
                state["status"] in {"paused", "waiting", "queued"}
                or _unstarted_continuation(state)
            )
            if state.get("continued_from"):
                summary["continued_from"] = state["continued_from"]
            summary["can_continue_solve"] = (
                (
                    bool(state.get("resume_candidate"))
                    or (state.get("result") or {}).get("checkpoint") == "unverified"
                    or state.get("outcome") == "completed"
                )
                and not quick
                and state["phase"] == "solve"
                and bool(state.get("accepted_mesh"))
                and state["status"] == "finished"
            )
            if state.get("resume_candidate"):
                summary["checkpoint_time_s"] = state["resume_candidate"]["checkpoint"][
                    "time"
                ]
            elif state.get("resume_source") and (
                state["status"]
                in {"paused", "waiting", "queued", "running", "stop_requested"}
                or _unstarted_continuation(state)
            ):
                summary["checkpoint_time_s"] = state["resume_source"]["checkpoint"][
                    "time"
                ]
            stages = self._stage_details(state, history.get(state["job_id"], {}))
            summary["stage_details"] = stages
            summary["solver_settings_defined"] = bool(
                quick
                or state["job_id"] in self.workspace._solver_intents
                or state["job_id"] in confirmed_settings
                or state.get("control_from_record")
                or state.get("resume_source")
                or stages.get("solve")
                or (state["phase"] == "solve" and state.get("until") == "solve")
            )
            if state["active_attempt"]:
                phase = Path(state["active_attempt"]).parent.name
                current = stages.get(phase, {})
                for field in (
                    "elapsed_wall_s",
                    "command",
                    "log_tail",
                    "log_name",
                    "simulation_time_s",
                    "end_time_s",
                    "iteration",
                    "declared_iterations",
                    "delta_t_s",
                    "remaining_wall_s",
                    "eta_basis",
                    "progress_fraction",
                    "mesh_gate",
                    "mesh_progress",
                    "log_idle_s",
                    "time_step_collapse",
                ):
                    if field in current:
                        summary[field] = current[field]
            if state.get("accepted_mesh"):
                evidence = (
                    _owned(self.workspace.path, state["accepted_mesh"]["case"]).parent
                    / "native-evidence.json"
                )
                mesh_key = state["accepted_mesh"]["case"]
                if mesh_key not in self._accepted_cell_counts:
                    try:
                        self._accepted_cell_counts[mesh_key] = parse_checkmesh(
                            evidence.parent / "case/log.checkMesh"
                        ).n_cells
                    except (OSError, MeshGateError):
                        self._accepted_cell_counts[mesh_key] = None
                summary["accepted_cells"] = self._accepted_cell_counts[mesh_key]
                summary["mesh_workers"] = state["accepted_mesh"].get("workers")
                if evidence.is_file():
                    summary["accepted_mesh_gate"] = json.loads(
                        evidence.read_text()
                    ).get("mesh_gate")
            jobs.append(summary)
        for run in runs:
            if run["run_id"] not in self.estimates:
                record = load_run_record(self.workspace.path / run["record"])
                value = record.manifest.domain.yplus_estimate
                surface = trimesh.load(
                    record.path.parent
                    / "inputs/generated/constant/triSurface/hull.stl",
                    force="mesh",
                    process=False,
                )
                self.estimates[run["run_id"]] = {
                    "n_cores": record.spec.n_cores,
                    "automatic_resources": self.workspace.automatic_resources(run["run_id"]),
                    "estimated_cells": round(estimate_cell_count(record.manifest.domain)["total"]),
                    "numerical_guidance": numerical_guidance(record),
                    "yplus_estimate": value,
                    "in_band": MESH_YPLUS_BAND[0] <= value <= MESH_YPLUS_BAND[1],
                    # 0 in cases saved before 1.0.15: every refinement loop then
                    # runs to OpenFOAM's 100-pass cap.
                    "min_refinement_cells": snappy_controls(
                        record.path.parent / "inputs/generated/system/snappyHexMeshDict"
                    ).get("min_refinement_cells"),
                    "resolved": {
                        "hull_bounds": surface.bounds.tolist(),
                        "hull_outline": surface_outline(surface.vertices),
                        "hull_sections": hull_sections(surface),
                        **{
                            key: getattr(record.manifest, key)
                            for key in (
                                "L_pp_used",
                                "length_basis",
                                "B_computed",
                                "T_used",
                                "T_source",
                                "nabla",
                                "S",
                                "Re",
                                "Fn_max",
                            )
                        },
                        "S_used": record.S_used,
                        "S_source": record.S_source,
                        "half_body_input": record.manifest.stl_ingestion.half_body_input,
                        "domain": {
                            key: getattr(record.manifest.domain, key)
                            for key in (
                                "x_inlet",
                                "x_outlet",
                                "y_side",
                                "z_bottom",
                                "z_top",
                                "h0",
                                "nx",
                                "ny",
                                "nz",
                                "hull_level_min",
                                "hull_level_max",
                                "boundary_layers",
                            )
                        },
                        "notes": preparation_notes(record),
                    },
                }
        resources = self.workspace.resource_provider() if getattr(self.workspace, "resource_provider", None) else None
        estimates = {key: dict(value) for key, value in self.estimates.items()}
        if resources:
            for estimate in estimates.values():
                estimate["mesh_resource_plan"] = stage_resources(
                    resources, "mesh", estimate["estimated_cells"], estimate["n_cores"],
                    automatic=estimate["automatic_resources"],
                )
            for job in jobs:
                estimate = estimates.get(job["job_id"])
                if not estimate or not job.get("accepted_mesh"):
                    continue
                failure = job.get("stage_details", {}).get("solve", {}).get("failure_diagnostics") or {}
                budget = (failure.get("memory") or {}).get("start", {}).get("memory_available_bytes")
                witnessed = (failure.get("kind") == "allocation_failed" or failure.get("oom_observed")
                             and (failure.get("mpi_rank") is not None or failure.get("returncode") in (-9, 137)))
                prior = ({"available_bytes": budget, "workers": failure["mpi_processes"]}
                         if witnessed and type(budget) is int and budget > 0 and failure.get("mpi_processes") else None)
                job["fresh_resource_plan"] = stage_resources(resources, "solve", job.get("accepted_cells"),
                    job.get("mesh_workers") or estimate["n_cores"], automatic=estimate["automatic_resources"] or job["automatic_retry"],
                    prior=prior)
        project = self.projects.state()
        return {
            "selected_revision": project["revision"],
            "project": {k: v for k, v in project.items() if k != "input"},
            **self.results.catalogue(self.workspace.retained_runs()),
            "jobs": jobs,
            "mesh_estimates": estimates,
            "memory_now": memory_snapshot(),
            "memory_now_observed_at": datetime.now(timezone.utc).isoformat(),
            "worker_error": self.error,
            "runtime": {
                k: v
                for k, v in self.runtime.info.items()
                if k
                not in {
                    "banners",
                    "environment",
                    "sha256",
                    "executables",
                    "worker_sha256",
                }
            } | ({"resources": resources} if resources else {}),
        }

    def _stage_history(self):
        """Last attempt per case and phase, selected by durable journal order.

        Directory dates and UUID ordering do not establish which retry is latest.
        Journal-bound attempts also prevent unrelated files being shown as logs.
        """
        with self._history_lock:
            while True:
                events = self.queue.events(after=self._stage_event_cursor, limit=1000)
                for event in events:
                    state = event["state"]
                    relative = state["active_attempt"]
                    if relative:
                        attempt = _owned(self.workspace.path, relative)
                        record = _owned(self.workspace.path, state["record"])
                        phase = attempt.parent.name
                        if (
                            phase not in {"mesh", "solve"}
                            or attempt.parent.parent != record.parent
                        ):
                            raise InputError(
                                "Execution attempt does not belong to this case"
                            )
                        _identifier(attempt.name)
                        self._stage_records.setdefault(state["job_id"], {})[phase] = (
                            state
                        )
                        # The attempts of the current submission, in journal order:
                        # a first mesh attempt starts a new list.
                        attempts = self._stage_attempts.setdefault(state["job_id"], {}).setdefault(phase, [])
                        if not attempts or attempts[-1] != relative:
                            if phase != "mesh" or state.get("mesh_attempts", 1) <= 1:
                                attempts[:] = [relative]
                            else:
                                attempts.append(relative)
                    self._stage_event_cursor = event["seq"]
                if len(events) < 1000:
                    break
            self._attempt_lists = copy.deepcopy(self._stage_attempts)
            return copy.deepcopy(self._stage_records)

    def _log_idle(self, path):
        """Seconds since a live log last changed, on the boot clock once seen.

        The first sight can only use the file's modification time. After that
        the service notes, on the boot clock, when the log's size or time last
        changed, so a wall clock set forward cannot raise a false "No new
        output" warning.
        """
        info = path.stat()
        wall = max(0.0, time.time() - info.st_mtime)
        now = _boot_now()
        if now is None:
            return wall
        seen = self.__dict__.setdefault("_log_seen", {})
        signature = (info.st_size, info.st_mtime_ns)
        previous = seen.get(str(path))
        if previous is None:
            seen[str(path)] = (signature, now - wall)
        elif previous[0] != signature:
            seen[str(path)] = (signature, now)
        return max(0.0, now - seen[str(path)][1])

    def _attempt_detail(self, state, phase, *, attempt=None, reused=False, previous=()):
        attempt = attempt or _owned(self.workspace.path, state["active_attempt"])
        quick = state.get("method") == methods.QUICK_ESTIMATE
        quick_solve = quick and phase == "solve"
        # An accepted mesh can remain active_attempt while a later solve is
        # queued/stopped, or can be reused by a different settings record. That
        # solve's outcome must never become the source mesh's outcome.
        owns_phase = not reused and state.get("phase") == phase
        stage_status = state["status"] if owns_phase else "recorded"
        stage_outcome = state.get("outcome") if owns_phase else None
        live = owns_phase and stage_status in {"running", "stop_requested"}
        detail = {
            "phase": phase,
            "attempt": attempt.relative_to(self.workspace.path).as_posix(),
            "status": stage_status,
            # A retry's launch event can still contain the previous attempt's
            # result. Only this attempt's result file supplies its detail.
            "detail": "",
        }
        request = _owned(attempt, "request.json")
        finish = _owned(attempt, "result.json")
        result = {}
        end_time = None
        if request.is_file():
            value = json.loads(request.read_text())
            end_time = value.get("end_time")
            if (
                isinstance(end_time, (int, float))
                and math.isfinite(end_time)
                and end_time > 0
            ):
                if quick_solve:
                    detail["declared_iterations"] = int(end_time)
                elif not quick:
                    detail["end_time_s"] = end_time
            else:
                end_time = None
            if value.get("resource_plan"):
                detail["resource_plan"] = value["resource_plan"]
            if value.get("resume"):
                detail["continued_from"] = value["resume"]["attempt"]
                detail["checkpoint_time_s"] = value["resume"]["checkpoint"]["time"]
            if value.get("phase") != phase:
                raise InputError(
                    "Execution request phase does not match its saved stage"
                )
            if not reused and value.get("input_sha256") != state["input_sha256"]:
                raise InputError("Execution request does not match this case's inputs")
            if finish.is_file() or live:
                detail["elapsed_wall_s"] = attempt_elapsed_s(
                    attempt,
                    live=live and not finish.is_file(),
                    request_mtime=request.stat().st_mtime,
                    finish_mtime=finish.stat().st_mtime if finish.is_file() else None,
                )
            elif owns_phase:
                # A reboot can leave a request with no final result. The time
                # since that request includes downtime, not known solver work.
                detail["detail"] = "The attempt has no recorded end time; total elapsed runtime is unknown."
        if finish.is_file():
            result = json.loads(finish.read_text())
            detail["detail"] = readable_result_detail(_solver_detail(result.get("detail", ""), quick_solve))
            complete = result.get(
                "mesh_checks_passed" if phase == "mesh" else "normal_end_reached"
            )
            if stage_status == "recovery_required":
                detail["status"] = "recovery_required"
            elif stage_outcome == "cancelled":
                detail["status"] = "cancelled"
            elif result.get("returncode") == 0 and complete is True:
                detail["status"] = "completed"
            else:
                detail["status"] = "finished"
            detail["outcome"] = stage_outcome
        # The serial global copy after mesh acceptance has its own guardian;
        # while it runs (and afterwards) it is the stage's latest command.
        progress = _owned(attempt, "mesh-reconstruction/native-progress.json")
        display_copy = progress.is_file()
        if not display_copy:
            progress = _owned(attempt, "native-progress.json")
        entries = []
        native_process = {}
        diagnostic_tail = ""
        if progress.is_file():
            completed_native = _owned(progress.parent, "native-result.json")
            native_record = completed_native if completed_native.is_file() else progress
            native_process = json.loads(native_record.read_text())
            entries = native_process["commands"]
            if entries:
                log = entries[-1]["log"]
                if log not in STAGE_LOGS:
                    raise InputError("Invalid native progress log")
                detail["command"] = log.removeprefix("log.")
                path = _owned(attempt, "case/" + log)
                if path.is_file():
                    with path.open("rb") as stream:
                        size = path.stat().st_size
                        stream.seek(max(0, size - 65536))
                        tail = stream.read(65536).decode(errors="replace")
                    detail["log_tail"] = diagnostic_tail = tail[-8192:]
                    detail["log_name"] = log.removeprefix("log.")
                    if log == "log.snappyHexMesh" and live:
                        progress_now = mesh_progress(
                            tail, snappy_controls(_owned(attempt, "case/system/snappyHexMeshDict"))
                        )
                        if progress_now:
                            detail["mesh_progress"] = progress_now
                    if live and not finish.is_file():
                        detail["log_idle_s"] = self._log_idle(path)
        # Commands the worker recovered under the bounded rule in native_worker.py: the
        # exit code is kept and shown with the recovery.
        teardown = []
        for folder in ("", "mesh-reconstruction/"):
            record = _owned(attempt, folder + "native-result.json")
            if not record.is_file():
                record = _owned(attempt, folder + "native-progress.json")
            if record.is_file():
                for entry in json.loads(record.read_text()).get("commands") or []:
                    if isinstance(entry, dict) and isinstance(entry.get("teardown_recovered"), dict):
                        teardown.append({"utility": str(entry.get("log", "")).removeprefix("log."),
                                         "returncode": entry.get("returncode")})
        if teardown:
            detail["teardown_recovered"] = teardown
        if display_copy and detail.get("command") == "reconstructParMesh":
            # The copy only serves display. OpenFOAM v2412 opens every
            # reconstructParMesh log with a fixed "Not well tested & use at your
            # own risk!" paragraph (printWarning(), printed unconditionally),
            # which reads as a fault to users. The stage shows the mesh's own
            # last log (checkMesh) instead; the copy's outcome is reported as
            # mesh_reconstruction, its failures are still diagnosed from its own
            # log below, and that log stays in the case folder.
            detail.pop("log_tail", None)
            detail.pop("log_name", None)
            main_record = _owned(attempt, "native-result.json")
            if not main_record.is_file():
                main_record = _owned(attempt, "native-progress.json")
            main_entries = json.loads(main_record.read_text())["commands"] if main_record.is_file() else []
            if main_entries:
                log = main_entries[-1]["log"]
                if log not in STAGE_LOGS:
                    raise InputError("Invalid native progress log")
                path = _owned(attempt, "case/" + log)
                if path.is_file():
                    with path.open("rb") as stream:
                        stream.seek(max(0, path.stat().st_size - 8192))
                        detail["log_tail"] = stream.read(8192).decode(errors="replace")
                    detail["log_name"] = log.removeprefix("log.")
        solver_log = _owned(attempt, "case/log.simpleFoam" if quick_solve else "case/log.interFoam")
        if phase == "solve" and solver_log.is_file():
            with solver_log.open("rb") as stream:
                stream.seek(max(0, solver_log.stat().st_size - 65536))
                tail = stream.read(65536).decode(errors="replace")
            record_path = _owned(self.workspace.path, state["record"]) if state.get("record") else None
            target = end_time or solve_end(load_run_record(_owned(self.workspace.path, state["record"])))
            progress = solver_progress(
                tail, target,
                initial_delta_t(record_path.parent / "inputs/generated/system/controlDict")
                if record_path and not quick_solve else None,
            )
            if quick_solve:
                # SIMPLE reports iteration counters as "Time". Only ClockTime is in seconds.
                progress["declared_iterations"] = int(progress.pop("end_time_s"))
                counter = progress.pop("simulation_time_s", None)
                progress.pop("delta_t_s", None)
                if counter is not None and counter.is_integer() and counter >= 0:
                    progress["iteration"] = int(counter)
                else:
                    for key in ("progress_fraction", "eta_basis", "remaining_wall_s"):
                        progress.pop(key, None)
            detail.update(progress)
            if finish.is_file() or not live:
                detail.pop("remaining_wall_s", None)
                detail.pop("eta_basis", None)
                detail.pop("time_step_collapse", None)
        if entries:
            entry = entries[-1]
            detail["resource_observations"] = entry.get("resource_observations")
            # A recovered command is not the failure to diagnose.
            failed = next((e for e in reversed(entries) if e.get("returncode") not in (None, 0)
                           and not e.get("teardown_recovered")), None)
            if (
                failed
                # A failed display copy never fails the accepted mesh; it is
                # reported as display_copy below.
                and not display_copy
                and stage_outcome != "cancelled"
                and not native_process.get("cancelled")
                and native_process.get("detail") != "command timed out"
                and (not finish.is_file() or result.get("returncode") != 0)
            ):
                diagnosis = command_diagnostics(failed, diagnostic_tail, phase=phase)
                if diagnosis:
                    argv = failed.get("argv", [])
                    try:
                        diagnosis["mpi_processes"] = int(argv[argv.index("-np") + 1]) if "-np" in argv else 1
                    except (ValueError, IndexError, TypeError):
                        diagnosis["mpi_processes"] = None
                    detail["failure_diagnostics"] = diagnosis
        evidence = _owned(attempt, "native-evidence.json")
        if evidence.is_file():
            recorded = json.loads(evidence.read_text())
            detail["mesh_gate"] = recorded.get("mesh_gate")
            # Reported apart from the stage status: display-only availability.
            detail["mesh_reconstruction"] = (
                recorded.get("mesh_reconstruction") or {}
            ).get("status")
            detail["fields_reconstruction"] = (
                recorded.get("fields_reconstruction") or {}
            ).get("status")
        if display_copy:
            # The display copy's own outcome and cause, from its guardian and the
            # evidence recorded after it; the accepted mesh's result stays apart.
            # "running" only while the stage is live without a record.
            copy_record = (recorded.get("mesh_reconstruction") or {}) if evidence.is_file() else {}
            status = copy_record.get("status")
            if status is None:
                # The case-root record the copy's runner writes: "succeeded" or "failed".
                try:
                    status = {"succeeded": "succeeded", "failed": "failed"}.get(
                        _owned(attempt, "case/" + RECONSTRUCTION_STATUS).read_text().strip()
                    )
                except OSError:
                    status = None
            failed_copy = next((e for e in reversed(entries) if e.get("returncode") not in (None, 0)), None)
            if status is None:
                status = "failed" if failed_copy else "running" if live and not finish.is_file() else "unknown"
            copy_state = {"status": status}
            if status in {"failed", "unknown"}:
                diagnosis = command_diagnostics(failed_copy, diagnostic_tail, phase="mesh") if failed_copy else None
                cause = (diagnosis or {}).get("message") or (diagnosis or {}).get("title") or copy_record.get("detail")
                if cause:
                    copy_state["cause"] = cause
            detail["display_copy"] = copy_state
        if previous and not reused:
            # An automatic mesh retry (local_jobs: a second attempt with fewer
            # wall layers) starts its own attempt. Its elapsed time counts the
            # earlier attempts of the same submission, and the stage says so.
            earlier = []
            for path in previous:
                before = _owned(self.workspace.path, path)
                request_before = _owned(before, "request.json")
                finish_before = _owned(before, "result.json")
                outcome = {}
                if finish_before.is_file():
                    try:
                        outcome = json.loads(finish_before.read_text())
                    except (OSError, ValueError):
                        outcome = {}
                seconds = (
                    attempt_elapsed_s(
                        before,
                        live=False,
                        request_mtime=request_before.stat().st_mtime,
                        finish_mtime=finish_before.stat().st_mtime if finish_before.is_file() else None,
                    )
                    if request_before.is_file()
                    else None
                )
                earlier.append({"detail": readable_result_detail(outcome.get("detail", "")), "elapsed_s": seconds})
            detail["attempt_number"] = len(earlier) + 1
            detail["earlier_attempts"] = earlier
            if isinstance(detail.get("elapsed_wall_s"), (int, float)):
                detail["elapsed_wall_s"] += sum(e["elapsed_s"] or 0 for e in earlier)
        if reused:
            detail["status"] = "reused"
            detail["source_run_id"] = attempt.parent.parent.name
            detail["detail"] = (
                ("This speed uses the mesh already built for another speed of the list. "
                 if state.get("fields_from_record") else
                 "Accepted mesh reused from the saved source case. ") + detail["detail"]
            )
        return detail

    def _stage_details(self, state, history):
        lists = getattr(self, "_attempt_lists", {}).get(state["job_id"], {})
        details = {
            phase: self._attempt_detail(
                record,
                phase,
                previous=tuple(
                    path
                    for path in lists.get(phase, [])[:-1]
                    if record.get("active_attempt") == lists[phase][-1]
                ),
            )
            for phase, record in history.items()
        }
        if "mesh" not in details and state.get("accepted_mesh"):
            attempt = _owned(self.workspace.path, state["accepted_mesh"]["case"]).parent
            if attempt.parent.name != "mesh":
                raise InputError("Accepted mesh does not belong to a mesh attempt")
            details["mesh"] = self._attempt_detail(
                state, "mesh", attempt=attempt, reused=True
            )
        return details

    def operate(self, request):
        # "stop_now" ends the wait for a solve that is saving its time step before
        # it stops; "stop_hold" is a stop that also pauses the queued requests,
        # for a save before the application closes.
        decision = isinstance(request, dict) and request.get("action") in {
            "stop",
            "stop_now",
            "stop_hold",
            "cancel_queued",
        }
        if not isinstance(request, dict) or set(request) != {
            "action",
            "run_id",
            "input_sha256",
            "request_id",
        } | ({"revision"} if decision else set()):
            raise InputError("Unsupported job request")
        action, run_id = request["action"], _identifier(request["run_id"])
        key = _identifier(request["request_id"])
        if decision and (type(request["revision"]) is not int or request["revision"] < 1):
            raise InputError("Unsupported job request")
        if action not in {
            "mesh",
            "solve",
            "stop",
            "stop_now",
            "stop_hold",
            "cancel_queued",
            "run",
            "resume",
            "retry",
            "retry_automatic",
            "recover",
        }:
            raise InputError("Unsupported job action")
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            if action in {"stop", "stop_now", "stop_hold", "cancel_queued"}:
                # The page asks for one of two decisions, each confirmed for one
                # state of the job: cancel a request that has not started, or
                # stop a job that is running. It names that state by the
                # revision it was shown. The queue refuses either when the job
                # has left that status or has been committed again since, under
                # the lock the worker starts and ends jobs with.
                try:
                    state = self.queue.get(run_id)
                    if request["input_sha256"] != state["input_sha256"]:
                        raise Conflict("Stale run checksum")
                    return self.queue.stop(
                        run_id,
                        expected={"queued"}
                        if action == "cancel_queued"
                        else {"stop_requested"}
                        if action == "stop_now"
                        else {"running"}
                        if action == "stop_hold"
                        else {"running", "stop_requested"},
                        revision=request["revision"],
                        now=action == "stop_now",
                        hold=action == "stop_hold",
                    )
                except JobStateChanged as exc:
                    if exc.replaced:
                        raise Conflict(
                            "This case's job changed after the question was asked, "
                            "so nothing was "
                            + ("cancelled" if action == "cancel_queued" else "stopped")
                            + ". Check its status and choose again."
                        ) from exc
                    if action == "stop_now" and exc.status == "running":
                        raise Conflict(
                            "This job is running and no stop was requested for it. "
                            "Choose Stop first."
                        ) from exc
                    if action == "stop_hold" and exc.status == "stop_requested":
                        raise Conflict(
                            "This job is already stopping; wait for it to end."
                        ) from exc
                    if action in {"stop", "stop_now", "stop_hold"}:
                        raise Conflict(
                            "This job is not running any more, so nothing was stopped."
                        ) from exc
                    if exc.status == "stop_requested":
                        raise Conflict(
                            "This job had already started and is now stopping, so "
                            "there was no queued request to cancel."
                        ) from exc
                    if exc.status == "running":
                        raise Conflict(
                            "This job had already started, so the request was not "
                            "cancelled and the job is still running. Choose Stop "
                            "if you want to stop it."
                        ) from exc
                    raise Conflict(
                        "This request is not queued any more, so nothing was cancelled."
                    ) from exc
                except JobError as exc:
                    raise Conflict(str(exc)) from exc
            if self.error and action != "recover":
                raise Conflict("Worker requires recovery: " + self.error)
            runs = self.workspace.state()["runs"]
            selected = next((r for r in runs if r["run_id"] == run_id), None)
            if selected is None:
                raise InputError("Run does not belong to a published preparation")
            if request["input_sha256"] != selected["input_sha256"]:
                raise Conflict("Stale run checksum; refresh the saved run list")
            method = selected.get("method", methods.DEFAULT)
            if action != "recover" and method not in methods.METHODS:
                raise InputError("This version cannot run the saved calculation method.")
            if (
                action not in {"stop", "recover"}
                and not self.runtime.info["preflight_passed"]
            ):
                raise Conflict(self.runtime.info["detail"])
            if action not in {"stop", "recover"}:
                probe = self.runtime.info.get("quick_estimate", {})
                if method == methods.QUICK_ESTIMATE and probe.get("available") is False:
                    raise Conflict("Quick estimate is unavailable. " + probe["detail"])
                self._require_execution_resources()
            solve_requested = action in {"run", "solve"}
            if action == "retry_automatic":
                solve_requested = bool(self.queue.get(run_id).get("accepted_mesh"))
            if action == "resume":
                paused = self.queue.get(run_id)
                solve_requested = (
                    paused["phase"] == "solve" or paused["until"] == "solve"
                )
            if solve_requested:
                record = load_run_record(self.workspace.path / selected["record"])
                if record.spec.mesh_preset not in SOLVE_MESH_PRESETS:
                    raise InputError(
                        "Resistance solves require Fine or Extra fine. Prepare and mesh a new case with a supported profile; the existing case is retained for geometry inspection."
                    )
            if action == "run" and method != methods.QUICK_ESTIMATE:
                estimate = record.manifest.domain.yplus_estimate
                if not MESH_YPLUS_BAND[0] <= estimate <= MESH_YPLUS_BAND[1]:
                    guidance = (
                        "Review the supported Fine or Extra fine profile in Mesh "
                        if estimate > MESH_YPLUS_BAND[1]
                        else "This operating point needs a separately reviewed near-wall mesh; it is outside the supported wall-function band. "
                    )
                    raise InputError(
                        f"Estimated y+ {estimate:.1f} is outside [30, 300]; this case "
                        f"cannot pass the resistance mesh gate. {guidance}"
                        "Prepare a new case after the mesh choice is reviewed, then check its saved estimate. "
                        "The existing case was retained. Build mesh remains available "
                        "as a geometry trial."
                    )
            try:
                if action in {"mesh", "run"}:
                    result = self.queue.submit(
                        self.workspace.path / selected["record"],
                        expected_sha256=selected["input_sha256"],
                        key=key,
                        until="solve" if action == "run" else "mesh",
                    )
                elif action == "recover":
                    absence = self._confirm_processes_absent(self.queue.get(run_id))
                    result = self.queue.resolve_interrupted(
                        run_id,
                        processes_confirmed_absent=True,
                        note="Explicit recovery: former execution absence established from boot identity or a complete dedicated-account scan; no PID was signalled",
                        absence_evidence=absence,
                    )
                    self.error = None
                elif action == "retry_automatic":
                    result = self.queue.retry(run_id, expected_sha256=selected["input_sha256"],
                                              key=key, automatic=True)
                elif action in {"resume", "retry"}:
                    result = getattr(self.queue, action)(
                        run_id, expected_sha256=selected["input_sha256"], key=key
                    )
                elif action == "solve":
                    result = self.queue.start_solve(
                        run_id,
                        expected_sha256=selected["input_sha256"],
                        key=key,
                    )
                else:
                    result = self.queue.stop(run_id)
            except JobError as exc:
                raise Conflict(str(exc)) from exc
            self.wake.set()
            return result

    def _confirm_processes_absent(self, state=None):
        """Fail closed on any other same-account process; never signal stale PIDs.

        This intentionally conservative recovery is for the dedicated app user.
        A completed targeted Windows recovery leaves only this new service.
        """
        if state and state.get("active_attempt"):
            attempt = _owned(self.workspace.path, state["active_attempt"])
            if (attempt / "native-owner.json").exists():
                try:
                    return prove_process_absence(attempt)
                except (OSError, KeyError, ValueError) as exc:
                    raise Conflict(
                        "Could not verify stopped processes: " + str(exc)
                    ) from exc
        if os.getuid() == 0:
            raise Conflict("Process recovery requires the dedicated non-root app user")
        try:
            for item in Path("/proc").iterdir():
                if not item.name.isdigit() or int(item.name) == os.getpid():
                    continue
                try:
                    status = dict(
                        line.split(":", 1)
                        for line in (item / "status").read_text().splitlines()
                        if ":" in line
                    )
                    if (
                        int(status["Uid"].split()[0]) == os.getuid()
                        and status["State"].strip()[0] != "Z"
                    ):
                        raise Conflict(
                            "Another process is still using the app Linux account. "
                            "Allow active jobs to finish, close HullCFD normally, reopen it and retry recovery. If the worker still cannot be verified, save case diagnostics and open Show log in HullCFD setup."
                        )
                except (FileNotFoundError, ProcessLookupError):
                    continue
        except (OSError, KeyError, ValueError) as exc:
            raise Conflict(
                "Process ownership could not be verified. Allow active jobs to finish, close HullCFD normally and reopen it. If the issue persists, save case diagnostics and open Show log in HullCFD setup."
            ) from exc

    def continuation_preview(self, request):
        if not isinstance(request, dict) or set(request) != {"run_id", "input_sha256"}:
            raise InputError("Unsupported saved-write inspection request")
        run_id = _identifier(request["run_id"])
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            self.workspace.case_versions(run_id)
            try:
                preview = self.queue.continuation_preview(
                    run_id, expected_sha256=request["input_sha256"]
                )
                if preview.get("next_action") == "verify_process_absence":
                    absence = self._confirm_processes_absent(self.queue.get(run_id))
                    preview = self.queue.continuation_preview(
                        run_id,
                        expected_sha256=request["input_sha256"],
                        absence_evidence=absence,
                    )
            except JobError as exc:
                raise Conflict(str(exc)) from exc
            state = self.queue.get(run_id)
            record = self.queue._verify_record(state)
            if (
                state["status"] == "finished"
                and state["phase"] == "solve"
                and record.spec.mesh_preset not in SOLVE_MESH_PRESETS
            ):
                preview.update(
                    can_continue=False,
                    reason_code="unsupported_mesh_settings",
                    reason=(
                        "Coarse is for geometry checks only. "
                        if record.spec.mesh_preset == "coarse" else
                        "This case uses mesh settings from an older version that are no longer supported for resistance calculations. "
                    ) + "Choose Fine or Extra fine in Mesh setup, prepare a new case, and start from 0 s. Existing results will be kept.",
                    next_action="new_mesh",
                )
            return {
                "run_id": run_id,
                "input_sha256": request["input_sha256"],
                **preview,
            }

    def continue_saved(self, request):
        """Publish and queue a solver-only version after an explicit user choice."""
        required = {
            "run_id",
            "input_sha256",
            "expected_revision",
            "request_id",
            "additional_time",
            "checkpoint_sha256",
            "accept_rollback",
        }
        if (
            not isinstance(request, dict)
            or not required.issubset(request)
            or set(request) - required - {"write_interval"}
        ):
            raise InputError("Unsupported continuation request")
        source_id = _identifier(request["run_id"])
        key = _identifier(request["request_id"])
        additional = request["additional_time"]
        try:
            valid_duration = (
                type(additional) in (int, float)
                and math.isfinite(additional)
                and additional > 0
            )
        except OverflowError:
            valid_duration = False
        if not valid_duration:
            raise InputError(
                "Additional simulation time must be a positive finite number of physical seconds"
            )
        if (
            type(request["accept_rollback"]) is not bool
            or not isinstance(request["checkpoint_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", request["checkpoint_sha256"])
        ):
            raise InputError(
                "Verify a saved checkpoint and acknowledge any later progress not used"
            )
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            if not self.runtime.info["preflight_passed"]:
                raise Conflict(self.runtime.info["detail"])
            self._require_execution_resources()
            if self.error:
                raise Conflict("Worker requires recovery: " + self.error)
            previous = self.workspace.case_request(request)
            if previous is not None:
                return self._continuation_result(previous, key)
            _, versions = self.workspace.case_versions(source_id)
            try:
                with self.queue.case_change_guard(
                    versions, record_paths=self._case_record_paths(versions)
                ):
                    preview = self.queue.continuation_preview(
                        source_id, expected_sha256=request["input_sha256"]
                    )
                    if not preview["can_continue"]:
                        raise Conflict(preview["reason"])
                    if preview["checkpoint_sha256"] != request["checkpoint_sha256"]:
                        raise Conflict(
                            "Saved checkpoint selection is stale; verify saved writes again"
                        )
                    if (
                        preview["requires_rollback_confirmation"]
                        and not request["accept_rollback"]
                    ):
                        raise InputError(
                            "Acknowledge that progress after the selected checkpoint will not be used; the original partial writes and outputs are kept"
                        )
                    source = self.queue.get(source_id)
                    needed = sum(
                        item["size"] for item in source["resume_candidate"]["files"]
                    )
                    if shutil.disk_usage(self.workspace.path).free < needed + max(
                        64 * 1024 * 1024, needed // 20
                    ):
                        raise Conflict(
                            "Not enough free disk space for a separate continuation checkpoint and mesh; free space and retry, the original outputs are retained"
                        )
                    old = self.queue._verify_record(source)
                    if old.spec.mesh_preset not in SOLVE_MESH_PRESETS:
                        raise InputError(
                            "Resistance continuations require a supported Fine or Extra fine mesh"
                        )
                    revision = source["record"].split("/")[1]
                    entered = json.loads(
                        _owned(
                            self.workspace.path, f"revisions/{revision}/entered.json"
                        ).read_text()
                    )["input"]
                    end_time = preview["checkpoint_time_s"] + additional
                    if (
                        not math.isfinite(end_time)
                        or end_time <= preview["checkpoint_time_s"]
                    ):
                        raise InputError(
                            "The added duration is too small or too large to advance the saved time"
                        )
                    # The entered added time is checked as the dialog checks it: a whole number
                    # of save intervals, at least one. The configuration checks the
                    # same count again from the new target and the saved time.
                    interval = request.get("write_interval", old.spec.write_interval)
                    if (
                        type(interval) not in (int, float)
                        or not math.isfinite(interval)
                        or not 0 < interval
                        or additional / interval < 1 - 1e-9
                    ):
                        raise InputError(
                            "Enter a positive output interval no greater than the added time."
                        )
                    writes = additional / interval
                    if not math.isfinite(writes) or abs(writes - round(writes)) > 1e-9 * writes:
                        raise InputError(
                            f"The output interval must divide the added time of {additional:g} s "
                            "exactly, so that the solution at the new target time is saved."
                        )
                    entered.update(
                        end_time=end_time,
                        # Its saves are counted from the saved time it continues from.
                        start_time=preview["checkpoint_time_s"],
                        process_mode="manual",
                        n_cores=old.spec.n_cores,
                        write_interval=interval,
                    )
                    prepared = self.workspace.prepare(
                        {
                            "expected_revision": request["expected_revision"],
                            "request_id": key,
                            "input": entered,
                        },
                        selected_speed=old.spec.Fn,
                        solver_intent={
                            "source_run_id": source_id,
                            "mode": "update_current",
                        },
                        # Keep the source's frozen solver controls; only the end
                        # time and write interval change. Templates of a
                        # later version, such as the centreplane sample of 1.0.15,
                        # do not apply to a continuation.
                        frozen_controls=old.path.parent
                        / "inputs/generated/system/controlDict",
                        # Animation frames are set for the run from the checkpoint.
                        continued_from=preview["checkpoint_time_s"],
                    )
                    selected = prepared["runs"][0]
                    self.queue.adopt_continuation(
                        source_id,
                        self.workspace.path / selected["record"],
                        expected_sha256=selected["input_sha256"],
                        key=key + ":continuation",
                        checkpoint_sha256=request["checkpoint_sha256"],
                    )
                    # The project keeps the case's settings; the saved time belongs to this version.
                    self.projects.prepared({key: value for key, value in entered.items() if key != "start_time"})
                    event = self.workspace.change_case(
                        request,
                        action="update_current",
                        source_run_id=source_id,
                        target_run_id=selected["run_id"],
                    )
                    return self._continuation_result(event, key)
            except JobError as exc:
                raise Conflict(str(exc)) from exc

    def _continuation_result(self, event, key):
        state = self.workspace.state()
        selected = next(
            r
            for r in state.get("retained_runs", state["runs"])
            if r["run_id"] == event["target_run_id"]
        )
        job = self.queue.start_solve(
            selected["run_id"],
            expected_sha256=selected["input_sha256"],
            key=key + ":start",
        )
        self.wake.set()
        return {
            "revision": state["revision"],
            "runs": [selected],
            "case_id": selected["case_id"],
            "continued_from": event["source_run_id"],
            "checkpoint_time_s": job["resume_source"]["checkpoint"]["time"],
            "end_time_s": selected["solver_settings"]["end_time"],
        }

    def solver_settings(self, request):
        required = {
            "run_id",
            "input_sha256",
            "expected_revision",
            "request_id",
            "end_time",
            "write_interval",
        }
        if (
            not isinstance(request, dict)
            or not required.issubset(request)
            or set(request) - required - {"mode", "surfaces_every_save", "animation_frames"}
        ):
            raise InputError("Unsupported saved-mesh solver settings request")
        for choice in ("surfaces_every_save", "animation_frames"):
            if choice in request and type(request[choice]) is not bool:
                raise InputError(f"{choice}: expected true or false")
        request = {"mode": "create_new", **request}
        if not isinstance(request["mode"], str) or request["mode"] not in {
            "update_current",
            "create_new",
        }:
            raise InputError("Choose update_current or create_new for solver settings")
        _identifier(request["run_id"])
        _identifier(request["request_id"])
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            previous = self.workspace.case_request(request)
            if previous is not None:
                return self._solver_settings_result(previous)
            _, versions = self.workspace.case_versions(request["run_id"])
            try:
                with self.queue.case_change_guard(
                    versions, record_paths=self._case_record_paths(versions)
                ):
                    source = self.queue.get(request["run_id"])
                    if source["input_sha256"] != request["input_sha256"]:
                        raise Conflict("Stale source run checksum")
                    if not source["accepted_mesh"]:
                        raise Conflict("Select a stopped case with an accepted mesh")
                    # Verify before publishing a new revision. This also holds
                    # the queue scheduler until the catalogue version is saved.
                    old = self.queue._verify_record(source)
                    if old.method == methods.QUICK_ESTIMATE:
                        raise InputError("Quick estimate uses fixed iterations. Choose Start solve.")
                    self.queue._verify_mesh(source)
                    # Writing the 3D surfaces at every save; a request without
                    # the choice keeps the source's.
                    controls = (old.path.parent / "inputs/generated/system/controlDict").read_text(errors="replace")
                    current_surfaces = surfaces_every_save(controls)
                    surfaces = request.get("surfaces_every_save", current_surfaces)
                    # Free-surface frames for an animation, kept likewise.
                    current_frames = animation_frames.present(controls)
                    frames = request.get("animation_frames", current_frames)
                    if (
                        request["mode"] == "update_current"
                        # A continuation's own settings run from its saved time, so a solve
                        # from 0 s always gets a new version with settings of its own.
                        and not source.get("continued_from")
                        and type(request["end_time"]) in {int, float}
                        and type(request["write_interval"]) in {int, float}
                        and request["end_time"] == old.spec.end_time
                        and request["write_interval"] == old.spec.write_interval
                        and surfaces == current_surfaces
                        and frames == current_frames
                    ):
                        # Explicitly confirming defaults needs a durable receipt,
                        # not a new immutable run that splits a prepared sweep.
                        with self.workspace.lock:
                            if request["expected_revision"] != self.workspace.current:
                                raise Conflict("Stale preparation revision; refresh the case list")
                            event = self.workspace.change_case(
                                request,
                                action="update_current",
                                source_run_id=source["job_id"],
                            )
                        return self._solver_settings_result(event)
                    revision = source["record"].split("/")[1]
                    entered = json.loads(
                        _owned(
                            self.workspace.path, f"revisions/{revision}/entered.json"
                        ).read_text()
                    )["input"]
                    entered.update(
                        end_time=request["end_time"],
                        write_interval=request["write_interval"],
                        process_mode="manual",
                        n_cores=old.spec.n_cores,
                    )
                    # New solver settings start a new solve from 0 s, not a continuation.
                    entered.pop("start_time", None)
                    if surfaces:
                        entered["surfaces_every_save"] = True
                    else:
                        entered.pop("surfaces_every_save", None)
                    if frames:
                        entered["animation_frames"] = True
                    else:
                        entered.pop("animation_frames", None)
                    prepared = self.workspace.prepare(
                        {
                            "expected_revision": request["expected_revision"],
                            "request_id": request["request_id"],
                            "input": entered,
                        },
                        selected_speed=old.spec.Fn,
                        solver_intent={
                            "source_run_id": source["job_id"],
                            "mode": request["mode"],
                        },
                    )
                    selected = prepared["runs"][0]
                    self.queue.adopt_mesh(
                        source["job_id"],
                        self.workspace.path / selected["record"],
                        expected_sha256=selected["input_sha256"],
                        key=request["request_id"],
                    )
                    self.projects.prepared(entered)
                    event = self.workspace.change_case(
                        request,
                        action=request["mode"],
                        source_run_id=source["job_id"],
                        target_run_id=selected["run_id"],
                    )
                    return self._solver_settings_result(event)
            except JobError as exc:
                raise Conflict(str(exc)) from exc

    def _solver_settings_result(self, event):
        state = self.workspace.state()
        selected = next(
            r
            for r in state.get("retained_runs", state["runs"])
            if r["run_id"] == event["target_run_id"]
        )
        return {
            "revision": state["revision"],
            "runs": [selected],
            "mesh_reused_run_id": selected["run_id"],
            "case_id": selected["case_id"],
            "mode": event["action"],
        }

    def _archive_case(self, request, *, archive):
        if not isinstance(request, dict) or set(request) != {
            "run_id",
            "input_sha256",
            "request_id",
        }:
            raise InputError("Unsupported case removal or restore request")
        run_id = _identifier(request["run_id"])
        _identifier(request["request_id"])
        # Include the operation in durable idempotency, so a removal key can
        # never be reused to restore or update a different case.
        intent = {**request, "action": "archive" if archive else "restore"}
        with self.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            previous = self.workspace.case_request(intent)
            if run_id in self.workspace._tombstones:
                raise Conflict(
                    "This case was permanently deleted and cannot be restored"
                )
            if previous is None:
                _, versions = self.workspace.case_versions(run_id, archived=True)
                try:
                    with self.queue.case_change_guard(
                        versions, record_paths=self._case_record_paths(versions)
                    ):
                        known = next(
                            r for r in self.workspace.runs if r["run_id"] == run_id
                        )
                        if known["input_sha256"] != request["input_sha256"]:
                            raise Conflict(
                                "Stale case checksum; refresh the saved case list"
                            )
                        # Verifies all frozen inputs without following an
                        # arbitrary client path or deleting any shared asset.
                        load_run_record(_owned(self.workspace.path, known["record"]))
                        previous = self.workspace.change_case(
                            intent,
                            action=intent["action"],
                            source_run_id=run_id,
                        )
                except JobError as exc:
                    raise Conflict(str(exc)) from exc
            state = self.workspace.state()
            selected = next(r for r in state["retained_runs"] if r["run_id"] == run_id)
            return {
                "case_id": selected["case_id"],
                "run_id": run_id,
                "archived": selected["archived"],
                "data_retained": True,
            }

    def delete_case(self, request):
        """Remove one stopped logical case from the list, retaining its data."""
        return self._archive_case(request, archive=True)

    def restore_case(self, request):
        return self._archive_case(request, archive=False)

    def purge_case(self, request):
        """Permanently remove an archived, stopped, unshared logical case."""
        from shipcfd.gui.case_purge import (
            case_views,
            dependent_jobs,
            remove_paths,
            validate_paths,
        )

        if not isinstance(request, dict) or set(request) != {
            "run_id",
            "input_sha256",
            "request_id",
            "confirmation",
        }:
            raise InputError("Unsupported permanent deletion request")
        run_id = _identifier(request["run_id"])
        _identifier(request["request_id"])
        intent = {**request, "action": "purge"}
        # Lock order matches result operations (results -> workspace -> queue).
        # No viewer conversion may still be reading any case being removed.
        with self.lock, self.viewer.lock, self.results.lock, self.workspace.lock:
            if self.closing.is_set():
                raise Conflict("Service is closing")
            if (
                self.viewer.thread
                and self.viewer.thread.is_alive()
                or self.viewer.blocked
            ):
                raise Conflict(
                    "Wait for the surface to finish loading in Visualization, or cancel loading, before deleting a case"
                )
            self.workspace.case_request(intent)
            case_id = self.workspace._run_cases.get(run_id)
            if case_id is None:
                raise InputError("Case does not belong to this workspace")
            versions = self.workspace._case_versions[case_id]
            known = next(r for r in self.workspace.runs if r["run_id"] == run_id)
            if (
                versions[-1] != run_id
                or known["input_sha256"] != request["input_sha256"]
            ):
                raise Conflict("Case selection changed; refresh before deleting")
            if (
                request["confirmation"]
                != self.workspace._metadata[case_id]["display_name"]
            ):
                raise Conflict(
                    "Permanent deletion confirmation does not match this case"
                )
            if case_id not in self.workspace._archived_cases:
                raise Conflict(
                    "Remove this case from the workspace before deleting it permanently"
                )
            try:
                with self.queue.case_change_guard(
                    versions, record_paths=self._case_record_paths(versions)
                ):
                    if any(
                        self.workspace._solver_intents[r]["source_run_id"] in versions
                        for r in self.workspace._pending_case_runs
                    ):
                        raise Conflict(
                            "An incomplete solver settings or continuation save still uses this case. Restore it and finish that save before deleting it permanently."
                        )
                    dependent = dependent_jobs(
                        self.workspace, self.queue.snapshot(), versions
                    )
                    if dependent:
                        names = sorted(
                            {
                                self.workspace._metadata[self.workspace._run_cases[r]][
                                    "display_name"
                                ]
                                for r in dependent
                            }
                        )
                        raise Conflict(
                            "Another case uses this case's mesh or saved solution: "
                            + ", ".join(names)
                            + ". Remove and permanently delete those dependent cases first, or keep this case."
                        )
                    view_ids = self.workspace._purge_views.get(case_id)
                    if view_ids is None:
                        view_ids = case_views(self.workspace, versions)
                    paths = validate_paths(self.workspace, case_id, view_ids=view_ids)
                    if case_id not in self.workspace._purged_cases:
                        for version in versions:
                            load_run_record(self._case_record_paths(versions)[version])
                        self.workspace.change_case(
                            intent,
                            action="purge",
                            source_run_id=run_id,
                            purge_view_ids=view_ids,
                        )
                    try:
                        remove_paths(paths, root=self.workspace.path)
                    except OSError as exc:
                        raise Conflict(
                            "Deletion was interrupted. Use Finish deleting in Removed from workspace to retry. "
                            + str(exc)
                        ) from exc
                    for version in versions:
                        self.estimates.pop(version, None)
                        self.results.errors.pop(version, None)
                    if (
                        self.viewer.current
                        and (self.viewer.current.get("data") or {}).get("run_id")
                        in versions
                    ):
                        self.viewer.current = None
            except JobError as exc:
                raise Conflict(str(exc)) from exc
        return {"run_id": run_id, "case_id": case_id, "permanently_deleted": True}

    def _case_record_paths(self, versions):
        return {
            r["run_id"]: _owned(self.workspace.path, r["record"])
            for r in self.workspace.runs
            if r["run_id"] in versions
        }

    def _work(self):
        while not self.closing.is_set():
            self.wake.wait(0.25)
            self.wake.clear()
            try:
                for state in self.queue.snapshot():
                    if state["job_id"] in self.workspace._tombstones:
                        continue
                    self.results.finalize(state)
            except (JobError, OSError) as exc:
                self.error = str(exc)
                self.queue.cancel_active()
                break
            while not self.closing.is_set():
                if not self.runtime.info["preflight_passed"]:
                    break
                try:
                    state = self.queue.run_next()
                    if state is None:
                        break
                    self.results.finalize(state)
                except JobBusy:
                    break
                except Exception as exc:  # noqa: BLE001 — block launches after worker failure
                    self.error = str(exc)
                    break

    def request_close(self):
        # Fast path: acknowledgement must not wait for a copy, analysis or poll.
        self.closing.set()
        self.queue.cancel_active()
        self.viewer.request_close()
        self.wake.set()

    def request_close_if_idle(self):
        """Close only if no mesh build or solve is running or queued.

        True: closing. False (work) or None (the queue is busy): nothing changed, and nothing is left pending.
        """
        answer = self.queue.close_if_idle(self.closing)
        if answer:
            self.request_close()
        return answer

    def close(self):
        self.request_close()
        self.thread.join()
        self.queue.pause_pending()
        self.viewer.close()
        self.queue.close()
