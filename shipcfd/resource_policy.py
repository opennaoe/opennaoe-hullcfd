# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Portable execution defaults; never change the numerical settings or saved mesh."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
from datetime import datetime

GIB = 1024**3
HOST_ENV = "SHIPCFD_HOST_RESOURCES_B64"
POLICY = "balanced-resources/1"


def windows_resources(environment=None):
    """Read only bounded numeric host metadata supplied by the Windows launcher."""
    encoded = (os.environ if environment is None else environment).get(HOST_ENV, "")
    if not isinstance(encoded, str) or not encoded or len(encoded) > 16384:
        return None
    try:
        data = json.loads(base64.b64decode(encoded, validate=True))
        if not isinstance(data, dict) or data.get("schema") != "shipcfd.windows-resources/1":
            return None
        captured = datetime.fromisoformat(data["captured_utc"].replace("Z", "+00:00"))
        if captured.tzinfo is None:
            return None
        result = {"schema": data["schema"], "captured_utc": captured.isoformat(), "source": "Windows CIM"}
        if data.get("source") == "Windows memory API":
            result["source"] = data["source"]
        written = data.get("wsl_config_written_unix")
        if type(written) is int and 0 < written <= captured.timestamp() + 5:
            result["wsl_config_written_unix"] = written
        for key in ("installed_memory_bytes", "free_memory_bytes", "physical_cores", "logical_processors", "configured_wsl_memory_bytes", "configured_wsl_swap_bytes"):
            value = data.get(key)
            if value is None:
                continue
            maximum = 8192 if key in {"physical_cores", "logical_processors"} else 2**52
            if type(value) is not int or not 0 <= value <= maximum:
                return None
            if key not in {"free_memory_bytes", "configured_wsl_swap_bytes"} and value == 0:
                return None
            result[key] = value
        if result.get("free_memory_bytes", 0) > result.get("installed_memory_bytes", 2**52):
            return None
        if result.get("physical_cores", 0) > result.get("logical_processors", 8192):
            return None
        return result
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error):
        return None


def recommended_wsl(installed_bytes):
    """Installation policy: keep at least 4 GiB/25% for Windows; cap swap at 16."""
    if type(installed_bytes) is not int or installed_bytes < 6 * GIB:
        return None
    total = installed_bytes / GIB
    reserve = max(4, math.ceil(total / 4))
    return {"policy": POLICY, "memory_gib": max(2, math.floor(total - reserve)),
            "swap_gib": min(16, max(4, math.ceil(total / 4))), "windows_reserve_gib": reserve}


def execution_resources(cpu, memory, *, host=None):
    """Choose concurrency from actual CPU/RAM limits, not a case-memory forecast."""
    result = {**cpu, **memory, "resource_policy": POLICY}
    cores = max(1, min(256, int(cpu.get("physical_cores_available", 1))))
    if host:
        result["windows_host"] = host
        cores = min(cores, host.get("physical_cores", cores))
        recommendation = recommended_wsl(host.get("installed_memory_bytes"))
        if recommendation:
            result["recommended_wsl"] = recommendation
            # A configured VM cap is not evidence that Windows can back it.
            ceiling = recommendation["memory_gib"] * GIB
            for key in ("memory_total_bytes", "memory_available_bytes"):
                if key in result:
                    result[key] = min(result[key], ceiling)
    result["physical_cores_available"] = cores
    available = result.get("memory_available_bytes")
    total = result.get("memory_total_bytes", available)
    if type(available) is int and available >= 0:
        reserve = max(GIB, int((total or available) * .1))
        count = max(1, (max(0, available - reserve)) // (2 * GIB))
        result["default_processes"] = min(cores, count)
        result["process_policy_reason"] = "Automatic concurrency allows 2 GiB of available RAM per worker plus Linux/app headroom. This is a scheduling heuristic, not a prediction that this mesh will fit."
        result["headroom_reserve_bytes"] = reserve
    else:
        result["default_processes"] = 1
        result["process_policy_reason"] = "Available memory is unknown; automatic concurrency falls back to one worker."
    block = ""
    if host:
        expected = host.get("configured_wsl_memory_bytes")
        actual = memory.get("linux_memory_total_bytes")
        swap = host.get("configured_wsl_swap_bytes")
        actual_swap = memory.get("linux_swap_total_bytes")
        pending_ram = expected is not None and actual is not None and actual < expected - max(GIB, expected * .08)
        pending_swap = swap is not None and actual_swap is not None and actual_swap + 1024**2 < swap
        if (pending_ram or pending_swap) and host.get("configuration_predates_boot") is not True:
            block = "The selected WSL RAM/swap allocation is not active yet. Save and close work in all WSL applications, then restart Windows and reopen HullCFD. Saved cases and accepted meshes are retained; no CFD was started."
            result["allocation_restart_required"] = True
    if not block and type(available) is int and available < max(512 * 1024**2, int((total or 0) * .05)):
        block = "Too little Linux memory is currently available to start another CFD stage. Close memory-heavy work and refresh status. A larger MPI count does not add RAM; no CFD was started."
    result["execution_block"] = block
    return result


def stage_resources(resources, phase, cells, prepared, *, automatic=True, prior=None,
                    checkpoint_workers=None):
    """Plan a local stage. Per-cell allowances are scheduling margins, not measured peaks."""
    available = resources.get("memory_available_bytes")
    count = prepared
    reason = "Using the saved manual worker count."
    block = resources.get("execution_block", "")
    allowance = None
    if automatic:
        count = min(prepared, resources["default_processes"])
        if type(cells) is int and cells > 0 and type(available) is int:
            # Allow space for mesh storage, and for fields and pressure matrices in a solve.
            # Keep the existing per-worker allowance for process and partition overhead.
            allowance = cells * (1024 if phase == "mesh" else 2048)
            headroom = resources.get("headroom_reserve_bytes", GIB)
            count = min(count, max(1, (available - headroom - allowance) // (2 * GIB)))
        reason = "Selected from the CPU limit, available RAM and the mesh working-space allowance."
    if checkpoint_workers:
        count = checkpoint_workers
        reason = "Continuing with the worker layout of the verified saved fields."
    if prior:
        before = prior["available_bytes"]
        # Small fluctuations in free RAM are common after Open MPI exits.
        improved = type(available) is int and available >= before + max(GIB, before // 5)
        if not improved and count >= prior["workers"]:
            if automatic and not checkpoint_workers and prior["workers"] > 1:
                count = max(1, prior["workers"] // 2)
                reason = "Reduced after an earlier memory failure at a similar available RAM budget."
            elif not block:
                block = ("This stage already ran out of memory with this worker layout and a similar "
                         "RAM budget. Free more memory or increase the WSL allowance before starting "
                         "again. A saved solution can also be continued on a larger machine.")
        elif not improved and automatic and not checkpoint_workers:
            reason = "Using fewer workers than the previous attempt that encountered memory pressure."
    if phase == "solve" and not cells and count != prepared and not checkpoint_workers:
        count = prepared
        reason = "Keeping the accepted layout because its total cell count is unavailable."
        if prior:
            block = ("This mesh lacks a verified total cell count for changing its worker layout after "
                     "the memory failure. Increase the available RAM or build a checked mesh.")
    warning = ""
    if allowance is not None and available < allowance + resources.get("headroom_reserve_bytes", GIB) + 2 * GIB:
        warning = ("The estimated working space plus one worker exceeds available RAM. "
                   "Even a single worker may run out of memory.")
    return {"phase": phase, "workers": count, "warning": warning, "automatic": automatic, "cells": cells,
            "cell_basis": "accepted checkMesh total" if phase == "solve" else "estimated at preparation",
            "memory_available_bytes": available, "working_space_allowance_bytes": allowance,
            "prior_memory_failure": prior, "reason": reason, "execution_block": block}
