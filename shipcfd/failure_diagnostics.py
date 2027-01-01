# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Evidence-qualified failure guidance, including older retained attempts."""

from __future__ import annotations

import re


def command_diagnostics(entry, tail, *, phase):
    if not isinstance(entry, dict):
        return None
    if entry.get("supervisor_stop_reason"):
        return None
    code = entry.get("returncode")
    if type(code) is not int or code == 0:
        return None
    killed = re.search(r"process rank\s+(\d+).*?exited on signal 9\s*\(Killed\)", tail, re.DOTALL)
    allocation = re.search(r"std::bad_alloc|cannot allocate memory|new cannot satisfy memory request", tail, re.IGNORECASE)
    before, after = entry.get("kernel_oom_before", {}), entry.get("kernel_oom_after", {})
    common = {
        key for key in before.keys() & after.keys()
        if type(before[key]) is int and type(after[key]) is int
        and 0 <= before[key] <= after[key]
    } if isinstance(before, dict) and isinstance(after, dict) else set()
    increased = sorted(key for key in common if after[key] > before[key])
    observed = bool(increased) or entry.get("kernel_oom_observed") is True
    signal9 = bool(killed) or code in (-9, 137)
    if not (observed or signal9 or allocation):
        return solver_failure(entry, tail, phase=phase)
    if observed:
        kind, title = "oom_observed", "Linux recorded a memory kill"
        explanation = (
            "An OOM-kill counter increased while this command ran. Linux recorded "
            "OOM-killer activity in the observed scope; the counter alone "
            "does not identify the killed process."
        )
    elif allocation:
        kind, title = "allocation_failed", "Memory allocation failed"
        explanation = "The failed utility reported that it could not allocate memory."
    else:
        kind, title = "sigkill", "A process was killed: check memory first"
        explanation = (
            (f"MPI rank {killed[1]} received SIGKILL. " if killed else "The command exited with a possible SIGKILL status. ")
            + "Memory pressure is a possible cause; this status does not establish who sent the signal."
        )
    counters = (
        "An OOM-kill counter increased during this command."
        if observed else
        "No increment was observed in readable OOM-kill counters. Other kill mechanisms remain possible."
        if common else
        "Before/after OOM-kill counters were unavailable for this attempt; memory exhaustion is unconfirmed."
    )
    actions = [
        "Free memory by closing other large applications and simulations, then review the Linux memory and swap figures shown here.",
        'In the compiled Windows app, choose Review WSL memory on this PC to see the allowance calculated for your hardware. If you apply it, save other WSL work and restart Windows when convenient. Earlier Windows installers offer this option in HullCFD setup.',
        "Automatic workers checks current RAM and the accepted cell count before a fresh solve. After a memory failure it can use fewer workers on a separately verified copy of the mesh. A continuation keeps the layout of its saved fields.",
        "If the Fine mesh still exceeds available memory, use a computer with more RAM or Export for cluster. Coarse geometry check is not a resistance-solve preset. A different mesh needs new acceptance checks and a mesh-convergence assessment.",
        "Save diagnostics below before retrying. If no complete saved write exists, use Start fresh solve with the accepted mesh; continuation requires a verified complete write.",
    ]
    return {
        "schema": "shipcfd.failure-diagnostics/1", "kind": kind, "title": title,
        "explanation": explanation, "oom_status": counters,
        "oom_counters_readable": bool(common), "oom_observed": observed,
        "oom_counter_readings": [
            {"scope": "Linux-wide" if ":oom_kill" in k else "cgroup", "before": before[k], "after": after[k]}
            for k in sorted(common)
        ],
        "increased_counter_scopes": ["Linux-wide" if ":oom_kill" in k else "cgroup" for k in increased],
        "phase": phase, "command": str(entry.get("log", "")).removeprefix("log."),
        "returncode": code, "mpi_rank": int(killed[1]) if killed else None,
        "memory": entry.get("resource_observations"), "actions": actions,
        "sources": [
            ["WSL memory and swap settings", "https://learn.microsoft.com/windows/wsl/wsl-config"],
            ["OpenFOAM parallel decomposition", "https://www.openfoam.com/documentation/user-guide/3-running-applications/3.2-running-applications-in-parallel"],
        ],
    }


# An actual floating-point exception: OpenFOAM's handler in the stack trace it
# prints, Open MPI's report of a rank ended by SIGFPE (signal 8), or the shell's
# termination line on its own. Not the startup banners that mention trapping
# ("trapFpe: Floating point exception trapping enabled (FOAM_SIGFPE)." in v2412,
# "sigFpe : Enabling floating point exception trapping" in earlier versions).
FPE = re.compile(
    r"sigFpe::sigHandler|exited on signal 8\b|^\s*Floating point exception(?: \(core dumped\))?\s*$",
    re.MULTILINE,
)
DISK_FULL = re.compile(r"No space left on device|disk quota exceeded", re.IGNORECASE)
# In parallel, OpenFOAM prefixes each line of its error stream with the rank,
# "[3] " (Perr; UPstream sets the prefix), so the header may carry one.
FATAL = re.compile(r"^(\[\d+\] )?--> FOAM FATAL (?:IO )?ERROR.*$", re.MULTILINE)
RANK = re.compile(r"^\[(\d+)\] ")
END_OF_MESSAGE = ("From ", "in file ", "FOAM exiting", "FOAM parallel run exiting")
NUMBER = r"[-+0-9.eE]+"


def _last(pattern, text):
    found = re.findall(pattern, text, re.MULTILINE)
    try:
        value = float(found[-1]) if found else None
    except ValueError:
        return None
    return value if value is not None and value == value and abs(value) != float("inf") else None


def solver_failure(entry, tail, *, phase):
    """Failures that are not about memory: a floating-point exception
    (a diverging solution) or an OpenFOAM fatal error, with its message."""
    common = {
        "schema": "shipcfd.failure-diagnostics/1", "phase": phase,
        "command": str(entry.get("log", "")).removeprefix("log."),
        "returncode": entry.get("returncode"), "memory": None,
    }
    if DISK_FULL.search(tail):
        return {
            **common, "kind": "disk_full", "title": "The disk is full",
            "explanation": f"{common['command'] or 'The command'} could not write its files because no free disk space was left.",
            "actions": [
                "Free disk space on the drive that holds the Linux workspace (on Windows, the drive with WSL), for example by deleting cases you no longer need in Build mesh or Solve.",
                "Saving fields less often, or not saving 3D surfaces at every field save, reduces the space a solve needs.",
                "A partly written save may be incomplete. Check the saved times before continuing from one.",
            ],
            "sources": [],
        }
    if FPE.search(tail):
        at, step = _last(rf"^Time = ({NUMBER})\s*$", tail), _last(rf"^deltaT = ({NUMBER})\s*$", tail)
        where = (f" at simulated time {at:.6g} s" if at is not None else "") + (
            f", last time step {step:.3g} s" if step is not None else "")
        return {
            **common, "kind": "diverged",
            "title": "The solution diverged" if phase == "solve" else "A floating-point error stopped the command",
            "explanation": (
                f"{common['command'] or 'The command'} stopped on a floating-point exception{where}. "
                "In a flow solve this usually means velocity or pressure grew without bound somewhere in the mesh."
            ),
            "actions": [
                "Check this case's mesh checks: quality, layer coverage and the estimated y+. A Coarse geometry-check mesh is not for resistance.",
                "Open Visualization at the last saved time and look for very large velocity or a broken free surface near the hull, the stern or the domain boundaries.",
                "Check the hull: a closed surface, the bow direction, the draught and the speed, and no gaps or thin parts much smaller than the hull cells.",
                "Continuing from a saved time before the failure usually diverges again unless the cause is removed. Save diagnostics before retrying.",
            ],
            "sources": [],
        }
    fatal = FATAL.search(tail)
    if fatal:
        # The message is the first reporting rank's lines after its header, without
        # rank markers; other ranks' interleaved lines and repeats are left out.
        rank = fatal[1]
        lines = []
        for line in tail[fatal.end():].splitlines():
            prefix = RANK.match(line)
            if (prefix[0] if prefix else None) != rank:
                continue
            text = line[len(rank or ""):].strip()
            if text.startswith(END_OF_MESSAGE):
                break
            if text and text[:240] not in lines:
                lines.append(text[:240])
            if len(lines) == 6:
                break
        return {
            **common, "kind": "openfoam_error", "title": "OpenFOAM stopped with an error",
            "explanation": f"{common['command'] or 'The command'} reported a fatal error and stopped.",
            "message": "\n".join(lines) or fatal[0].strip(),
            "actions": [
                "Read the message above; it names the setting, file or geometry that OpenFOAM could not use.",
                "For a mesh, check the hull: a closed surface, units, scale, bow direction and draught, as previewed in Hull and Condition.",
                "Save diagnostics before retrying, and report the message through Feedback if it is not clear.",
            ],
            "sources": [],
        }
    return None
