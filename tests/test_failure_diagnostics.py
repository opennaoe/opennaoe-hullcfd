# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Failure evidence and helpful recovery; all process jobs are synthetic."""

import json
import sys
import threading
from types import SimpleNamespace

import pytest

from shipcfd.failure_diagnostics import command_diagnostics
from shipcfd.gui.execution import ExecutionService
from shipcfd.native_runtime import guarded
from shipcfd.native_worker import cgroup_reclaimable, memory_snapshot, oom_observed, oom_snapshot

KILLED = "mpirun noticed that process rank 5 with PID 0 exited on signal 9 (Killed)."


def fake_linux(tmp_path):
    proc, group = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "self").mkdir(parents=True)
    group.mkdir()
    (proc / "self/cgroup").write_text("0::/\n")
    (proc / "meminfo").write_text("MemTotal: 8000000 kB\nMemAvailable: 3000000 kB\nSwapTotal: 2000000 kB\nSwapFree: 1000000 kB\n")
    return proc, group


def test_global_oom_is_observable_without_nonroot_cgroup(tmp_path):
    proc, group = fake_linux(tmp_path)
    (proc / "vmstat").write_text("oom_kill 2\n")
    before = oom_snapshot(proc, group)
    (proc / "vmstat").write_text("oom_kill 3\n")
    after = oom_snapshot(proc, group)
    assert oom_observed(before, after)
    diagnosis = command_diagnostics({"returncode": 137, "kernel_oom_before": before, "kernel_oom_after": after}, KILLED, phase="solve")
    assert diagnosis["kind"] == "oom_observed"
    assert diagnosis["increased_counter_scopes"] == ["Linux-wide"]
    assert "does not identify" in diagnosis["explanation"]


def test_memory_reports_linux_budget_and_finite_cgroup_headroom(tmp_path):
    proc, group = fake_linux(tmp_path)
    (group / "memory.max").write_text("6000000000")
    (group / "memory.current").write_text("5000000000")
    (group / "memory.swap.max").write_text("0")
    (group / "memory.swap.current").write_text("0")
    result = memory_snapshot(proc, group)
    assert result["linux_memory_total_bytes"] == 8000000 * 1024
    assert result["memory_total_bytes"] == 6000000000
    assert result["memory_available_bytes"] == 1000000000
    assert result["swap_available_bytes"] == result["swap_total_bytes"] == 0
    assert "windows_memory_bytes" not in result
    (group / "memory.max").write_text("max")
    assert memory_snapshot(proc, group)["memory_total_bytes"] == 8000000 * 1024


def test_reclaimable_file_cache_is_not_counted_as_used(tmp_path):
    """memory.current includes page cache that the kernel reclaims before the limit applies; a full cache must not
    make a cgroup look out of memory (v2 inactive_file, v1 total_inactive_file)"""
    proc, group = fake_linux(tmp_path)
    (proc / "meminfo").write_text("MemTotal: 8000000 kB\nMemAvailable: 7000000 kB\n")
    (group / "memory.max").write_text("6000000000")
    (group / "memory.current").write_text("5900000000")
    (group / "memory.stat").write_text("anon 900000000\nfile 5000000000\ninactive_file 4000000000\nactive_file 1000000000\n")
    assert memory_snapshot(proc, group)["memory_available_bytes"] == 4100000000
    (group / "memory.stat").write_text("inactive_file 9000000000\n")      # never below zero in use
    assert memory_snapshot(proc, group)["memory_available_bytes"] == 6000000000
    (group / "memory.stat").write_text("not a number\n")
    assert memory_snapshot(proc, group)["memory_available_bytes"] == 100000000
    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / "memory.stat").write_text("cache 7\ntotal_inactive_file 5\n")
    assert cgroup_reclaimable(v1, False) == 5 and cgroup_reclaimable(v1, True) == 0


def test_cgroup_ancestors_and_unknown_telemetry(tmp_path):
    proc, group = fake_linux(tmp_path)
    (proc / "self/cgroup").write_text("0::/parent/child\n")
    (group / "parent/child").mkdir(parents=True)
    (group / "parent/memory.max").write_text("4000000000")
    (group / "parent/memory.current").write_text("3500000000")
    assert memory_snapshot(proc, group)["memory_available_bytes"] == 500000000
    assert memory_snapshot(tmp_path / "absent", tmp_path / "none") == {}


@pytest.mark.parametrize("before,after", [({}, {}), ({"x": 2}, {"x": 2})])
def test_sigkill_guidance_does_not_claim_oom_or_more_workers_as_a_cure(before, after):
    result = command_diagnostics({"returncode": 137, "kernel_oom_before": before, "kernel_oom_after": after}, KILLED, phase="solve")
    assert result["kind"] == "sigkill" and not result["oom_observed"]
    assert result["mpi_rank"] == 5
    assert "does not establish" in result["explanation"]
    assert any("fewer workers" in a and "copy of the mesh" in a for a in result["actions"])
    assert any("Coarse geometry check is not" in a for a in result["actions"])


@pytest.mark.parametrize("reason", ["timeout", "stop_requested"])
def test_supervisor_stop_does_not_become_a_memory_failure(reason):
    assert command_diagnostics({"returncode": -9, "supervisor_stop_reason": reason}, KILLED, phase="solve") is None
    assert command_diagnostics({"returncode": 0}, KILLED, phase="solve") is None


def test_guardian_persists_sampled_memory_and_final_counters(tmp_path):
    # A real private Python child, explicitly not an OpenFOAM solve.
    attempt, case = tmp_path / "attempt", tmp_path / "case"
    attempt.mkdir(); case.mkdir()
    import os
    # The child ends once the guardian has recorded a periodic sample, so that a slow computer
    # does not end it between the first sample and the last.
    child = ("import json, sys, time; data = bytearray(1024 * 1024); end = time.monotonic() + 30\n"
             "def samples():\n"
             "    try: return json.load(open(sys.argv[1]))['commands'][0]['resource_observations']['samples']\n"
             "    except (OSError, ValueError, LookupError): return 0\n"
             "while samples() < 2 and time.monotonic() < end: time.sleep(0.05)\n")
    result = guarded(attempt, case, [{"argv": [sys.executable, "-c", child, str(attempt / "native-progress.json")], "log": "log.synthetic", "timeout": 60}], {}, dict(os.environ), threading.Event())
    assert result["returncode"] == 0 and result["processes_stopped"]
    entry = result["commands"][0]
    assert entry["resource_observations"]["samples"] >= 3
    assert "memory_available_bytes" in entry["resource_observations"]["start"]
    assert "kernel_oom_after" in entry
    progress = json.loads((attempt / "native-progress.json").read_text())
    assert progress["commands"][0]["returncode"] == 0


@pytest.mark.parametrize("cancelled", [False, True])
def test_gui_prefers_final_telemetry_over_stale_live_progress(tmp_path, cancelled):
    attempt = tmp_path / "case-run/solve/attempt"
    (attempt / "case").mkdir(parents=True)
    state = {"phase": "solve", "active_attempt": str(attempt.relative_to(tmp_path)), "status": "finished", "outcome": "cancelled" if cancelled else "failed", "input_sha256": "abc"}
    (attempt / "request.json").write_text(json.dumps({"phase": "solve", "input_sha256": "abc", "end_time": 2}))
    (attempt / "result.json").write_text(json.dumps({"returncode": 137, "normal_end_reached": False}))
    live = {"commands": [{"argv": ["mpirun", "-np", "8", "interFoam"], "log": "log.interFoam", "returncode": None}]}
    (attempt / "native-progress.json").write_text(json.dumps(live))
    final = json.loads(json.dumps(live)); final["commands"][0].update({"returncode": 137, "kernel_oom_before": {"/proc/vmstat:oom_kill": 2}, "kernel_oom_after": {"/proc/vmstat:oom_kill": 3}})
    (attempt / "native-result.json").write_text(json.dumps(final))
    (attempt / "case/log.interFoam").write_text("Time = 0.000263651\n" + KILLED)
    service = ExecutionService.__new__(ExecutionService)
    service.workspace = SimpleNamespace(path=tmp_path)
    detail = service._attempt_detail(state, "solve")
    assert detail["simulation_time_s"] == pytest.approx(.000263651)
    if cancelled:
        assert detail["status"] == "cancelled"
        assert detail["outcome"] == "cancelled"
        assert "failure_diagnostics" not in detail
    else:
        assert detail["failure_diagnostics"]["oom_observed"]
        assert detail["failure_diagnostics"]["mpi_processes"] == 8
