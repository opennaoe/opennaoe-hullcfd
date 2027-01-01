# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Private Linux child supervisor; never exposed as an HTTP command endpoint.

A separate, single-threaded subreaper owns descendants, including MPI ranks
that change session. Parent death requests cleanup rather than orphaning CFD.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def solver_fields_inventory(case, check=None, *, stat_only=False, selected_paths=None):
    """Record all saved time directories, including empty/incomplete writes.

    Exit evidence calls this after owned descendants stop. Private display
    preparation may request stat-only inventory of one selected completed time
    while a solve continues, then verify/copy that time separately. The check
    bounds traversal and hashing between reads, not an operating-system I/O stall.
    """
    case = Path(case)
    entries = []

    def filesystem_identity(info):
        return [
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_mode,
            info.st_nlink,
        ]

    def pulse():
        if check:
            check()

    def plain(path):
        pulse()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Linked saved fields cannot establish exit identity")
        return info

    def walk(directory):
        pending = [directory]
        while pending:
            path = pending.pop()
            before = plain(path)
            relative = path.relative_to(case).as_posix()
            if stat.S_ISDIR(before.st_mode):
                entries.append(
                    {
                        "path": relative,
                        "type": "directory",
                        **(
                            {"identity": filesystem_identity(before)}
                            if stat_only
                            else {}
                        ),
                    }
                )
                with os.scandir(path) as children:
                    for child in children:
                        pulse()
                        pending.append(Path(child.path))
            elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
                if stat_only:
                    entries.append(
                        {
                            "path": relative,
                            "type": "file",
                            "size": before.st_size,
                            "identity": filesystem_identity(before),
                        }
                    )
                    continue
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        pulse()
                        digest.update(chunk)
                    after = os.fstat(stream.fileno())
                current = path.lstat()
                identity = lambda x: (
                    x.st_dev,
                    x.st_ino,
                    x.st_size,
                    x.st_mtime_ns,
                    x.st_ctime_ns,
                    x.st_mode,
                    x.st_nlink,
                )
                if identity(before) != identity(after) or identity(before) != identity(
                    current
                ):
                    raise ValueError(
                        "Saved field changed while its exit identity was recorded"
                    )
                entries.append(
                    {
                        "path": relative,
                        "type": "file",
                        "size": before.st_size,
                        "sha256": digest.hexdigest(),
                    }
                )
            else:
                raise ValueError(
                    "Nonregular or linked saved fields cannot be continued"
                )

    if not stat.S_ISDIR(plain(case).st_mode):
        raise ValueError("Saved case is not a plain directory")
    parents = [case]
    for path in case.iterdir():
        info = plain(path)
        if re.fullmatch(r"processor[0-9]+", path.name):
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Saved processor layout is not a directory")
            parents.append(path)
            entries.append(
                {
                    "path": path.name,
                    "type": "directory",
                    **({"identity": filesystem_identity(info)} if stat_only else {}),
                }
            )
    for parent in parents:
        for path in parent.iterdir():
            info = plain(path)
            try:
                value = float(path.name)
            except ValueError:
                continue
            if math.isfinite(value) and value >= 0:
                if (
                    selected_paths is not None
                    and path.relative_to(case).as_posix() not in selected_paths
                ):
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("Saved time is not a directory")
                walk(path)
    return sorted(entries, key=lambda x: x["path"])


def seal_solver_fields(request_path, result, check=None):
    """Bind exit-time field bytes to this guardian, launch and initialized mesh."""
    directory = request_path.parent
    if result.get("processes_stopped") is not True or not result.get(
        "mesh_proof_sha256"
    ):
        raise ValueError(
            "Saved fields require stopped processes and an initialized mesh proof"
        )
    request = json.loads(request_path.read_text())
    mesh = json.loads((directory / "native-mesh.json").read_text())
    proof = {
        "schema": "shipcfd.solver-fields/1",
        "processes_stopped": True,
        "entries": solver_fields_inventory(Path(request["case"]), check),
        "input_request_sha256": mesh.get("input_request_sha256"),
        "accepted_mesh_sha256": mesh.get("accepted_mesh_sha256"),
        "mesh_proof_sha256": result["mesh_proof_sha256"],
        "native_request_sha256": hashlib.sha256(request_path.read_bytes()).hexdigest(),
        "owner_sha256": hashlib.sha256(
            (directory / "native-owner.json").read_bytes()
        ).hexdigest(),
        "guardian_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    if check:
        check()
    path = directory / "native-fields.json"
    write_json(path, proof)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def oom_snapshot(proc=Path("/proc"), cgroup=Path("/sys/fs/cgroup")):
    """Read kernel OOM-kill counters; unavailable telemetry never blocks work."""
    folders = {cgroup}
    try:
        for line in (proc / "self/cgroup").read_text().splitlines():
            _, controllers, relative = line.split(":", 2)
            if controllers or ".." in Path(relative).parts:
                continue
            folder = cgroup / relative.lstrip("/")
            for _ in range(64):
                if not folder.is_relative_to(cgroup):
                    break
                folders.add(folder)
                if folder == cgroup:
                    break
                folder = folder.parent
    except (OSError, ValueError):
        pass
    result = {}
    # WSL/global OOM can occur without a readable non-root memory cgroup.
    # This counter is VM-wide: an increment does not identify our killed rank.
    try:
        with (proc / "vmstat").open() as stream:
            match = re.search(r"(?m)^oom_kill ([0-9]{1,20})$", stream.read(65536))
        if match:
            result[str(proc / "vmstat") + ":oom_kill"] = int(match[1])
    except OSError:
        pass
    for folder in sorted(folders):
        path = folder / "memory.events"
        try:
            with path.open() as stream:
                text = stream.read(4096)
            match = re.search(r"(?m)^oom_kill ([0-9]{1,20})$", text)
            if match:
                result[str(path)] = int(match[1])
        except (OSError, ValueError):
            continue
    return result


def oom_observed(before, after):
    return any(key in before and value > before[key] for key, value in after.items())


def cgroup_reclaimable(folder, v2):
    """Inactive file cache that the kernel reclaims before it enforces the cgroup's limit
    (memory.stat: inactive_file in cgroup v2, total_inactive_file in v1); zero when unknown."""
    key = "inactive_file" if v2 else "total_inactive_file"
    try:
        for line in (folder / "memory.stat").read_text().splitlines():
            name, _, value = line.partition(" ")
            if name == key:
                return max(0, int(value))
    except (OSError, ValueError):
        pass
    return 0


def memory_snapshot(proc=Path("/proc"), cgroup=Path("/sys/fs/cgroup")):
    """Bounded Linux/WSL memory view; never infer Windows RAM or job RSS."""
    result = {}
    names = {
        "MemTotal": "linux_memory_total_bytes",
        "MemAvailable": "linux_memory_available_bytes",
        "SwapTotal": "linux_swap_total_bytes",
        "SwapFree": "linux_swap_available_bytes",
    }
    try:
        with (proc / "meminfo").open() as stream:
            text = stream.read(65536)
        for source, target in names.items():
            match = re.search(r"(?m)^" + source + r":\s+([0-9]{1,20})\s+kB$", text)
            if match:
                result[target] = int(match[1]) * 1024
    except OSError:
        pass
    folders = {(cgroup, True), (cgroup / "memory", False)}
    try:
        for line in (proc / "self/cgroup").read_text().splitlines():
            _, controllers, relative = line.split(":", 2)
            if ".." in Path(relative).parts:
                continue
            if controllers and "memory" not in controllers.split(","):
                continue
            base = cgroup if not controllers else cgroup / "memory"
            folder = base / relative.lstrip("/")
            for _ in range(64):
                if not folder.is_relative_to(base):
                    break
                folders.add((folder, not controllers))
                if folder == base:
                    break
                folder = folder.parent
    except (OSError, ValueError):
        pass
    limits, headrooms, swap_limits, swap_headrooms = [], [], [], []
    for folder, v2 in folders:
        pairs = [("memory.max", "memory.current", limits, headrooms)] if v2 else [
            ("memory.limit_in_bytes", "memory.usage_in_bytes", limits, headrooms)
        ]
        if v2:
            pairs.append(("memory.swap.max", "memory.swap.current", swap_limits, swap_headrooms))
        for maximum, current, values, remaining in pairs:
            try:
                limit = int((folder / maximum).read_text())
                used = int((folder / current).read_text())
                if values is limits:    # memory, not swap: file cache that can be reclaimed is not in use
                    used -= min(used, cgroup_reclaimable(folder, v2))
                if min(limit, used) >= 0:
                    values.append(limit)
                    remaining.append(max(0, limit - used))
            except (OSError, ValueError):
                pass
    for target, source, extra in [
        ("memory_total_bytes", "linux_memory_total_bytes", limits),
        ("memory_available_bytes", "linux_memory_available_bytes", headrooms),
        ("swap_total_bytes", "linux_swap_total_bytes", swap_limits),
        ("swap_available_bytes", "linux_swap_available_bytes", swap_headrooms),
    ]:
        values = ([result[source]] if source in result else []) + extra
        if values:
            result[target] = min(values)
    if limits:
        result["cgroup_memory_limit_bytes"] = min(limits)
    if swap_limits:
        result["cgroup_swap_limit_bytes"] = min(swap_limits)
    return result


def sample_memory(observations):
    current = memory_snapshot()
    observations["latest"] = current
    observations["samples"] += 1
    for field in ("memory_available_bytes", "swap_available_bytes"):
        if field in current:
            key = "minimum_" + field
            observations[key] = min(observations.get(key, current[field]), current[field])


def case_paths(case):
    """Enumerate case paths without entering the generated code cache.

    OpenFOAM's top-level dynamicCode directory contains build products and
    lnInclude links. Never copy or attest that cache as mesh/restart authority.
    A linked cache root remains visible so callers still reject it.
    """
    case = Path(case)
    for directory, children, files in os.walk(case, followlinks=False):
        children.sort()
        files.sort()
        if (
            Path(directory) == case
            and "dynamicCode" in children
            and not (case / "dynamicCode").is_symlink()
        ):
            children.remove("dynamicCode")
        for name in children + files:
            yield Path(directory) / name


def mesh_inventory(case, check=None):
    """Hash every mesh topology file, including any unexpected time-local mesh."""
    result = []
    if case.is_symlink():
        raise ValueError("Linked case contents cannot establish mesh identity")
    for path in sorted(case_paths(case)):
        relative = path.relative_to(case)
        if path.is_symlink():
            raise ValueError("Linked case contents cannot establish mesh identity")
        if "polyMesh" not in relative.parts or not path.is_file():
            continue
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if check:
                    check()
                digest.update(chunk)
        result.append(
            {
                "path": relative.as_posix(),
                "sha256": digest.hexdigest(),
                "size": path.stat().st_size,
            }
        )
    if not result:
        raise ValueError("No initialized mesh files are available")
    return result


def write_text(path, text):
    """Atomically replace a small text record, as write_json does for JSON."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".native-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".native-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, allow_nan=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def children():
    # procfs may be mounted from an ancestor PID namespace (as in some
    # containers). Translate NSpid at our namespace depth before signalling.
    def status(path):
        return dict(
            line.split(":", 1) for line in path.read_text().splitlines() if ":" in line
        )

    own = status(Path("/proc/self/status"))
    namespace = own.get("NSpid", own["Pid"]).split()
    if int(namespace[-1]) != os.getpid():
        raise RuntimeError("procfs does not identify the worker PID namespace")
    result = []
    for item in Path("/proc").iterdir():
        if not item.name.isdigit():
            continue
        try:
            data = status(item / "status")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if data["PPid"].strip() == own["Pid"].strip():
            identifiers = data.get("NSpid", data["Pid"]).split()
            if len(identifiers) < len(namespace):
                raise RuntimeError("child PID namespace cannot be identified")
            result.append(int(identifiers[len(namespace) - 1]))
    return result


def boot_clock():
    """Seconds since boot (CLOCK_BOOTTIME): wall-clock steps do not move it."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None


# A bounded recovery. A parallel snappyHexMesh can print "Finished meshing without any
# errors", End and "Finalising parallel run", after which mpirun prints Open MPI 4.1's
# report that a rank was "exiting improperly" and exits 1. That report alone does not
# prove a harmless shutdown, so mpirun's code is
# kept and a recovery is recorded beside it only when every condition below holds;
# otherwise the command failed. The report block is compared whole, with its rank, PID
# and node replaced, by the SHA-256 of its whitespace-normalized text, so no other
# report (an MPI_ABORT, a signal, another Open MPI version's wording) can pass for it.
TEARDOWN_BLOCK_SHA256 = "62b64556c99fd0fd9934fb35a27904eebc013b214ea3ab56db419d33ce9ae0a3"
POLYMESH_FILES = ("points", "faces", "owner", "neighbour", "boundary")
LOG_FAILURES = re.compile(
    r"FOAM FATAL|FOAM exiting|FOAM aborting|MPI_ABORT was invoked|exited on signal|"
    r"noticed that process|Killed|Segmentation fault|Bus error|cannot satisfy memory request"
)


TEARDOWN_TAIL = re.compile(
    r"Finished meshing without any errors[^\n]*\n(?:[^\n]*\n){0,3}?End[ \t]*\n"
    r"\s*Finalising parallel run[ \t]*\n(-{20,}[ \t]*\n.*?\n-{20,})\s*\Z",
    re.DOTALL,
)


def teardown_block_digest(block):
    block = re.sub(
        r"process rank \d+ with PID \d+ on\s+node \S+",
        "process rank R with PID P on node N",
        block,
    )
    return hashlib.sha256(" ".join(block.split()).encode()).hexdigest()


def teardown_report_only(path):
    """True only when snappyHexMesh ended normally and Open MPI's report follows alone.

    The log must state "Finished meshing without any errors", then End, then
    "Finalising parallel run", then exactly Open MPI 4.1's "exiting improperly"
    block between two dashed lines, and nothing after it. Nothing before that
    block may report a fatal error, an abort, a signal or a failed allocation.
    """
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return False
    offset = max(0, len(text) - 65536)
    match = TEARDOWN_TAIL.search(text, offset)
    if not match or teardown_block_digest(match[1]) != TEARDOWN_BLOCK_SHA256:
        return False
    return LOG_FAILURES.search(text, 0, match.start(1)) is None


def polymesh_state(case, ranks):
    """(inode, size, mtime_ns) of each processor mesh file, plain or compressed."""
    state = {}
    for rank in range(ranks):
        mesh = case / f"processor{rank}" / "constant" / "polyMesh"
        for name in POLYMESH_FILES:
            found = next(
                (mesh / f for f in (name, name + ".gz") if (mesh / f).is_file() and not (mesh / f).is_symlink()),
                None,
            )
            info = found.stat() if found else None
            state[f"{rank}/{name}"] = (
                [info.st_ino, info.st_size, info.st_mtime_ns] if info else None
            )
    return state


def teardown_recovery(command, entry, case, before):
    """The evidence for a recovered snappyHexMesh, or None if the command failed."""
    rc, argv = entry["returncode"], command["argv"]
    if (
        command.get("teardown_recovery") != "snappyHexMesh"
        or before is None
        or not isinstance(rc, int)
        # Only the observed status. Open MPI's mpirun also exits nonzero for its
        # own launcher errors, a process's status before MPI_Finalize, or a
        # timeout (often 110), so no other status is covered.
        or rc != 1
        or entry.get("kernel_oom_observed") is not False
        # The OOM-kill counters must have been readable before and after.
        or not set(entry.get("kernel_oom_before") or {}) & set(entry.get("kernel_oom_after") or {})
        or Path(argv[0]).name != "mpirun"
        or "-np" not in argv
    ):
        return None
    ranks = int(argv[argv.index("-np") + 1])
    if not teardown_report_only(case / command["log"]):
        return None
    after = polymesh_state(case, ranks)
    if any(
        value is None or value[1] == 0 or value == before.get(key)
        for key, value in after.items()
    ):
        return None
    return {
        "utility": "snappyHexMesh",
        "mpirun_returncode": rc,
        "ranks": ranks,
        "rewritten_files": len(after),
        "report_sha256": TEARDOWN_BLOCK_SHA256,
        "rule": "completed_meshing_with_verified_output",
    }


def reap(exclude=None):
    for child in children():
        if child == exclude:
            continue
        try:
            os.waitpid(child, os.WNOHANG)
        except ChildProcessError:
            pass


# A Stop of a running solve first asks the solver to save. OpenFOAM
# re-reads system/controlDict while it runs (runTimeModifiable) when the file's
# modification time is later than the one it read by more than
# fileModificationSkew, 10 s unless the user's OpenFOAM settings change it
# (fileMonitor::checkFiles). With "stopAt writeNow" the next time step the
# solver starts becomes its last: Time::operator++ sets the end time to that
# step's time and marks it for writing, so the step is solved, written as an
# ordinary save, and the solver ends by itself.
CONTROL_REREAD_SKEW_S = 30
# A solver that starts more time steps than this after the request has not
# taken it; it is then stopped at once, as before.
SAVE_ON_STOP_STEPS = 3
STOP_AT_END = re.compile(rb"(?m)^(stopAt[ \t]+)endTime([ \t]*;)")
RUN_TIME_MODIFIABLE = re.compile(rb"(?m)^runTimeModifiable[ \t]+(yes|true|on)[ \t]*;")
TIME_STEP = re.compile(rb"(?m)^Time = ")


def replace_control(control, data, scratch, stamp=None):
    """Replace the solver controls in one step; the solver never reads a part of them."""
    # The temporary file is kept out of system/, whose file set is a frozen launch input.
    fd, name = tempfile.mkstemp(dir=scratch, prefix=".native-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o644)
        if stamp is not None:
            os.utime(name, (stamp, stamp))
        os.replace(name, control)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def restore_controls(control, original, scratch):
    """Put the launch controls back and confirm that the file holds them again."""
    try:
        replace_control(control, original, scratch)
        return Path(control).read_bytes() == original
    except OSError:
        return False


def request_solver_save(case, scratch):
    """Ask the running solver to finish a time step, write it and end.

    Returns the controls as they were, to be restored when the solver has ended.
    Raises ValueError where the request cannot be made; the caller then stops
    the solver at once.
    """
    control = Path(case) / "system/controlDict"
    info = control.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("the solver controls are not one plain file")
    original = control.read_bytes()
    if not RUN_TIME_MODIFIABLE.search(original):
        raise ValueError("the solver does not re-read its controls while it runs")
    changed, count = STOP_AT_END.subn(rb"\g<1>writeNow\g<2>", original)
    if count != 1:
        raise ValueError("the solver controls have no single 'stopAt endTime' setting")
    replace_control(
        control, changed, scratch, max(time.time(), info.st_mtime + CONTROL_REREAD_SKEW_S)
    )
    return original


def time_steps_since(log, offset):
    """Time steps the solver has started in its log after a byte offset."""
    try:
        with Path(log).open("rb") as stream:
            stream.seek(offset)
            return len(TIME_STEP.findall(stream.read(8 * 1024 * 1024)))
    except OSError:
        return 0


LOGGED_TIME = re.compile(rb"(?m)^Time = ([-+0-9.eE]{1,40})[ \t]*\r?$")


def last_logged_time(log):
    """The name of the last time step a solver log gives, as written, or None.

    The solver prints "Time = " followed by the time's name, which is also the
    name of the directory a save of that step is written to. The name is kept
    as text: two names are the same time step only when they are the same text.
    """
    try:
        with Path(log).open("rb") as stream:
            stream.seek(max(0, Path(log).stat().st_size - 1024 * 1024))
            found = LOGGED_TIME.findall(stream.read())
        name = found[-1].decode("ascii") if found else None
        value = float(name) if name else None
    except (OSError, ValueError):
        return None
    return name if value is not None and math.isfinite(value) and value >= 0 else None


def cleanup(process=None, grace=0.5):
    """Kill owned groups and adopted children; never signal a recovered PID."""
    start = time.monotonic()
    while time.monotonic() - start < grace + 5:
        sig = signal.SIGTERM if time.monotonic() - start < grace else signal.SIGKILL
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass
        # A direct child cannot have its PID reused until this process reaps it.
        for pid in children():
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        if process is not None:
            process.poll()
        reap(
            process.pid if process is not None and process.returncode is None else None
        )
        if not children():
            return True
        time.sleep(0.025)
    return False


def main(request_path):
    directory = request_path.parent
    cancelled = False
    # A signal (the service ended, or the session is ending) stops at once: no
    # one is left to wait for a solver that is asked to save first.
    signalled = False

    def stop(*_):
        nonlocal cancelled, signalled
        cancelled = signalled = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    result = {
        "returncode": None,
        "processes_stopped": False,
        "commands": [],
        "detail": "",
    }
    try:
        # Command times below are on this boot's clock.
        result["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    process = None
    # Solver controls changed for a save on Stop and not yet put back.
    changed_controls = None
    save_record = None
    try:
        request = json.loads(request_path.read_text())
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "cannot establish child ownership")
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), "cannot observe service death")
        if os.getppid() != request["parent_pid"]:
            cancelled = True
        stat = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()
        write_json(
            directory / "native-owner.json",
            {
                "pid": os.getpid(),
                "start_ticks": int(stat[19]),
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "parent_pid": request["parent_pid"],
                "subreaper": True,
            },
        )
        case = Path(request["case"])
        input_mesh_files = None

        def check_mesh_stop():
            nonlocal cancelled
            cancelled |= (directory / "native-stop").exists()
            if cancelled:
                raise RuntimeError("stop requested while recording initialized mesh")

        for command in request["commands"]:
            cancelled |= (directory / "native-stop").exists()
            if cancelled:
                result["detail"] = "stop requested before next command"
                break
            if "verify_input_mesh" in command:
                input_mesh_files = mesh_inventory(case, check_mesh_stop)
                if input_mesh_files != command["verify_input_mesh"]:
                    raise ValueError("Mesh no longer matches the frozen launch inputs")
                continue
            if "use_global_mesh" in command:
                # The launch mesh was hashed above. The global copy either has its
                # accepted reconstruction receipt or was just rebuilt by the guardian.
                if not input_mesh_files:
                    raise ValueError("Changing processor layout requires a verified input mesh")
                global_mesh = case / "constant/polyMesh"
                if not all(any((global_mesh / (name + suffix)).is_file() for suffix in ("", ".gz"))
                           for name in POLYMESH_FILES):
                    raise ValueError("The complete global mesh is unavailable for changing worker count")
                ranks = {f"processor{i}" for i in range(command["use_global_mesh"])}
                found = {p.name for p in case.iterdir() if re.fullmatch(r"processor[0-9]+", p.name)}
                if found != ranks:
                    raise ValueError("The source processor layout differs from its accepted record")
                for name in sorted(ranks):
                    check_mesh_stop()
                    shutil.rmtree(case / name)
                write_text(case / command["record"], "succeeded\n")
                continue
            if "verify_layout_cells" in command:
                with (case / "log.checkSolveLayout").open(errors="replace") as stream:
                    totals = [int(match[1]) for line in stream
                              if (match := re.fullmatch(r"\s*(?:\[0\]\s*)?cells:\s*([0-9]+)\s*", line))]
                if totals != [command["verify_layout_cells"]]:
                    raise ValueError("The new worker layout does not match the accepted total cell count")
                continue
            if "requires_record" in command:
                # reconstructPar maps processor fields onto the global mesh
                # written by the serial reconstructParMesh. Without a recorded
                # success that mesh is unavailable: skip the step and say so;
                # the solve's own outcome is unaffected (display-only).
                marker = case / command["requires_record"]
                recorded = (
                    marker.read_text(errors="replace").strip()
                    if marker.is_file() and not marker.is_symlink()
                    else None
                )
                if recorded != "succeeded":
                    result.setdefault("skipped", []).append(
                        {
                            "argv": command["argv"],
                            "log": command["log"],
                            "record": recorded,
                            "reason": "the serial reconstructParMesh -constant step "
                            + (
                                "failed"
                                if recorded == "failed"
                                else "has no recorded outcome for this mesh"
                            ),
                        }
                    )
                    write_json(directory / "native-progress.json", result)
                    continue
            if "seal_mesh" in command:
                files = mesh_inventory(case, check_mesh_stop)
                seal = command["seal_mesh"]
                if (
                    seal.get("expected_files") is not None
                    and files != seal["expected_files"]
                ):
                    raise ValueError(
                        "Initialized mesh changed before continuation launch"
                    )
                proof = {
                    "schema": "shipcfd.initialized-mesh/1",
                    "files": files,
                    "accepted_mesh_sha256": seal.get("accepted_mesh_sha256"),
                    "input_request_sha256": seal.get("input_request_sha256"),
                    "input_mesh_files": input_mesh_files,
                    "transformation": "continued unchanged"
                    if seal.get("expected_files") is not None
                    else "guarded renumberMesh -overwrite"
                    if any("renumberMesh" in " ".join(map(str, item.get("argv", [])))
                           for item in result["commands"] if isinstance(item, dict))
                    else "unchanged after the mesh stage",
                    "initialization_commands": list(result["commands"]),
                }
                write_json(directory / "native-mesh.json", proof)
                result["mesh_proof_sha256"] = hashlib.sha256(
                    (directory / "native-mesh.json").read_bytes()
                ).hexdigest()
                # Commit independently of the eventual solver exit. The
                # service can die while MPI runs; explicit recovery may use
                # this bound receipt after proving all processes are absent.
                write_json(
                    directory / "native-mesh-receipt.json",
                    {
                        "schema": "shipcfd.initialized-mesh-receipt/1",
                        "mesh_proof_sha256": result["mesh_proof_sha256"],
                        "accepted_mesh_sha256": seal.get("accepted_mesh_sha256"),
                        "input_request_sha256": seal.get("input_request_sha256"),
                        "guardian_sha256": hashlib.sha256(
                            Path(__file__).read_bytes()
                        ).hexdigest(),
                        "native_request_sha256": hashlib.sha256(
                            request_path.read_bytes()
                        ).hexdigest(),
                        "owner_sha256": hashlib.sha256(
                            (directory / "native-owner.json").read_bytes()
                        ).hexdigest(),
                    },
                )
                continue
            if "restore" in command:
                parents = (
                    [case / f"processor{rank}" for rank in range(command["restore"])]
                    if command["restore"]
                    else [case]
                )
                for parent in parents:
                    destination = parent / "0"
                    if not destination.parent.is_dir() or destination.is_symlink():
                        raise ValueError(
                            "decomposed processor directory missing or linked"
                        )
                    if destination.exists():
                        shutil.rmtree(destination)
                    shutil.copytree(case / "0.orig", destination)
                continue
            if "record" in command:
                # Conditional step whose outcome is recorded in the case: run
                # only when no outcome is recorded yet (a recorded success or
                # failure is never repeated here). An unrecorded earlier log
                # is kept beside the new one rather than overwritten.
                marker = case / command["record"]
                if marker.is_symlink():
                    raise ValueError("Linked step record cannot be trusted")
                if marker.exists():
                    continue
                earlier = case / command["log"]
                if earlier.exists() or earlier.is_symlink():
                    suffix = 0
                    while (case / f"{command['log']}.earlier{suffix or ''}").exists():
                        suffix += 1
                    os.replace(
                        earlier, case / f"{command['log']}.earlier{suffix or ''}"
                    )
            for executable, digest in request["executables"].items():
                if executable not in command["argv"]:
                    continue
                if hashlib.sha256(Path(executable).read_bytes()).hexdigest() != digest:
                    raise ValueError("verified runtime executable changed")
            entry = {
                "argv": command["argv"],
                "log": command["log"],
                "returncode": None,
                "boot_start_s": boot_clock(),
                "kernel_oom_before": oom_snapshot(),
                "resource_observations": {
                    "schema": "shipcfd.command-memory/1",
                    "start": memory_snapshot(),
                    "samples": 0,
                    "sample_interval_s": 1,
                },
            }
            sample_memory(entry["resource_observations"])
            mesh_before = (
                polymesh_state(case, int(command["argv"][command["argv"].index("-np") + 1]))
                if command.get("teardown_recovery") and "-np" in command["argv"]
                else None
            )
            result["commands"].append(entry)
            write_json(directory / "native-progress.json", result)
            with (case / command["log"]).open("xb") as stream:
                environment = dict(os.environ)
                # subprocess cwd does not update the inherited POSIX PWD variable.
                # OpenFOAM reads it before resolving -case; a download directory
                # containing spaces/non-ASCII can otherwise abort a valid case.
                environment["PWD"] = str(case.resolve())
                process = subprocess.Popen(
                    command["argv"],
                    cwd=case,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                entry["pid"] = process.pid
                write_json(directory / "native-progress.json", result)
                deadline = (
                    time.monotonic() + command["timeout"]
                    if command.get("timeout")
                    else None
                )
                timed_out = False
                next_sample = time.monotonic() + 1
                # a Stop first asks a solver that can save its time step
                # to do so, and waits for it to end by itself.
                saving, controls_before, saving_deadline, log_offset = None, None, None, 0
                while process.poll() is None:
                    cancelled |= (directory / "native-stop").exists()
                    timed_out = deadline is not None and time.monotonic() >= deadline
                    immediate = signalled or (directory / "native-stop-now").exists()
                    if cancelled and saving is None and command.get("save_on_stop"):
                        saving = False
                        if not (immediate or timed_out):
                            try:
                                log_offset = (case / command["log"]).stat().st_size
                                controls_before = request_solver_save(case, directory)
                                changed_controls = (case / "system/controlDict", controls_before)
                                saving = True
                                saving_deadline = time.monotonic() + command["save_on_stop"]
                                entry["save_on_stop"] = {
                                    "status": "requested",
                                    "grace_s": command["save_on_stop"],
                                }
                            except (OSError, ValueError) as exc:
                                entry["save_on_stop"] = {
                                    "status": "not_requested",
                                    "detail": str(exc),
                                }
                            try:
                                write_json(directory / "native-progress.json", result)
                            except OSError:
                                pass
                    if saving and not timed_out:
                        abandoned = (
                            "an immediate stop was requested"
                            if immediate
                            else f"the solver did not end within {command['save_on_stop']:g} s"
                            if time.monotonic() >= saving_deadline
                            else "the solver went on to later time steps"
                            if time.monotonic() >= next_sample
                            and time_steps_since(case / command["log"], log_offset)
                            > SAVE_ON_STOP_STEPS
                            else None
                        )
                        if abandoned:
                            saving = False
                            entry["save_on_stop"].update(status="abandoned", detail=abandoned)
                    if (cancelled and not saving) or timed_out:
                        entry["supervisor_stop_reason"] = "stop_requested" if cancelled else "timeout"
                        result["processes_stopped"] = cleanup(process)
                        break
                    if time.monotonic() >= next_sample:
                        sample_memory(entry["resource_observations"])
                        try:
                            write_json(directory / "native-progress.json", result)
                        except OSError:
                            # Optional monitoring must not terminate a solver
                            # because a transient progress write failed.
                            entry["telemetry_note"] = "Periodic memory progress could not be persisted"
                        next_sample = time.monotonic() + 1
                    time.sleep(0.025)
                entry["returncode"] = process.poll()
                result["returncode"] = entry["returncode"]
                if controls_before is not None:
                    # The attempt keeps the controls it was launched with. The
                    # restoration is read back: a save is reported only with it
                    # and the exit path tries again where it failed.
                    save_record = entry["save_on_stop"]
                    save_record["controls_restored"] = restore_controls(
                        case / "system/controlDict", controls_before, directory
                    )
                    if save_record["controls_restored"]:
                        changed_controls = None
                    if saving:
                        save_record["status"] = "solver_ended"
                        # What the solver last logged; whether that time step is
                        # saved is established from the saved files, not here.
                        save_record["final_time_name"] = last_logged_time(case / command["log"])
            entry["boot_end_s"] = boot_clock()
            entry["kernel_oom_after"] = oom_snapshot()
            entry["kernel_oom_observed"] = oom_observed(
                entry["kernel_oom_before"], entry["kernel_oom_after"]
            )
            sample_memory(entry["resource_observations"])
            write_json(directory / "native-progress.json", result)
            reap()
            orphaned = bool(children())
            malformed_log = False
            recovered = (
                teardown_recovery(command, entry, case, mesh_before)
                if entry["returncode"] not in (None, 0)
                and not (cancelled or timed_out or orphaned)
                else None
            )
            if recovered:
                # mpirun's code stays the command's code; the recovery is recorded
                # beside it, and the stage's checks (checkMesh, the mesh gate) follow.
                entry["teardown_recovered"] = recovered
                result.setdefault("teardown_recovered", []).append(recovered["utility"])
            completed = entry["returncode"] == 0 or recovered is not None
            if command.get("require_end") and completed and not orphaned:
                ended, fatal = False, False
                with (case / command["log"]).open(errors="replace") as stream:
                    for line in stream:
                        ended |= line.strip() == "End"
                        fatal |= "FOAM FATAL" in line or "FOAM exiting" in line
                malformed_log = not ended or fatal
            if orphaned:
                result["processes_stopped"] = cleanup(process)
            else:
                result["processes_stopped"] = True
            if "record" in command and not (cancelled or timed_out or orphaned):
                outcome = (
                    "failed"
                    if malformed_log or not completed
                    else "succeeded"
                )
                write_text(case / command["record"], outcome + "\n")
                entry["recorded"] = outcome
                write_json(directory / "native-progress.json", result)
                if outcome == "failed":
                    # Recorded, not fatal: the later step that needs this
                    # output checks the record and refuses by name.
                    continue
            if (
                "requires_record" in command
                and not (cancelled or timed_out or orphaned)
                and (malformed_log or not completed)
            ):
                # This is a display reconstruction after a successful solver.
                # Its ordinary utility failure must not replace solver success.
                entry["display_failed"] = True
                result["fields_reconstruction"] = "failed"
                write_json(directory / "native-progress.json", result)
                continue
            if (
                cancelled
                or timed_out
                or orphaned
                or malformed_log
                or not completed
            ):
                result["returncode"] = entry["returncode"] or 125
                # A solver that ended after the request proves no save by
                # ending. The worker reports what it observed (the request was
                # answered, the last logged time, the controls put back); the queue
                # compares that time with the newest complete saved time it verifies
                # and only then says that the time step was saved.
                if (
                    cancelled
                    and entry.get("save_on_stop", {}).get("status") == "solver_ended"
                    and entry["returncode"] == 0
                    and not (timed_out or orphaned or malformed_log)
                ):
                    result["save_on_stop"] = {
                        key: entry["save_on_stop"].get(key)
                        for key in ("status", "final_time_name", "controls_restored")
                    }
                result["detail"] = (
                    "stop requested; checkpoint not verified"
                    if cancelled
                    else "command timed out"
                    if timed_out
                    else "command left live descendants"
                    if orphaned
                    else "utility log has no normal End marker or contains a fatal error"
                    if malformed_log
                    else f"command failed: {Path(command['argv'][0]).name}"
                )
                break
        else:
            result["returncode"] = 0
            result["detail"] = (
                "solver commands completed; optional display reconstruction failed"
                if result.get("fields_reconstruction") == "failed"
                else "commands completed; snappyHexMesh's mpirun exited nonzero with only Open MPI's "
                "shutdown report after a normal end, and every processor mesh was rewritten (recovered)"
                if result.get("teardown_recovered")
                else "all commands exited zero"
            )
    except BaseException as exc:  # noqa: BLE001 — always clean up descendants
        result["detail"] = f"native worker error: {type(exc).__name__}: {exc}"
        result["returncode"] = 125
    finally:
        # Reap only after Popen has collected its own child return status.
        if process is not None:
            process.poll()
        result["processes_stopped"] = cleanup(process)
        if changed_controls is not None and result["processes_stopped"]:
            # An error ended the wait before the controls were put back, or the
            # first restoration failed. A second failure leaves "stopAt writeNow"
            # in this attempt's controls and is recorded: the attempt is never
            # run again in place, a fresh solve starts from the accepted mesh's
            # files, and a continuation writes "stopAt endTime" into its own copy.
            restored = restore_controls(*changed_controls, directory)
            if save_record is not None:
                save_record["controls_restored"] = restored
            if isinstance(result.get("save_on_stop"), dict):
                result["save_on_stop"]["controls_restored"] = restored
            if not restored:
                result["detail"] += "; the solver controls of this attempt could not be put back"
        if result["processes_stopped"] and result.get("mesh_proof_sha256"):
            deadline = time.monotonic() + 60
            def check_fields_deadline():
                nonlocal cancelled
                cancelled |= (directory / "native-stop").exists()
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "exit-time saved-field verification exceeded its cooperative time limit"
                    )

            try:
                result["fields_verification"] = "checking"
                write_json(directory / "native-progress.json", result)
                result["fields_proof_sha256"] = seal_solver_fields(
                    request_path, result, check_fields_deadline
                )
                result["fields_verification"] = "verified"
            except (OSError, ValueError, KeyError) as exc:
                result["fields_verification"] = "pending"
                result["detail"] += f'; saved solution needs checking (files kept; choose "Check saved solution"): {exc}'
        result["cancelled"] = cancelled
        write_json(directory / "native-result.json", result)
    return 0 if result["processes_stopped"] else 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
