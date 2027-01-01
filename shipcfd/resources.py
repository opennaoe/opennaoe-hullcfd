# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Conservative resources available to this Linux process, not Windows totals."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from shipcfd.failure_diagnostics import command_diagnostics
from shipcfd.native_worker import cgroup_reclaimable, memory_snapshot
from shipcfd.resource_policy import execution_resources, windows_resources


def _cgroup_paths(proc, root):
    """Include the process's cgroup and its parents, including namespace roots."""
    values = [(root, True), (root / "cpu", False), (root / "memory", False)]
    try:
        for line in (proc / "self/cgroup").read_text().splitlines():
            _, controllers, relative = line.split(":", 2)
            if ".." in Path(relative).parts:
                continue
            bases = (
                [root]
                if not controllers
                else [root / c for c in controllers.split(",")]
            )
            for base in bases:
                path = base / relative.lstrip("/")
                while path.is_relative_to(base):
                    values.append((path, not controllers))
                    if path == base:
                        break
                    path = path.parent
    except (OSError, ValueError):
        pass
    return list(dict.fromkeys(values))


def _host_for_boot(environment, proc):
    host = windows_resources(environment)
    if host and "wsl_config_written_unix" in host:
        try:
            with (proc / "stat").open() as stream:
                boot = next(int(line.split()[1]) for line in stream if line.startswith("btime "))
            host["configuration_predates_boot"] = host["wsl_config_written_unix"] <= boot
        except (OSError, ValueError, StopIteration, IndexError):
            pass
    return host


def available_resources(
    *,
    proc=Path("/proc"),
    sys_cpu=Path("/sys/devices/system/cpu"),
    cgroup=Path("/sys/fs/cgroup"),
    affinity=None,
    environment=None,
):
    """Physical cores intersected with affinity and CPU quota; unknown means one.

    A fractional quota is rounded down (minimum one process). Hyperthreads of
    the same physical core count once. Detection failure is reported rather
    than silently substituting the machine's logical CPU total.
    """
    details = []
    allowed = set()
    try:
        allowed = set(os.sched_getaffinity(0) if affinity is None else affinity)
        if not allowed:
            raise ValueError("empty affinity")
        logical = len(allowed)
        cores = set()
        for cpu in allowed:
            topology = sys_cpu / f"cpu{cpu}" / "topology"
            package = int((topology / "physical_package_id").read_text())
            core = int((topology / "core_id").read_text())
            if min(package, core) < 0:
                raise ValueError("unknown topology")
            cores.add((package, core))
        physical = len(cores)
        details.append(
            "Linux physical core topology within this process's CPU affinity"
        )
    except (AttributeError, OSError, TypeError, ValueError):
        logical = len(allowed) or 1
        physical = 1
        details.append(
            "Physical core detection unavailable; conservative fallback of one process"
        )
    limits = []
    memory_limits = []
    for folder, version2 in _cgroup_paths(proc, cgroup):
        try:
            if version2:
                quota, period = (folder / "cpu.max").read_text().split()
            else:
                quota = (folder / "cpu.cfs_quota_us").read_text().strip()
                period = (folder / "cpu.cfs_period_us").read_text().strip()
            if quota != "max" and int(quota) > 0 and int(period) > 0:
                limits.append(int(quota) / int(period))
        except (OSError, ValueError):
            pass
        try:
            limit = int(
                (
                    folder / ("memory.max" if version2 else "memory.limit_in_bytes")
                ).read_text()
            )
            used = int(
                (
                    folder / ("memory.current" if version2 else "memory.usage_in_bytes")
                ).read_text()
            )
            used -= min(used, cgroup_reclaimable(folder, version2))   # reclaimable file cache is not in use
            if limit >= 0 and used >= 0:
                memory_limits.append(max(0, limit - used))
        except (OSError, ValueError):
            pass
    available = min(physical, max(1, math.floor(min(limits)))) if limits else physical
    if limits:
        details.append(f"Linux cgroup CPU quota: {min(limits):g} CPUs")
    result = {
        "physical_cores_available": available,
        "logical_cpus_available": logical,
        "default_processes": available,
        "detection": "; ".join(details),
    }
    try:
        lines = dict(
            line.split(":", 1) for line in (proc / "meminfo").read_text().splitlines()
        )
        memory = int(lines["MemAvailable"].split()[0]) * 1024
        result["memory_available_bytes"] = min([memory] + memory_limits)
    except (OSError, KeyError, ValueError):
        if memory_limits:
            result["memory_available_bytes"] = min(memory_limits)
    memory = memory_snapshot(proc, cgroup)
    return execution_resources(result, memory, host=_host_for_boot(environment, proc))


def refresh_resources(initial, *, environment=None):
    """Refresh memory for status/launch checks without re-reading CPU topology."""
    cpu = {key: initial[key] for key in ("physical_cores_available", "logical_cpus_available", "detection") if key in initial}
    current = execution_resources(cpu, memory_snapshot(), host=_host_for_boot(environment, Path("/proc")))
    env = os.environ if environment is None else environment
    if env.get("SHIPCFD_WSL_MEMORY_REVIEW"):
        current["can_review_wsl_memory"] = True
    if env.get("SHIPCFD_WSL_MEMORY_PENDING") == "1":
        current["execution_block"] = "The Windows memory settings were saved. Save other WSL work, restart Windows and reopen HullCFD to use the new allowance."
    return current


def memory_failure(attempt, phase):
    """Return an observed budget only for a failed CFD utility under memory pressure."""
    result_path = attempt / "native-result.json"
    try:
        result = json.loads(result_path.read_text())
        if not isinstance(result, dict) or result.get("cancelled") or result.get("detail") == "command timed out":
            return None
        for entry in reversed(result.get("commands", [])):
            if not isinstance(entry, dict):
                continue
            utility = entry.get("log")
            if utility not in ({"log.interFoam"} if phase == "solve" else {"log.snappyHexMesh", "log.blockMesh"}):
                continue
            if not entry.get("returncode") or entry.get("supervisor_stop_reason"):
                continue
            with (attempt / "case" / utility).open("rb") as stream:
                stream.seek(max(0, stream.seek(0, 2) - 16384))
                tail = stream.read().decode(errors="replace")
            diagnosis = command_diagnostics(entry, tail, phase=phase) or {}
            killed = diagnosis.get("mpi_rank") is not None or entry["returncode"] in (-9, 137)
            if diagnosis.get("kind") != "allocation_failed" and not (diagnosis.get("oom_observed") and killed):
                continue
            before = (diagnosis.get("memory") or {}).get("start", {}).get("memory_available_bytes")
            argv = entry["argv"]
            workers = int(argv[argv.index("-np") + 1]) if "-np" in argv else 1
            if type(before) is int and before > 0 and 1 <= workers <= 256:
                return {"available_bytes": before, "workers": workers, "command": utility[4:],
                        "attempt": attempt.name}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        pass
    return None
