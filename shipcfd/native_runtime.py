# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Opt-in Linux/WSL2 adapter for local OpenCFD v2412 and Open MPI.

Preflight establishes executable identity, not numerical qualification. Commands
are explicit argv lists; generated Allmesh/Allsolve shell scripts are not run.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from shipcfd import native_worker
from shipcfd.clean_case import MESH_RECONSTRUCTION_RECORD
from shipcfd.local_jobs import StageResult
from shipcfd.mesh_gate import MeshGateError, evaluate_mesh_gate
from shipcfd.resources import available_resources, refresh_resources
from shipcfd.run_record import (
    _atomic_write,
    _inventory,
    _json_bytes,
    _sha,
    application_identity,
    load_run_record,
)
from shipcfd.solve_resume import ResumeError, autosave_policy, verify_launch_inputs

PROGRAMS = (
    "surfaceFeatureExtract",
    "blockMesh",
    "decomposePar",
    "snappyHexMesh",
    "reconstructParMesh",
    "checkMesh",
    "topoSet",
    "setFields",
    "renumberMesh",
    "interFoam",
    "reconstructPar",
)
# Needed only by a Quick estimate solve: found and checked at preflight when present, never
# required, so a runtime without it still runs the time-domain method.
QUICK_PROGRAMS = ("simpleFoam",)
VERSION = re.compile(r"OpenFOAM[-\s]+v?2412\b", re.IGNORECASE)
TIME = re.compile(r"^Time\s*=\s*(\S+)\s*$")
ALLOCATION = re.compile(
    r"new cannot satisfy memory request\.|std::bad_alloc|cannot allocate memory",
    re.IGNORECASE,
)
WORKER = Path(native_worker.__file__).resolve()
# Case-root record of the serial global copy of an accepted parallel mesh:
# "succeeded" or "failed". Allsolve and the native solve plan check it before
# reconstructPar; the viewer reads it before showing the global mesh.
RECONSTRUCTION_STATUS = MESH_RECONSTRUCTION_RECORD
RECONSTRUCTION_UNAVAILABLE = (
    "Reconstructed mesh unavailable for display: the serial reconstructParMesh "
    "-constant step after mesh acceptance did not succeed (see "
    "log.reconstructParMesh). The accepted processor mesh is unchanged and the "
    "solver can run on it; a solve will skip reconstructPar, so its "
    "reconstructed fields will be unavailable."
)
FIELDS_SKIPPED = (
    "Reconstructed mesh and fields unavailable: reconstructPar was skipped "
    "because the serial reconstructParMesh -constant step did not succeed (see "
    ".shipcfd_mesh_reconstruction and log.reconstructParMesh). This does not "
    "change the solve's outcome; its parallel results remain in processor*/."
)


def prove_process_absence(attempt: Path, *, proc=Path("/proc")):
    """Prove an old execution cannot still run, without signalling any PID.

    The queue's exclusive workspace writer lock is held by the caller. A boot
    change makes the former guardian and descendants impossible. On the same
    boot, retain the conservative complete dedicated-account scan because MPI
    descendants can change session and outlive a missing guardian.
    """
    owner_path = Path(attempt) / "native-owner.json"
    if owner_path.is_symlink():
        raise ValueError("Linked guardian ownership receipt cannot be trusted")
    owner = json.loads(owner_path.read_text())
    uuid_pattern = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    current_boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    if (
        not isinstance(owner, dict)
        or owner.get("subreaper") is not True
        or type(owner.get("pid")) is not int
        or owner["pid"] <= 0
        or type(owner.get("start_ticks")) is not int
        or owner["start_ticks"] <= 0
        or not isinstance(owner.get("boot_id"), str)
        or not re.fullmatch(uuid_pattern, owner["boot_id"])
        or not re.fullmatch(uuid_pattern, current_boot)
    ):
        raise ValueError(
            "Guardian boot/process ownership receipt is unavailable or malformed"
        )
    evidence = {
        "schema": "shipcfd.process-absence/1",
        "former_execution_absent": True,
        "previous_boot_id": owner["boot_id"],
        "observed_boot_id": current_boot,
        "owner_sha256": _sha(owner_path),
        "observed_utc": datetime.now(timezone.utc).isoformat(),
        "workspace_writer_lock_held": True,
    }
    if current_boot != owner["boot_id"]:
        return {**evidence, "method": "boot_changed"}
    own = dict(
        line.split(":", 1)
        for line in (proc / "self/status").read_text().splitlines()
        if ":" in line
    )
    namespace = own.get("NSpid", own["Pid"]).split()
    if int(namespace[-1]) != os.getpid():
        raise ValueError("procfs does not identify the service PID namespace")
    scanned = 0
    other_account_process = False
    for item in proc.iterdir():
        if not item.name.isdigit():
            continue
        try:
            status = dict(
                line.split(":", 1)
                for line in (item / "status").read_text().splitlines()
                if ":" in line
            )
            scanned += 1
            identifiers = status.get("NSpid", status["Pid"]).split()
            local_pid = (
                int(identifiers[len(namespace) - 1])
                if len(identifiers) >= len(namespace)
                else None
            )
            live = status["State"].strip()[0] != "Z"
            if local_pid == owner["pid"] and live:
                ticks = int((item / "stat").read_text().rsplit(")", 1)[1].split()[19])
                if ticks == owner["start_ticks"]:
                    raise ValueError(
                        "The former guardian is still active; close normally and retry recovery. No PID was signalled"
                    )
            if (
                local_pid != os.getpid()
                and int(status["Uid"].split()[0]) == os.getuid()
                and live
            ):
                other_account_process = True
        except (FileNotFoundError, ProcessLookupError):
            continue
    if os.getuid() == 0:
        raise ValueError(
            "Recovery requires the dedicated application account. Close HullCFD normally, reopen it from its Windows shortcut and retry. If recovery still cannot verify the worker, save case diagnostics and open Show log in HullCFD setup."
        )
    if other_account_process:
        raise ValueError(
            "Another process is using the application account. Allow any active job to finish, close HullCFD normally and retry. If recovery still cannot verify the worker, save case diagnostics and open Show log in HullCFD setup."
        )
    return {
        **evidence,
        "method": "dedicated_account_scan",
        "scanned_processes": scanned,
    }


def command_plan(
    executables, *, phase, n_cores, wave_damping, resume=False, mesh_seal=None,
    save_on_stop=None, resource_plan=None, method="time_domain",
):
    """Explicit counterpart of Allmesh/Allreconstruct/Allsolve.

    Tested against the rendered scripts. ``mesh`` holds only the commands whose
    logs decide acceptance (the parallel checkMesh on the decomposed mesh and
    the mesh gate). ``reconstruct`` is the serial global copy, run only after
    the mesh is accepted; its failure is recorded, never a rejection.
    A Quick estimate (``method="quick_estimate"``) solves its double body with
    ``simpleFoam`` from the initial fields of its case, put on every process here since its
    mesh may have been built for another speed: nothing else is initialized,
    the mesh is not renumbered and the solve is never resumed.
    """
    quick = method == "quick_estimate"
    if quick and resume:
        raise ValueError("A Quick estimate is solved from the start")

    def command(name, *args, parallel=False):
        argv = [executables[name], *args]
        if parallel and n_cores > 1:
            argv = [
                executables["mpirun"],
                "-np",
                str(n_cores),
                "--host",
                f"localhost:{n_cores}",
                *argv,
                "-parallel",
            ]
        return {"argv": argv, "log": f"log.{name}", "require_end": True}

    if phase == "mesh":
        return [
            command("surfaceFeatureExtract"),
            command("blockMesh"),
            *([command("decomposePar")] if n_cores > 1 else []),
            {
                **command("snappyHexMesh", "-overwrite", parallel=True),
                # Only this utility, and only in parallel, may have Open MPI's
                # shutdown report after a normal end recovered.
                **({"teardown_recovery": "snappyHexMesh"} if n_cores > 1 else {}),
            },
            {"restore": n_cores if n_cores > 1 else 0},
            command("checkMesh", "-latestTime", parallel=True),
        ]
    if phase == "reconstruct":
        # Parallel snappy changes only processor meshes; the root mesh is still
        # the blockMesh box. The serial copy holds the whole mesh in one process.
        return [command("reconstructParMesh", "-constant")] if n_cores > 1 else []
    if phase != "solve":
        raise ValueError("Unsupported native stage")
    repartition = (resource_plan or {}).get("repartition") and not resume
    layout = []
    if repartition:
        if resource_plan["needs_global_copy"]:
            layout.append({**command("reconstructParMesh", "-constant"),
                           "log": "log.globalMeshForSolve"})
        layout.append({"use_global_mesh": resource_plan["source_workers"],
                       "record": RECONSTRUCTION_STATUS})
        if n_cores > 1:
            layout.append({**command("decomposePar", "-no-fields"), "log": "log.solveDecompose"})
        layout.extend([
            {"restore": n_cores if n_cores > 1 else 0},
            {**command("checkMesh", "-constant", parallel=True), "log": "log.checkSolveLayout"},
            {"verify_layout_cells": resource_plan["cells"]},
        ])
    initialize = (
        []
        if resume or quick
        else [
            *([command("topoSet", parallel=True)] if wave_damping else []),
            command("setFields", parallel=True),
            command("renumberMesh", "-overwrite", parallel=True),
        ]
    )
    # A parallel mesh accepted before its global copy was recorded has no
    # record: make the copy once here, before the fields are initialized and
    # the mesh is sealed, and record its outcome in this solve's case. A
    # recorded outcome (success or failure) is never repeated. Continuations
    # keep their sealed mesh unchanged, so they never run it.
    unrecorded_copy = (
        [
            {
                **command("reconstructParMesh", "-constant"),
                "record": RECONSTRUCTION_STATUS,
            }
        ]
        if n_cores > 1 and not resume and not repartition
        else []
    )
    return [
        *(
            [{"verify_input_mesh": mesh_seal["input_files"]}]
            if mesh_seal and mesh_seal.get("input_files") is not None
            else []
        ),
        *layout,
        *unrecorded_copy,
        *([{"restore": n_cores if n_cores > 1 else 0}] if quick and not repartition else []),
        *initialize,
        {"seal_mesh": mesh_seal or {}},
        # A Stop asks the solver to finish its time step and save it.
        {
            **command("simpleFoam" if quick else "interFoam", parallel=True),
            "save_on_stop": SAVE_ON_STOP_GRACE_S if save_on_stop is None else save_on_stop,
        },
        # Display-only: skipped (and reported) when no reconstructed mesh is
        # recorded; the solve's outcome does not depend on it.
        *(
            [{**command("reconstructPar"), "requires_record": RECONSTRUCTION_STATUS}]
            if n_cores > 1
            else []
        ),
    ]


# Time a stopped solver is given to finish its time step and write it before it
# is stopped at once. "Stop now" ends the
# wait.
SAVE_ON_STOP_GRACE_S = 300


def worker_command(request):
    # Load the guardian from the verified file, independent of cwd and PYTHONPATH.
    bootstrap = (
        "import importlib.util as u,sys; from pathlib import Path; "
        "s=u.spec_from_file_location('native_worker',sys.argv[1]); "
        "m=u.module_from_spec(s); s.loader.exec_module(m); "
        "sys.exit(m.main(Path(sys.argv[2])))"
    )
    return [sys.executable, "-I", "-B", "-c", bootstrap, str(WORKER), str(request)]


def guarded(directory, case, commands, executables, environment, cancel):
    """Own one guardian; a missing final receipt always leaves ownership unknown."""
    if cancel.is_set():
        return {
            "returncode": None,
            "processes_stopped": True,
            "commands": [],
            "detail": "cancelled before guardian launch",
        }
    request = directory / "native-request.json"
    _atomic_write(
        request,
        _json_bytes(
            {
                "parent_pid": os.getpid(),
                "case": str(case),
                "commands": commands,
                "executables": executables,
            }
        ),
    )
    with (directory / "native-worker.log").open("xb") as log:
        process = subprocess.Popen(
            worker_command(request),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=True,
        )
        stopping = immediate = None
        # local_jobs.StopSignal: `now` asks that nothing be waited for.
        now = getattr(cancel, "now", None)
        grace = max(
            (c.get("save_on_stop", 0) for c in commands if isinstance(c, dict)),
            default=0,
        )
        while process.poll() is None:
            if cancel.is_set() and (stopping is None or immediate is None):
                if immediate is None and now is not None and now.is_set():
                    # Written first, so that the guardian never starts a save
                    # that it is at once told to abandon.
                    _atomic_write(directory / "native-stop-now", b"stop\n")
                    immediate = time.monotonic()
                if stopping is None:
                    _atomic_write(directory / "native-stop", b"stop\n")
                    stopping = time.monotonic()
            # Cleanup has a 5.5 s bound, followed by up to 60 s of read-only
            # field sealing. A stop must not turn that verification into a
            # spurious unconfirmed-process failure after only 12 seconds. A
            # solver asked to save its time step first has its grace before that.
            if stopping is not None and time.monotonic() - (
                immediate if immediate is not None else stopping + grace
            ) > 75:
                return {
                    "returncode": None,
                    "processes_stopped": False,
                    "commands": [],
                    "detail": "guardian has not confirmed termination",
                }
            time.sleep(0.025)
    path = directory / "native-result.json"
    if process.returncode != 0 or not path.is_file():
        return {
            "returncode": process.returncode,
            "processes_stopped": False,
            "commands": [],
            "detail": "guardian termination receipt unavailable",
        }
    return json.loads(path.read_text())


def log_end(path):
    """Read bounded-memory completion evidence; End must follow the last Time."""
    ended, last, fatal, verdict = False, None, False, False
    with path.open(errors="replace") as stream:
        for line in stream:
            value = line.strip()
            match = TIME.fullmatch(value)
            if match:
                try:
                    last = float(match[1])
                except ValueError:
                    last = None
                ended = False
            elif value == "End":
                ended = True
            fatal |= "FOAM FATAL" in value or "FOAM exiting" in value
            verdict |= value == "Mesh OK." or bool(
                re.search(r"Failed\s+\d+\s+mesh checks\.", value)
            )
    return ended and not fatal, last, verdict


# Open MPI settings for runs on one computer. TCP stays on the
# loopback interface, so VPN and virtual network adapters cannot stall or
# break the launch; shared memory copies without cross-memory attach, which
# kernels that restrict ptrace (some WSL and container setups) refuse. A value
# already in the environment is kept, and the preflight launch uses these.
MPI_DEFAULTS = {
    "OMPI_MCA_btl_tcp_if_include": "lo",
    "OMPI_MCA_oob_tcp_if_include": "lo",
    "OMPI_MCA_btl_vader_single_copy_mechanism": "none",
}
# Free space below which a stage is not started: it would fail while writing.
# A parallel fine mesh of several million cells in ASCII takes gigabytes.
MIN_FREE_BYTES = 2 * 1024**3
# Time allowed to each startup check. The first start of OpenFOAM utilities
# after Windows or WSL starts, with a cold disk cache or a virus scan of new
# files, can take several seconds. A working utility answers well within this; only a hung one uses it.
PREFLIGHT_TIMEOUT_S = 30


class NativeRuntime:
    """Identified runner whose preflight is explicit and runs once at startup."""

    def __init__(self, *, enabled=False, environment=None):
        # Time a stopped solver is given to save its time step.
        self.save_on_stop_s = SAVE_ON_STOP_GRACE_S
        self.environment = dict(os.environ if environment is None else environment)
        for key, value in MPI_DEFAULTS.items():
            self.environment.setdefault(key, value)
        self.executables, self.hashes = {}, {}
        self.info = {
            "application": application_identity(),
            "engine_digest": None,
            "engine_digest_status": "unavailable: system OpenFOAM executables are identified individually; no immutable engine image is in use",
            "platform": platform.system(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "resources": available_resources(environment=self.environment),
            "execution_adapter": "native-linux/1",
            "interFoam_found": shutil.which(
                "interFoam", path=self.environment.get("PATH", "")
            )
            is not None,
            "enabled": enabled,
            "preflight_passed": False,
            "supported_runtime_verified": False,
            "quick_estimate": {"available": False, "detail": "not checked"},
            "detail": "Native execution is off. Launch with --enable-native-execution after loading OpenFOAM v2412.",
        }
        if enabled:
            try:
                self._preflight()
            except (OSError, ValueError, KeyError) as exc:
                self.info["detail"] = f"Runtime preflight failed: {exc}"
        self.identity = (
            "native-linux/1:" + hashlib.sha256(_json_bytes(self.info)).hexdigest()
        )

    def _preflight(self):
        if platform.system() != "Linux" or not Path("/proc/self").is_dir():
            raise ValueError("this adapter requires Linux/WSL2 with procfs")
        for name in (*PROGRAMS, "mpirun"):
            found = shutil.which(name, path=self.environment.get("PATH", ""))
            if not found:
                raise ValueError(f"required executable missing: {name}")
            self.executables[name] = str(Path(found).absolute())
        self.hashes = {path: _sha(Path(path)) for path in self.executables.values()}
        commands = [
            {
                "argv": [path, "--version" if name == "mpirun" else "-help"],
                "log": f"log.{name}",
                "timeout": PREFLIGHT_TIMEOUT_S,
            }
            for name, path in self.executables.items()
        ]
        commands.append(
            {
                "argv": [
                    self.executables["mpirun"],
                    "-np",
                    "1",
                    "--host",
                    "localhost",
                    self.executables["blockMesh"],
                    "-help",
                ],
                "log": "log.mpi-launch",
                "timeout": PREFLIGHT_TIMEOUT_S,
            }
        )
        with tempfile.TemporaryDirectory(prefix="shipcfd-preflight-") as temporary:
            directory = Path(temporary)
            result = guarded(
                directory,
                directory,
                commands,
                self.hashes,
                self.environment,
                threading.Event(),
            )
            if result["returncode"] != 0 or not result["processes_stopped"]:
                entries = result.get("commands", [])
                log = directory / (
                    entries[-1]["log"] if entries else "native-worker.log"
                )
                detail = ""
                if log.is_file():
                    with log.open("rb") as stream:
                        stream.seek(max(0, log.stat().st_size - 8000))
                        detail = stream.read(8000).decode(errors="replace")
                raise ValueError(result["detail"] + "\n" + detail)
            banners = {}
            for name in self.executables:
                output = (directory / f"log.{name}").read_text(errors="replace")
                if len(output) > 65536:
                    raise ValueError(f"unexpectedly large help output from {name}")
                if not (
                    "Open MPI" in output if name == "mpirun" else VERSION.search(output)
                ):
                    raise ValueError(
                        f"{name} is not the required OpenFOAM v2412/Open MPI runtime"
                    )
                banners[name] = output
            mpi_output = (directory / "log.mpi-launch").read_text(errors="replace")
            if len(mpi_output) > 65536 or not VERSION.search(mpi_output):
                raise ValueError(
                    "Open MPI did not launch the identified OpenCFD utility"
                )
        self.info.update(
            {
                "preflight_passed": True,
                "executables": self.executables,
                "sha256": self.hashes,
                "banners": banners,
                "worker_sha256": _sha(WORKER),
                "mpi_launch_checked": True,
                "environment": {
                    key: self.environment.get(key)
                    for key in (
                        "WM_PROJECT_VERSION",
                        "WM_PROJECT_DIR",
                        "WM_OPTIONS",
                        "FOAM_MPI",
                        *MPI_DEFAULTS,
                    )
                },
                "detail": "OpenFOAM v2412 utilities and Open MPI identified.",
            }
        )
        self.info["quick_estimate"] = self._probe_quick()

    def _probe_quick(self):
        """Identify the programs that only the Quick estimate runs.

        The time-domain method does not run them, so one that is missing, of another
        OpenFOAM version or unable to start is recorded here with its reason and leaves the
        startup check, and the time-domain method, as they are.
        """
        found, banners = {}, {}
        for name in QUICK_PROGRAMS:
            path = shutil.which(name, path=self.environment.get("PATH", ""))
            if not path:
                return {"available": False,
                        "detail": f"{name} was not found in the OpenFOAM installation"}
            path = str(Path(path).absolute())
            try:
                digest = _sha(Path(path))
                with tempfile.TemporaryDirectory(prefix="shipcfd-preflight-") as temporary:
                    directory = Path(temporary)
                    result = guarded(
                        directory, directory,
                        [{"argv": [path, "-help"], "log": f"log.{name}",
                          "timeout": PREFLIGHT_TIMEOUT_S}],
                        {path: digest}, self.environment, threading.Event(),
                    )
                    log = directory / f"log.{name}"
                    output = log.read_text(errors="replace") if log.is_file() else ""
            except OSError as exc:
                return {"available": False, "detail": f"{name} could not be checked: {exc}"}
            if result["returncode"] != 0 or not result["processes_stopped"]:
                return {"available": False,
                        "detail": f"{name} did not start: {result['detail']}"}
            if len(output) > 65536 or not VERSION.search(output):
                return {"available": False,
                        "detail": f"{name} is not the required OpenFOAM v2412 program"}
            found[name], banners[name] = (path, digest), output
        for name, (path, digest) in found.items():
            self.executables[name], self.hashes[path] = path, digest
        self.info["banners"].update(banners)
        return {"available": True, "detail": "OpenFOAM v2412 programs identified."}

    def _hashes_for(self, quick):
        """The executables a stage may run; a Quick-only program that changed since the
        startup check does not hold up the time-domain method."""
        only_quick = set() if quick else {
            self.executables[name] for name in QUICK_PROGRAMS if name in self.executables}
        return {path: digest for path, digest in self.hashes.items() if path not in only_quick}

    def __call__(self, context, cancel):
        if not self.info["preflight_passed"]:
            return StageResult(None, True, detail=self.info["detail"])
        record = load_run_record(context.input_record)
        if (record.spec.motion_mode, record.spec.solver_mode) != (
            "fixed",
            "time_accurate",
        ):
            return StageResult(
                None, True, detail="native GUI supports fixed, time-accurate runs only"
            )
        if context.phase not in {"mesh", "solve"}:
            return StageResult(None, True, detail="unsupported native stage")
        quick = getattr(record, "method", "time_domain") == "quick_estimate"
        solver_log = "log.simpleFoam" if quick else "log.interFoam"
        if quick and context.resume_time is not None:
            return StageResult(None, True, detail="A Quick estimate is solved from the start",
                               retry_allowed=False)
        if quick and not self.info["quick_estimate"]["available"]:
            return StageResult(None, True, retry_allowed=False, detail=(
                f"The Quick estimate cannot run here: {self.info['quick_estimate']['detail']}. "
                "The time-domain method is not affected"))
        resource_check = refresh_resources(self.info["resources"], environment=self.environment)
        if resource_check["execution_block"]:
            return StageResult(125, True, detail=resource_check["execution_block"], retry_allowed=False,
                               checkpoint="unavailable", resource_blocked_before_launch=True)
        try:
            free = shutil.disk_usage(context.case_dir).free
        except OSError:
            free = None
        if free is not None and free < MIN_FREE_BYTES:
            return StageResult(
                125,
                True,
                detail=(
                    f"Only {free / 1024**3:.1f} GiB of disk space is free where the Linux workspace is "
                    f"kept; at least {MIN_FREE_BYTES / 1024**3:.0f} GiB is needed to start a stage, and a "
                    "fine mesh of several million cells can need several gigabytes. Free disk space "
                    "(on Windows, on the drive that holds WSL), for example by removing cases you no "
                    "longer need, then start again. Nothing was run."
                ),
                retry_allowed=False,
                checkpoint="unavailable",
                resource_blocked_before_launch=True,
            )
        launch_inputs = None
        if context.launch_request_sha256 is not None:
            request_path = context.attempt_dir / "request.json"
            if _sha(request_path) != context.launch_request_sha256:
                return StageResult(None, True, detail="Frozen launch request changed")
            launch_inputs = json.loads(request_path.read_text())
            if context.phase == "solve":
                try:
                    verify_launch_inputs(context.case_dir, launch_inputs)
                except (OSError, ResumeError) as exc:
                    return StageResult(None, True, detail=str(exc))
        if context.phase == "solve":
            try:
                if quick:
                    from shipcfd.quick_estimate.case import solver_controls

                    policy = solver_controls(context.case_dir, iterations=context.end_time)
                else:
                    policy = autosave_policy(
                        context.case_dir, end_time=context.end_time,
                        write_interval=record.spec.write_interval,
                    )
                _atomic_write(context.attempt_dir / "autosave-policy.json", _json_bytes(policy))
            except (OSError, ResumeError) as exc:
                return StageResult(None, True, detail=str(exc))
        hashes = self._hashes_for(quick)
        # Nothing has been launched yet, so a program that is gone or cannot be read ends this
        # stage like one that changed. Raising here would leave the queue waiting for a recovery
        # of processes that never started, and hold up the cases behind this one.
        for path, digest in (*hashes.items(), (WORKER, self.info["worker_sha256"])):
            path = Path(path)
            try:
                changed = _sha(path) != digest
            except OSError as exc:
                return StageResult(None, True, retry_allowed=False, detail=(
                    f"{path.name} can no longer be read ({exc.strerror or exc}), so nothing was run. "
                    f"Restore or repair the installation that holds {path}, then close and reopen "
                    "the application"))
            if changed:
                return StageResult(None, True, retry_allowed=False, detail=(
                    "native worker changed; restart and repeat preflight" if path == WORKER else
                    f"verified runtime executable changed ({path.name}); restart and repeat preflight"))

        commands = command_plan(
            self.executables,
            phase=context.phase,
            n_cores=context.n_cores,
            wave_damping=record.spec.wave_damping,
            resume=context.resume_time is not None,
            mesh_seal={
                "accepted_mesh_sha256": context.accepted_mesh_sha256,
                "input_request_sha256": context.launch_request_sha256,
                "expected_files": context.resume_mesh_files,
                "input_files": [
                    {**f, "path": f["path"].removeprefix("case/")}
                    for f in launch_inputs["case_files"]
                    if "polyMesh" in Path(f["path"]).parts
                ]
                if launch_inputs is not None and context.phase == "solve"
                else None,
            },
            save_on_stop=self.save_on_stop_s,
            resource_plan=context.resource_plan,
            method="quick_estimate" if quick else "time_domain",
        )
        process = guarded(
            context.attempt_dir,
            context.case_dir,
            commands,
            hashes,
            self.environment,
            cancel,
        )
        passed, normal, detail, mesh = None, None, process["detail"], None
        retry_allowed = True
        # Global and shared-cgroup OOM counters identify activity, not this
        # command's victim. Keep them in diagnostics without changing retry
        # policy or overriding the command's failure detail. A failed utility's
        # explicit allocation error below remains command-specific evidence.
        if (
            context.phase == "solve"
            and process["processes_stopped"]
            and process["returncode"] not in (None, 0)
            and not process.get("cancelled")
        ):
            failed = next(
                (c for c in reversed(process["commands"]) if c.get("returncode") not in (None, 0)),
                None,
            )
            if failed and failed.get("log") == solver_log:
                try:
                    path = context.case_dir / failed["log"]
                    with path.open("rb") as stream:
                        stream.seek(max(0, path.stat().st_size - 16384))
                        tail = stream.read(16384).decode(errors="replace")
                    killed = re.search(r"process rank\s+(\d+).*?exited on signal 9\s*\(Killed\)", tail, re.DOTALL)
                    if killed:
                        detail = (
                            f"MPI rank {killed[1]} was killed by signal 9 (SIGKILL). "
                            "Memory pressure or a Linux/WSL memory limit is a possible cause; "
                            "the log alone does not establish who sent the signal. "
                            "The case panel shows any recorded memory evidence. A fresh automatic solve "
                            "checks the accepted mesh and current RAM before selecting workers."
                        )
                except OSError:
                    pass
        if (
            context.phase == "mesh"
            and process["processes_stopped"]
            and process["returncode"] not in (None, 0)
            and not process.get("cancelled")
        ):
            # A failed utility's explicit allocation diagnostic is evidence;
            # SIGKILL alone, old successful logs and generic failures are not.
            failed = next(
                (
                    item
                    for item in reversed(process["commands"])
                    if item.get("returncode") not in (None, 0)
                ),
                None,
            )
            if failed and failed.get("log") in {f"log.{name}" for name in (*PROGRAMS, *QUICK_PROGRAMS)}:
                try:
                    path = context.case_dir / failed["log"]
                    with path.open("rb") as stream:
                        stream.seek(max(0, path.stat().st_size - 16384))
                        tail = stream.read(16384).decode(errors="replace")
                    if ALLOCATION.search(tail):
                        retry_allowed = False
                        detail = (
                            f"{failed['log'].removeprefix('log.')} reported a memory "
                            "allocation failure. Automatic retry was stopped because "
                            "fewer wall layers do not reduce earlier volume refinement. "
                            "Check available memory and any WSL memory limit before "
                            "retrying, or use a larger machine. A coarser mesh can be "
                            "used as a geometry trial, but must still pass all mesh "
                            "checks before a resistance solve. Saved inputs and logs "
                            "were retained."
                        )
                except OSError:
                    pass  # Keep the original failure; no allocation claim without its log.
        if process["processes_stopped"] and process["returncode"] == 0:
            try:
                # A conditional step with a recorded outcome is judged by its
                # record, and a skipped display-only step has no log.
                skipped = {item["log"] for item in process.get("skipped", [])}
                logs = [
                    context.case_dir / c["log"]
                    for c in commands
                    if "log" in c
                    and "record" not in c
                    and "requires_record" not in c
                    and c["log"] not in skipped
                ]
                if not all(log_end(path)[0] for path in logs):
                    raise ValueError(
                        "utility log lacks a normal End marker or contains a fatal error"
                    )
                if context.phase == "mesh":
                    if not log_end(context.case_dir / "log.checkMesh")[2]:
                        raise ValueError("checkMesh log lacks an explicit verdict")
                    if quick:
                        from shipcfd.quick_estimate.gate import check_mesh

                        mesh = check_mesh(context.case_dir, context.yplus_estimate)
                    else:
                        mesh = dataclasses.asdict(
                            evaluate_mesh_gate(context.case_dir, context.yplus_estimate)
                        )
                    passed, detail = mesh["passed"], mesh["reason"]
                else:
                    if launch_inputs is not None:
                        verify_launch_inputs(context.case_dir, launch_inputs)
                    _, last, _ = log_end(context.case_dir / solver_log)
                    tolerance = max(1e-9, abs(context.end_time) * 5e-7)
                    normal = (
                        last is not None
                        and math.isfinite(last)
                        and last + tolerance >= context.end_time
                    )
                    detail = (
                        "requested end time reached"
                        if normal
                        else "solver exited before requested end time"
                    )
            except (OSError, MeshGateError, ValueError) as exc:
                detail = str(exc)
                passed = False if context.phase == "mesh" else None
                normal = False if context.phase == "solve" else None
        stopped, reconstruction, fields = process["processes_stopped"], None, None
        if context.phase == "solve":
            fields = self._fields_reconstruction(context, process)
            if fields["status"] == "unavailable":
                detail = f"{detail}; {FIELDS_SKIPPED}"
            elif fields["status"] == "failed":
                detail += "; reconstructPar failed; reconstructed fields are unavailable for display; the solver outcome is unchanged"
        if context.phase == "mesh":
            # Acceptance is already decided above from the parallel checkMesh
            # on the decomposed mesh and the mesh gate. The serial copy runs
            # only for an accepted parallel mesh and cannot change `passed`.
            if passed is not True:
                reconstruction = {"status": "not_run", "detail": "mesh not accepted"}
            elif context.n_cores == 1:
                reconstruction = {
                    "status": "not_required",
                    "detail": "one core: constant/polyMesh is the global mesh",
                }
            else:
                reconstruction = self._reconstruct_accepted_mesh(context, cancel)
                stopped = stopped and reconstruction["process"]["processes_stopped"]
                if reconstruction["status"] != "succeeded":
                    detail = f"{detail}; {RECONSTRUCTION_UNAVAILABLE}"
        evidence = {
            "runtime": self.info,
            "process": process,
            "mesh_gate": mesh,
            "mesh_reconstruction": reconstruction,
            "fields_reconstruction": fields,
            "normal_end_reached": normal,
            "detail": detail,
            "retry_allowed": retry_allowed,
            "command_plan": commands,
            "resume_time": context.resume_time,
            "logs": _inventory(context.case_dir, context.case_dir.glob("log.*"))
            if stopped
            else None,
        }
        _atomic_write(
            context.attempt_dir / "native-evidence.json", _json_bytes(evidence)
        )
        return StageResult(
            process["returncode"],
            stopped,
            mesh_checks_passed=passed,
            normal_end_reached=normal,
            detail=detail,
            checkpoint="unverified",
            retry_allowed=retry_allowed,
            mesh_proof_sha256=process.get("mesh_proof_sha256"),
            fields_proof_sha256=process.get("fields_proof_sha256"),
            save_on_stop=process.get("save_on_stop"),
        )

    @staticmethod
    def _fields_reconstruction(context, process):
        """Reconstructed-field availability, reported apart from solve outcome."""
        if context.n_cores == 1:
            return {"status": "not_required", "detail": "one core: fields are global"}
        record = context.case_dir / RECONSTRUCTION_STATUS
        recorded = (
            record.read_text(errors="replace").strip()
            if record.is_file() and not record.is_symlink()
            else None
        )
        skipped = [
            s for s in process.get("skipped", []) if s["log"] == "log.reconstructPar"
        ]
        ran = [
            c
            for c in process.get("commands", [])
            if c.get("log") == "log.reconstructPar"
        ]
        if skipped:
            return {
                "status": "unavailable",
                "mesh_record": recorded,
                "detail": "reconstructPar skipped: " + skipped[0]["reason"],
            }
        if ran and ran[-1].get("returncode") == 0 and not ran[-1].get("display_failed"):
            return {"status": "reconstructed", "mesh_record": recorded, "detail": ""}
        return {
            "status": "not_run" if not ran else "failed",
            "mesh_record": recorded,
            "detail": "solve stopped before reconstructPar"
            if not ran
            else "reconstructPar failed",
        }

    def _reconstruct_accepted_mesh(self, context, cancel):
        """Serial global copy of an accepted parallel mesh, in its own guardian.

        Its outcome is written to RECONSTRUCTION_STATUS in the case, so it is
        part of the accepted-mesh inventory that every solve copies. A failure
        is recorded and reported; it never rejects the accepted mesh.
        """
        commands = command_plan(
            self.executables,
            phase="reconstruct",
            n_cores=context.n_cores,
            wave_damping=False,
        )
        directory = context.attempt_dir / "mesh-reconstruction"
        directory.mkdir()
        process = guarded(
            directory,
            context.case_dir,
            commands,
            self.hashes,
            self.environment,
            cancel,
        )
        record = {"command_plan": commands, "process": process}
        if not process["processes_stopped"]:
            # Ownership is unknown: write nothing into the case.
            return {**record, "status": "unknown", "detail": process["detail"]}
        status, detail = "failed", process["detail"]
        if process["returncode"] == 0 and not process.get("cancelled"):
            try:
                if all(log_end(context.case_dir / c["log"])[0] for c in commands):
                    status = "succeeded"
                    detail = "global mesh written to constant/polyMesh"
                else:
                    detail = "reconstructParMesh log lacks a normal End marker or contains a fatal error"
            except OSError as exc:
                detail = f"reconstructParMesh log unreadable: {exc}"
        if status == "failed":
            log = context.case_dir / "log.reconstructParMesh"
            try:
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 16384))
                    if ALLOCATION.search(stream.read(16384).decode(errors="replace")):
                        detail += (
                            "; reconstructParMesh reported a memory allocation failure"
                        )
            except OSError:
                pass  # No allocation claim without its log.
        _atomic_write(
            context.case_dir / RECONSTRUCTION_STATUS, (status + "\n").encode()
        )
        return {**record, "status": status, "detail": detail}
